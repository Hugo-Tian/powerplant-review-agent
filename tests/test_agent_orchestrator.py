"""Unit tests for the Tiered Multi-Agent Collaboration Orchestrator."""
import asyncio
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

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


class MultiAgentOrchestratorTests(unittest.TestCase):
    def test_red_lane_parallel_specialists_veto_and_critic_revision(self):
        order = {
            "event_id": "red-01",
            "title": "#1机给水泵电机跳闸",
            "content": "#1机给水泵电机运行中跳闸，备用泵联启，保护已动作，值长要求立即处置。",
            "level": "普通",
            "defect_status": "present",
            "unit_no": "#1",
        }
        pred = {
            "defect_review": {"status": "present"},
            "effective_level": "普通",
            "tags": [{"code": "FWP", "category": "device_type"}, {"code": "GENERATOR", "category": "device_type"}],
            "triage": {"needs_review": True, "needs_dispatch_review": True, "reasons": []},
        }

        agent = object.__new__(orch.MultiAgentDispatchOrchestrator)
        agent.cfg = type("Cfg", (), {"model": "scripted"})()
        agent.model = "scripted"
        agent.mode = "multi_tiered"

        def fake_wrap(specs, box, trace, submit, labels):
            return (trace, submit["name"])

        async def fake_invoke(built, trace, query):
            _, submit_name = built
            trace.usage["calls"] += 1
            trace.usage["input_tokens"] += 100
            trace.usage["output_tokens"] += 40
            if submit_name == "submit_specialist_decision":
                if "汽轮机专工" in query:
                    trace.decision = {
                        "devices": [{"code": "FWP", "span": "给水泵"}],
                        "own_unit": "must", "other_units": "reference",
                        "own_unit_reason": "给水泵为核心设备",
                        "evidence": [{"tool": "get_order", "fact": "#1机给水泵电机运行中跳闸"}],
                    }
                else:
                    # Electrical specialist initially misses it -> critic will catch and revise!
                    trace.decision = {
                        "devices": [],
                        "own_unit": "none", "other_units": "none",
                        "own_unit_reason": "非本专业",
                        "evidence": [{"tool": "get_order", "fact": "给水泵"}],
                    }
            elif submit_name == "submit_safety_veto":
                trace.decision = {
                    "level": "紧急",
                    "level_span": "保护已动作，值长要求立即处置",
                    "veto_to_duty": True,
                    "reason": "保护动作且值长要求立即处置",
                    "evidence": [{"tool": "get_order", "fact": "保护已动作，值长要求立即处置"}],
                }
            elif submit_name == "submit_critic_review":
                trace.decision = {
                    "agreed": False,
                    "revisions": [{
                        "role": "电气专工",
                        "own_unit": "must",
                        "other_units": "none",
                        "own_unit_reason": "电机跳闸且保护动作，电气专工须同步接收",
                        "evidence": [{"tool": "get_order", "fact": "给水泵电机运行中跳闸"}],
                    }],
                    "questions": ["请核实保护动作具体定值及电机绝缘情况。"],
                    "critique_summary": "修正电气专工漏推，并触发值班紧急确认。",
                }

        with ExitStack() as stack:
            stack.enter_context(patch.object(orch, "wrap_tools", fake_wrap))
            stack.enter_context(patch.object(orch, "build_agent", lambda cfg, uid, prompt, tools: tools))
            stack.enter_context(patch.object(orch, "invoke_traced", fake_invoke))
            stack.enter_context(patch.object(orch, "teardown", lambda agents: None))
            stack.enter_context(patch.object(orch, "_run_coro", asyncio.run))
            run = agent.run(order, pred, USERS, lambda k: [], lambda ids: [])

        self.assertEqual(run["orchestration"]["lane"], "red")
        self.assertTrue(run["orchestration"]["critic_triggered"])
        self.assertIn("safety_veto", run["orchestration"]["agents_invoked"])
        self.assertIn("critic", run["orchestration"]["agents_invoked"])
        self.assertTrue(run["suspected_emergency"]["flag"])
        self.assertEqual(run["suspected_emergency"]["status"], "pending")
        # Both turbine (t) and electrical (e) were missed vs current_score=0.2 -> now caught!
        self.assertEqual(sorted(p["user_id"] for p in run["missed"]), ["e", "t"])
        self.assertEqual(run["usage"]["calls"], 5)  # 3 specialists + 1 veto + 1 critic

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


if __name__ == "__main__":
    unittest.main()
