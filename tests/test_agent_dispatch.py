"""工单审核智能体，通过真实 openJiuwen 和本地模拟模型接口检查一次完整审核。

openjiuwen 需要 Python 3.11-3.13；没装时依赖它的用例跳过，纯函数用例照常运行。
"""
import importlib.util
import json
import re
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from core.agent_dispatch import OrderReviewAgent, Trace, aggregate, validate_role_decision

HAS_JW = importlib.util.find_spec("openjiuwen") is not None

if HAS_JW:
    import httpx
    import threading

    import uvicorn
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from core.agent_urgency import validate_urgency
    from core.llm import LLMClient, LLMConfig
    from core.priority14b import Priority14BAnalyzer
    from demo_api import create_app
    from tests.test_agent import ScriptedModel, call
    from tests.test_llm import openai_transport
    from tests.test_agent_openjiuwen import FakeOpenAI, _free_port

ORDER = {"event_id": "T-DISPATCH-1", "title": "【模拟】#1机3号瓦轴振升高",
         "content": "本条为虚构演示工单。#1机汽轮机3号瓦轴振升高至 90μm，需现场测振。", "level": "普通",
         "unit_no": "#1", "defect_status": "present"}
USERS = [("u-turbine-1", "汽轮机专工", "#1", {"TURBINE": 1.0}), ("u-turbine-2", "汽轮机专工", "#2", {"TURBINE": 1.0}),
         ("u-boiler-1", "锅炉专工", "#1", {"BOILER": 1.0}), ("u-electric-1", "电气专工", "#1", {"GENERATOR": 1.0})]


def review_script(level, span):
    evidence = {"tool": "get_order", "fact": "汽轮机3号瓦轴振升高"}
    # 故意漏掉电气岗位：即便没有进原候选名单，系统也必须标出它还需要审核。
    roles = [
        {"role": "汽轮机专工", "devices": [{"code": "TURBINE", "span": "汽轮机"},
                                       {"code": "NOT_A_CODE", "span": "汽轮机"}, {"code": "BOILER", "span": "原文没有这句"}],
         "own_unit": "must", "own_unit_reason": "本机组汽轮机轴系问题",
         "other_units": "reference", "other_units_reason": "同类设备参考",
         "evidence": [evidence, {"tool": "search_similar", "fact": "没有调用过"}], "summary": "汽轮机轴系问题"},
        {"role": "锅炉专工", "devices": [{"code": "TURBINE", "span": "汽轮机"}],
         "own_unit": "none", "own_unit_reason": "设备是汽轮机", "other_units": "none", "other_units_reason": "设备是汽轮机",
         "evidence": [evidence], "summary": "与锅炉无关"},
    ]
    decision = {"urgency": {"level": level, "level_span": span, "reason": "轴振升高", "evidence": [evidence]},
                "roles": roles, "questions": []}
    return [
        {"calls": [call(1, "get_order", {})]},
        {"calls": [call(2, "get_push_policy", {})]},
        {"calls": [call(3, "role_members", {})]},
        {"calls": [call(4, "submit_order_review", decision)]},
        {"content": "完成"},
    ]


if HAS_JW:
    class FakeAgentsOpenAI:
        """/v1/chat/completions replaying one script per agent (urgency agent or a role, from the system prompt)."""

        def __init__(self, scripts, route=None):
            self.scripts, self.turns, self.requests = scripts, {r: 0 for r in scripts}, []
            self.route = route or (lambda system: (m.group(1) if (m := re.search(r"“(.+?)”岗位的岗位代理", system)) else "urgency"))
            self.port = _free_port()
            app = FastAPI()

            @app.post("/v1/chat/completions")
            async def chat(request: Request):
                body = await request.json()
                system = body["messages"][0]["content"]
                who = self.route(system)
                self.requests.append(who)
                script = self.scripts[who]
                step = script[min(self.turns[who], len(script) - 1)]
                self.turns[who] += 1
                calls = [{"id": f"{who}{self.turns[who]}_{i}", "type": "function",
                          "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
                         for i, (name, args) in enumerate(step.get("calls", []))]
                msg = {"role": "assistant", "content": step.get("content", "")}
                if calls:
                    msg["tool_calls"] = calls
                return {"id": "r", "object": "chat.completion", "created": int(time.time()), "model": body.get("model"),
                        "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if calls else "stop"}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}

            self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
            self.thread = threading.Thread(target=self.server.run, daemon=True)

        def __enter__(self):
            self.thread.start()
            for _ in range(100):
                if self.server.started:
                    break
                time.sleep(0.05)
            return self

        def __exit__(self, *a):
            self.server.should_exit = True
            self.thread.join(timeout=5)


@unittest.skipUnless(HAS_JW, "openjiuwen 未安装（需要 Python 3.11-3.13）")
class DispatchAgentTests(unittest.TestCase):
    def dispatch(self, script, after=None, analysis=None, expected_sessions=1, priority_analyzer=None):
        with FakeOpenAI(script) as fake, TemporaryDirectory() as tmp:
            cfg = LLMConfig("openai", "k", "deepseek-flash", f"http://127.0.0.1:{fake.port}/v1")
            transport = openai_transport(analysis, []) if analysis else ScriptedModel([]).transport()
            app = create_app(Path(tmp) / "t.sqlite3", llm_config=cfg, llm_client=LLMClient(cfg, transport),
                             priority_analyzer=priority_analyzer)
            with TestClient(app) as c:
                for uid, role, unit, devices in USERS:
                    c.post("/users", json={"user_id": uid, "role": role, "responsible_units": [unit],
                                           "device_interests": devices})
                    if uid != "u-turbine-2":
                        c.post("/predict", json={"order": ORDER, "user_id": uid}).raise_for_status()
                run = c.post(f"/orders/{ORDER['event_id']}/dispatch-review").json()
                stored = c.get(f"/orders/{ORDER['event_id']}/dispatch-review").json()
                urg = c.get(f"/orders/{ORDER['event_id']}/urgency").json()
                review_calls = len(fake.requests)
                extra = after(c) if after else None
        self.assertEqual(stored["run_id"], run["run_id"])
        starts = [body for body in fake.requests if not any(m["role"] == "assistant" for m in body["messages"])]
        self.assertEqual(len(starts), expected_sessions, "一个工单的岗位和风险复核共用一个调查会话")
        self.assertEqual(len(fake.requests), review_calls, "人工确认或取回记录不应再调用模型")
        self.assertEqual(run["usage"].get("calls", 0), review_calls)
        return run, urg, extra

    def test_local_emergency_conflict_holds_own_unit_scope_for_duty(self):
        evidence = "轴振升高至 90μm"
        suggestion = {"suggested_priority": "紧急", "evidence": evidence}
        payload = {"choices": [{"message": {"content": json.dumps({"priority_review": suggestion})}}]}
        local = Priority14BAnalyzer("http://127.0.0.1:8015/v1",
                                    transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)))

        for accept in (False, True):
            with self.subTest(accept=accept):
                def resolve(client):
                    overview = client.get("/dispatch/overview").raise_for_status().json()
                    decision = client.post(f"/orders/{ORDER['event_id']}/emergency-confirm",
                                           json={"confirmed": accept, "reviewer": "值班长"})
                    return overview, decision

                run, _, (overview, decision) = self.dispatch(review_script("高", evidence), after=resolve,
                                                             priority_analyzer=local)
                self.assertEqual(run["level"], "普通")
                self.assertFalse(run["fast_path"]["triggered"])
                self.assertEqual(run["suspected_emergency"]["status"], "pending")
                self.assertFalse(run["suspected_emergency"]["by_urgency_agent"])
                self.assertEqual(overview["suspected"][0]["local_priority_suggestion"], suggestion)
                self.assertTrue(run["requires_human"])
                people = {item["user_id"]: item["decision"] for item in run["people"]}
                self.assertIsNone(people["u-boiler-1"])
                self.assertEqual(people["u-turbine-1"], "must")
                self.assertEqual(people["u-turbine-2"], "reference")
                reviewed = decision.raise_for_status().json()
                boiler = next(p for p in reviewed["people"] if p["user_id"] == "u-boiler-1")
                self.assertEqual(boiler["decision"], "must" if accept else "none")
                self.assertEqual(reviewed["level"], "紧急" if accept else "普通")

    def test_one_investigation_reviews_risk_and_all_registered_roles(self):
        run, urg, _ = self.dispatch(review_script("高", "轴振升高至 90μm"))
        self.assertEqual((urg["level"], urg["raised"]), ("高", True))
        self.assertEqual(run["level"], "普通")  # 推送按等级复核（本测试中大模型理解不可用，即填报等级）
        self.assertFalse(run["suspected_emergency"]["flag"])
        # 整张工单的模型用量只统计一次，每次响应记录 10 个输入和 5 个输出 token。
        self.assertEqual(run["usage"]["input_tokens"], 10 * run["usage"]["calls"])
        self.assertEqual(run["usage"]["output_tokens"], 5 * run["usage"]["calls"])
        self.assertEqual(run["status"], "partial", run.get("error"))  # 电气岗位没有提交
        turbine = run["roles"]["汽轮机专工"]["result"]
        self.assertEqual([d["code"] for d in turbine["devices"]], ["TURBINE"])  # 词表外代码、原文找不到的都丢弃
        self.assertEqual([e["tool"] for e in turbine["evidence"]], ["get_order"])  # 没调用过的工具不算证据
        self.assertFalse(run["fast_path"]["triggered"])
        people = {p["user_id"]: p for p in run["people"]}
        self.assertEqual(people["u-turbine-1"]["decision"], "must")
        self.assertEqual(people["u-turbine-2"]["relation"], "other_units")
        self.assertEqual(people["u-turbine-2"]["decision"], "reference")
        self.assertIn("u-turbine-2", [p["user_id"] for p in run["missed"]])
        self.assertEqual(people["u-boiler-1"]["decision"], "none")
        self.assertIsNone(people["u-electric-1"]["decision"])
        self.assertEqual([p["user_id"] for p in run["needs_human"]], ["u-electric-1"])
        pushed_now = {p["user_id"] for p in run["people"] if p["currently_pushed"]}
        self.assertEqual({p["user_id"] for p in run["missed"]}, {"u-turbine-1", "u-turbine-2"} - pushed_now)
        self.assertEqual({p["user_id"] for p in run["extra"]}, {"u-boiler-1"} & pushed_now)

    def test_failed_state_goes_to_duty_confirmation(self):
        analysis = {"tags": [], "new_terms": [], "level_review": {"suggested_level": "普通", "reason": "", "evidence": "",
                                                                  "confidence": 0.5},
                    "states": [{"object": "汽轮机", "severity": "failed", "span": "轴振升高至 90μm"}]}
        run, urg, overview = self.dispatch(review_script("高", "轴振升高至 90μm"), analysis=analysis,
                                           after=lambda c: c.get("/dispatch/overview").json())
        self.assertEqual(urg["level"], "高")
        self.assertEqual(run["level"], "普通")
        self.assertEqual(run["suspected_emergency"]["status"], "pending")  # 但工单理解判为失效：转值班人员确认
        self.assertEqual(run["suspected_emergency"]["by_states"], analysis["states"])
        self.assertFalse(run["fast_path"]["triggered"])
        self.assertEqual(overview["suspected"][0]["by_states"], analysis["states"])

    def test_agent_only_emergency_waits_for_duty_staff(self):
        def confirm(c):
            before = c.get("/dispatch/overview").json()
            ok = c.post(f"/orders/{ORDER['event_id']}/emergency-confirm", json={"confirmed": True, "reviewer": "值班长"}).json()
            again = c.post(f"/orders/{ORDER['event_id']}/emergency-confirm", json={"confirmed": False, "reviewer": "x"})
            return ok, again.status_code, before, c.get("/dispatch/overview").json()
        run, urg, (confirmed, again, before, after) = self.dispatch(review_script("紧急", "需现场测振"), after=confirm)
        # 值班台：确认前在“待确认”里，确认后进入“快速通道记录”和“已处理”
        self.assertEqual([s["event_id"] for s in before["suspected"]], [ORDER["event_id"]])
        self.assertEqual(before["suspected"][0]["urgency_span"], "需现场测振")
        self.assertEqual(len(before["suspected"][0]["would_notify"]), 3)
        self.assertEqual(before["fast_path"], [])
        self.assertEqual(after["suspected"], [])
        self.assertEqual([(f["event_id"], f["source"]) for f in after["fast_path"]], [(ORDER["event_id"], "duty_confirmed")])
        self.assertEqual([(d["status"], d["reviewer"]) for d in after["decided"]], [("confirmed", "值班长")])
        self.assertEqual(after["todo"], 0)
        self.assertEqual(urg["level"], "紧急")
        # 只有审核智能体判紧急：疑似紧急，不自动推给所有人
        self.assertEqual(run["level"], "普通")
        self.assertEqual(run["suspected_emergency"]["status"], "pending")
        self.assertEqual(set(run["suspected_emergency"]["would_notify"]), {"u-turbine-1", "u-boiler-1", "u-electric-1"})
        self.assertFalse(run["fast_path"]["triggered"])
        self.assertIsNone({p["user_id"]: p["decision"] for p in run["people"]}["u-boiler-1"])
        self.assertEqual(run["extra"], [])
        # 值班人员确认后：由代码按规程走快速通道（不调用大模型）
        self.assertEqual(confirmed["level"], "紧急")
        self.assertEqual(confirmed["suspected_emergency"]["status"], "confirmed")
        self.assertTrue(confirmed["fast_path"]["triggered"])
        people = {p["user_id"]: p for p in confirmed["people"]}
        self.assertEqual(people["u-boiler-1"]["decision"], "must")  # 审核建议不推，规程要求本机组紧急须知晓
        self.assertTrue(people["u-boiler-1"]["by_policy"])
        self.assertEqual(people["u-electric-1"]["decision"], "must")  # 未给出岗位结论也覆盖
        self.assertEqual(people["u-turbine-2"]["decision"], "reference")  # 其他机组不受快速通道影响
        self.assertEqual(confirmed["needs_human"], [])
        self.assertEqual(again, 409)  # 已处理过，不能重复确认


class DispatchPureTests(unittest.TestCase):
    def test_local_emergency_signal_requires_verbatim_evidence(self):
        users = [{"user_id": "boiler", "role": "锅炉专工", "responsible_units": ["#1"],
                  "current_score": 0.2, "currently_pushed": False}]
        agent = OrderReviewAgent(SimpleNamespace(model="test"))
        prediction = {"inference_mode": "rule_tfidf_priority_14b", "effective_level": "普通",
                      "defect_review": {"status": "present"}}

        def submit(_, trace, query):
            evidence = [{"tool": "get_order", "fact": "轴振升高"}]
            trace.decision = {"urgency": {"level": "普通", "evidence": evidence},
                              "roles": [{"role": "锅炉专工", "own_unit": "none", "other_units": "none",
                                         "evidence": evidence}]}

        with (patch("core.agent_dispatch.build_agent"), patch("core.agent_dispatch.wrap_tools"),
              patch("core.agent_dispatch._run_coro"),
              patch("core.agent_dispatch.invoke_traced", new=submit)):
            for quote, pending in (("不存在的引文", False), ("轴振升高至 90μm", True)):
                with self.subTest(quote=quote):
                    result = agent.run(ORDER, {**prediction, "priority_review": {
                        "suggested_priority": "紧急", "evidence": quote}}, users, list, list)
                    self.assertEqual(result["suspected_emergency"]["flag"], pending)
                    self.assertEqual(result["people"][0]["decision"], None if pending else "none")

    def test_usage_accounting(self):
        from core import usage
        acc = usage.add_openai(usage.empty(), {"prompt_tokens": 100, "completion_tokens": 20, "prompt_cache_hit_tokens": 60})
        usage.add_openai(acc, {"prompt_tokens": 50, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 10}})
        self.assertEqual(acc, {"calls": 2, "input_tokens": 150, "output_tokens": 25, "cache_hit_tokens": 70})
        self.assertEqual(usage.merge(acc, None, {"calls": 1, "input_tokens": 1}),
                         {"calls": 3, "input_tokens": 151, "output_tokens": 25, "cache_hit_tokens": 70})

        class Meta:
            input_tokens, output_tokens, cache_read_tokens = 7, 3, None

        class Msg:
            usage_metadata = Meta()
        self.assertEqual(usage.add_jiuwen(usage.empty(), Msg()),
                         {"calls": 1, "input_tokens": 7, "output_tokens": 3, "cache_hit_tokens": 0})
        self.assertEqual(usage.add_jiuwen(usage.empty(), None)["calls"], 1)  # 没有用量信息也计一次调用

    def test_validate_and_aggregate(self):
        order = {"event_id": "x", "title": "#2机给水泵振动", "content": "给水泵轴承振动大", "level": "普通", "unit_no": "#2"}
        t = Trace("锅炉专工")
        t.used, t.outputs = {"get_order"}, {"get_order": '{"level": "普通", "score": 0.66}'}
        res = validate_role_decision({"devices": [{"code": "FWP", "span": "给水泵"}], "escalate_level": "高",
                                      "escalate_span": "振动大", "own_unit": "must", "other_units": "maybe",
                                      "evidence": [{"tool": "get_order", "fact": "系统分 0.66，另有 0.93"}]},
                                     t, order, {"FWP": "给水泵"})
        self.assertEqual(res["escalation"], {"level": "高", "span": "振动大"})
        self.assertIsNone(res["decisions"]["other_units"]["decision"])  # 无效的档位需人工判断
        self.assertEqual(res["evidence"][0]["unverified"], ["0.93"])
        users = [{"user_id": "a", "role": "锅炉专工", "responsible_units": ["#2"], "current_score": 0.3, "currently_pushed": False},
                 {"user_id": "b", "role": "锅炉专工", "responsible_units": ["#1"], "current_score": 0.7, "currently_pushed": True}]
        agg = aggregate(order, users, {"锅炉专工": {"result": res}})
        self.assertEqual([p["user_id"] for p in agg["missed"]], ["a"])
        self.assertEqual([p["user_id"] for p in agg["needs_human"]], ["b"])
        self.assertEqual(agg["extra"], [])
        # 紧急：本机组（#2）有人才触发快速通道；没人负责该机组时不触发
        self.assertEqual(aggregate(order, users, {"锅炉专工": {"result": res}}, "紧急")["fast_path"],
                         {"triggered": True, "people": ["a"]})
        other = dict(order, unit_no="#4")
        self.assertFalse(aggregate(other, users, {"锅炉专工": {"result": res}}, "紧急")["fast_path"]["triggered"])

    @unittest.skipUnless(HAS_JW, "openjiuwen 未安装")
    def test_urgency_never_lowers_and_needs_a_quote(self):
        order = {"event_id": "y", "title": "#1炉汽包水位低", "content": "水位继续下降，接近保护动作值", "level": "高"}
        t = Trace("紧急程度")
        self.assertEqual(validate_urgency({"level": "普通", "evidence": []}, t, order)["level"], "高")
        self.assertEqual(validate_urgency({"level": "紧急", "level_span": "已经跳闸", "evidence": []}, t, order)["level"], "高")
        ok = validate_urgency({"level": "紧急", "level_span": "接近保护动作值", "evidence": []}, t, order)
        self.assertEqual((ok["level"], ok["raised"], ok["immediate"]), ("紧急", True, True))


if __name__ == "__main__":
    unittest.main()
