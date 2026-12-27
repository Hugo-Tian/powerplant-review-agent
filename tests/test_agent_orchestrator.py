"""Unit tests for the Tiered Multi-Agent Collaboration Orchestrator."""
import asyncio
import json
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from core import agent_dispatch
from core import agent_orchestrator as orch
from core.llm import LLMConfig
from demo_api import create_app


USERS = [
    {"user_id": "t", "name": "汽机", "role": "汽轮机专工", "responsible_units": ["#1"], "current_score": 0.2, "currently_pushed": False},
    {"user_id": "e", "name": "电气", "role": "电气专工", "responsible_units": ["#1"], "current_score": 0.2, "currently_pushed": False},
    {"user_id": "b", "name": "锅炉", "role": "锅炉专工", "responsible_units": ["#1"], "current_score": 0.8, "currently_pushed": True},
]


class LaneClassifierTests(unittest.TestCase):
    def test_absent_defect_goes_green(self):
        res = orch.classify_lane({"event_id": "o1", "level": None, "defect_status": "absent"}, {}, USERS)
        self.assertEqual(res["lane"], "green")

    def test_unambiguous_routine_goes_green(self):
        pred = {
            "defect_review": {"status": "present"},
            "effective_level": "普通",
            "tags": [{"code": "TURBINE", "category": "device_type"}],
            "triage": {"needs_review": False, "needs_dispatch_review": False, "reasons": []},
        }
        res = orch.classify_lane({"event_id": "o2", "level": "普通", "unit_no": "#1"}, pred, USERS)
        self.assertEqual(res["lane"], "green")

    def test_single_device_gray_zone_goes_yellow(self):
        pred = {
            "defect_review": {"status": "present"},
            "effective_level": "普通",
            "tags": [{"code": "TURBINE", "category": "device_type"}],
            "triage": {"needs_review": True, "needs_dispatch_review": True, "reasons": ["匹配分 0.48 处于灰区"]},
        }
        res = orch.classify_lane({"event_id": "o3", "level": "普通", "unit_no": "#1"}, pred, USERS)
        self.assertEqual(res["lane"], "yellow")

    def test_cross_discipline_or_suspected_emergency_goes_red(self):
        pred = {
            "defect_review": {"status": "present"},
            "effective_level": "普通",
            "tags": [
                {"code": "FWP", "category": "device_type"},
                {"code": "GENERATOR", "category": "device_type"},
            ],
            "triage": {"needs_review": True, "needs_dispatch_review": True, "reasons": []},
        }
        res = orch.classify_lane({"event_id": "o4", "level": "普通", "unit_no": "#1"}, pred, USERS)
        self.assertEqual(res["lane"], "red")

    def test_text_risk_terms_never_go_green(self):
        pred = {
            "defect_review": {"status": "present"},
            "effective_level": "普通",
            "tags": [{"code": "GENERATOR", "category": "device_type"}],
            "triage": {"needs_review": False, "needs_dispatch_review": False, "reasons": []},
        }
        order = {"event_id": "o5", "level": "普通", "unit_no": "#1",
                 "title": "#1机漏氢量突增", "content": "发电机漏氢量突增，氢压快速下降，已紧急停机排氢。"}
        res = orch.classify_lane(order, pred, USERS)
        self.assertEqual(res["lane"], "red")
        self.assertTrue(any("风险词" in r for r in res["reasons"]))

    def test_green_does_not_expand_one_persons_score_to_role_peers(self):
        order = {"event_id": "g", "title": "发电机检查", "level": "普通", "unit_no": "#1"}
        pred = {"effective_level": "普通", "defect_review": {"status": "present"},
                "tags": [{"category": "device_type", "code": "GENERATOR"}], "triage": {"needs_review": False}}
        users = [USERS[1], dict(USERS[1], user_id="e2", currently_pushed=True, current_score=0.8)]
        self.assertNotEqual(orch.classify_lane(order, pred, users)["lane"], "green")

    def test_dispatch_doubt_from_later_recipient_is_kept(self):
        first = {"effective_level": "普通", "defect_review": {"status": "present"},
                 "tags": [{"category": "device_type", "code": "GENERATOR"}], "triage": {"needs_review": False}}
        second = {**first, "triage": {"needs_dispatch_review": True, "reasons": ["该设备可能只用作地点"]}}
        self.assertEqual(orch.classify_lane({"unit_no": "#1"}, orch.dispatch_prediction([first, second]), USERS)["lane"], "red")

    def test_only_present_routine_core_equipment_can_skip_review(self):
        order = {"event_id": "routine", "unit_no": "#1", "level": "普通", "title": "例行记录"}
        for level, defect, code, title in (
            ("高", "present", "TURBINE", "轴振偏高"),
            ("紧急", "present", "TURBINE", "紧急停机"),
            ("普通", "present", "INSTRUMENT", "变送器漂移"),
            ("普通", "present", "FWP", "给水泵振动"),
            ("普通", None, "TURBINE", "轴振偏高"),
            ("普通", "absent", "TURBINE", "运行中冒烟"),
            ("紧急", "absent", "TURBINE", "待复核的检查记录"),
            ("普通", "present", "BOILER", "mft 动作"),
        ):
            with self.subTest(level=level, defect=defect, code=code, title=title):
                pred = {"effective_level": level, "defect_review": {"status": defect},
                        "tags": [{"category": "device_type", "code": code}], "triage": {"needs_review": False}}
                self.assertNotEqual(orch.classify_lane(dict(order, title=title), pred, USERS)["lane"], "green")


def _scripted_agent(mode: str = "multi_tiered"):
    agent = object.__new__(orch.MultiAgentDispatchOrchestrator)
    agent.cfg = type("Cfg", (), {"model": "scripted"})()
    agent.model = "scripted"
    agent.mode = mode
    return agent


def _run_scripted(agent, order, pred, users, script, **kwargs):
    """script(kind, role, trace, query) sets trace.decision; kind is specialist / veto / critic."""
    queries = []

    def fake_wrap(specs, box, trace, submit, labels):
        return (trace, submit["name"])

    async def fake_invoke(built, trace, query):
        _, submit_name = built
        trace.usage["calls"] += 1
        trace.usage["input_tokens"] += 100
        trace.usage["output_tokens"] += 40
        kind = {"submit_specialist_decision": "specialist", "submit_safety_veto": "veto",
                "submit_critic_review": "critic", "submit_order_review": "primary"}[submit_name]
        role = trace.name.split(":", 1)[1] if trace.name.startswith("专家:") else None
        queries.append((kind, role, query))
        script(kind, role, trace, query)

    with ExitStack() as stack:
        for module in (orch, agent_dispatch):
            stack.enter_context(patch.object(module, "wrap_tools", fake_wrap))
            stack.enter_context(patch.object(module, "build_agent", lambda cfg, uid, prompt, tools, **kw: tools))
            stack.enter_context(patch.object(module, "invoke_traced", fake_invoke))
            stack.enter_context(patch.object(module, "teardown", lambda agents: None))
            stack.enter_context(patch.object(module, "_run_coro", asyncio.run))
        run = agent.run(order, pred, users, lambda k: [], lambda ids: [], **kwargs)
    return run, queries


class YellowEscalationTests(unittest.TestCase):
    order = {"event_id": "y", "title": "汽轮机检查", "content": "汽轮机轴振升高",
             "level": "普通", "unit_no": "#1", "defect_status": "present"}
    prediction = {"defect_review": {"status": "present"}, "effective_level": "普通",
                  "tags": [{"code": "TURBINE", "category": "device_type"}],
                  "triage": {"needs_dispatch_review": True}}

    def respond(self, kind, role, trace, query):
        evidence = [{"tool": "get_order", "fact": "汽轮机轴振升高"}]
        if kind == "primary":
            trace.decision = {"urgency": {"level": "紧急", "level_span": "轴振升高",
                                         "reason": "初审独有判断", "evidence": evidence}, "roles": []}
        elif kind == "veto":
            trace.decision = {"level": "普通", "evidence": evidence, "veto_to_duty": False}
        elif kind == "specialist":
            trace.decision = {"own_unit": "none", "other_units": "none", "evidence": evidence}
        else:
            trace.decision = {"agreed": True}

    def test_yellow_escalates_once_and_dissent_cannot_cancel_pending(self):
        self.assertEqual(orch.classify_lane(self.order, self.prediction, USERS)["lane"], "yellow")
        early = []
        def respond(kind, role, trace, query):
            if kind == "veto":
                early.append("veto")
            self.respond(kind, role, trace, query)

        run, q = _run_scripted(_scripted_agent(), self.order, self.prediction, USERS, respond,
                               on_escalation=lambda result: early.append(result["suspected_emergency"]["status"]))
        self.assertEqual(early, ["pending", "veto"])
        self.assertEqual([k for k, _, _ in q], ["primary", "veto"] + ["specialist"] * 3 + ["critic"])
        self.assertNotIn("初审独有判断", q[1][2])
        self.assertEqual(run["orchestration"]["lane"], "red")
        self.assertEqual(run["orchestration"]["escalated_from"], "yellow")
        self.assertEqual(run["orchestration"]["veto_level"], "普通")
        self.assertEqual(run["yellow_review"]["urgency"]["level_span"], "轴振升高")
        self.assertEqual(run["usage"]["calls"], 6)
        self.assertEqual(run["suspected_emergency"]["status"], "pending")
        self.assertEqual(run["level"], "普通")
        self.assertTrue(run["requires_human"])

    def test_unverified_urgent_quote_does_not_launch_the_team(self):
        def respond(kind, role, trace, query):
            self.respond(kind, role, trace, query)
            trace.decision["urgency"]["level_span"] = "虚构的引文"
        run, q = _run_scripted(_scripted_agent(), self.order, self.prediction, USERS, respond)
        self.assertEqual(len(q), 1)
        self.assertEqual(run["orchestration"]["lane"], "yellow")
        self.assertTrue(run["requires_human"])

    def test_joint_timeout_keeps_the_initial_evidence(self):
        with patch.object(orch, "ESCALATION_TIMEOUT", 0):
            run, _ = _run_scripted(_scripted_agent(), self.order, self.prediction, USERS, self.respond)
        self.assertEqual(run["orchestration"]["joint_status"], "timeout")
        self.assertEqual(run["suspected_emergency"]["status"], "pending")
        self.assertEqual(run["urgency"]["level_span"], "轴振升高")
        self.assertTrue(run["requires_human"])

    def test_normal_yellow_does_not_escalate(self):
        def respond(kind, role, trace, query):
            self.respond(kind, role, trace, query)
            trace.decision["urgency"]["level"] = "普通"
        run, q = _run_scripted(_scripted_agent(), self.order, self.prediction, USERS, respond)
        self.assertEqual([k for k, _, _ in q], ["primary"])
        self.assertFalse(run["suspected_emergency"]["flag"])
        self.assertEqual(run["orchestration"]["lane"], "yellow")

    def test_api_alert_is_committed_before_joint_failure(self):
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            app = create_app(Path(tmp) / "y.sqlite3", llm_config=LLMConfig(), agent_engine="builtin")
            client = stack.enter_context(TestClient(app))
            client.post("/predict", json={"order": self.order, "profile": {
                "user_id": "t", "role": "汽轮机专工", "responsible_units": ["#1"]}}).raise_for_status()
            seen = []

            def joint(*args, **kwargs):
                seen.append(app.state.store.emergency_inbox()["y"]["recipient_ids"])
                raise RuntimeError("unavailable")

            async def initial(agent, trace, query):
                self.respond("primary", None, trace, query)

            stack.enter_context(patch("api.context.AppContext.agent_unavailable", return_value=None))
            stack.enter_context(patch.object(orch, "dispatch_prediction", return_value=self.prediction))
            stack.enter_context(patch.object(orch.MultiAgentDispatchOrchestrator, "_joint_review", joint))
            stack.enter_context(patch.object(agent_dispatch, "build_agent", return_value=object()))
            stack.enter_context(patch.object(agent_dispatch, "invoke_traced", initial))
            stack.enter_context(patch.object(agent_dispatch, "teardown"))
            run = client.post("/orders/y/multi-agent-review", json={"mode": "multi_tiered"}).raise_for_status().json()
            self.assertEqual(seen, [["t"]])
            self.assertEqual(run["delivery"]["new_ids"], [])
            self.assertEqual(run["orchestration"]["joint_status"], "error")
            self.assertEqual(app.state.store.pending_reviews("y")[0]["run_id"], run["run_id"])
            self.assertEqual(client.get("/dispatch/overview").json()["emergency_inbox"]["y"]["status"], "pending")


class MultiAgentOrchestratorTests(unittest.TestCase):
    ORDER = {
        "event_id": "red-01",
        "title": "#1机给水泵电机跳闸",
        "content": "#1机给水泵电机运行中跳闸，备用泵联启，保护已动作，值长要求立即处置。",
        "level": "普通",
        "defect_status": "present",
        "unit_no": "#1",
    }
    PRED = {
        "defect_review": {"status": "present"},
        "effective_level": "普通",
        "tags": [{"code": "FWP", "category": "device_type"}, {"code": "GENERATOR", "category": "device_type"}],
        "triage": {"needs_review": True, "needs_dispatch_review": True, "reasons": []},
    }

    def test_veto_runs_first_and_verified_emergency_applies_own_unit_rule(self):
        def script(kind, role, trace, query):
            if kind == "veto":
                trace.decision = {
                    "level": "紧急", "level_span": "保护已动作，值长要求立即处置", "veto_to_duty": True,
                    "reason": "保护动作且值长要求立即处置",
                    "evidence": [{"tool": "get_order", "fact": "保护已动作，值长要求立即处置"}],
                }
            elif kind == "specialist":
                if role == "汽轮机专工":
                    trace.decision = {
                        "devices": [{"code": "FWP", "span": "给水泵"}], "own_unit": "must", "other_units": "reference",
                        "own_unit_reason": "给水泵为核心设备",
                        "evidence": [{"tool": "get_order", "fact": "#1机给水泵电机运行中跳闸"}],
                    }
                else:  # electrical/boiler ignore the emergency -> code applies the rule
                    trace.decision = {"devices": [], "own_unit": "none", "other_units": "none",
                                      "evidence": [{"tool": "get_order", "fact": "给水泵"}]}

        run, queries = _run_scripted(_scripted_agent(), self.ORDER, self.PRED, USERS, script)

        self.assertEqual(queries[0][0], "veto")  # Stage 0 before specialists
        self.assertTrue(all('"confirmed_emergency": true' in q for k, _, q in queries if k == "specialist"))
        for kind, _, query in queries:
            if kind == "specialist":
                context = json.loads(query.split("已提供资料：", 1)[1])
                roster = context["role_members"].get("roster", [])
                self.assertEqual({(r["role"], r["user_id"]) for r in roster}, {(u["role"], u["user_id"]) for u in USERS})
        orch_info = run["orchestration"]
        self.assertEqual(orch_info["lane"], "red")
        self.assertFalse(orch_info["critic_triggered"])
        self.assertEqual(sorted(orch_info["emergency_applied_roles"]), ["电气专工", "锅炉专工"])
        self.assertTrue(run["suspected_emergency"]["flag"])
        self.assertEqual(run["suspected_emergency"]["status"], "pending")
        self.assertFalse(run["fast_path"]["triggered"])  # still awaits duty confirmation
        self.assertEqual([p["user_id"] for p in run["missed"]], ["t"])
        self.assertEqual(run["extra"], [])
        self.assertEqual(run["push_count"], 1)
        for confirmed, recipients in ((False, {"t"}), (True, {"t", "e", "b"})):
            decided = agent_dispatch.confirm_emergency(run, self.ORDER, USERS, confirmed=confirmed, reviewer="值长")
            self.assertEqual({p["user_id"] for p in decided["people"] if p["decision"] == "must"}, recipients)
        self.assertEqual(run["usage"]["calls"], 4)  # 1 veto + 3 specialists

    def test_zero_push_triggers_critic_and_specialist_evidence_uses_own_sources(self):
        order = dict(self.ORDER, content="#1机发电机运行中电流摆动，需检查。", title="#1机发电机电流摆动")

        def script(kind, role, trace, query):
            if kind == "veto":
                trace.decision = {"level": "普通", "veto_to_duty": False, "reason": "无紧急迹象",
                                  "evidence": [{"tool": "get_order", "fact": "电流摆动"}]}
            elif kind == "specialist":
                # Numeric fact taken from this role's own roster read (score 0.2 / 0.8).
                score = "0.8" if role == "锅炉专工" else "0.2"
                trace.decision = {"devices": [], "own_unit": "none", "other_units": "none",
                                  "evidence": [{"tool": "role_members", "fact": f"本岗位人员评分 {score}"}]}
            elif kind == "critic":
                trace.decision = {
                    "agreed": False,
                    "revisions": [{"role": "电气专工", "own_unit": "must", "other_units": "none",
                                   "evidence": [{"tool": "get_order", "fact": "发电机运行中电流摆动"}]}],
                    "questions": ["请核实电机电流摆动幅度。"],
                    "critique_summary": "电机电气异常应由电气专工接收。",
                }

        run, _ = _run_scripted(_scripted_agent("multi_full"), order, self.PRED, USERS, script)

        orch_info = run["orchestration"]
        self.assertTrue(orch_info["critic_triggered"])
        self.assertIn("漏推", orch_info["critic_reason"])
        self.assertEqual(orch_info["critic_revised_roles"], ["电气专工"])
        self.assertEqual(run["needs_human"], [])  # every role's evidence verified against its own trace
        self.assertEqual([p["user_id"] for p in run["missed"]], ["e"])
        self.assertEqual([p["user_id"] for p in run["extra"]], ["b"])
        self.assertIn("请核实电机电流摆动幅度。", run["questions"])
        self.assertEqual(orch_info["stage_usage"]["critic"]["input_tokens"], 100)
        self.assertEqual(orch_info["stage_usage"]["specialists"]["calls"], 3)
        self.assertEqual(orch_info["stage_usage"]["verifier"]["calls"], 1)
        self.assertEqual(orch_info["initial_decisions"]["电气专工"]["own_unit"], "none")

    def test_other_unit_reference_does_not_trigger_false_missed_push_critic(self):
        order = dict(self.ORDER, unit_no="#3", title="#3炉送风机动叶卡涩",
                     content="#3炉B送风机动叶卡涩，开度指令与反馈偏差大，已切至手动。")

        def script(kind, role, trace, query):
            if kind == "veto":
                trace.decision = {"level": "普通", "veto_to_duty": False, "reason": "已切手动",
                                  "evidence": [{"tool": "get_order", "fact": "已切至手动"}]}
            elif kind == "specialist":
                ref = "reference" if role == "锅炉专工" else "none"
                trace.decision = {"devices": [], "own_unit": "none", "other_units": ref,
                                  "evidence": [{"tool": "get_order", "fact": "#3炉B送风机动叶卡涩"}]}

        run, _ = _run_scripted(_scripted_agent("multi_full"), order, self.PRED, USERS, script)

        self.assertFalse(run["orchestration"]["critic_triggered"])
        pushed = sorted(p["user_id"] for p in run["people"] if p["decision"] in ("must", "reference"))
        self.assertEqual(pushed, ["b"])
        self.assertEqual(run["usage"]["calls"], 4)

    def test_api_green_lane_multi_agent_needs_no_llm(self):
        with TemporaryDirectory() as tmp:
            app = create_app(Path(tmp) / "t.sqlite3", llm_config=LLMConfig(), agent_engine="builtin")
            with TestClient(app) as client:
                client.post("/predict", json={
                    "order": {"event_id": "g-1", "title": "轴承复查正常", "content": "运行正常，无缺陷",
                              "level": None, "defect_status": "absent", "unit_no": "#1"},
                    "profile": {"user_id": "u1", "role": "汽轮机专工", "responsible_units": ["#1"]},
                }).raise_for_status()
                res = client.post("/orders/g-1/multi-agent-review", json={"mode": "multi_tiered"})
                self.assertEqual(res.status_code, 200, res.text)
                body = res.json()
                self.assertEqual(body["status"], "ok")
                self.assertEqual(body["orchestration"]["lane"], "green")
                self.assertEqual(body["push_count"], 0)
                res = client.post("/orders/g-1/multi-agent-review", json={"mode": "primary_verified"})
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual(res.json()["usage"]["calls"], 0)

    def test_primary_verified_keeps_valid_primary_and_checks_risk_independently(self):
        evidence = [{"tool": "get_order", "fact": "给水泵电机运行中跳闸"}]
        def script(kind, role, trace, query):
            if kind == "primary":
                trace.decision = {"urgency": {"level": "普通", "evidence": evidence},
                                  "roles": [{"role": u["role"], "own_unit": "must" if u["user_id"] == "t" else "none",
                                             "other_units": "none", "evidence": evidence} for u in USERS]}
            elif kind == "veto":
                trace.decision = {"level": "普通", "veto_to_duty": False, "evidence": evidence}
        run, queries = _run_scripted(_scripted_agent("primary_verified"), self.ORDER, self.PRED, USERS, script)
        self.assertCountEqual([kind for kind, _, _ in queries], ["primary", "veto"])
        self.assertEqual(run["push_count"], 1)
        self.assertEqual(run["usage"]["calls"], 2)
        self.assertFalse(run["orchestration"]["critic_triggered"])

    def test_primary_veto_conflict_asks_critic_without_releasing_emergency_recipients(self):
        evidence = [{"tool": "get_order", "fact": "给水泵电机运行中跳闸"}]
        def script(kind, role, trace, query):
            if kind == "primary":
                trace.decision = {"urgency": {"level": "普通", "evidence": evidence}, "roles": [
                    {"role": u["role"], "devices": [{"code": "FWP", "span": "给水泵"}],
                     "own_unit": "must" if u["user_id"] == "t" else "none",
                     "other_units": "none", "evidence": evidence} for u in USERS]}
            elif kind == "veto":
                trace.decision = {"level": "紧急", "level_span": "电机运行中跳闸", "veto_to_duty": True,
                                  "evidence": evidence}
            elif kind == "critic":
                trace.decision = {"agreed": False, "revisions": [
                    {"role": "汽轮机专工", "own_unit": "none", "evidence": evidence},
                    {"role": "电气专工", "own_unit": "must", "evidence": [{"tool": "get_order", "fact": "绕组已烧毁"}]}],
                    "questions": ["请核实受影响的设备。"]}
        run, queries = _run_scripted(_scripted_agent("primary_verified"), self.ORDER, self.PRED, USERS, script)
        self.assertCountEqual([kind for kind, _, _ in queries], ["primary", "veto", "critic"])
        info = run["orchestration"]
        self.assertEqual(info["stage_usage"]["primary"]["calls"], 1)
        self.assertEqual(sum(u["calls"] for u in info["stage_usage"].values()), run["usage"]["calls"])
        self.assertFalse(info["primary_pending"])
        self.assertEqual(info["critic_questions"], ["请核实受影响的设备。"])
        self.assertEqual(run["orchestration"]["critic_revised_roles"], [])
        self.assertEqual(run["push_count"], 1)
        self.assertEqual(set(run["suspected_emergency"]["would_notify"]), {"e", "b", "t"})
        self.assertIn("请核实受影响的设备。", run["questions"])

    def test_model_cannot_make_emergency_awareness_actionable_before_duty_confirmation(self):
        ev = [{"tool": "get_order", "fact": "给水泵电机运行中跳闸"}]
        def script(kind, role, trace, query):
            if kind == "veto":
                trace.decision = {"level": "紧急", "level_span": "电机运行中跳闸", "evidence": ev}
            elif kind == "specialist":
                trace.decision = {"own_unit": "must", "other_units": "none", "evidence": ev,
                                  "devices": [{"code": "FWP", "span": "给水泵"}],
                                  "own_unit_reason": "本专业核心设备" if role != "电气专工" else "紧急事件全员知晓"}
        run, _ = _run_scripted(_scripted_agent("multi_full"), self.ORDER, self.PRED, USERS, script)
        self.assertEqual({p["user_id"] for p in run["people"] if p["decision"] == "must"}, {"t", "b"})
        self.assertTrue(next(p for p in run["people"] if p["user_id"] == "e")["pending_emergency"])
        denied = agent_dispatch.confirm_emergency(run, self.ORDER, USERS, confirmed=False, reviewer="值班员")
        self.assertNotEqual(next(p for p in denied["people"] if p["user_id"] == "e")["decision"], "must")

    def test_critic_can_restore_an_independent_device_duty_while_emergency_is_pending(self):
        ev = [{"tool": "get_order", "fact": "给水泵电机运行中跳闸"}]
        def script(kind, role, trace, query):
            if kind == "veto":
                trace.decision = {"level": "紧急", "level_span": "电机运行中跳闸", "evidence": ev}
            elif kind == "primary":
                trace.decision = {"urgency": {"level": "普通", "evidence": ev}, "roles": [
                    {"role": u["role"], "own_unit": "none", "other_units": "none", "evidence": ev} for u in USERS]}
            elif kind == "critic":
                trace.decision = {"agreed": False, "revisions": [
                    {"role": "汽轮机专工", "own_unit": "must", "evidence": ev,
                     "devices": [{"code": "FWP", "span": "给水泵"}]}]}
        run, _ = _run_scripted(_scripted_agent("primary_verified"), self.ORDER, self.PRED, USERS, script)
        self.assertEqual([p["user_id"] for p in run["people"] if p["decision"] == "must"], ["t"])
        self.assertTrue(run["suspected_emergency"]["flag"])

    def test_rejecting_legacy_overlay_does_not_reuse_a_policy_injected_must(self):
        legacy = {"level": "普通", "suspected_emergency": {"status": "pending"},
                  "roles": {"电气专工": {"result": {"decisions": {
                      "own_unit": {"decision": "must", "by_emergency": True}, "other_units": {"decision": "none"}}}}},
                  "requires_human": True}
        out = agent_dispatch.confirm_emergency(legacy, self.ORDER, [USERS[1]], confirmed=False, reviewer="值班员")
        self.assertEqual(out["push_count"], 0)
        self.assertEqual(len(out["needs_human"]), 1)
        self.assertEqual(legacy["roles"]["电气专工"]["result"]["decisions"]["own_unit"]["decision"], "must")

    def test_only_represented_scopes_count_and_unverified_votes_cannot_suppress_critic(self):
        users = [USERS[0], dict(USERS[1], responsible_units=["#2"])]
        def script(kind, role, trace, query):
            if kind == "veto":
                trace.decision = {"level": "普通", "evidence": [{"tool": "get_order", "fact": "电机运行中跳闸"}]}
            elif kind == "specialist":
                evidence = [{"tool": "recent_unit_orders", "fact": "未读历史"}] if role == "汽轮机专工" else [
                    {"tool": "get_order", "fact": "电机运行中跳闸"}]
                trace.decision = {"own_unit": "must", "other_units": "none", "evidence": evidence}
            elif kind == "critic":
                trace.decision = {"agreed": False, "revisions": [
                    {"role": "汽轮机专工", "own_unit": "must", "evidence": [{"tool": "get_order", "fact": "给水泵电机运行中跳闸"}]}]}
        run, _ = _run_scripted(_scripted_agent("multi_full"), self.ORDER, self.PRED, users, script)
        self.assertTrue(run["orchestration"]["critic_triggered"])
        self.assertEqual(run["orchestration"]["critic_revised_roles"], ["汽轮机专工"])
        self.assertEqual(run["push_count"], 1)


if __name__ == "__main__":
    unittest.main()
