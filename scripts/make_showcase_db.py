"""Build a showcase database for live demos: prepared orders with every agent already run.

Copies the demo database, adds a few synthetic hard cases that each show one behaviour, scores them
for every user, then runs the single review agent (for the turbine engineer) and the urgency +
role-based dispatch once, so the demo opens instantly and does not depend on the network.

Model output varies between runs; the script prints what each case actually produced (for example
whether HOLD4-01 became a suspected emergency) so you know what to show.

Usage:
  .jiuwen-venv\\Scripts\\python.exe scripts/make_showcase_db.py --env-file llm.env.bat
  start_demo.bat showcase
  ... --add-shift   # only add the shift (SHIFT-A) and its shift-supervisor report to an existing showcase DB
  ... --add-consult # only add two consultation cases (CONS-02 sensor fault, CONS-26 missing information) with their consultation
"""
import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from eval_hard_cases import load_env_file  # noqa: E402

# (题集文件, 工单号, 演示要点)
SHOWCASE = [
    ("hard_cases_holdout.json", "HOLD-C01", "设备字段误填发电机：规则漏推汽轮机专工，智能体纠正并提示漏推"),
    ("hard_cases.json", "HARD-B06", "设备词只作地点（汽轮机厂房漏雨）：规则多推，按岗位调查判不推"),
    ("hard_cases_holdout4.json", "HOLD4-16", "本机组紧急（DEH 失电跳闸）：快速通道，本机组各专业必须推送"),
    ("hard_cases_holdout4.json", "HOLD4-01", "填报等级偏低（润滑油压偏低）：可能成为疑似紧急，由值班人员确认"),
    ("hard_cases_holdout3.json", "HOLD3-08", "其他机组紧急（#3炉水冷壁泄漏）：只推本专业作参考，不推其他专业"),
    ("hard_cases_holdout4.json", "HOLD4-12", "相关设备（胶球清洗）：了解即可，不推送"),
]
REVIEW_USER = "synthetic-turbine"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default=str(ROOT / "data/demo.sqlite3"))
    ap.add_argument("--out", default=str(ROOT / "data/demo_showcase.sqlite3"))
    ap.add_argument("--env-file", help="e.g. llm.env.bat; only `set K=V` lines are read")
    ap.add_argument("--add-shift", action="store_true", help="only add SHIFT-A and run the shift supervisor on the existing --out DB")
    ap.add_argument("--add-consult", action="store_true", help="only add CONS-02 / CONS-26 and run the consultation on the existing --out DB")
    args = ap.parse_args()
    if args.env_file:
        load_env_file(Path(args.env_file))
    src, out = Path(args.source), Path(args.out)
    if src.resolve() == out.resolve():
        sys.exit("--out must differ from --source")
    if not (args.add_shift or args.add_consult):
        shutil.copy(src, out)
    elif not out.exists():
        sys.exit(f"{out} does not exist; build it first without --add-shift")

    from fastapi.testclient import TestClient
    from demo_api import create_app

    with TestClient(create_app(out, agent_engine="openjiuwen")) as c:
        if not c.get("/llm/status").json()["enabled"]:
            sys.exit("needs an LLM; pass --env-file llm.env.bat")
        users = [u["user_id"] for u in c.get("/users").json() if u.get("role")]
        if args.add_consult:
            cons = {x["event_id"]: x for x in json.loads((ROOT / "data/synthetic/consult_cases.json").read_text(encoding="utf-8"))["cases"]}
            for eid in ("CONS-02", "CONS-26"):
                o = {k: cons[eid][k] for k in ("event_id", "title", "content", "level", "unit_no")}
                for u in users:
                    c.post("/predict", json={"order": o, "user_id": u}).raise_for_status()
                r = c.post(f"/orders/{eid}/consult").json()
                print(json.dumps({"consult": eid, "status": r.get("status"), "responsible": (r.get("conclusion") or {}).get("responsible")},
                                 ensure_ascii=False))
            print(f"showcase database: {out}")
            return
        for file, event_id, point in ([] if args.add_shift else SHOWCASE):
            case = next(x for x in json.loads((ROOT / "data/synthetic" / file).read_text(encoding="utf-8"))["cases"]
                        if x["event_id"] == event_id)
            order = {k: case[k] for k in ("event_id", "title", "content", "level", "unit_no", "device_type_name")
                     if case.get(k) is not None}
            preds = {u: c.post("/predict", json={"order": order, "user_id": u}).json() for u in users}
            review = c.post(f"/predictions/{preds[REVIEW_USER]['prediction_id']}/agent-review").json()
            run = c.post(f"/orders/{event_id}/dispatch-review").json()
            sus = (run.get("suspected_emergency") or {}).get("status")
            print(json.dumps({
                "event_id": event_id, "point": point, "level": run.get("level"), "filed": run.get("filed_level"),
                "urgency_agent": (run.get("urgency") or {}).get("level"), "suspected_emergency": sus,
                "fast_path": (run.get("fast_path") or {}).get("triggered"),
                "push": [p["user_id"] for p in run.get("people", []) if p["decision"] in ("must", "reference")],
                "missed": [p["user_id"] for p in run.get("missed", [])], "extra": [p["user_id"] for p in run.get("extra", [])],
                "rule_scores": {u: preds[u]["score"] for u in users},
                "single_agent": review.get("recommendation"), "status": run.get("status"),
            }, ensure_ascii=False), flush=True)
        # 一个班次（SHIFT-A：#2机A凝泵接连出问题、#1炉B磨出口温度高被录入两次）+ 值班长报告
        shift = json.loads((ROOT / "data/synthetic/shift_cases.json").read_text(encoding="utf-8"))["shifts"][0]
        for o in shift["orders"]:
            for u in users:
                c.post("/predict", json={"order": o, "user_id": u}).raise_for_status()
        report = c.post("/shift/review", json={"event_ids": [o["event_id"] for o in shift["orders"]]}).json()
        print(json.dumps({"shift": shift["shift_id"], "status": report.get("status"),
                          "findings": [(f["type"], f["event_ids"]) for f in report.get("findings", [])]}, ensure_ascii=False))
    print(f"showcase database: {out}  (start with: start_demo.bat showcase)")


if __name__ == "__main__":
    main()
