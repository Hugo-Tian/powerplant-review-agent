"""把人工审核过的记录整理成大模型微调样本（对话格式 JSONL）。

两类任务：
* ``order_analysis``：工单理解。提示词与线上 ``core/llm.py`` 完全一致（SYSTEM_PROMPT + build_user_prompt），
  微调后的模型可直接通过 ``LLM_BASE_URL`` 替换现在的大模型，代码不改。
  目标答案来自线上大模型当时的输出（“教师”标签），再用人工结论修正：
  值班人员确认的紧急 → 等级改为紧急；专工驳回的新词 → 删除。被人工修正过的样本标为 ``human``。
* ``push_review``：某条工单该不该推给某位专工。目标来自专工在工作台上的确认 / 修正。
  这是为以后“本地审核模型”准备的数据，目前线上没有直接使用这个提示词。

只做整理，不调用模型。模拟审核（``scripts/simulate_review.py``）写入的记录默认不导出，
因为它们来自规则，用来训练只会让模型模仿规则。
"""
from __future__ import annotations

import hashlib
import json
from typing import Iterable, Optional

from core.inference import PushPredictor, WorkOrder
from core.llm import LEVELS, PROMPT_VERSION, SYSTEM_PROMPT, build_user_prompt

FORMAT_VERSION = "finetune-v2-defect-priority"
SIMULATED_REVIEWERS = {"模拟审核（规则）"}
SYNTHETIC_PREFIXES = ("SYNTH-", "HARD-", "HOLD", "SA-", "SB-", "SC-", "BR-")
PUSH_THRESHOLD = 0.5  # 与工作台“目前推送”一致：score >= 0.5

PUSH_REVIEW_SYSTEM = """你是火电厂工单推送审核助手。根据一条运维工单和一位专工的岗位、负责机组，判断这条工单是否应推送给他。
只依据工单原文和岗位信息。输出 JSON：{"push": true/false, "score": 0~1, "reason": "一句话理由"}。
score 表示推送的必要程度：0.5 及以上表示应推送。"""


def split_of(event_id: str, val_ratio: float) -> str:
    """按工单划分训练 / 验证集（同一工单的所有样本在同一侧，避免泄漏），结果稳定可复现。"""
    h = int(hashlib.sha256(event_id.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
    return "val" if h < val_ratio else "train"


def anon(value: str) -> str:
    return "r-" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:10] if value else ""


def is_synthetic(order: dict) -> bool:
    """本项目生成的模拟工单（标题带【模拟】、正文写明虚构、或工单号是生成器 / 题集的前缀）。"""
    text = f"{order.get('title', '')}{order.get('content', '')}"
    return "【模拟】" in text or "虚构" in text or str(order.get("event_id", "")).startswith(SYNTHETIC_PREFIXES)


def order_text(order: dict) -> str:
    return PushPredictor.order_text(WorkOrder(**{k: v for k, v in order.items() if k in WorkOrder.__dataclass_fields__}))


def analysis_target(result: dict, level: str, *, rejected_terms: set, duty: Optional[dict]) -> tuple[dict, list[str]]:
    """线上大模型的工单理解输出（已过护栏）+ 人工修正 → 目标 JSON；返回 (目标, 用到的人工修正)。"""
    a = result.get("analysis") or {}
    tags = [{"code": t["code"], "category": t["category"], "span": t.get("span") or t.get("name", ""),
             "confidence": round(float(t.get("confidence", 0.5)), 2)}
            for t in result.get("tags") or [] if t.get("llm")]
    human = []
    terms = []
    for n in a.get("new_terms") or []:
        if (n["term"], n["category"]) in rejected_terms:
            human.append(f"删除被驳回的新词：{n['term']}")
            continue
        terms.append({"term": n["term"], "category": n["category"], "span": n.get("span") or n["term"]})
    defect = dict(a.get('defect_review') or {'status':'unknown','reason':'历史记录未标注缺陷状态','evidence':''})
    priority = dict(a.get('priority_review') or {'suggested_priority':None,'reason':'历史记录缺少新版优先级标注','evidence':''})
    if duty and duty.get('status') == 'confirmed':
        defect = {'status':'present','reason':'值班人员确认紧急缺陷','evidence':duty.get('span') or ''}
        priority = {'suggested_priority':'紧急','reason':'值班人员确认紧急。'+(duty.get('comment') or ''),'evidence':duty.get('span') or ''}
        human.append('值班人员确认紧急')
    states = [{k: state[k] for k in ('object','severity','span')} for state in a.get('states') or []]
    return {'tags':tags,'new_terms':terms,'defect_review':defect,'priority_review':priority,'states':states}, human


def analysis_sample(order: dict, result: dict, *, rejected_terms: set, duty: Optional[dict], val_ratio: float) -> Optional[dict]:
    if (result.get("analysis") or {}).get("status") != "ok" or order.get("level") not in [*LEVELS, None]:
        return None
    target, human = analysis_target(result, order["level"], rejected_terms=rejected_terms, duty=duty)
    if duty and duty.get("span") and duty["span"] not in order_text(order):
        return None  # 证据必须逐字来自原文，与线上护栏一致
    return {"messages": [{"role": "system", "content": SYSTEM_PROMPT},
                         {"role": "user", "content": build_user_prompt(order_text(order), order["level"])},
                         {"role": "assistant", "content": json.dumps(target, ensure_ascii=False)}],
            "meta": {"task": "order_analysis", "event_id": order["event_id"], "split": split_of(order["event_id"], val_ratio),
                     "label_source": "human" if human else "teacher", "human_edits": human,
                     "teacher_model": (result.get("analysis") or {}).get("model"), "prompt_version": PROMPT_VERSION,
                     "synthetic_order": is_synthetic(order),
                     "format": FORMAT_VERSION}}


def push_user_prompt(order: dict, role: str, units: list) -> str:
    fields = [f"标题：{order['title']}", f"等级：{order['level']}", f"机组：{order.get('unit_no') or '未填'}",
              f"设备类型：{order.get('device_type_name') or '未填'}", f"内容：{order['content']}"]
    return ("【工单】\n" + "\n".join(fields) + f"\n\n【专工】岗位：{role or '未填'}；负责机组：{'、'.join(units) or '未填'}\n\n"
            "请输出 JSON：{\"push\": ..., \"score\": ..., \"reason\": ...}")


def push_sample(sample: dict, *, val_ratio: float) -> dict:
    """``sample``：``SQLiteStore.reviewed_samples()`` 的一项。"""
    order, profile, result, fb = sample["order"], sample["profile"], sample["result"], sample["feedback"]
    score = result["score"] if fb["action"] == "confirm" else fb.get("corrected_score")
    if score is None:  # 只改了推送类型：分数沿用系统的
        score = result["score"]
    target = {"push": score >= PUSH_THRESHOLD, "score": round(float(score), 2),
              "reason": (fb.get("comment") or "").strip() or ("专工确认系统判断。" if fb["action"] == "confirm" else "专工修正。")}
    return {"messages": [{"role": "system", "content": PUSH_REVIEW_SYSTEM},
                         {"role": "user", "content": push_user_prompt(order, profile.get("role", ""),
                                                                      profile.get("responsible_units") or [])},
                         {"role": "assistant", "content": json.dumps(target, ensure_ascii=False)}],
            "meta": {"task": "push_review", "event_id": order["event_id"], "split": split_of(order["event_id"], val_ratio),
                     "label_source": "human", "action": fb["action"], "reviewer": anon(fb.get("reviewer", "")),
                     "simulated": fb.get("reviewer") in SIMULATED_REVIEWERS, "synthetic_order": is_synthetic(order),
                     "system_score": result["score"],
                     "format": FORMAT_VERSION}}


def check_sample(s: dict) -> list[str]:
    """训练前的格式检查；返回问题列表（空表示没问题）。"""
    problems = []
    msgs = s.get("messages")
    if not isinstance(msgs, list) or [m.get("role") for m in msgs] != ["system", "user", "assistant"]:
        return ["messages 必须是 system / user / assistant 三条"]
    if any(not str(m.get("content") or "").strip() for m in msgs):
        problems.append("有空消息")
    try:
        out = json.loads(msgs[2]["content"])
    except ValueError:
        return problems + ["assistant 不是 JSON"]
    task = (s.get("meta") or {}).get("task")
    if task == "order_analysis":
        if set(out) != {"tags", "new_terms", "states", "defect_review", "priority_review"}:
            problems.append("order_analysis 字段不对")
        elif out['defect_review'].get('status') not in ('present','absent','unknown'):
            problems.append('defect status 无效')
        elif out['priority_review'].get('suggested_priority') not in [*LEVELS, None]:
            problems.append('priority 无效')
        elif out['defect_review']['status'] != 'present' and out['priority_review']['suggested_priority'] is not None:
            problems.append('无缺陷或未知不能有处理优先级')
    elif task == "push_review":
        if not isinstance(out.get("push"), bool) or not 0 <= float(out.get("score", -1)) <= 1:
            problems.append("push_review 的 push / score 不对")
    else:
        problems.append(f"未知任务 {task}")
    return problems


def summarize(samples: Iterable[dict]) -> dict:
    out: dict = {}
    for s in samples:
        m = s["meta"]
        d = out.setdefault(m["task"], {"train": 0, "val": 0, "human": 0, "teacher": 0, "synthetic_order": 0})
        d[m["split"]] += 1
        d[m["label_source"]] += 1
        d["synthetic_order"] += bool(m.get("synthetic_order"))
    return out
