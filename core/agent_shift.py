"""值班长智能体（openJiuwen ReActAgent）：把一个班次的工单放在一起看。

单条工单的智能体看不到工单之间的关系。值班长读一个班次内的全部工单，找出：
* repeated：同一机组的同一设备 / 系统在本班次内接连出现问题（尤其在恶化），建议升级或通知专工；
* duplicate：同一件事被重复录入，建议合并；
* escalate：结合本班次其他工单，某条工单应提高等级；
* watch：值得交接班时提醒关注的其他情况。

全部工具只读；结论只是给值班人员的建议，不自动改等级或推送。代码校验：工单必须在本班次内；
repeated / duplicate 至少两条且同一机组；证据只能来自本次调用过的工具，数字要能在工具返回中找到。
"""
from __future__ import annotations

import time
import uuid
from typing import Callable, Optional

from core.agent_dispatch import (Trace, _SPECS, available, build_agent, check_evidence, component_lookup,
                                 import_error, invoke_traced, teardown, wrap_tools, _run_coro)

AGENT_VERSION = "shift-supervisor-v1-openjiuwen"
BUDGET = 12
MAX_ITERATIONS = 16
TYPES = {"repeated": "同机组同设备接连出问题", "duplicate": "重复录入", "escalate": "建议升级", "watch": "提醒关注"}
GROUP_TYPES = {"repeated", "duplicate"}

NO_ARGS = {"type": "object", "properties": {}}
SHIFT_TOOLS = [
    {"name": "list_shift_orders", "description": "列出本班次的全部工单（按时间先后）：序号、工单号、机组、填报等级、等级复核、标题、系统识别的设备和故障标签。",
     "parameters": NO_ARGS},
    {"name": "get_order", "description": "查看一条工单的原文和标签。",
     "parameters": {"type": "object", "properties": {"event_id": {"type": "string"}}, "required": ["event_id"]}},
    {"name": "compare_orders", "description": "比较两条工单：是否同一机组、原文相似度（0–1）、共同的设备和故障标签。",
     "parameters": {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "string"}}, "required": ["a", "b"]}},
    {"name": "unit_history", "description": "查某机组某设备在本班次之前的历史工单条数和最近几条标题，用来判断是否长期反复。",
     "parameters": {"type": "object", "properties": {"unit_no": {"type": "string"},
                                                     "device_code": {"type": "string", "description": "设备代码，如 TURBINE、FWP"}},
                    "required": ["unit_no", "device_code"]}},
    _SPECS["lookup_component"],
]
SUBMIT_SHIFT_REPORT = {
    "name": "submit_shift_report", "description": "提交本班次的值班长报告。",
    "parameters": {"type": "object", "properties": {
        "findings": {"type": "array", "items": {"type": "object", "properties": {
            "type": {"type": "string", "enum": list(TYPES)},
            "event_ids": {"type": "array", "items": {"type": "string"}, "description": "涉及的工单号"},
            "unit_no": {"type": "string"},
            "summary": {"type": "string", "description": "发现了什么，不超过 60 字"},
            "suggestion": {"type": "string", "description": "建议值班人员怎么做，不超过 40 字"},
            "evidence": {"type": "array", "items": {"type": "object", "properties": {
                "tool": {"type": "string"}, "fact": {"type": "string"}}, "required": ["tool", "fact"]}}},
            "required": ["type", "event_ids", "summary", "suggestion", "evidence"]}},
        "summary": {"type": "string", "description": "本班次整体情况，不超过 80 字"}},
        "required": ["findings", "summary"]}}
LABELS = {"list_shift_orders": "查看本班次工单", "get_order": "查看工单", "compare_orders": "比较两条工单",
          "unit_history": "查机组设备历史", "lookup_component": "查设备部件知识库", "submit_shift_report": "提交值班长报告"}

PROMPT = f"""你是火电厂的值班长。下面是一个班次内的全部运维工单，你要把它们放在一起看，找出单看一条工单发现不了的情况：
- repeated：同一机组的同一台设备或同一系统，在本班次内接连出现问题，特别是数值在恶化、现象在增多的，建议升级或通知专工；
- duplicate：同一件事被重复录入（同一机组、同一设备、同一现象和数值），建议合并；
- escalate：结合本班次其他工单，某条工单的等级明显偏低，建议升级；
- watch：其他值得交接班时提醒的情况。
判断要点：不同机组的设备是不同的设备，不能归为一组；同一机组但属于不同系统的问题，也不是同一个问题；标题相似不等于重复录入，要看机组、设备和数值。
工作方式：先调用 list_shift_orders 看全部工单，对可能有关联的工单用 get_order 看原文、用 compare_orders 比较，需要时用 unit_history 查历史、用 lookup_component 判断部件属于哪个系统。
只报告有明确依据的发现，没有就不报；evidence 每条写明来自哪个工具（tool）和具体事实（fact），只引用你本次真正调用过的工具。
最多调用 {BUDGET} 次工具。调用 submit_shift_report 提交后，直接回复“完成”。"""


def _char_ngrams(text: str) -> set[str]:
    t = "".join(text.split())
    return {t[i:i + 2] for i in range(len(t) - 1)}


def text_similarity(a: str, b: str) -> float:
    """Jaccard similarity of character bigrams (no model, no index)."""
    x, y = _char_ngrams(a), _char_ngrams(b)
    return round(len(x & y) / len(x | y), 3) if x and y else 0.0


class ShiftToolbox:
    """Read-only tools over one shift's orders."""

    def __init__(self, *, orders: list[dict], tags: dict[str, list[dict]], review_levels: dict[str, str],
                 history: Callable[[str, str, set], list[dict]]):
        self.orders = orders
        self.by_id = {o["event_id"]: o for o in orders}
        self.tags, self.review_levels, self.history = tags, review_levels, history

    def run(self, name: str, args: dict) -> tuple[dict, str]:
        fn = getattr(self, f"t_{name}", None)
        if fn is None:
            return {"error": f"没有名为 {name} 的工具"}, f"调用了不存在的工具 {name}"
        return fn(**{k: v for k, v in args.items() if not k.startswith("_")})

    def _names(self, eid: str, category: str) -> list[str]:
        return [t["name"] for t in self.tags.get(eid, []) if t["category"] == category]

    def t_list_shift_orders(self):
        items = [{"seq": i + 1, "event_id": o["event_id"], "unit_no": o.get("unit_no"), "level": o.get("level"),
                  "review_level": self.review_levels.get(o["event_id"]), "title": o["title"],
                  "devices": self._names(o["event_id"], "device_type"), "faults": self._names(o["event_id"], "fault_type")}
                 for i, o in enumerate(self.orders)]
        return {"orders": items}, f"本班次 {len(items)} 条工单"

    def t_get_order(self, event_id: str):
        o = self.by_id.get(event_id)
        if o is None:
            return {"error": f"{event_id} 不在本班次"}, f"{event_id} 不在本班次"
        return ({"event_id": event_id, "unit_no": o.get("unit_no"), "level": o.get("level"), "title": o["title"],
                 "content": o.get("content", ""), "tags": [{"code": t["code"], "name": t["name"], "category": t["category"]}
                                                          for t in self.tags.get(event_id, [])]},
                f"{o['title']}（{o.get('unit_no') or '机组未填'}）")

    def t_compare_orders(self, a: str, b: str):
        oa, ob = self.by_id.get(a), self.by_id.get(b)
        if oa is None or ob is None:
            return {"error": "工单不在本班次"}, "工单不在本班次"
        ta = {t["code"]: t["name"] for t in self.tags.get(a, [])}
        tb = {t["code"]: t["name"] for t in self.tags.get(b, [])}
        sim = text_similarity(oa["title"] + oa.get("content", ""), ob["title"] + ob.get("content", ""))
        return ({"a": a, "b": b, "same_unit": oa.get("unit_no") == ob.get("unit_no"), "units": [oa.get("unit_no"), ob.get("unit_no")],
                 "text_similarity": sim, "shared_tags": [ta[c] for c in ta if c in tb]},
                f"{a} 与 {b}：{'同一机组' if oa.get('unit_no') == ob.get('unit_no') else '不同机组'}，原文相似度 {sim}")

    def t_unit_history(self, unit_no: str, device_code: str):
        rows = self.history(unit_no, device_code, set(self.by_id))
        return ({"unit_no": unit_no, "device_code": device_code, "count": len(rows),
                 "recent": [{"event_id": r["event_id"], "title": r["title"], "level": r.get("level")} for r in rows[-5:]]},
                f"{unit_no} 含 {device_code} 的历史工单 {len(rows)} 条")

    def t_lookup_component(self, term: Optional[str] = None):
        text = "\n".join(o["title"] + "\n" + o.get("content", "") for o in self.orders)
        return component_lookup({"title": "", "content": text}, term)


def validate_report(args: dict, trace: Trace, orders: list[dict]) -> dict:
    """Keep findings that refer to orders of this shift; group findings need >= 2 orders on one unit."""
    unit = {o["event_id"]: o.get("unit_no") for o in orders}
    findings, notes, seen = [], [], set()
    for f in args.get("findings") or []:
        ftype = (f or {}).get("type")
        ids = [e for e in dict.fromkeys(f.get("event_ids") or []) if e in unit]
        dropped = [e for e in f.get("event_ids") or [] if e not in unit]
        if ftype not in TYPES:
            notes.append(f"类型 {ftype} 无效，已丢弃")
            continue
        if dropped:
            notes.append(f"{'、'.join(dropped)} 不在本班次，已从发现中去掉")
        if not ids or (ftype in GROUP_TYPES and len(ids) < 2):
            notes.append(f"{TYPES[ftype]}的发现工单不足，已丢弃")
            continue
        if ftype in GROUP_TYPES and len({unit[e] for e in ids}) > 1:
            notes.append(f"{TYPES[ftype]}的发现跨了不同机组（{'、'.join(ids)}），已丢弃")
            continue
        key = (ftype, tuple(sorted(ids)))
        if key in seen:
            continue
        seen.add(key)
        local: list[str] = []
        evidence = check_evidence(f, trace, local)
        notes += local
        findings.append({"type": ftype, "type_label": TYPES[ftype], "event_ids": ids, "unit_no": unit[ids[0]],
                         "summary": str(f.get("summary") or "")[:120], "suggestion": str(f.get("suggestion") or "")[:80],
                         "evidence": evidence, "valid_evidence": bool(evidence)})
    return {"findings": findings, "summary": str(args.get("summary") or "")[:160], "notes": notes}


class ShiftSupervisorAgent:
    engine = "openjiuwen_shift"

    def __init__(self, llm_config):
        if not available():
            raise RuntimeError(f"openjiuwen 不可用：{import_error()}")
        self.cfg, self.model = llm_config, llm_config.model

    def run(self, box: ShiftToolbox) -> dict:
        start = time.monotonic()
        trace = Trace("值班长", BUDGET)
        agent, error = None, None
        try:
            agent = build_agent(self.cfg, f"shift_{uuid.uuid4().hex[:10]}", PROMPT,
                                wrap_tools(SHIFT_TOOLS, box, trace, SUBMIT_SHIFT_REPORT, LABELS), MAX_ITERATIONS)
            query = f"本班次共 {len(box.orders)} 条工单，请做值班长分析。"
            _run_coro(invoke_traced(agent, trace, query))
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:300]
        teardown([agent] if agent else [])
        if trace.decision is not None:
            result, status = validate_report(trace.decision, trace, box.orders), "ok"
        else:
            result = {"findings": [], "summary": "值班长未能给出报告", "notes": []}
            status = "error" if (error or trace.error) else "incomplete"
        return {"status": status, "agent_version": AGENT_VERSION, "engine": self.engine, "model": self.model,
                "event_ids": [o["event_id"] for o in box.orders], **result, "steps": trace.steps,
                "tool_calls": trace.calls, "usage": trace.usage,
                "duration_ms": int((time.monotonic() - start) * 1000), "error": error or trace.error}
