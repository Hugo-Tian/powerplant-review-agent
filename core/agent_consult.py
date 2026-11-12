"""多专业会诊（openJiuwen，多个 ReActAgent）：一条缺陷 → 原因排序、责任专业、安全措施、派工建议。

流程（参考《电厂设备运维多智能体会诊系统》方案，按本项目的约束实现）：
1. 接单员（ReActAgent）：规范化缺陷描述，判断信息是否足够；不够时列出待补充的问题，不往下猜；
   判断难度和需要召集的专业（机务 / 电气 / 热控）。
2. 专业专家（每个被召集的专业一个 ReActAgent，**并行、互不可见**）：从本专业角度给出原因假设
   （原因代码只能取本专业列表）、把握、证据和建议检查项；可以判断“不是本专业问题”。
3. 交叉质询（最多一轮）：首选原因不一致或把握都不高时，各专家看到其他人的假设，提出有证据的支持或反驳。
4. 主持人（代码）：按证据强度排序；不收敛时输出按顺序排查的现场检查项，不强行下结论。
5. 安全审核员（ReActAgent）：判断处理涉及的作业类型；安全措施清单由代码按规则表生成；可以否决，
   否决或判断不出作业类型时标为“需安全专工人工审核”。
6. 调度员（代码）：按技能、等级、是否当班、在手任务推荐派工对象。

所有智能体只读；证据必须来自本次调用过的工具，数字必须能在工具返回中找到；最终由值长确认。
难度分流：接单员判为简单的，只召集一个专业、跳过交叉质询。
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Optional

from core import consult as C
from core import usage as token_usage
from core.agent_dispatch import (GET_ORDER, LABELS as _LABELS, Trace, _SPECS, build_agent, check_evidence,
                                 component_lookup, invoke_traced, order_view, teardown, wrap_tools, _run_coro)
from core.agent_openjiuwen import available, import_error

AGENT_VERSION = "consult-v1-openjiuwen"
EVIDENCE = {"type": "array", "items": {"type": "object", "properties": {
    "tool": {"type": "string"}, "fact": {"type": "string"}}, "required": ["tool", "fact"]}}

INTAKE_TOOLS = [GET_ORDER, _SPECS["lookup_component"]]
SUBMIT_INTAKE = {"name": "submit_intake", "description": "提交规范化后的缺陷信息和会诊安排。", "parameters": {
    "type": "object", "properties": {
        "device": {"type": "string", "description": "出问题的设备（原文中的叫法）"},
        "component": {"type": "string", "description": "部件或部位，原文没写就留空"},
        "phenomenon": {"type": "string", "description": "现象，含原文中的数值"},
        "condition": {"type": "string", "description": "发生时的工况，原文没写就留空"},
        "info_sufficient": {"type": "boolean", "description": "信息是否足以开始诊断：设备不明确、现象或参数缺失时为 false"},
        "missing_questions": {"type": "array", "items": {"type": "string"},
                              "description": "信息不足时必填：需要现场补充的问题，最多 5 个"},
        "disciplines": {"type": "array", "items": {"type": "string", "enum": list(C.DISCIPLINES)},
                        "description": "需要召集的专业；跨专业或原因不明时召集多个"},
        "difficulty": {"type": "string", "enum": ["simple", "complex"],
                       "description": "simple：单一专业、现象明确；complex：跨专业或原因不明"},
        "reason": {"type": "string", "description": "不超过 60 字"}},
    "required": ["info_sufficient", "disciplines", "difficulty", "reason"]}}

EXPERT_TOOLS = [
    {"name": "get_intake", "description": "查看接单员规范化后的缺陷信息（设备、部件、现象、工况）。", "parameters": {"type": "object", "properties": {}}},
    GET_ORDER,
    _SPECS["lookup_component"],
    {"name": "get_discipline_causes", "description": "查看本专业可选的原因代码和名称。", "parameters": {"type": "object", "properties": {}}},
    {"name": "search_cases", "description": "检索相似的历史缺陷处理记录：现象、原因、处理方法、结果、相似度。",
     "parameters": {"type": "object", "properties": {
         "k": {"type": "integer", "description": "返回条数，1–8，默认 5"},
         "only_my_discipline": {"type": "boolean", "description": "是否只看本专业处理过的案例，默认 false"}}}},
]
CROSS_TOOLS = EXPERT_TOOLS + [
    {"name": "get_board", "description": "查看会诊记录板：各专家在独立诊断阶段给出的原因假设、把握和证据。",
     "parameters": {"type": "object", "properties": {}}}]
_HYP = {"type": "object", "properties": {
    "cause": {"type": "string", "description": "原因代码，只能取本专业列表"},
    "confidence": {"type": "number", "description": "0–1"},
    "evidence_ids": {"type": "array", "items": {"type": "integer"}, "description": "支撑本假设的 evidence 序号（从 0 开始）"},
    "checks": {"type": "array", "items": {"type": "string"}, "description": "建议的现场检查项，最多 4 条"}},
    "required": ["cause", "confidence", "checks"]}
SUBMIT_HYP = {"name": "submit_hypotheses", "description": "提交本专业的诊断。", "parameters": {
    "type": "object", "properties": {
        "verdict": {"type": "string", "enum": ["mine", "not_mine", "uncertain"],
                    "description": "mine 本专业问题 / not_mine 不是本专业问题 / uncertain 不能确定"},
        "hypotheses": {"type": "array", "items": _HYP, "description": "按可能性从高到低，最多 3 个；not_mine 时可为空"},
        "evidence": EVIDENCE, "reason": {"type": "string", "description": "不超过 80 字"}},
    "required": ["verdict", "hypotheses", "evidence", "reason"]}}
SUBMIT_CROSS = {"name": "submit_cross_exam", "description": "提交对其他专家假设的意见。", "parameters": {
    "type": "object", "properties": {
        "opinions": {"type": "array", "items": {"type": "object", "properties": {
            "target_cause": {"type": "string", "description": "针对的原因代码"},
            "stance": {"type": "string", "enum": ["support", "oppose"]},
            "evidence_ids": {"type": "array", "items": {"type": "integer"}},
            "reason": {"type": "string"}}, "required": ["target_cause", "stance", "reason"]}},
        "evidence": EVIDENCE},
    "required": ["opinions", "evidence"]}}

SAFETY_TOOLS = [
    {"name": "get_plan", "description": "查看会诊结论：原因排序、责任专业、建议检查项，以及相似历史案例的处理方法。",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "get_safety_rules", "description": "查看作业类型与对应的必需安全措施（本厂简化规则）。",
     "parameters": {"type": "object", "properties": {}}},
    GET_ORDER,
]
SUBMIT_SAFETY = {"name": "submit_safety_review", "description": "提交安全审核。", "parameters": {
    "type": "object", "properties": {
        "work_types": {"type": "array", "items": {"type": "object", "properties": {
            "code": {"type": "string", "description": "作业类型代码，只能取规则表"},
            "reason": {"type": "string"}}, "required": ["code", "reason"]},
            "description": "处理这条缺陷会涉及的全部作业类型"},
        "veto": {"type": "boolean", "description": "处理方案本身存在安全问题（如要求带电、带压或在运行设备上直接解体）时为 true"},
        "veto_reason": {"type": "string"}, "evidence": EVIDENCE},
    "required": ["work_types", "veto"]}}
LABELS = dict(_LABELS, get_intake="查看规范化缺陷", get_discipline_causes="查看本专业原因列表", search_cases="检索历史案例",
              get_board="查看会诊记录板", get_plan="查看会诊结论", get_safety_rules="查看安全规则",
              submit_intake="提交接单结果", submit_hypotheses="提交诊断", submit_cross_exam="提交质询意见",
              submit_safety_review="提交安全审核")

INTAKE_PROMPT = """你是火电厂缺陷会诊的“接单员”。把工单描述规范化，并安排会诊。
- 先调用 get_order 看原文，可用 lookup_component 判断部件属于哪个系统。
- 设备不明确（例如只说“某风机”“泵”“电机”）、现象或关键参数缺失时，info_sufficient 填 false，并在 missing_questions 列出需要现场补充的问题；不要猜测。
- 专业：机务（转动机械、阀门、管道、润滑冷却）、电气（电机、开关、电源、电缆、发电机、变压器、保护）、热控（测点、变送器、信号回路、DCS/DEH、执行机构）。
- 单一专业且现象明确的为 simple，只召集一个专业；可能涉及多个专业（例如振动可能是机械问题，也可能是测点误报或电机问题）或原因不明的为 complex。
最多调用 3 次工具。调用 submit_intake 提交后，直接回复“完成”。"""


def expert_prompt(disc: str) -> str:
    return f"""你是火电厂缺陷会诊中的“{disc}专家”，只从{disc}专业的角度判断。{C.taxonomy()['disciplines'][disc]}。
你看不到其他专家的意见，请独立判断。
- 先调用 get_intake 和 get_order，再调用 get_discipline_causes 看本专业可选的原因；可用 search_cases 查相似历史案例、lookup_component 查部件归属。
- 如果原文的证据表明问题不在{disc}专业（例如另一测点或就地测量正常说明设备本身没问题、参数说明是其他专业的部件），verdict 填 not_mine。
- 每个假设的原因代码只能取本专业列表；每个假设都要有证据（evidence 中的序号），证据写明来自哪个工具和具体事实，只引用本次真正调用过的工具；没有证据的假设会被当作推测。
- checks 写具体、可在现场执行的检查项。
最多调用 5 次工具。调用 submit_hypotheses 提交后，直接回复“完成”。"""


def cross_prompt(disc: str) -> str:
    return f"""你是火电厂缺陷会诊中的“{disc}专家”，现在是交叉质询阶段。
- 调用 get_board 查看各专家的假设，必要时用其他工具核实。
- 对你有证据支持或反对的假设发表意见（stance=support / oppose）；反对必须给出证据（evidence 序号），只表态不给证据的意见不计入。
- 也可以对自己的假设补充支持证据。没有新证据时 opinions 可以为空。
最多调用 4 次工具。调用 submit_cross_exam 提交后，直接回复“完成”。"""


SAFETY_PROMPT = """你是火电厂缺陷会诊中的“安全审核员”。
- 调用 get_plan 看会诊结论和相似案例的处理方法，调用 get_safety_rules 看作业类型与必需安全措施。
- 判断处理这条缺陷会涉及哪些作业类型（可多选），每个写明理由。运行中只做检查、测量、调整的用 WT_INSPECT；需要解体、停电、隔离的，按设备类型选对应作业类型；进入炉膛、风道、容器、电场的加 WT_CONFINED；需要焊接切割的加 WT_HOT；高处的加 WT_HEIGHT；热控在运行中处理测点、卡件、执行机构的用 WT_INSTRUMENT_ONLINE。
- 安全措施清单由系统按你判断的作业类型生成，你不需要逐条列出。
- 只有处理方案本身存在安全问题时才否决（veto）。
最多调用 4 次工具。调用 submit_safety_review 提交后，直接回复“完成”。"""


SUBMIT_SINGLE = {"name": "submit_diagnosis", "description": "提交完整诊断。", "parameters": {
    "type": "object", "properties": {
        "info_sufficient": {"type": "boolean"},
        "missing_questions": {"type": "array", "items": {"type": "string"}},
        "hypotheses": {"type": "array", "items": _HYP, "description": "按可能性从高到低，最多 3 个，原因代码取全部原因列表"},
        "work_types": {"type": "array", "items": {"type": "object", "properties": {
            "code": {"type": "string"}, "reason": {"type": "string"}}, "required": ["code", "reason"]}},
        "veto": {"type": "boolean"}, "evidence": EVIDENCE, "reason": {"type": "string"}},
    "required": ["info_sufficient", "hypotheses", "work_types", "evidence", "reason"]}}
SINGLE_PROMPT = """你是火电厂缺陷诊断助手，独自完成整个诊断：
- 调用 get_order 看原文。设备不明确、现象或关键参数缺失时，info_sufficient 填 false 并列出 missing_questions，不要猜测。
- 用 get_discipline_causes 看全部原因代码（机务 / 电气 / 热控），search_cases 查相似历史案例，lookup_component 查部件归属。
- 给出最多 3 个原因假设（原因代码只能取列表），每个附证据（evidence 序号）和现场检查项。注意区分设备真实故障和测点误报。
- 用 get_safety_rules 看作业类型，判断处理涉及的作业类型（可多选）；方案本身不安全时 veto 为 true。
- 证据写明来自哪个工具和具体事实，只引用本次真正调用过的工具。
最多调用 8 次工具。调用 submit_diagnosis 提交后，直接回复“完成”。"""


class ConsultBoard:
    """Shared, append-only record of the consultation (who said what, in which phase)."""

    def __init__(self):
        self.entries: list[dict] = []

    def add(self, role: str, phase: str, content: dict):
        self.entries.append({"role": role, "phase": phase, "content": content,
                             "at": time.strftime("%Y-%m-%dT%H:%M:%S")})


class ConsultToolbox:
    def __init__(self, *, order: dict, prediction: Optional[dict], discipline: Optional[str] = None,
                 intake: Optional[dict] = None, board: Optional[ConsultBoard] = None, plan: Optional[dict] = None):
        self.order, self.prediction, self.discipline = order, prediction, discipline
        self.intake, self.board, self.plan = intake, board, plan
        self.text = order["title"] + "\n" + order.get("content", "")

    def run(self, name: str, args: dict) -> tuple[dict, str]:
        fn = getattr(self, f"t_{name}", None)
        if fn is None:
            return {"error": f"没有名为 {name} 的工具"}, f"调用了不存在的工具 {name}"
        return fn(**{k: v for k, v in args.items() if not k.startswith("_")})

    def t_get_order(self):
        return order_view(self.order, self.prediction)

    def t_lookup_component(self, term: Optional[str] = None):
        return component_lookup(self.order, term)

    def t_get_intake(self):
        return {k: v for k, v in (self.intake or {}).items() if k != "notes"}, "接单员的规范化结果"

    def t_get_discipline_causes(self):
        causes = C.causes_of(self.discipline)
        return {"discipline": self.discipline, "causes": causes}, f"{self.discipline}原因 {len(causes)} 个"

    def t_search_cases(self, k: int = 5, only_my_discipline: bool = False):
        k = max(1, min(8, int(k or 5)))
        query = self.text + " " + " ".join(str((self.intake or {}).get(x, "")) for x in ("device", "component", "phenomenon"))
        found = C.search_cases(query, k, self.discipline if only_my_discipline else None)
        return {"cases": found}, f"找到 {len(found)} 个相似历史案例"

    def t_get_board(self):
        indep = [e for e in (self.board.entries if self.board else []) if e["phase"] == "independent"]
        return {"hypotheses": [{"expert": e["role"], **{k: e["content"][k] for k in ("verdict", "hypotheses", "reason")}}
                               for e in indep]}, f"记录板上 {len(indep)} 位专家的独立诊断"

    def t_get_plan(self):
        plan = dict(self.plan or {})
        cause = plan.get("top_cause")
        cases = [c for c in C.search_cases(self.text, 8) if c["cause"] == cause][:3] if cause else []
        plan["similar_handling"] = [{"case_id": c["case_id"], "handling": c["handling"], "work_types": c["work_types"]}
                                    for c in cases]
        return plan, f"会诊结论（首选原因 {cause or '未定'}），相似处理 {len(cases)} 条"

    def t_get_safety_rules(self):
        tax = C.taxonomy()
        return ({"work_types": {k: {"name": v["name"], "measures": [tax["measures"][m] for m in v["measures"]]}
                                for k, v in tax["work_types"].items()},
                 "note": "本厂简化规则，参照 GB 26860 等标准的条目主题编写"}, f"作业类型 {len(tax['work_types'])} 种")


def _trim(h: dict) -> dict:
    return {k: h[k] for k in ("discipline", "cause", "cause_name", "confidence", "speculative", "checks", "evidence")}


class ConsultAgent:
    engine = "openjiuwen_consult"

    def __init__(self, llm_config, *, cross_exam: bool = True):
        if not available():
            raise RuntimeError(f"openjiuwen 不可用：{import_error()}")
        self.cfg, self.model, self.cross_exam = llm_config, llm_config.model, cross_exam

    async def _all(self, jobs):
        import asyncio
        await asyncio.gather(*(invoke_traced(a, t, q) for a, t, q in jobs))

    def _one(self, name: str, prompt: str, specs: list, submit: dict, box: ConsultToolbox, query: str, budget: int):
        trace = Trace(name, budget)
        agent = build_agent(self.cfg, f"consult_{uuid.uuid4().hex[:10]}", prompt, wrap_tools(specs, box, trace, submit, LABELS))
        return agent, trace, query

    def run(self, order: dict, prediction: Optional[dict] = None, *, date: Optional[str] = None,
            loads: Optional[dict] = None) -> dict:
        start = time.monotonic()
        board, made, traces = ConsultBoard(), [], []
        text = order["title"] + "\n" + order.get("content", "")
        head = f"工单 {order['event_id']}《{order['title']}》（{order.get('unit_no') or '机组未填'}，填报等级 {order.get('level')}）。"
        result = {"status": "ok", "agent_version": AGENT_VERSION, "engine": self.engine, "model": self.model,
                  "event_id": order["event_id"], "cross_exam_enabled": self.cross_exam}
        try:
            # 1. 接单
            a, t, q = self._one("接单员", INTAKE_PROMPT, INTAKE_TOOLS, SUBMIT_INTAKE,
                                ConsultToolbox(order=order, prediction=prediction), head + "请规范化并安排会诊。", 3)
            made.append(a), traces.append(t)
            _run_coro(invoke_traced(a, t, q))
            if t.decision is None:
                raise RuntimeError("接单员没有提交")
            intake = C.validate_intake(t.decision, text)
            board.add("接单员", "intake", intake)
            result["intake"] = intake
            if not intake["info_sufficient"]:
                result.update(status="needs_info", experts=[], rebuttals=[], conclusion=None, safety=None, dispatch=None)
                return self._finish(result, board, traces, made, start)
            # 2. 独立诊断（并行、互不可见）
            disc = intake["disciplines"][:1] if intake["difficulty"] == "simple" else intake["disciplines"]
            jobs = []
            for d in disc:
                box = ConsultToolbox(order=order, prediction=prediction, discipline=d, intake=intake)
                jobs.append(self._one(f"{d}专家", expert_prompt(d), EXPERT_TOOLS, SUBMIT_HYP, box,
                                      head + f"请从{d}专业角度独立诊断。", 5))
            made += [j[0] for j in jobs]
            traces += [j[1] for j in jobs]
            _run_coro(self._all(jobs))
            experts = []
            for d, (_, tr, _) in zip(disc, jobs):
                notes: list[str] = []
                ev = check_evidence(tr.decision or {}, tr, notes)
                e = C.validate_hypotheses(tr.decision or {}, d, ev, notes) if tr.decision else \
                    {"discipline": d, "verdict": "uncertain", "hypotheses": [], "reason": "专家未提交", "notes": [tr.error or "未提交"]}
                experts.append(e)
                board.add(f"{d}专家", "independent", e)
            # 3. 交叉质询（最多一轮）
            rebuttals = []
            if self.cross_exam and len(experts) > 1 and C.need_cross_exam(experts):
                jobs = []
                for d in disc:
                    box = ConsultToolbox(order=order, prediction=prediction, discipline=d, intake=intake, board=board)
                    jobs.append(self._one(f"{d}专家（质询）", cross_prompt(d), CROSS_TOOLS, SUBMIT_CROSS, box,
                                          head + "请查看记录板并发表有证据的意见。", 4))
                made += [j[0] for j in jobs]
                traces += [j[1] for j in jobs]
                _run_coro(self._all(jobs))
                allowed = set(C.taxonomy()["causes"])
                for d, (_, tr, _) in zip(disc, jobs):
                    notes = []
                    ev = check_evidence(tr.decision or {}, tr, notes)
                    for o in (tr.decision or {}).get("opinions") or []:
                        if o.get("target_cause") not in allowed or o.get("stance") not in ("support", "oppose"):
                            continue
                        refs = {int(i) for i in (o.get("evidence_ids") or []) if str(i).isdigit()}
                        r = {"by": d, "target_cause": o["target_cause"], "stance": o["stance"],
                             "reason": str(o.get("reason") or "")[:120],
                             "evidence": [e for i, e in enumerate(ev) if i in refs] if refs else []}
                        rebuttals.append(r)
                        board.add(f"{d}专家", "cross_exam", r)
            result["cross_exam_ran"] = bool(rebuttals) or any(t.name.endswith("（质询）") for t in traces)
            # 4. 主持人（代码）
            concl = C.moderate(experts, rebuttals)
            board.add("主持人", "converge", {k: concl[k] for k in ("converged", "responsible", "top_cause", "field_checks")})
            # 5. 安全审核
            plan = {"top_cause": concl["top_cause"], "responsible": concl["responsible"], "converged": concl["converged"],
                    "ranked": [_trim(h) for h in concl["ranked"][:3]], "field_checks": concl["field_checks"]}
            a, t, q = self._one("安全审核员", SAFETY_PROMPT, SAFETY_TOOLS, SUBMIT_SAFETY,
                                ConsultToolbox(order=order, prediction=prediction, plan=plan), head + "请做安全审核。", 4)
            made.append(a), traces.append(t)
            _run_coro(invoke_traced(a, t, q))
            safety = C.validate_safety(t.decision or {}, text) if t.decision else \
                {"work_types": [], "checklist": [], "veto": False, "veto_reason": "", "needs_safety_engineer": True,
                 "notes": ["安全审核员未提交"]}
            board.add("安全审核员", "safety", safety)
            # 6. 派工（代码）
            disp = C.dispatch(concl["responsible"], concl["top_cause"], date=date, loads=loads)
            board.add("调度员", "dispatch", {"primary": (disp.get("primary") or {}).get("user_id")})
            status = "needs_safety_review" if safety["needs_safety_engineer"] else ("ok" if concl["converged"] else "not_converged")
            result.update(status=status, experts=experts, rebuttals=rebuttals,
                          conclusion={**concl, "ranked": [dict(_trim(h), score=h["score"], score_reasons=h["score_reasons"])
                                                          for h in concl["ranked"]]},
                          safety=safety, dispatch=disp)
        except Exception as exc:
            result.update(status="error", error=f"{type(exc).__name__}: {exc}"[:300])
        return self._finish(result, board, traces, made, start)

    def run_single(self, order: dict, prediction: Optional[dict] = None, *, date: Optional[str] = None,
                   loads: Optional[dict] = None) -> dict:
        """Baseline A: one agent with every tool and every discipline's causes does intake, diagnosis and work types.
        The safety checklist and dispatch are generated by the same code as the full system."""
        start = time.monotonic()
        board, made, traces = ConsultBoard(), [], []
        text = order["title"] + "\n" + order.get("content", "")
        head = f"工单 {order['event_id']}《{order['title']}》（{order.get('unit_no') or '机组未填'}，填报等级 {order.get('level')}）。"
        result = {"status": "ok", "agent_version": AGENT_VERSION + "-single", "engine": "openjiuwen_consult_single",
                  "model": self.model, "event_id": order["event_id"], "cross_exam_enabled": False}
        try:
            box = ConsultToolbox(order=order, prediction=prediction, discipline=None)
            box.t_get_discipline_causes = lambda: ({"causes": {k: f"{v['discipline']}：{v['name']}"
                                                               for k, v in C.taxonomy()["causes"].items()}}, "全部原因")
            a, t, q = self._one("单智能体", SINGLE_PROMPT, [GET_ORDER, _SPECS["lookup_component"], EXPERT_TOOLS[3],
                                                         EXPERT_TOOLS[4], SAFETY_TOOLS[1]], SUBMIT_SINGLE, box,
                                head + "请完成诊断。", 8)
            made.append(a), traces.append(t)
            _run_coro(invoke_traced(a, t, q))
            d = t.decision or {}
            if not d:
                raise RuntimeError("单智能体没有提交")
            notes: list[str] = []
            ev = check_evidence(d, t, notes)
            if d.get("info_sufficient") is False and d.get("missing_questions"):
                result.update(status="needs_info", intake={"info_sufficient": False, "missing_questions":
                              [str(x)[:80] for x in d["missing_questions"]][:5], "disciplines": []},
                              experts=[], rebuttals=[], conclusion=None, safety=None, dispatch=None)
                return self._finish(result, board, traces, made, start)
            experts = []
            for disc in C.DISCIPLINES:  # 按原因代码所属专业拆开，复用同一套校验和主持人排序
                hyps = [h for h in d.get("hypotheses") or [] if C.taxonomy()["causes"].get(h.get("cause"), {}).get("discipline") == disc]
                if hyps:
                    experts.append(C.validate_hypotheses({"verdict": "mine", "hypotheses": hyps}, disc, ev, list(notes)))
            concl = C.moderate(experts, [])
            safety = C.validate_safety({"work_types": d.get("work_types"), "veto": d.get("veto")}, text)
            disp = C.dispatch(concl["responsible"], concl["top_cause"], date=date, loads=loads)
            status = "needs_safety_review" if safety["needs_safety_engineer"] else ("ok" if concl["converged"] else "not_converged")
            result.update(status=status, intake={"info_sufficient": True, "disciplines": [e["discipline"] for e in experts]},
                          experts=experts, rebuttals=[], conclusion={**concl, "ranked": [dict(_trim(h), score=h["score"])
                                                                                        for h in concl["ranked"]]},
                          safety=safety, dispatch=disp)
        except Exception as exc:
            result.update(status="error", error=f"{type(exc).__name__}: {exc}"[:300])
        return self._finish(result, board, traces, made, start)

    @staticmethod
    def _finish(result, board, traces, made, start):
        teardown(made)
        result.update(board=board.entries,
                      agents=[{"name": t.name, "tool_calls": t.calls, "duration_ms": t.ms, "error": t.error,
                               "steps": t.steps, "usage": t.usage} for t in traces],
                      tool_calls=sum(t.calls for t in traces), usage=token_usage.merge(*(t.usage for t in traces)),
                      duration_ms=int((time.monotonic() - start) * 1000))
        result.setdefault("error", next((t.error for t in traces if t.error), None))
        return result
