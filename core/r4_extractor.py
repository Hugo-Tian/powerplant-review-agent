"""Run the R4 LoRA with its evaluated prompt and retain grounded observations."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os

import httpx

from core.llm import OrderAnalysis


MODEL = "powerplant-r4"
PROMPT = """你是火电厂工单复核助手。阅读工单原文和预填优先级，只输出一个 JSON 对象。
格式为 {"issues":[{"device_name":null,"problem":null,"is_failed":null,"evidence":""}],"defect_review":{"status":"unknown","evidence":""},"priority_review":{"suggested_priority":null,"evidence":""}}。字段名必须准确，不输出其他字段或 Markdown。
issues 逐项记录异常设备或部件、问题、是否失效和原文证据。明确失去自身功能时 is_failed 填 true；明确仍可工作或仅功能劣化填 false；未能判断填 null。部件失效仅标该部件。只作地点的设备不要当成故障对象。无可提取的问题时 issues 填 []。工单号、机组号、设备编号、KKS、设备类型、厂家和型号由规则或台账处理。
defect_review.status 取 present（有缺陷）、absent（无缺陷）、unknown（待确认）。有缺陷或无缺陷都要引用支持该判断的原文。待确认可引用原文中的现象或待核查描述。
priority_review.suggested_priority 取「普通」「高」「紧急」或 null。明确无缺陷时填 null。只在原文足以支撑改档时调整预填等级，并逐字引用对应的影响、风险、备用情况或处置要求。紧急需要明确紧迫风险或立即处置；高需要明显功能影响、冗余下降或优先处置依据；普通需要可计划处理或影响轻微的依据。等级证据不足、有已填等级时保留已填值并将等级 evidence 填空字符串；无预填值且证据不足时填 null。预填等级不是原文证据。
所有 evidence 必须逐字引用工单原文。没有对应证据填空字符串，不生成理由。is_failed 为 true 或 false 时须提供该对象的状态依据。null、true 和 false 都不加引号。"""


@dataclass
class R4Analysis(OrderAnalysis):
    observations: list[dict] = field(default_factory=list)

    def to_public(self) -> dict:
        result = {"status": self.status, "model": self.model, "observations": self.observations}
        if self.error:
            result["error"] = self.error
        return result


class R4Extractor:
    def __init__(
        self,
        api_url: str,
        *,
        model: str = MODEL,
        timeout: float = 45.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self.api_url = api_url.rstrip("/")
        self.url = self.api_url + "/chat/completions"
        self.model = model
        self.timeout = timeout
        self.client = httpx.Client(timeout=timeout, transport=transport, trust_env=False)

    @classmethod
    def from_env(cls) -> "R4Extractor | None":
        url = os.getenv("R4_API_URL", "").strip()
        if not url:
            return None
        model = os.getenv("R4_MODEL", MODEL).strip() or MODEL
        try:
            timeout = float(os.getenv("R4_TIMEOUT", "45"))
        except ValueError:
            timeout = 45.0
        return cls(url, model=model, timeout=timeout)

    def health_check(self, timeout: float = 3.0) -> dict:
        try:
            response = self.client.get(self.api_url + "/models", timeout=timeout)
            response.raise_for_status()
            models = [m.get("id") for m in response.json().get("data", []) if isinstance(m, dict)]
            return {"ok": True, "api_url": self.api_url, "model": self.model, "available_models": models}
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            return {"ok": False, "api_url": self.api_url, "model": self.model, "error": str(exc)}

    def analyze(self, text: str, level: str | None) -> R4Analysis:
        user = f"{PROMPT}\n【工单原文】\n{text}\n\n【预填优先级】{level or '未填写'}"
        try:
            response = self.client.post(
                self.url,
                json={
                    "model": self.model,
                    "messages": [{"role": "user", "content": user}],
                    "max_tokens": 512,
                    "temperature": 0.01,
                    "top_p": 0.7,
                },
            )
            response.raise_for_status()
            result = json.loads(response.json()["choices"][0]["message"]["content"])
            if not isinstance(result, dict) or not isinstance(result.get("issues"), list):
                raise ValueError("模型未返回异常列表")
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
            return R4Analysis(status="error", model=self.model, error="本地 R4 服务未返回有效的工单分析")

        observations = []
        for issue in result["issues"]:
            if not isinstance(issue, dict):
                continue
            quote = issue.get("evidence")
            if not isinstance(quote, str) or not quote.strip() or quote not in text:
                continue
            device, problem = issue.get("device_name"), issue.get("problem")
            observations.append(
                {
                    "device_name": device if isinstance(device, str) else None,
                    "problem": problem if isinstance(problem, str) else None,
                    "evidence": quote,
                }
            )
        return R4Analysis(status="ok", model=self.model, observations=observations)
