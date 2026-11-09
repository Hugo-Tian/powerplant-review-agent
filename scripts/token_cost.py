"""Measure tokens per order for each model-calling step and turn them into a cost estimate.

Runs on a temporary copy of the demo database with the hard-case orders of the given sets. Per order:
* order understanding (LLM tags + level review): one direct call, bypassing the cache;
* single review agent: one run, for one engineer (rotating over the three), as a per-person sample;
* urgency agent and role-based dispatch: one run each.
Token counts are what the provider reported. Costs use the DeepSeek prices given on the command
line (defaults: deepseek-flash, CNY per 1M tokens, official pricing page read on 2026-11-09).

Usage:
  .jiuwen-venv\\Scripts\\python.exe scripts/token_cost.py --env-file llm.env.bat --out data/eval/token_cost.json
"""
import argparse
import json
import shutil
import statistics
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from eval_hard_cases import load_env_file  # noqa: E402

USERS = ["synthetic-turbine", "synthetic-electric", "synthetic-boiler"]
# deepseek-flash，元 / 百万 token（官方中文定价页，2026-11-09 读取）
PRICES = {"idle": {"hit": 0.02, "miss": 1.0, "out": 4.0}, "peak": {"hit": 0.04, "miss": 2.0, "out": 8.0}}


def cost(u: dict, price: dict) -> float:
    miss = max(0, u["input_tokens"] - u["cache_hit_tokens"])
    return (u["cache_hit_tokens"] * price["hit"] + miss * price["miss"] + u["output_tokens"] * price["out"]) / 1e6


def summary(rows: list[dict]) -> dict:
    keys = ("calls", "input_tokens", "output_tokens", "cache_hit_tokens")
    out = {k: round(statistics.mean(r[k] for r in rows), 1) for k in keys}
    out.update({f"cost_{t}_yuan": round(statistics.mean(cost(r, p) for r in rows), 5) for t, p in PRICES.items()})
    out["n"] = len(rows)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", nargs="+", default=["hard_cases_holdout3.json", "hard_cases_holdout4.json"])
    ap.add_argument("--db", default=str(ROOT / "data/demo.sqlite3"))
    ap.add_argument("--env-file", help="e.g. llm.env.bat; only `set K=V` lines are read")
    ap.add_argument("--out", help="write results as JSON")
    args = ap.parse_args()
    if args.env_file:
        load_env_file(Path(args.env_file))

    from fastapi.testclient import TestClient
    from core import usage
    from core.inference import PushPredictor, WorkOrder
    from core.llm import SYSTEM_PROMPT, build_user_prompt
    from demo_api import create_app

    cases = [c for f in args.cases for c in json.loads((ROOT / "data/synthetic" / f).read_text(encoding="utf-8"))["cases"]]
    tmp = Path(tempfile.mkdtemp(prefix="token_cost_"))
    db = tmp / "t.sqlite3"
    shutil.copy(args.db, db)
    steps = {"understanding": [], "single_agent": [], "urgency": [], "roles": []}
    with TestClient(create_app(db, agent_engine="openjiuwen")) as c:
        if not c.get("/llm/status").json()["enabled"]:
            sys.exit("needs an LLM; pass --env-file llm.env.bat")
        client = c.app.state.analyzer.client
        for i, case in enumerate(cases):
            order = {k: case[k] for k in ("event_id", "title", "content", "level", "unit_no", "device_type_name")
                     if case.get(k) is not None}
            text = PushPredictor.order_text(WorkOrder(**order))
            _, u = client.complete_json(SYSTEM_PROMPT, build_user_prompt(text, order["level"]))
            steps["understanding"].append(usage.add_openai(usage.empty(), u))
            preds = {uid: c.post("/predict", json={"order": order, "user_id": uid}).json() for uid in USERS}
            uid = USERS[i % len(USERS)]
            review = c.post(f"/predictions/{preds[uid]['prediction_id']}/agent-review").json()
            steps["single_agent"].append(review.get("usage") or usage.empty())
            run = c.post(f"/orders/{order['event_id']}/dispatch-review").json()
            steps["roles"].append(run.get("usage") or usage.empty())
            steps["urgency"].append(c.get(f"/orders/{order['event_id']}/urgency").json().get("usage") or usage.empty())
            print(json.dumps({"event_id": order["event_id"], **{k: v[-1] for k, v in steps.items()}}, ensure_ascii=False),
                  flush=True)
    shutil.rmtree(tmp, ignore_errors=True)

    per_step = {k: summary(v) for k, v in steps.items()}
    # 每条工单的费用：两种方案（48 人规模测试的分流比例：每条工单平均 2623/320 ≈ 8.2 次按人调查；
    # 320 条中 185 条需要按岗位调查）
    pairs_per_order, dispatch_share = 2623 / 320, 185 / 320
    scenarios = {}
    for t in PRICES:
        und, single = per_step["understanding"][f"cost_{t}_yuan"], per_step["single_agent"][f"cost_{t}_yuan"]
        urg, roles = per_step["urgency"][f"cost_{t}_yuan"], per_step["roles"][f"cost_{t}_yuan"]
        scenarios[t] = {
            "per_order_per_person_scheme": round(und + pairs_per_order * single, 4),
            "per_order_role_scheme": round(und + dispatch_share * (urg + roles), 4),
            "per_order_role_scheme_urgency_every_order": round(und + urg + dispatch_share * roles, 4),
        }
    report = {"note": "token 为模型服务返回的实数；数据为模拟困难工单（偏难，调查步数可能多于普通工单）；"
                      "价格为 deepseek-flash 官方中文定价页 2026-11-09 读取的价格（元 / 百万 token），可能调整；"
                      "两种方案的每条工单费用按 48 名模拟员工规模测试的分流比例估算。",
              "orders": len(cases), "prices_yuan_per_million": PRICES, "per_step": per_step,
              "assumptions": {"person_scheme_runs_per_order": round(pairs_per_order, 2),
                              "role_scheme_share_of_orders": round(dispatch_share, 3)},
              "per_order_cost_yuan": scenarios}
    print(json.dumps(report, ensure_ascii=False, indent=1))
    if args.out:
        Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
