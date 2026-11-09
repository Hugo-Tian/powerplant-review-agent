"""Evaluate the shift supervisor on the planted shift test set, against a simple rule baseline.

For each shift in data/synthetic/shift_cases.json the orders are scored for the three synthetic users on a
temporary copy of the demo database, then the shift supervisor analyses the whole shift once.

Scoring (both for the agent and for the rule baseline):
* found: a planted pattern counts as found if some finding of a compatible type (repeated <- repeated or
  escalate; duplicate <- duplicate) contains at least two of its orders; "complete" if it contains all of them;
* decoy violations: findings that put a not_together pair in the same group;
* unmatched: findings that cover fewer than two orders of any planted pattern (may still be reasonable,
  listed for reading).
Rule baseline: same unit + a shared device tag -> repeated; same unit + character-bigram similarity >= 0.6
-> duplicate. Synthetic data; the numbers only describe these planted cases.

Usage:
  .jiuwen-venv\\Scripts\\python.exe scripts/eval_shift.py --env-file llm.env.bat --out data/eval/shift_eval.json
"""
import argparse
import itertools
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from eval_hard_cases import load_env_file  # noqa: E402

USERS = ["synthetic-turbine", "synthetic-electric", "synthetic-boiler"]
COMPAT = {"repeated": {"repeated", "escalate"}, "duplicate": {"duplicate"}}
DUP_THRESHOLD = 0.6


def rule_baseline(orders: list[dict], tags: dict[str, list[dict]]) -> list[dict]:
    from core.agent_shift import text_similarity
    findings = []
    groups: dict[tuple, list[str]] = {}
    for o in orders:
        for t in tags.get(o["event_id"], []):
            if t["category"] == "device_type":
                groups.setdefault((o.get("unit_no"), t["code"]), []).append(o["event_id"])
    for (unit, code), ids in groups.items():
        if len(ids) >= 2:
            findings.append({"type": "repeated", "event_ids": ids, "summary": f"{unit} {code}"})
    for a, b in itertools.combinations(orders, 2):
        if a.get("unit_no") == b.get("unit_no") and \
                text_similarity(a["title"] + a.get("content", ""), b["title"] + b.get("content", "")) >= DUP_THRESHOLD:
            findings.append({"type": "duplicate", "event_ids": [a["event_id"], b["event_id"]], "summary": "相似"})
    return findings


def score(findings: list[dict], shift: dict) -> dict:
    planted = []
    for p in shift["expected"]:
        best = max((len(set(p["event_ids"]) & set(f["event_ids"])) for f in findings if f["type"] in COMPAT[p["type"]]),
                   default=0)
        planted.append({"type": p["type"], "event_ids": p["event_ids"], "found": best >= 2,
                        "complete": best == len(p["event_ids"])})
    decoys = [pair for pair in shift["not_together"] for f in findings if set(pair) <= set(f["event_ids"])]
    unmatched = [f for f in findings
                 if all(len(set(p["event_ids"]) & set(f["event_ids"])) < 2 for p in shift["expected"])]
    return {"planted": planted, "found": sum(p["found"] for p in planted), "complete": sum(p["complete"] for p in planted),
            "decoy_violations": decoys, "unmatched": [{"type": f["type"], "event_ids": f["event_ids"],
                                                       "summary": f.get("summary")} for f in unmatched]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data/demo.sqlite3"))
    ap.add_argument("--cases", default=str(ROOT / "data/synthetic/shift_cases.json"))
    ap.add_argument("--env-file", help="e.g. llm.env.bat; only `set K=V` lines are read")
    ap.add_argument("--out", help="write results as JSON")
    args = ap.parse_args()
    if args.env_file:
        load_env_file(Path(args.env_file))

    from fastapi.testclient import TestClient
    from demo_api import create_app

    shifts = json.loads(Path(args.cases).read_text(encoding="utf-8"))["shifts"]
    tmp = Path(tempfile.mkdtemp(prefix="shift_eval_"))
    db = tmp / "s.sqlite3"
    shutil.copy(args.db, db)
    results = []
    with TestClient(create_app(db, agent_engine="openjiuwen")) as c:
        if not c.get("/llm/status").json()["enabled"]:
            sys.exit("needs an LLM; pass --env-file llm.env.bat")
        for shift in shifts:
            tags = {}
            for o in shift["orders"]:
                for uid in USERS:
                    p = c.post("/predict", json={"order": o, "user_id": uid}).json()
                tags[o["event_id"]] = p["tags"]
            run = c.post("/shift/review", json={"event_ids": [o["event_id"] for o in shift["orders"]]}).json()
            base = rule_baseline(shift["orders"], tags)
            res = {"shift_id": shift["shift_id"], "agent": score(run.get("findings") or [], shift),
                   "rule": score(base, shift), "agent_findings": run.get("findings"), "agent_notes": run.get("notes"),
                   "agent_status": run.get("status"), "duration_ms": run.get("duration_ms"),
                   "tool_calls": run.get("tool_calls"), "usage": run.get("usage")}
            results.append(res)
            print(json.dumps({"shift": shift["shift_id"], "agent_found": res["agent"]["found"],
                              "agent_decoys": len(res["agent"]["decoy_violations"]),
                              "agent_unmatched": len(res["agent"]["unmatched"]), "rule_found": res["rule"]["found"],
                              "rule_decoys": len(res["rule"]["decoy_violations"]),
                              "rule_unmatched": len(res["rule"]["unmatched"]), "secs": (run.get("duration_ms") or 0) / 1000},
                             ensure_ascii=False), flush=True)
    shutil.rmtree(tmp, ignore_errors=True)
    total = lambda who, k: sum(r[who][k] if isinstance(r[who][k], int) else len(r[who][k]) for r in results)  # noqa: E731
    report = {"note": "值班长测试题为手写模拟班次，题目在智能体实现前提交；数字只说明这些埋入的模式，不代表真实效果。",
              "planted": sum(len(s["expected"]) for s in shifts),
              "agent": {k: total("agent", k) for k in ("found", "complete", "decoy_violations", "unmatched")},
              "rule": {k: total("rule", k) for k in ("found", "complete", "decoy_violations", "unmatched")},
              "shifts": results}
    print(json.dumps({k: report[k] for k in ("planted", "agent", "rule")}, ensure_ascii=False))
    if args.out:
        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
