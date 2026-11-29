"""Local three-grade priority model, independent of the filed priority."""
from __future__ import annotations

import json
import os

import httpx

from core.llm import OrderAnalysis
from core.priority import PRIORITIES


MODEL = "powerplant-priority-14b"
PROMPT = """你是火电厂工单优先级复核助手。只根据工单原文独立判断处理优先级。
只输出一个 JSON 对象。顶层字段为 priority_review，其内部只有 suggested_priority 和 evidence 两个字段。suggested_priority 必须从「普通」「高」「紧急」中选择一个字符串。
紧急：原文明确存在紧迫安全或运行风险，或明确要求立即处置。高：原文明确有显著功能影响、备用能力下降或需要优先处置，但未说明要立即处置。普通：原文有影响轻微、可继续稳定运行或可计划处置的依据。
结合原文已写明的影响、备用情况、风险和处置要求，选出支持最充分的一个档位。设备失效本身不决定等级。evidence 必须是一段能支撑所选档位的非空连续原文，引文须逐字一致。不要推测原文未写明的事实，不输出其他字段、原因或 Markdown。"""


class Priority14BAnalyzer:
    def __init__(
        self,
        api_url: str,
        *,
        model: str = MODEL,
        timeout: float = 60.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self.api_url = api_url.rstrip("/")
        self.url = self.api_url + "/chat/completions"
        self.model = model
        self.timeout = timeout
        self.client = httpx.Client(timeout=timeout, transport=transport, trust_env=False)

    @classmethod
    def from_env(cls) -> "Priority14BAnalyzer | None":
        url = os.getenv("PRIORITY14B_API_URL", "").strip()
        if not url:
            return None
        model = os.getenv("PRIORITY14B_MODEL", MODEL).strip() or MODEL
        try:
            timeout = float(os.getenv("PRIORITY14B_TIMEOUT", "60"))
        except ValueError:
            timeout = 60.0
        return cls(url, model=model, timeout=timeout)

    def health_check(self, timeout: float = 3.0) -> dict:
        try:
            response = self.client.get(self.api_url + "/models", timeout=timeout)
            response.raise_for_status()
            models = [m.get("id") for m in response.json().get("data", []) if isinstance(m, dict)]
            return {"ok": True, "api_url": self.api_url, "model": self.model, "available_models": models}
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            return {"ok": False, "api_url": self.api_url, "model": self.model, "error": str(exc)}

    def analyze(self, text: str) -> OrderAnalysis:
        try:
            response = self.client.post(
                self.url,
                json={
                    "model": self.model,
                    "messages": [{"role": "user", "content": f"{PROMPT}\n{text}"}],
                    "max_tokens": 128,
                    "temperature": 0.01,
                    "top_p": 0.7,
                },
            )
            response.raise_for_status()
            result = json.loads(response.json()["choices"][0]["message"]["content"])
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
            return OrderAnalysis(status="error", model=self.model, error="本地 14B 未返回可读取的判级结果")

        priority = result.get("priority_review") if isinstance(result, dict) else None
        if (
            not isinstance(priority, dict)
            or set(result) != {"priority_review"}
            or set(priority) != {"suggested_priority", "evidence"}
            or priority["suggested_priority"] not in PRIORITIES
        ):
            return OrderAnalysis(status="error", model=self.model, error="本地 14B 的判级字段不符合三档格式")
        quote = priority["evidence"]
        if not isinstance(quote, str) or not quote.strip() or quote not in text:
            return OrderAnalysis(status="error", model=self.model, error="本地 14B 未提供可逐字核对的判级引文")
        return OrderAnalysis(
            status="ok",
            model=self.model,
            priority_review={
                **priority,
                "reason": "本地 14B 根据工单原文提供审核建议",
            },
        )
