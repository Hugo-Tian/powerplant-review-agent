"""Evaluate the multi-discipline consultation on data/synthetic/consult_cases.json (written before the agents).

Configurations (as in the consultation design document):
  A  one agent with every tool and every discipline's causes
  B  multi-agent: intake + isolated experts, no cross-examination
  C  full system: B + one round of cross-examination
Safety checklists and dispatch are produced by the same code in all three.

Metrics (on simulated cases; the safety reference uses the same simplified rules table as the system,
so safety recall mainly tests the work-type judgement):
  info      insufficient-information cases flagged / sufficient cases wrongly flagged
  discipline  responsible discipline correct (on cases with enough information)
  cause     top-1 / top-3 hit (true or acceptable cause)
  safety    required measures all listed (per case) and mean recall; extra measures
  cost      tokens, seconds, CNY at deepseek-flash idle prices

Usage:
  .jiuwen-venv\\Scripts\\python.exe scripts/eval_consult.py --config C --env-file llm.env.bat --out data/eval/consult_C.json
"""
import argparse
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from eval_hard_cases import load_env_file  # noqa: E402
from token_cost import PRICES  # noqa: E402


def yuan(u: dict, p=PRICES["idle"]) -> float:
    miss = max(0, u.get("input_tokens", 0) - u.get("cache_hit_tokens", 0))
    return (u.get("cache_hit_tokens", 0) * p["hit"] + miss * p["miss"] + u.get("output_tokens", 0) * p["out"]) / 1e6


def score_case(case: dict, run: dict, tax: dict) -> dict:
    flagged = run.get("status") == "needs_info"
    row = {"event_id": case["event_id"], "cross": case["cross"], "info_sufficient": case["info_sufficient"],
           "status": run.get("status"), "flagged_insufficient": flagged, "error": run.get("error"),
           "tokens": run.get("usage", {}), "seconds": round(run.get("duration_ms", 0) / 1000, 1),
           "tool_calls": run.get("tool_calls", 0)}
    if not case["info_sufficient"]:
        row["questions"] = (run.get("intake") or {}).get("missing_questions") or []
        return row
    concl = run.get("conclusion") or {}
    ranked = [h["cause"] for h in concl.get("ranked") or []]
    ok = {case["true_cause"], *case["acceptable_causes"]}
    top = ranked[0] if ranked else None
    required = {m for w in case["required_work_types"] for m in tax["work_types"][w]["measures"]}
    listed = {m["code"] for m in (run.get("safety") or {}).get("checklist") or []}
    row.update(responsible=concl.get("responsible"), top_discipline=tax["causes"][top]["discipline"] if top else None,
               true_discipline=case["true_discipline"], discipline_ok=(concl.get("responsible") or
                                                                      (tax["causes"][top]["discipline"] if top else None)) == case["true_discipline"],
               converged=concl.get("converged"), ranked=ranked[:3], true_cause=case["true_cause"],
               top1=top in ok, top3=bool(ok & set(ranked[:3])),
               work_types=[w["code"] for w in (run.get("safety") or {}).get("work_types") or []],
               required_measures=sorted(required), missing_measures=sorted(required - listed),
               extra_measures=sorted(listed - required),
               safety_recall=round(len(required & listed) / len(required), 3) if required else 1.0,
               cross_ran=bool(run.get("cross_exam_ran")), rebuttals=len(run.get("rebuttals") or []))
    return row


def summarize(rows: list[dict]) -> dict:
    suff = [r for r in rows if r["info_sufficient"]]
    insuff = [r for r in rows if not r["info_sufficient"]]

    def block(rs):
        return {"n": len(rs), "discipline": sum(r["discipline_ok"] for r in rs), "top1": sum(r["top1"] for r in rs),
                "top3": sum(r["top3"] for r in rs), "converged": sum(bool(r["converged"]) for r in rs),
                "safety_full": sum(not r["missing_measures"] for r in rs),
                "safety_recall_mean": round(statistics.mean(r["safety_recall"] for r in rs), 3) if rs else None,
                "extra_measures_mean": round(statistics.mean(len(r["extra_measures"]) for r in rs), 2) if rs else None}
    tokens = [r["tokens"] for r in rows]
    return {"cases": len(rows), "errors": sum(1 for r in rows if r["status"] == "error"),
            "info": {"insufficient_flagged": sum(r["flagged_insufficient"] for r in insuff), "insufficient_total": len(insuff),
                     "sufficient_wrongly_flagged": sum(r["flagged_insufficient"] for r in suff)},
            "sufficient": block([r for r in suff if not r["flagged_insufficient"]]),
            "sufficient_all": {"n": len(suff), "discipline": sum(r.get("discipline_ok", False) for r in suff),
                               "top1": sum(r.get("top1", False) for r in suff), "top3": sum(r.get("top3", False) for r in suff)},
            "cross_cases": block([r for r in suff if r["cross"] and not r["flagged_insufficient"]]),
            "single_cases": block([r for r in suff if not r["cross"] and not r["flagged_insufficient"]]),
            "cross_exam_runs": sum(r.get("cross_ran", False) for r in suff),
            "cost": {"tokens_mean": round(statistics.mean(t.get("input_tokens", 0) + t.get("output_tokens", 0) for t in tokens)),
                     "yuan_mean_idle": round(statistics.mean(yuan(t) for t in tokens), 4),
                     "seconds_mean": round(statistics.mean(r["seconds"] for r in rows), 1)}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", choices=["A", "B", "C"], required=True)
    ap.add_argument("--cases", default=str(ROOT / "data/synthetic/consult_cases.json"))
    ap.add_argument("--env-file")
    ap.add_argument("--out")
    ap.add_argument("--only", nargs="*", help="event ids")
    a = ap.parse_args()
    if a.env_file:
        load_env_file(Path(a.env_file))
    from core.agent_consult import ConsultAgent
    from core.consult import taxonomy
    from core.llm import LLMConfig
    cfg = LLMConfig.from_env()
    if not cfg.enabled:
        sys.exit("needs an LLM; pass --env-file llm.env.bat")
    tax = taxonomy()
    cases = [c for c in json.loads(Path(a.cases).read_text(encoding="utf-8"))["cases"] if not a.only or c["event_id"] in a.only]
    agent = ConsultAgent(cfg, cross_exam=a.config == "C")
    rows, runs = [], []
    for c in cases:
        order = {k: c[k] for k in ("event_id", "title", "content", "level", "unit_no")}
        t0 = time.monotonic()
        run = agent.run_single(order, date="2026-11-12") if a.config == "A" else agent.run(order, date="2026-11-12")
        row = score_case(c, run, tax)
        rows.append(row)
        runs.append({k: run.get(k) for k in ("event_id", "status", "intake", "experts", "rebuttals", "conclusion", "safety",
                                              "dispatch", "usage", "duration_ms", "error")})
        print(json.dumps({k: row.get(k) for k in ("event_id", "status", "responsible", "true_discipline", "ranked", "true_cause",
                                                  "top1", "missing_measures", "seconds")}, ensure_ascii=False), flush=True)
    report = {"config": a.config, "model": cfg.model, **summarize(rows),
              "note": "模拟会诊题，编写者知道系统设计；安全措施参考答案与系统使用同一张简化规则表。"}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if a.out:
        Path(a.out).write_text(json.dumps({"report": report, "rows": rows, "runs": runs}, ensure_ascii=False, indent=1,
                                          default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
