"""Tiered Multi-Agent Collaboration Orchestrator for work-order dispatch and risk review.

Architecture (3 lanes, L0 deterministic router = 0 tokens):
- Green lane: unambiguous routine orders or absent defects -> deterministic rule result (0 LLM calls).
- Yellow lane: single-discipline gray zone -> single OrderReviewAgent pass (low cost).
- Red lane: cross-discipline coupling, ambiguous/missing device, or suspected emergency ->
    1) Parallel isolated Specialist Agents (one per rostered role) + independent Safety/Urgency Veto Agent;
    2) Conditional Adversarial Critic Agent (triggered on overlap, zero-push present defect, or safety veto);
    3) Deterministic code arbiter reusing OrderReviewAgent's validation and aggregation guardrails.

Supports ``mode="multi_tiered"`` (default, 3-lane escalation) and ``mode="multi_full"`` (always run
the red-lane multi-agent pipeline for ablation benchmarking against single-agent OrderReviewAgent).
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
    DECISIONS,
    LABELS,
    LEVELS,
    OrderReviewAgent,
    OrderReviewToolbox,
    RELATIONS,
    Trace,
    _ROLE_DECISIONS,
    aggregate,
    build_agent,
    device_names,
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
from core.policy import policy_view
from core.priority import normalize_priority

AGENT_VERSION = "dispatch-multi-v1-openjiuwen"
SPECIALIST_BUDGET = 4
VETO_BUDGET = 4
CRITIC_BUDGET = 3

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
    "description": "提交对抗复核结论：可维持原建议，或凭原文证据修正漏推/错推并给出给现场的补问。",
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
                        "own_unit": {"type": "string", "enum": ["must", "none", "needs_human"]},
                        "other_units": {"type": "string", "enum": ["reference", "none", "needs_human"]},
                        "own_unit_reason": {"type": "string"},
                        "other_units_reason": {"type": "string"},
                        "evidence": _EVIDENCE,
                    },
                    "required": ["role", "own_unit", "other_units", "evidence"],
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
    if defect == "absent":
        return {"lane": "green", "reasons": ["明确无缺陷，免调用智能体"]}

    reasons: list[str] = []
    triage = p.get("triage") or {}
    needs_dispatch = triage.get("needs_dispatch_review", triage.get("needs_review", True))

    filed = normalize_priority(order.get("level"))
    base = normalize_priority(p.get("effective_level"))
    pr = p.get("priority_review") or {}
    local_emergency = (
        p.get("inference_mode") == "rule_tfidf_priority_14b"
        and pr.get("suggested_priority") == "紧急"
        and base != "紧急"
    )
    failed_states = [s for s in (p.get("analysis") or {}).get("states") or [] if s.get("severity") == "failed"]

    devices = {t["code"] for t in p.get("tags") or [] if t.get("category") == "device_type"}
    triage_reasons_text = " ".join(triage.get("reasons") or [])

    if local_emergency or (filed == "紧急" and base != "紧急") or failed_states:
        reasons.append("疑似紧急或存在功能失效线索，需安全红线独立复核")
    if len(devices) >= 2:
        reasons.append(f"涉及多类设备（{','.join(sorted(devices))}），可能跨专业耦合")
    if not devices:
        reasons.append("未识别出明确设备类别，需多专业并行排查")
    if any(k in triage_reasons_text for k in ("地点", "矛盾", "未出现", "冲突", "调用失败")):
        reasons.append("原文存在字段冲突或歧义描述")
    if defect == "unknown" or not order.get("unit_no") or base not in LEVELS:
        reasons.append("关键字段（缺陷状态/机组/生效等级）待核实")

    if reasons:
        return {"lane": "red", "reasons": reasons}
    if not needs_dispatch and p:
        return {"lane": "green", "reasons": ["明确常规工单且无灰区冲突，沿用规则匹配"]}
    return {"lane": "yellow", "reasons": ["单一专业灰区复核，走单智能体快速通道"]}


def _specialist_prompt(role: str, devices: dict[str, str]) -> str:
    return f"""你是火电厂【{role}】的专属审核专家。你只负责判断本岗位（{role}）是否应接收这张工单，不替其他岗位决策。
已提供 get_order、本岗位推送规程（get_push_policy）和本岗位名册（role_members），可直接作为证据来源。仅在存在明确部件歧义或需查历史审核时调用工具（最多 {SPECIALIST_BUDGET} 次）。
规则：
1. own_unit 只能填 must / none / needs_human；other_units 只能填 reference / none / needs_human。
2. reference 仅用于本岗位核心设备发生在其他机组的情况；若设备仅作地点出现，不是本岗位故障。
3. 可用设备代码：{json.dumps(devices, ensure_ascii=False)}，设备引文必须逐字来自原文。
4. 若缺失的事实确实会改变本岗位判断，才填 needs_human 并写明缺什么；否则给出明确判断。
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
2. 错推风险：是否有岗位把仅作地点的设备（如“汽机房”“主变区域”）误当成了故障设备？
3. 证据缺口：哪些关键事实原文未写明，需要向现场提出 1–3 条具体补问？
仅在发现确凿原文/规程依据时通过 revisions 修正对应岗位结论，否则保持 agreed=true。最多调用 {CRITIC_BUDGET} 次工具。
调用 submit_critic_review 提交复核结果。"""


def _merge_usage(usages: list[dict]) -> dict:
    total = token_usage.empty()
    for u in usages:
        if not isinstance(u, dict):
            continue
        for k in ("calls", "input_tokens", "output_tokens", "cache_hit_tokens"):
            if k in total and isinstance(u.get(k), int):
                total[k] += u[k]
    return total


class MultiAgentDispatchOrchestrator:
    """Tiered multi-agent orchestrator compatible with OrderReviewAgent's output contract."""

    engine = "openjiuwen"

    def __init__(self, llm_config, *, mode: str = "multi_tiered"):
        if not available():
            raise RuntimeError(f"openjiuwen 不可用：{import_error()}")
        if mode not in ("multi_tiered", "multi_full"):
            raise ValueError("mode must be 'multi_tiered' or 'multi_full'")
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
    ) -> dict:
        start = time.monotonic()
        p = prediction or {}
        classification = p.get("defect_review") or {}
        defect = classification.get("status", order.get("defect_status"))
        lane_info = classify_lane(order, p, users)

        if defect == "absent" or (self.mode == "multi_tiered" and lane_info["lane"] == "green"):
            return self._run_green(order, p, users, lane_info, start)

        if self.mode == "multi_tiered" and lane_info["lane"] == "yellow":
            single = OrderReviewAgent(self.cfg).run(
                order, p, users, similar=similar, feedback_rows=feedback_rows,
                unit_orders=unit_orders, tags_by_event=tags_by_event,
            )
            single["agent_version"] = AGENT_VERSION
            single["orchestration"] = {
                "mode": self.mode, "lane": "yellow", "lane_reasons": lane_info["reasons"],
                "agents_invoked": ["single:OrderReviewAgent"], "critic_triggered": False, "critic_reason": None,
            }
            return single

        # Red lane (or multi_full mode): parallel isolated specialists + independent safety veto + conditional critic.
        filed = order.get("level")
        base = normalize_priority(
            p.get("effective_level") if classification else max((filed, p.get("effective_level")), key=level_rank)
        )
        if defect == "unknown":
            base = None
        priority = p.get("priority_review") or {}
        quote = priority.get("evidence")
        text = order.get("title", "") + "\n" + order.get("content", "")
        local_emergency = (
            p.get("inference_mode") == "rule_tfidf_priority_14b"
            and defect == "present"
            and base != "紧急"
            and priority.get("suggested_priority") == "紧急"
            and isinstance(quote, str)
            and bool(quote.strip())
            and quote in text
        )
        roles = sorted({u["role"] for u in users if u.get("role")})
        devices = device_names()
        order_tools = UrgencyToolbox(
            order=order, prediction=p, similar=similar,
            unit_orders=unit_orders or list, tags_by_event=tags_by_event or dict,
        )
        box = OrderReviewToolbox(order_tools, users, feedback_rows)
        order_snapshot, _ = order_view(order, p)

        def _seed_trace(trace: Trace, ctx_map: dict) -> None:
            for name, data in ctx_map.items():
                trace.used.add(name)
                trace.outputs[name] = json.dumps(data, ensure_ascii=False, default=lambda o: bool(o) if hasattr(o, "item") else str(o))
                trace.steps.append({"tool": name, "args": {}, "summary": LABELS.get(name, name), "ok": True, "preloaded": True})

        async def _run_specialist(role: str) -> tuple[str, Trace]:
            tr = Trace(f"专家:{role}", SPECIALIST_BUDGET)
            role_ctx = {
                "get_order": order_snapshot,
                "get_push_policy": policy_view(role),
                "role_members": box.run("role_members", {"role": role})[0],
            }
            _seed_trace(tr, role_ctx)
            ag = None
            try:
                tools = wrap_tools(SPECIALIST_TOOLS, box, tr, SUBMIT_SPECIALIST, MULTI_LABELS)
                ag = build_agent(self.cfg, f"spec_{uuid.uuid4().hex[:8]}", _specialist_prompt(role, devices), tools)
                q = (
                    f"审核工单 {order['event_id']}，判断【{role}】的接收范围。当前生效等级为 {base or '待确认'}。"
                    f"\n已提供资料：{json.dumps(role_ctx, ensure_ascii=False, default=lambda o: o.item() if hasattr(o, 'item') else str(o))}"
                )
                await invoke_traced(ag, tr, q)
            except Exception as exc:
                tr.error = f"{type(exc).__name__}: {exc}"[:300]
            finally:
                if ag is not None:
                    teardown([ag])
            return role, tr

        async def _run_veto() -> Trace:
            tr = Trace("安全守门员", VETO_BUDGET)
            veto_ctx = {"get_order": order_snapshot}
            _seed_trace(tr, veto_ctx)
            ag = None
            try:
                tools = wrap_tools(SPECIALIST_TOOLS[:2], box, tr, SUBMIT_VETO, MULTI_LABELS)
                ag = build_agent(self.cfg, f"veto_{uuid.uuid4().hex[:8]}", _veto_prompt(), tools)
                q = f"复核工单 {order['event_id']} 的紧急程度与安全红线。当前生效等级：{base or '待确认'}。"
                if local_emergency:
                    q += " 本地 14B 判级建议紧急，请重点核查 priority_review 引文。"
                q += f"\n已提供资料：{json.dumps(veto_ctx, ensure_ascii=False, default=lambda o: o.item() if hasattr(o, 'item') else str(o))}"
                await invoke_traced(ag, tr, q)
            except Exception as exc:
                tr.error = f"{type(exc).__name__}: {exc}"[:300]
            finally:
                if ag is not None:
                    teardown([ag])
            return tr

        async def _run_stage1():
            spec_tasks = [_run_specialist(r) for r in roles]
            veto_task = _run_veto()
            results = await asyncio.gather(*spec_tasks, veto_task)
            return results[:-1], results[-1]

        spec_results, veto_trace = _run_coro(_run_stage1())
        agents_invoked = [f"specialist:{r}" for r, _ in spec_results] + ["safety_veto"]

        # Collect Stage 1 raw decisions
        raw_roles_list: list[dict] = []
        merged_trace = Trace("多智能体协作汇总", 32)
        all_traces: list[Trace] = [veto_trace]
        for role, tr in spec_results:
            all_traces.append(tr)
            merged_trace.used |= tr.used
            merged_trace.outputs.update(tr.outputs)
            merged_trace.calls += tr.calls
            merged_trace.steps.extend({"agent": f"specialist:{role}", **s} for s in tr.steps)
            dec = dict(tr.decision or {})
            dec["role"] = role
            raw_roles_list.append(dec)
        merged_trace.used |= veto_trace.used
        merged_trace.outputs.update(veto_trace.outputs)
        merged_trace.calls += veto_trace.calls
        merged_trace.steps.extend({"agent": "safety_veto", **s} for s in veto_trace.steps)

        veto_dec = veto_trace.decision if isinstance(veto_trace.decision, dict) else {}
        must_roles = [r["role"] for r in raw_roles_list if r.get("own_unit") == "must"]
        needs_human_roles = [r["role"] for r in raw_roles_list if r.get("own_unit") == "needs_human"]
        veto_emergency = veto_dec.get("level") == "紧急" or bool(veto_dec.get("veto_to_duty"))

        # Stage 2: Conditional Adversarial Critic (triggered on overlap, zero-push, needs_human, or safety veto)
        critic_reason = None
        if len(must_roles) >= 2:
            critic_reason = f"多专业同时认领本机组必推（{'、'.join(must_roles)}），触发对抗复核"
        elif defect == "present" and not must_roles:
            critic_reason = "有缺陷工单但无任何专业认领本机组必推，触发漏推复核"
        elif veto_emergency and base != "紧急":
            critic_reason = "安全守门员触发红线/疑似紧急提示，触发对抗复核"
        elif needs_human_roles:
            critic_reason = f"部分岗位待人工（{'、'.join(needs_human_roles)}），触发补问收敛"

        critic_questions: list[str] = []
        critic_summary = None
        if critic_reason:
            critic_trace = Trace("对抗复核员", CRITIC_BUDGET)
            critic_ctx = {
                "get_order": order_snapshot,
                "get_push_policy": policy_view(),
                "specialist_submissions": raw_roles_list,
                "safety_veto": veto_dec,
            }
            _seed_trace(critic_trace, {"get_order": order_snapshot, "get_push_policy": policy_view()})

            async def _run_critic():
                ag = None
                try:
                    tools = wrap_tools(SPECIALIST_TOOLS[:2], box, critic_trace, SUBMIT_CRITIC, MULTI_LABELS)
                    ag = build_agent(self.cfg, f"critic_{uuid.uuid4().hex[:8]}", _critic_prompt(roles), tools)
                    q = (
                        f"对抗复核工单 {order['event_id']}（触发原因：{critic_reason}）。"
                        f"\n已提供资料：{json.dumps(critic_ctx, ensure_ascii=False, default=lambda o: o.item() if hasattr(o, 'item') else str(o))}"
                    )
                    await invoke_traced(ag, critic_trace, q)
                except Exception as exc:
                    critic_trace.error = f"{type(exc).__name__}: {exc}"[:300]
                finally:
                    if ag is not None:
                        teardown([ag])

            _run_coro(_run_critic())
            agents_invoked.append("critic")
            all_traces.append(critic_trace)
            merged_trace.used |= critic_trace.used
            merged_trace.outputs.update(critic_trace.outputs)
            merged_trace.calls += critic_trace.calls
            merged_trace.steps.extend({"agent": "critic", **s} for s in critic_trace.steps)

            c_dec = critic_trace.decision if isinstance(critic_trace.decision, dict) else {}
            critic_summary = c_dec.get("critique_summary")
            if isinstance(c_dec.get("questions"), list):
                critic_questions = [q.strip() for q in c_dec["questions"] if isinstance(q, str) and q.strip()]
            if not c_dec.get("agreed", True) and isinstance(c_dec.get("revisions"), list):
                by_role = {item["role"]: item for item in raw_roles_list}
                for rev in c_dec["revisions"]:
                    if isinstance(rev, dict) and rev.get("role") in by_role:
                        target = by_role[rev["role"]]
                        for k in ("own_unit", "other_units", "own_unit_reason", "other_units_reason", "evidence"):
                            if rev.get(k) is not None:
                                target[k] = rev[k]

        # Stage 3: Deterministic Code Arbiter (identical guardrails to OrderReviewAgent)
        checked = validate_urgency(veto_dec, veto_trace, order)
        risk_ok = (
            veto_dec.get("level") in LEVELS
            and checked["level"] == veto_dec["level"]
            and "get_order" in veto_trace.used
            and any(not e.get("unverified") for e in checked["evidence"])
        )
        risk = {
            "engine": self.engine, "agent_version": AGENT_VERSION, "model": self.model,
            "filed_level": filed, "level": None, "level_span": None, "raised": False,
            "immediate": False, "reason": "", "notes": [], "evidence": [],
            "steps": veto_trace.steps, "tool_calls": veto_trace.calls, "duration_ms": 0,
            "usage": veto_trace.usage,
        }
        risk.update(checked, status="ok" if risk_ok else "incomplete")

        questions = list(critic_questions)
        if base not in LEVELS:
            questions.append("请先确认这张工单的生效等级。")
        elif not risk_ok:
            questions.append("请根据工单原文核实紧急程度及其依据。")
        if defect == "unknown":
            questions.append("现场是否已确认存在缺陷？")
        if not order.get("unit_no"):
            questions.append("这张工单属于哪台机组？")
        questions = list(dict.fromkeys(questions))

        hold = defect == "unknown" or not order.get("unit_no") or base not in LEVELS
        role_out = reviewed_roles(raw_roles_list, roles, merged_trace, order, devices, base, hold=hold)
        dispatch = aggregate(order, users, role_out, base, pending_emergency=local_emergency)

        suspected = {
            "flag": False, "status": None, "by_urgency_agent": False,
            "by_roles": [], "by_states": [], "would_notify": [],
        }
        failed = [s for s in (p.get("analysis") or {}).get("states") or [] if s.get("severity") == "failed"]
        raised_to_emergency = (risk_ok and risk["level"] == "紧急") or bool(veto_dec.get("veto_to_duty"))
        if base != "紧急" and (local_emergency or raised_to_emergency or failed or filed == "紧急"):
            suspected.update(
                flag=True, status="pending", by_urgency_agent=raised_to_emergency,
                by_states=failed,
                would_notify=[u["user_id"] for u in users if relation(order, u["responsible_units"]) == "own_unit"],
            )
        if local_emergency:
            suspected["local_priority_suggestion"] = {"suggested_priority": "紧急", "evidence": quote}

        errors = [tr.error for tr in all_traces if tr.error]
        incomplete = hold or not roles or bool(dispatch["needs_human"])
        status = "error" if errors and not any(tr.decision for _, tr in spec_results) else "partial" if incomplete else "ok"
        return {
            "event_id": order["event_id"], "engine": self.engine, "agent_version": AGENT_VERSION,
            "model": self.model, "filed_level": filed, "review_level": p.get("effective_level"),
            "escalations": [], **dispatch, "status": status, "level": base,
            "roles": role_out, "urgency": risk, "suspected_emergency": suspected,
            "questions": questions, "requires_human": bool(suspected["flag"] or incomplete),
            "steps": merged_trace.steps, "tool_calls": merged_trace.calls,
            "usage": _merge_usage([tr.usage for tr in all_traces]),
            "duration_ms": int((time.monotonic() - start) * 1000),
            "error": "; ".join(errors)[:300] if errors else None,
            "orchestration": {
                "mode": self.mode,
                "lane": "red" if self.mode == "multi_full" else lane_info["lane"],
                "lane_reasons": lane_info["reasons"],
                "agents_invoked": agents_invoked,
                "critic_triggered": bool(critic_reason),
                "critic_reason": critic_reason,
                "critic_summary": critic_summary,
            },
        }
