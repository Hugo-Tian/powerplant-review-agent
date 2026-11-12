"""多专业会诊的纯代码部分：数据加载、提交校验、主持人排序、安全措施清单、派工。不调用模型。

* 标签体系、安全规则：data/knowledge/consult_taxonomy.json（简化规则，未摘录标准原文）
* 历史案例库、人员名单与排班：data/synthetic/case_library.json、roster.json（虚构）
* 智能体部分在 core/agent_consult.py
"""
from __future__ import annotations

import json
import statistics
from functools import lru_cache
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
DISCIPLINES = ("机务", "电气", "热控")
CASE_SUPPORT = 0.15      # 有历史案例支持的假设加分
AGREE_BONUS = 0.10       # 另一位专家独立给出同一原因
REBUT_PENALTY = 0.20     # 每条有证据的反驳
SPECULATIVE_FACTOR = 0.5  # 没有有效证据的假设打折
CONVERGE_GAP = 0.15      # 首位领先第二位至少这么多才算收敛
CONVERGE_MIN = 0.45      # 首位分数至少这么高才算收敛


@lru_cache(maxsize=1)
def taxonomy() -> dict:
    return json.loads((ROOT / "data/knowledge/consult_taxonomy.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def case_library() -> tuple[dict, ...]:
    p = ROOT / "data/synthetic/case_library.json"
    return tuple(json.loads(p.read_text(encoding="utf-8"))["cases"]) if p.exists() else ()


@lru_cache(maxsize=1)
def roster() -> dict:
    p = ROOT / "data/synthetic/roster.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"people": [], "schedule": []}


def causes_of(discipline: str) -> dict[str, str]:
    return {k: v["name"] for k, v in taxonomy()["causes"].items() if v["discipline"] == discipline}


def _ngrams(text: str) -> set[str]:
    t = "".join(text.split())
    return {t[i:i + 2] for i in range(len(t) - 1)}


def similarity(a: str, b: str) -> float:
    x, y = _ngrams(a), _ngrams(b)
    return round(len(x & y) / len(x | y), 3) if x and y else 0.0


def search_cases(text: str, k: int = 5, discipline: Optional[str] = None) -> list[dict]:
    """Similar handled defects (character-bigram Jaccard), optionally of one discipline."""
    scored = [(similarity(text, c["phenomenon"]), c) for c in case_library()
              if discipline is None or c["discipline"] == discipline]
    scored.sort(key=lambda x: -x[0])
    return [{"case_id": c["case_id"], "similarity": s, "phenomenon": c["phenomenon"], "discipline": c["discipline"],
             "cause": c["cause"], "cause_name": taxonomy()["causes"][c["cause"]]["name"], "handling": c["handling"],
             "outcome": c["outcome"], "work_types": c["work_types"]} for s, c in scored[:k] if s > 0]


# ── 校验 ─────────────────────────────────────────────────────────────────────

def validate_intake(args: dict, text: str) -> dict:
    """Structured intake: disciplines from the fixed set; difficulty simple -> exactly one discipline;
    when information is insufficient, questions are required and no discipline is summoned."""
    notes = []
    disc = [d for d in dict.fromkeys(args.get("disciplines") or []) if d in DISCIPLINES]
    if len(disc) < len(args.get("disciplines") or []):
        notes.append("召集的专业中有不在 机务 / 电气 / 热控 之内的，已忽略")
    sufficient = bool(args.get("info_sufficient", True))
    questions = [str(q)[:80] for q in (args.get("missing_questions") or []) if str(q).strip()][:5]
    if not sufficient and not questions:
        notes.append("判为信息不足但没有列出待补充的问题，改按信息充足处理")
        sufficient = True
    difficulty = args.get("difficulty") if args.get("difficulty") in ("simple", "complex") else "complex"
    if sufficient and not disc:
        disc, difficulty = list(DISCIPLINES), "complex"
        notes.append("没有召集任何专业，改为三个专业都参与")
    if difficulty == "simple" and len(disc) > 1:
        difficulty = "complex"
    device = str(args.get("device") or "")[:40]
    return {"device": device, "device_in_text": bool(device) and device in text,
            "component": str(args.get("component") or "")[:40], "phenomenon": str(args.get("phenomenon") or "")[:120],
            "condition": str(args.get("condition") or "")[:80], "info_sufficient": sufficient,
            "missing_questions": questions if not sufficient else [], "disciplines": disc if sufficient else [],
            "difficulty": difficulty, "reason": str(args.get("reason") or "")[:120], "notes": notes}


def validate_hypotheses(args: dict, discipline: str, evidence_ok: list[dict], notes: list[str]) -> dict:
    """An expert's submission: causes only from its own discipline; without valid evidence a hypothesis is
    marked speculative. ``evidence_ok`` = evidence already checked against the tools actually called."""
    allowed = causes_of(discipline)
    hyps = []
    for h in (args.get("hypotheses") or [])[:3]:
        cause = (h or {}).get("cause")
        if cause not in allowed:
            notes.append(f"原因代码 {cause} 不属于{discipline}，已丢弃")
            continue
        try:
            conf = max(0.0, min(1.0, float(h.get("confidence", 0.5))))
        except (TypeError, ValueError):
            conf = 0.5
        refs = {int(i) for i in (h.get("evidence_ids") or []) if str(i).isdigit()}
        ev = [e for i, e in enumerate(evidence_ok) if i in refs] if refs else list(evidence_ok)
        hyps.append({"discipline": discipline, "cause": cause, "cause_name": allowed[cause], "confidence": round(conf, 2),
                     "evidence": ev, "speculative": not ev,
                     "checks": [str(c)[:60] for c in (h.get("checks") or [])][:4]})
    verdict = args.get("verdict") if args.get("verdict") in ("mine", "not_mine", "uncertain") else "uncertain"
    if verdict == "not_mine":
        hyps = []
    return {"discipline": discipline, "verdict": verdict, "hypotheses": hyps,
            "reason": str(args.get("reason") or "")[:160], "notes": notes}


def need_cross_exam(experts: list[dict]) -> bool:
    """Disagreement (different top causes among experts who claim the problem) or low confidence."""
    tops = [e["hypotheses"][0] for e in experts if e["verdict"] != "not_mine" and e["hypotheses"]]
    if len({t["cause"] for t in tops}) > 1:
        return True
    return not tops or max(t["confidence"] for t in tops) < 0.6


def moderate(experts: list[dict], rebuttals: list[dict]) -> dict:
    """Rank hypotheses by evidence strength. ``rebuttals``: [{target_cause, stance: support|oppose, by, evidence}]."""
    ranked = []
    for e in experts:
        for h in e["hypotheses"]:
            score = h["confidence"] * (SPECULATIVE_FACTOR if h["speculative"] else 1.0)
            reasons = []
            if any(ev["tool"] == "search_cases" for ev in h["evidence"]):
                score += CASE_SUPPORT
                reasons.append("有历史案例支持")
            others = [x for x in experts if x is not e and any(y["cause"] == h["cause"] for y in x["hypotheses"])]
            if others:
                score += AGREE_BONUS * len(others)
                reasons.append(f"{'、'.join(x['discipline'] for x in others)}专家独立给出同一原因")
            for r in rebuttals:
                if r["target_cause"] != h["cause"] or r["by"] == e["discipline"] or not r["evidence"]:
                    continue
                if r["stance"] == "oppose":
                    score -= REBUT_PENALTY
                    reasons.append(f"{r['by']}专家有证据反驳")
                else:
                    score += AGREE_BONUS
                    reasons.append(f"{r['by']}专家有证据支持")
            if h["speculative"]:
                reasons.append("没有有效证据，按推测处理")
            ranked.append(dict(h, score=round(max(0.0, score), 3), score_reasons=reasons))
    ranked.sort(key=lambda h: -h["score"])
    top = ranked[0] if ranked else None
    second = ranked[1]["score"] if len(ranked) > 1 and ranked[1]["cause"] != (top or {}).get("cause") else 0.0
    converged = bool(top) and not top["speculative"] and top["score"] >= CONVERGE_MIN and top["score"] - second >= CONVERGE_GAP
    checks = []
    for h in ranked[:3]:
        for c in h["checks"]:
            if c not in checks:
                checks.append(c)
    return {"ranked": ranked, "converged": converged,
            "responsible": top["discipline"] if top and converged else None,
            "top_cause": top["cause"] if top else None,
            "field_checks": [] if converged else checks[:6]}


def safety_checklist(work_types: list[str]) -> list[dict]:
    """Required measures for the work types (union, in table order), each with the work types requiring it."""
    tax = taxonomy()
    need: dict[str, list[str]] = {}
    for wt in work_types:
        for m in tax["work_types"].get(wt, {}).get("measures", []):
            need.setdefault(m, []).append(wt)
    return [{"code": m, "text": tax["measures"][m], "for": [tax["work_types"][w]["name"] for w in need[m]]}
            for m in tax["measures"] if m in need]


def validate_safety(args: dict, text_pool: str) -> dict:
    """Work types from the table, each with a reason; the checklist itself is generated in code."""
    tax = taxonomy()["work_types"]
    notes, wts = [], []
    for w in args.get("work_types") or []:
        code = (w or {}).get("code")
        if code not in tax:
            notes.append(f"作业类型 {code} 不在规则表中，已丢弃")
        elif code not in [x["code"] for x in wts]:
            wts.append({"code": code, "name": tax[code]["name"], "reason": str(w.get("reason") or "")[:80]})
    if not wts:
        notes.append("没有判断出作业类型，安全措施须安全专工人工补充")
    veto = bool(args.get("veto"))
    return {"work_types": wts, "checklist": safety_checklist([w["code"] for w in wts]), "veto": veto,
            "veto_reason": str(args.get("veto_reason") or "")[:160] if veto else "",
            "needs_safety_engineer": veto or not wts, "notes": notes}


# ── 派工 ─────────────────────────────────────────────────────────────────────

LEVEL_SCORE = {"高级工": 2, "中级工": 1, "初级工": 0}


def on_shift(person: dict, date: Optional[str], night: bool = False) -> bool:
    if person.get("shift") == "白班":
        return not night
    day = next((d for d in roster().get("schedule", []) if d["date"] == date), None)
    if not day:
        return True
    team = person.get("shift", "")[:1]
    return team == (day["night"] if night else day["day"])


def skills_for(cause: Optional[str]) -> list[str]:
    """Skills that handled this cause in the case library (most common first)."""
    count: dict[str, int] = {}
    for c in case_library():
        if c["cause"] == cause:
            count[c["skill"]] = count.get(c["skill"], 0) + 1
    return [s for s, _ in sorted(count.items(), key=lambda x: -x[1])]


def dispatch(discipline: Optional[str], cause: Optional[str], *, date: Optional[str] = None, night: bool = False,
             loads: Optional[dict] = None) -> dict:
    """Rank maintenance staff of the responsible discipline: skill match, level, on shift, open tasks."""
    if not discipline:
        return {"primary": None, "backup": [], "note": "责任专业未确定，派工待会诊结论或现场检查后再定"}
    need = skills_for(cause)
    staff = [p for p in roster()["people"] if p.get("kind") == "maintenance" and p["discipline"] == discipline]
    rows = []
    for p in staff:
        load = (loads or {}).get(p["user_id"], p.get("open_tasks", 0))
        match = [s for s in p["skills"] if s in need]
        present = on_shift(p, date, night)
        score = 2.0 * bool(match) + 0.5 * LEVEL_SCORE.get(p["level"], 0) + (1.0 if present else -3.0) - 0.3 * load
        why = [f"技能匹配：{'、'.join(match)}" if match else "技能不直接匹配",
               p["level"], "当班" if present else "不在班", f"在手任务 {load} 项"]
        rows.append({"user_id": p["user_id"], "name": p["name"], "skills": p["skills"], "score": round(score, 2),
                     "reason": "；".join(why), "on_shift": present, "open_tasks": load})
    rows.sort(key=lambda r: -r["score"])
    hours = [c["hours_to_fix"] for c in case_library() if c["cause"] == cause]
    return {"primary": rows[0] if rows else None, "backup": rows[1:3], "needed_skills": need[:3],
            "estimated_hours": round(statistics.median(hours), 1) if hours else None,
            "note": "按技能匹配、等级、是否当班、在手任务排序；最终由值长确认"}
