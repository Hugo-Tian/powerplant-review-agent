"""Tiered Multi-Agent Collaboration Orchestrator for work-order dispatch and risk review.

Architecture (3 lanes, L0 deterministic router = 0 tokens):
- Green lane: unambiguous routine orders or absent defects -> deterministic rule result (0 LLM calls).
  Orders whose text carries safety/emergency cues (fire, smoke, trip, shutdown, hydrogen leak ...) never go green.
- Yellow lane: single-discipline review; pending emergencies enter the red lane once.
- Red lane: cross-discipline coupling, ambiguous/missing device, or suspected emergency ->
    0) Safety/Urgency Veto Agent runs first; its verified verdict is broadcast to every specialist;
    1) Parallel Specialist Agents (one per rostered role) sharing the full role map and roster, each deciding
       only for its own role (shared context, separate responsibility);
    2) Conditional Adversarial Critic Agent when a reviewable defect has no recipient after validation;
    3) Deterministic code arbiter reusing OrderReviewAgent's guardrails; each submission is validated against
       its own agent's sources, and a verified emergency applies the own-unit awareness rule (pending duty).

The primary_verified mode pairs the whole-order reviewer with an independent, short safety check.
Conflicting emergency assessments, missing evidence or an empty recipient list can trigger the critic.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Callable, Optional

from core import usage as token_usage
from core.agent import TOOLS
from core.agent_dispatch import (
    LABELS,
    LEVELS,
    OrderReviewAgent,
    OrderReviewToolbox,
    RELATIONS,
    Trace,
    _ROLE_DECISIONS,
    aggregate,
    build_agent,
    check_evidence,
    device_names,
    quoted_devices,
    invoke_traced,
    level_rank,
    order_view,
    relation,
    reviewed_roles,
    teardown,
    wrap_tools,
)
from core.agent_openjiuwen import _run_coro, available, import_error
from core.agent_urgency import UrgencyToolbox, validate_urgency
from core.dispatch_risk import absence_conflict, duty_evidence, emergency_signal, risk_terms
from core.knowledge import ambiguous_mentions
from core.policy import ROLE_RULES
from core.priority import normalize_priority

AGENT_VERSION = "dispatch-multi-v6-openjiuwen"
ESCALATION_TIMEOUT = 120  # seconds shared by all stages after the initial alert
MODES = ("multi_tiered", "multi_full", "primary_verified")
SPECIALIST_BUDGET = 4
VETO_BUDGET = 4
CRITIC_BUDGET = 3

def facility_only(order: dict, text: str) -> bool:
    """Conservative exception for unanimous exclusions of routine facility work."""
    return (any(term in text for term in ("围栏门锁", "平台栏杆", "集控室空调", "地面积水"))
            and not risk_terms(order) and not quoted_devices(text, text) and not ambiguous_mentions(text))

_SPECS = {t["name"]: t for t in TOOLS}
SPECIALIST_TOOLS = [
    _SPECS["lookup_component"],
    _SPECS["recent_unit_orders"],
    {
        "name": "search_similar",
        "description": "找相似工单、当时的等级和人工审核记录，每条审核标有岗位。",
        "parameters": {"type": "object", "properties": {"k": {"type": "integer", "description": "条数，1–6"}}},
    },
]
_EVIDENCE = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"tool": {"type": "string"}, "fact": {"type": "string"}},
        "required": ["tool", "fact"],
    },
}
SUBMIT_SPECIALIST = {
    "name": "submit_specialist_decision",
    "description": "提交本岗位的接收范围判断与原文证据。",
    "parameters": {
        "type": "object",
        "properties": {
            "devices": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"code": {"type": "string"}, "span": {"type": "string"}},
                    "required": ["code", "span"],
                },
            },
            **{rel: {"type": "string", "enum": [*allowed, "needs_human"]} for rel, allowed in _ROLE_DECISIONS.items()},
            "own_unit_reason": {"type": "string"},
            "other_units_reason": {"type": "string"},
            "evidence": _EVIDENCE,
            "summary": {"type": "string"},
        },
        "required": ["own_unit", "other_units", "evidence"],
    },
}
SUBMIT_VETO = {
    "name": "submit_safety_veto",
    "description": "提交独立安全与紧急程度复核结果。",
    "parameters": {
        "type": "object",
        "properties": {
            "level": {"type": "string", "enum": LEVELS},
            "level_span": {"type": "string", "description": "上调或判定紧急时必须逐字引用原文"},
            "veto_to_duty": {"type": "boolean", "description": "存在安全红线或疑似紧急需值班确认时为 true"},
            "reason": {"type": "string"},
            "evidence": _EVIDENCE,
        },
        "required": ["level", "veto_to_duty", "reason", "evidence"],
    },
}
SUBMIT_CRITIC = {
    "name": "submit_critic_review",
    "description": "凭逐字原文补充遗漏的接收范围，或向现场补问。可维持原判断。",
    "parameters": {
        "type": "object",
        "properties": {
            "agreed": {"type": "boolean", "description": "完全认可各专业与安全员结论为 true"},
            "revisions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "role": {"type": "string"},
                        "devices": SUBMIT_SPECIALIST["parameters"]["properties"]["devices"],
                        "own_unit": {"type": "string", "enum": ["must", "none", "needs_human"]},
                        "other_units": {"type": "string", "enum": ["reference", "none", "needs_human"]},
                        "own_unit_reason": {"type": "string"},
                        "other_units_reason": {"type": "string"},
                        "evidence": _EVIDENCE,
                    },
                    "required": ["role", "evidence"],
                },
            },
            "questions": {"type": "array", "items": {"type": "string"}},
            "critique_summary": {"type": "string"},
        },
        "required": ["agreed", "critique_summary"],
    },
}

MULTI_LABELS = dict(
    LABELS,
    submit_specialist_decision="提交本岗位专业判断",
    submit_safety_veto="提交安全红线复核",
    submit_critic_review="提交对抗复核结论",
)


def classify_lane(order: dict, prediction: Optional[dict], users: list[dict]) -> dict:
    """L0 deterministic router (0 tokens): green (rule fast-path), yellow (single agent), red (multi-agent)."""
    p = prediction or {}
    classification = p.get("defect_review") or {}
    defect = classification.get("status", order.get("defect_status"))
    hits = risk_terms(order)
    reasons: list[str] = []
    triage = p.get("triage") or {}
    needs_dispatch = triage.get("needs_dispatch_review", triage.get("needs_review", True))

    base = normalize_priority(p.get("effective_level"))
    signal = emergency_signal(order, p)
    if defect == "absent" and not hits and not signal:
        return {"lane": "green", "reasons": ["明确无缺陷，免调用智能体"]}

    devices = {t["code"] for t in p.get("tags") or [] if t.get("category") == "device_type"}
    triage_reasons_text = " ".join(triage.get("reasons") or [])

    if signal:
        reasons.append("疑似紧急或存在功能失效线索，需安全红线独立复核")
    if hits:
        reasons.append(f"原文含安全/紧急风险词（{'、'.join(hits[:4])}），需安全红线独立复核")
    if len(devices) >= 2:
        reasons.append(f"涉及多类设备（{','.join(sorted(devices))}），可能跨专业耦合")
    if not devices:
        reasons.append("未识别出明确设备类别，需多专业并行排查")
    if len(devices) == 1:
        owners = {u["role"] for u in users if devices & ROLE_RULES.get(u.get("role"), (set(), set()))[0]}
        if len(owners) != 1:
            reasons.append("该设备未对应唯一在册核心岗位，需核对职责范围")
    if any(k in triage_reasons_text for k in ("地点", "矛盾", "未出现", "冲突", "调用失败")):
        reasons.append("原文存在字段冲突或歧义描述")
    if defect != "present" or not order.get("unit_no") or base not in LEVELS:
        reasons.append("关键字段（缺陷状态/机组/生效等级）待核实")

    if reasons:
        return {"lane": "red", "reasons": reasons}
    if not needs_dispatch and base == "普通":
        scope_votes = {}
        for u in users:
            scope = (u["role"], relation(order, u["responsible_units"]))
            vote = u["currently_pushed"]
            if u.get("current_score") is None or scope_votes.setdefault(scope, vote) != vote:
                return {"lane": "yellow", "reasons": ["同一岗位范围的人员评分不全或候选结论不一致"]}
        return {"lane": "green", "reasons": ["明确常规工单且无灰区冲突，沿用规则匹配"]}
    return {"lane": "yellow", "reasons": ["单一专业灰区复核，走单智能体快速通道"]}


def _specialist_prompt(role: str, devices: dict[str, str]) -> str:
    return f"""你是火电厂【{role}】的专属审核专家。你只对本岗位（{role}）是否接收这张工单下结论，不替其他岗位决策。
已提供 get_order、全部在册岗位的职责与推送规程（get_push_policy）、全部岗位的名册与本岗位人员（role_members），以及安全守门员的紧急度结论，均可直接作为证据来源。
仅在存在明确部件歧义或需查历史审核时调用工具（最多 {SPECIALIST_BUDGET} 次）。
规则：
1. own_unit 只能填 must / none / needs_human；other_units 只能填 reference / none / needs_human。
2. 对照全部岗位的核心设备，用排除法判断真正出问题的设备归哪个岗位；设备仅作地点出现，不是本岗位故障。
3. 两个范围都按当前已生效等级和设备职责提交。疑似紧急的本机组全员知晓由代码另列待确认；此时仍主张常规 must，须在 devices 提交本岗位核心设备及其逐字引文。
4. 本岗位核心设备发生在其他机组时 other_units 填 reference；其他机组的非本专业事件填 none。
5. 可用设备代码：{json.dumps(devices, ensure_ascii=False)}，设备引文必须逐字来自原文。
6. get_order 的 fact 逐字摘自标题或正文。若缺失的事实确实会改变本岗位判断，才填 needs_human 并写明缺什么；否则给出明确判断。
调用 submit_specialist_decision 提交本岗位结论。"""


def _veto_prompt() -> str:
    return f"""你是火电厂独立安全与紧急度守门员（Safety & Urgency Veto Agent）。你与岗位派发解耦，只负责核查风险等级与安全红线。
已提供 get_order，可直接作为证据来源。必要时可调用 lookup_component 或 recent_unit_orders（最多 {VETO_BUDGET} 次）。
规则：
1. 紧急程度只能维持或上调当前等级，不可下调。
2. 仅当原文明确存在紧迫安全/运行风险、保护动作、关键冗余丧失或要求立即处置时才判为「紧急」，并必须逐字引用原文作为 level_span。
3. 区分正在发生的故障、已恢复状态与计划性工作，避免无依据误升紧急。
4. 若判定存在安全红线或疑似紧急需值班确认，将 veto_to_duty 设为 true。
调用 submit_safety_veto 提交结论。"""


def _critic_prompt(roles: list[str]) -> str:
    return f"""你是火电厂工单审核对抗复核员（Adversarial Critic）。你的职责不是附和专家，而是专门挑刺，检查以下三类隐患：
1. 漏推风险：是否有在册岗位（{json.dumps(roles, ensure_ascii=False)}）明明在原文和规程下应接收，却被判为 none？
   注意：本机组紧急事件按规程各岗位都要知晓；工单在其他机组时 own_unit 不适用，核心设备岗位应给 other_units=reference。
2. 错推风险：是否有岗位把仅作地点的设备（如“汽机房”“主变区域”）误当成了故障设备？测点/回路故障与设备本体异常是否区分清楚？
3. 证据缺口：哪些关键事实原文未写明，需要向现场提出 1–3 条具体补问？
只可补充遗漏的 must 或 reference，每项 evidence 至少含一条 get_order 的 fact，逐字摘录含该岗位核心设备或已知别名的工单标题或正文，并说明岗位职责依据。
疑似紧急的本机组全员知晓另由值班确认。此时主张按设备职责补推须在 devices 给出核心设备代码和原文引文。已有推送保持，争议写入 questions。最多调用 {CRITIC_BUDGET} 次工具。
调用 submit_critic_review 提交复核结果。"""


def _json(data) -> str:
    return json.dumps(data, ensure_ascii=False, default=lambda x: x.item() if hasattr(x, "item") else str(x))


def rule_only(mode: str, lane: str, defect: Optional[str]) -> bool:
    return defect == "absent" or (lane == "green" and mode == "multi_tiered")


def dispatch_prediction(predictions, order=None) -> Optional[dict]:
    """Keep the shared order data and consider dispatch doubts from every scored recipient."""
    rows = list(predictions)
    if not rows:
        return None
    triages = [p.get("triage") or {} for p in rows]
    # A no-defect / risk conflict takes precedence over any ordinary recipient prediction.
    source = next((p for p in rows if absence_conflict(order or {}, p)), rows[0])
    return {**source, "triage": {
        **triages[0],
        "needs_dispatch_review": any(t.get("needs_dispatch_review", t.get("needs_review", True)) for t in triages),
        "reasons": list(dict.fromkeys(r for t in triages for r in t.get("reasons", []))),
    }}


async def _investigate(cfg, name, budget, box, context, prompt, question, specs, submit, *, brief=False):
    trace = Trace(name, budget)
    for tool, data in context.items():
        trace.used.add(tool)
        trace.outputs[tool] = _json(data)
        trace.steps.append({"agent": name, "tool": tool, "args": {}, "label": LABELS.get(tool, tool),
                            "summary": LABELS.get(tool, tool), "ok": True, "preloaded": True})
    agent = None
    try:
        tools = wrap_tools(specs, box, trace, submit, MULTI_LABELS)
        options = {"max_iterations": 2} if brief else {}
        agent = build_agent(cfg, f"audit_{uuid.uuid4().hex[:10]}", prompt, tools, **options)
        await invoke_traced(agent, trace, question + "\n已提供资料：" + _json(context))
    except Exception as exc:
        trace.error = f"{type(exc).__name__}: {exc}"[:300]
    finally:
        if agent is not None:
            teardown([agent])
    return trace


def _decisions(roles: dict) -> dict:
    return {role: {rel: d.get("decision") for rel, d in ((r.get("result") or {}).get("decisions") or {}).items()}
            for role, r in roles.items()}


def _apply_additions(revisions, trace, roles, order, devices, base, scopes):
    """Accept only additions for real recipients backed by a verbatim quote from the critic's order."""
    changes = []
    text = order["title"] + "\n" + order.get("content", "")
    for rev in revisions if isinstance(revisions, list) else []:
        if not isinstance(rev, dict) or not isinstance(rev.get("role"), str) or rev["role"] not in roles:
            continue
        role = rev["role"]
        evidence = check_evidence(rev, trace, [])
        quotes = [e for e in evidence if e["tool"] == "get_order" and not e.get("unverified")
                  and any(e["fact"] in (order.get(k) or "") for k in ("title", "content"))]
        core = ROLE_RULES.get(role, (set(), set()))[0]
        if not any(core.intersection(quoted_devices(e["fact"], text)) for e in quotes):
            continue
        candidate = reviewed_roles([{**rev, "evidence": quotes}], [role], trace, order, devices, base, hold=False)
        checked = candidate[role].get("result")
        if not checked:
            continue
        original = roles[role].get("result")
        for rel, push in (("own_unit", "must"), ("other_units", "reference")):
            if (role, rel) not in scopes:
                continue
            if checked["decisions"][rel]["decision"] != push:
                continue
            if original is None:
                original = {**checked, "decisions": {r: {"decision": None, "reason": ""} for r in RELATIONS},
                            "evidence": [], "notes": []}
                roles[role]["result"] = original
            before = original["decisions"][rel]["decision"]
            if before == push:
                continue
            original["decisions"][rel] = checked["decisions"][rel]
            original["evidence"].extend(e for e in quotes if e not in original["evidence"])
            original["devices"].extend(d for d in checked["devices"] if d not in original["devices"])
            original["valid_evidence"] = True
            changes.append({"role": role, "scope": rel, "before": before, "after": push, "evidence": quotes})
            if all(original["decisions"][r]["decision"] is not None for r in RELATIONS if (role, r) in scopes):
                roles[role].update(status="ok", error=None)
    return changes


class MultiAgentDispatchOrchestrator:
    """Tiered multi-agent orchestrator compatible with OrderReviewAgent's output contract."""

    engine = "openjiuwen"

    def __init__(self, llm_config, *, mode: str = "multi_tiered"):
        if mode not in MODES:
            raise ValueError(f"未知审核模式 {mode}")
        self.cfg = llm_config
        self.model = llm_config.model
        self.mode = mode

    def _run_green(self, order: dict, prediction: Optional[dict], users: list[dict],
                   lane_info: dict, start: float) -> dict:
        p = prediction or {}
        filed = order.get("level")
        classification = p.get("defect_review") or {}
        defect = classification.get("status", order.get("defect_status"))
        base = normalize_priority(p.get("effective_level") if classification else max((filed, p.get("effective_level")), key=level_rank))
        roles = sorted({u["role"] for u in users if u.get("role")})
        risk = {
            "engine": self.engine, "agent_version": AGENT_VERSION, "model": self.model,
            "filed_level": filed, "level": None if defect == "absent" else base,
            "level_span": None, "raised": False, "immediate": False,
            "reason": "明确无缺陷，保留检查记录" if defect == "absent" else "绿道明确常规工单，沿用规则匹配",
            "notes": [], "evidence": [], "steps": [], "tool_calls": 0, "duration_ms": 0,
            "usage": token_usage.empty(), "status": "ok",
        }
        suspected = {"flag": False, "status": None, "by_urgency_agent": False,
                     "by_roles": [], "by_states": [], "would_notify": []}
        if defect == "absent":
            role_out = {r: {"result": {"decisions": {rel: {"decision": "none"} for rel in RELATIONS}}} for r in roles}
            level_out = None
        else:
            role_out = {}
            for r in roles:
                own_pushed = any(u["currently_pushed"] for u in users if u["role"] == r and relation(order, u["responsible_units"]) == "own_unit")
                other_pushed = any(u["currently_pushed"] for u in users if u["role"] == r and relation(order, u["responsible_units"]) == "other_units")
                role_out[r] = {
                    "status": "ok",
                    "result": {
                        "decisions": {
                            "own_unit": {"decision": "must" if own_pushed else "none", "reason": "绿道沿用规则匹配"},
                            "other_units": {"decision": "reference" if other_pushed else "none", "reason": "绿道沿用规则匹配"},
                        }
                    },
                }
            level_out = base
        dispatch = aggregate(order, users, role_out, level_out)
        return {
            "event_id": order["event_id"], "engine": self.engine, "agent_version": AGENT_VERSION,
            "model": self.model, "filed_level": filed, "review_level": p.get("effective_level"),
            "escalations": [], **dispatch, "status": "ok", "level": level_out,
            "roles": role_out, "urgency": risk, "suspected_emergency": suspected,
            "questions": [], "requires_human": False, "steps": [], "tool_calls": 0,
            "usage": token_usage.empty(), "duration_ms": int((time.monotonic() - start) * 1000),
            "error": None,
            "orchestration": {
                "mode": self.mode, "lane": "green", "lane_reasons": lane_info["reasons"],
                "agents_invoked": [], "critic_triggered": False, "critic_reason": None,
            },
        }

    def run(
        self,
        order: dict,
        prediction: Optional[dict],
        users: list[dict],
        similar: Callable[[int], list[dict]],
        feedback_rows: Callable[[list[str]], list[dict]],
        *,
        unit_orders: Optional[Callable[[], list[dict]]] = None,
        tags_by_event: Optional[Callable[[], dict[str, set[str]]]] = None,
        on_escalation: Optional[Callable[[dict], None]] = None,
    ) -> dict:
        start = time.monotonic()
        p = prediction or {}
        classification = p.get("defect_review") or {}
        defect = classification.get("status", order.get("defect_status"))
        lane_info = classify_lane(order, p, users)

        if defect == "absent" and lane_info["lane"] == "red":
            result = OrderReviewAgent(self.cfg).run(order, p, users, similar, feedback_rows)
            result.update(engine=self.engine, agent_version=AGENT_VERSION, orchestration={
                "mode": self.mode, "lane": "red", "lane_reasons": lane_info["reasons"],
                "agents_invoked": [], "critic_triggered": False, "critic_reason": None})
            return result
        if rule_only(self.mode, lane_info["lane"], defect):
            return self._run_green(order, p, users, lane_info, start)
        if not available():
            raise RuntimeError(f"openjiuwen 不可用：{import_error()}")
        if self.mode == "multi_tiered" and lane_info["lane"] == "yellow":
            single = OrderReviewAgent(self.cfg).run(
                order, p, users, similar, feedback_rows, unit_orders=unit_orders, tags_by_event=tags_by_event)
            single["agent_version"] = AGENT_VERSION
            single["orchestration"] = {
                "mode": self.mode, "lane": "yellow", "lane_reasons": lane_info["reasons"],
                "agents_invoked": ["single:OrderReviewAgent"], "critic_triggered": False, "critic_reason": None,
            }
            if (single.get("suspected_emergency") or {}).get("status") != "pending":
                return single
            # Persist the alert before starting any further model calls. A write failure
            # must surface to the caller rather than masquerading as a successful alert.
            handoff = {**single, "requires_human": True, "orchestration": {
                **single["orchestration"], "lane": "red", "escalated_from": "yellow",
                "lane_reasons": [*lane_info["reasons"], "黄道主审发现疑似紧急，转红道独立联审"],
                "joint_status": "running"}}
            if on_escalation:
                on_escalation(handoff)
            try:
                return self._joint_review(order, p, users, similar, feedback_rows, unit_orders, tags_by_event,
                                          {"reasons": handoff["orchestration"]["lane_reasons"]}, start, yellow=single)
            except Exception as exc:
                timeout = isinstance(exc, (TimeoutError, asyncio.TimeoutError))
                reason = "红道联审超时" if timeout else "红道联审异常"
                return {**handoff, "status": "partial", "duration_ms": int((time.monotonic() - start) * 1000),
                        "error": f"{reason}（{type(exc).__name__}），保留初审预警，请值班人员核对",
                        "orchestration": {**handoff["orchestration"], "joint_status": "timeout" if timeout else "error"}}
        return self._joint_review(order, p, users, similar, feedback_rows, unit_orders, tags_by_event,
                                  lane_info, start)

    def _joint_review(self, order, p, users, similar, feedback_rows, unit_orders, tags_by_event,
                      lane_info, start, *, yellow=None):
        deadline = time.monotonic() + ESCALATION_TIMEOUT

        def stage(coro):
            if yellow is None:
                return _run_coro(coro)
            return _run_coro(asyncio.wait_for(coro, timeout=max(0, deadline - time.monotonic())))

        classification = p.get("defect_review") or {}
        defect = classification.get("status", order.get("defect_status"))
        if defect != "present":
            defect = "unknown"
            classification = {**classification, "status": defect}
            p = {**p, "defect_review": classification, "effective_level": None}
        filed = order.get("level")
        base = normalize_priority(p.get("effective_level") if classification else
                                  max((filed, p.get("effective_level")), key=level_rank))
        if defect != "present":
            base = None
        hold = base not in LEVELS or not order.get("unit_no")
        priority = p.get("priority_review") or {}
        quote = priority.get("evidence")
        text = order.get("title", "") + "\n" + order.get("content", "")
        local_emergency = (p.get("inference_mode") == "rule_tfidf_priority_14b" and defect == "present"
                           and base != "紧急" and priority.get("suggested_priority") == "紧急"
                           and isinstance(quote, str) and bool(quote.strip()) and quote in text)
        roles = sorted({u["role"] for u in users if u.get("role")})
        scopes = {(u["role"], relation(order, u["responsible_units"])) for u in users}
        devices = device_names()
        order_tools = UrgencyToolbox(order=order, prediction=p, similar=similar,
                                     unit_orders=unit_orders or list, tags_by_event=tags_by_event or dict)
        box = OrderReviewToolbox(order_tools, users, feedback_rows)
        snapshot, _ = order_view(order, p)
        shared = {"get_order": snapshot, "get_push_policy": box.run("get_push_policy", {})[0]}

        primary_mode = self.mode == "primary_verified"
        primary = yellow or {}
        agents_invoked = ["single:OrderReviewAgent"] if yellow else []
        if primary_mode:
            primary = OrderReviewAgent(self.cfg).run(order, p, users, similar, feedback_rows,
                                                     unit_orders=unit_orders, tags_by_event=tags_by_event)
            agents_invoked.append("primary:OrderReviewAgent")
        primary_risk = primary.get("urgency") or {}
        primary_signal = primary.get("suspected_emergency") or {}

        # The verifier only sees the order. In the primary workflow it has one submission tool and no searches.
        veto_order = ({k: snapshot[k] for k in ("event_id", "title", "content", "level", "effective_level", "unit_no")}
                      if primary_mode else snapshot)
        prompt = (_veto_prompt() if not primary_mode else
                  "只凭已提供的 get_order 核对当前生效等级。区分计划、已恢复与正在发生的风险。"
                  "上调必须给逐字原文 level_span，evidence 用 get_order 和逐字事实。提交 submit_safety_veto。")
        veto = stage(_investigate(
            self.cfg, "安全守门员", 0 if primary_mode else VETO_BUDGET, box, {"get_order": veto_order},
            prompt, f"独立核对原文风险。当前生效等级为 {base or '待确认'}。",
            [] if primary_mode else SPECIALIST_TOOLS[:2], SUBMIT_VETO, brief=primary_mode))
        agents_invoked.append("safety_veto")
        traces = [veto]
        submitted = veto.decision if isinstance(veto.decision, dict) else {}
        checked = validate_urgency(submitted, veto, {**order, "level": base})
        risk_ok = (submitted.get("level") in LEVELS and checked["level"] == submitted["level"]
                   and any(not e.get("unverified") for e in checked["evidence"]))
        veto_emergency = bool(risk_ok and not hold and base != "紧急" and checked["level"] == "紧急"
                              and checked.get("level_span"))
        veto_brief = {"level": checked["level"], "level_span": checked.get("level_span"), "verified": risk_ok,
                      "confirmed_emergency": veto_emergency, "veto_to_duty": submitted.get("veto_to_duty") is True,
                      "reason": checked["reason"]}
        risk = {**checked, "status": "ok" if risk_ok else "incomplete", "engine": self.engine,
                "agent_version": AGENT_VERSION, "model": self.model, "filed_level": filed,
                "steps": veto.steps, "tool_calls": veto.calls, "duration_ms": veto.ms, "usage": veto.usage}

        if primary_mode:
            role_out = primary["roles"]
        else:
            roster = [{k: u[k] for k in ("role", "user_id", "responsible_units")} for u in users]

            async def specialist(role):
                members, _ = box.run("role_members", {"role": role})
                context = {**shared, "role_members": {**members, "roster": roster}}
                question = (f"只判断【{role}】在当前生效等级 {base or '待确认'} 下的接收范围。"
                            f"\n安全守门员结论：{_json(veto_brief)}")
                return await _investigate(self.cfg, f"专家:{role}", SPECIALIST_BUDGET, box, context,
                                          _specialist_prompt(role, devices), question,
                                          SPECIALIST_TOOLS, SUBMIT_SPECIALIST)

            async def specialists():
                return await asyncio.gather(*(specialist(role) for role in roles))

            role_out = {}
            for role, trace in zip(roles, stage(specialists())):
                traces.append(trace)
                agents_invoked.append(f"specialist:{role}")
                entries = [{**trace.decision, "role": role}] if isinstance(trace.decision, dict) else []
                role_out.update(reviewed_roles(entries, [role], trace, order, devices, base, hold=hold))

        primary_emergency = (primary_risk.get("status") == "ok" and primary_risk.get("level") == "紧急"
                             and base != "紧急")
        failed = [s for s in (p.get("analysis") or {}).get("states") or [] if s.get("severity") == "failed"]
        raised = veto_emergency or veto_brief["veto_to_duty"] or primary_emergency
        evidence = duty_evidence(order)
        pending = base != "紧急" and bool(
            evidence or raised or primary_signal.get("flag") or local_emergency or failed or filed == "紧急"
        )
        initial = _decisions(role_out)
        before = aggregate(order, users, role_out, base)
        own_gaps = [u for u in before["people"] if u["relation"] == "own_unit" and u["decision"] != "must"]
        critic_reason = None
        facility_exclusion = (before["push_count"] == 0 and bool(users) and not hold and not pending
                              and base == "普通" and risk_ok and checked["level"] == "普通"
                              and (not primary_mode or primary_risk.get("status") == "ok")
                              and not before["needs_human"] and facility_only(order, text))
        if users and not hold:
            if yellow and (not risk_ok or checked["level"] != "紧急"):
                critic_reason = "黄道主审提示疑似紧急，独立校验未确认，请复核风险与接收范围"
            elif primary_mode and veto_emergency and own_gaps:
                critic_reason = "守门员有紧急原文引证，主审尚未覆盖本机组全员"
            elif before["push_count"] == 0 and not facility_exclusion:
                critic_reason = "有缺陷工单但无任何岗位接收（必推或参考），触发漏推复核"
            elif primary_mode and (before["needs_human"] or primary_risk.get("status") != "ok" or not risk_ok):
                critic_reason = "主审或独立校验缺少可核实的证据"
            elif primary_mode and primary_emergency and risk_ok and checked["level"] != "紧急":
                critic_reason = "主审与独立校验对紧急程度的判断有分歧"

        questions = list(primary.get("questions") or [])
        changes = []
        stage_usage = {"primary": primary.get("usage") or token_usage.empty(),
                       "verifier": veto.usage,
                       "specialists": token_usage.merge(*(t.usage for t in traces[1:])),
                       "critic": token_usage.empty()}
        critic_questions = []
        critic_summary = None
        if critic_reason:
            context = {**shared, "role_members": box.run("role_members", {})[0]}
            findings = {r: {"决策": initial[r], "证据": (v.get("result") or {}).get("evidence", []),
                            "待核实": v.get("error")} for r, v in role_out.items()}
            question = (f"复核原因：{critic_reason}。当前生效等级：{base}。\n已有岗位判断：{_json(findings)}"
                        f"\n独立风险结论：{_json(veto_brief)}")
            if yellow:
                question += "\n黄道主审原文依据：" + _json(primary_risk.get("level_span"))
            critic = stage(_investigate(self.cfg, "对抗复核员", CRITIC_BUDGET, box, context,
                                             _critic_prompt(roles), question, SPECIALIST_TOOLS[:2], SUBMIT_CRITIC))
            traces.append(critic)
            stage_usage["critic"] = critic.usage
            agents_invoked.append("critic")
            decision = critic.decision if isinstance(critic.decision, dict) else {}
            critic_summary = decision.get("critique_summary")
            if isinstance(decision.get("questions"), list):
                critic_questions = [q.strip() for q in decision["questions"] if isinstance(q, str) and q.strip()]
                questions.extend(critic_questions)
            if decision.get("agreed") is False:
                changes = _apply_additions(decision.get("revisions"), critic, role_out, order, devices, base,
                                           scopes)

        if base not in LEVELS:
            questions.append("请先确认这张工单的生效等级。")
        if not risk_ok:
            questions.append("请根据工单原文核实紧急程度及其依据。")
        if defect != "present":
            questions.append("现场是否已确认存在缺陷？")
        if not order.get("unit_no"):
            questions.append("这张工单属于哪台机组？")
        if not roles:
            questions.append("应使用哪些岗位的接收名册？")

        dispatch = aggregate(order, users, role_out, base, pending_emergency=pending)
        would_notify = [u["user_id"] for u in dispatch["people"] if u["relation"] == "own_unit"] if pending else []
        pending_roles = {person["role"] for person in dispatch["people"] if person.get("pending_emergency")}
        suspected = {"flag": pending, "status": "pending" if pending else None, "by_urgency_agent": raised,
                     "by_roles": [], "by_states": failed, "would_notify": would_notify,
                     "duty_evidence": evidence if pending else None}
        if local_emergency:
            suspected["local_priority_suggestion"] = {"suggested_priority": "紧急", "evidence": quote}
        errors = [tr.error for tr in traces if tr.error]
        if primary.get("error"):
            errors.append(primary["error"])
        incomplete = hold or not roles or bool(dispatch["needs_human"]) or not risk_ok
        no_decisions = not any(any(d is not None for d in values.values()) for values in _decisions(role_out).values())
        status = "error" if errors and no_decisions else "partial" if incomplete or errors else "ok"
        result = {
            "event_id": order["event_id"], "engine": self.engine, "agent_version": AGENT_VERSION,
            "model": self.model, "filed_level": filed, "review_level": p.get("effective_level"),
            "escalations": [], **dispatch, "status": status, "level": base, "roles": role_out,
            "urgency": primary_risk if primary_emergency and not veto_emergency else risk, "suspected_emergency": suspected,
            "questions": list(dict.fromkeys(questions)), "requires_human": bool(pending or incomplete or errors),
            "steps": list(primary.get("steps") or []) + [step for tr in traces for step in tr.steps],
            "tool_calls": primary.get("tool_calls", 0) + sum(tr.calls for tr in traces),
            "usage": token_usage.merge(primary.get("usage"), *(tr.usage for tr in traces)),
            "duration_ms": int((time.monotonic() - start) * 1000), "error": "; ".join(errors)[:300] or None,
            "orchestration": {
                "mode": self.mode, "lane": "primary" if primary_mode else "red", "lane_reasons": lane_info["reasons"],
                "agents_invoked": agents_invoked, "critic_triggered": bool(critic_reason),
                "facility_exclusion": facility_exclusion,
                "stage_usage": stage_usage, "critic_questions": critic_questions,
                "primary_pending": bool(primary_signal.get("flag")) if primary_mode else None,
                "critic_reason": critic_reason, "critic_summary": critic_summary, "critic_revisions": changes,
                "critic_revised_roles": sorted({c["role"] for c in changes}), "initial_decisions": initial,
                "veto_first": not primary_mode, "veto_level": checked["level"], "veto_verified": risk_ok,
                "veto_span": checked["level_span"], "primary_level": primary_risk.get("level"),
                "emergency_applied_roles": sorted(pending_roles) if veto_emergency else [],
            },
        }
        if yellow:
            result["yellow_review"] = {key: yellow.get(key) for key in
                                       ("urgency", "roles", "suspected_emergency", "questions", "tool_calls")}
            result["orchestration"].update(escalated_from="yellow", joint_status=status, primary_pending=True)
        return result
