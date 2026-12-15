"""Regression cases for an order-level review covering every rostered role."""
import asyncio
from contextlib import ExitStack
from copy import deepcopy
import unittest
from unittest.mock import patch

from core import agent_dispatch as dispatch


ORDER = {"event_id": "o", "title": "轴振异常", "content": "汽轮机轴振升高", "level": "普通", "unit_no": "#1"}
USERS = [
    {"user_id": "t", "role": "汽轮机专工", "responsible_units": ["#1"], "current_score": 0.2, "currently_pushed": False},
    {"user_id": "b", "role": "锅炉专工", "responsible_units": ["#1"], "current_score": 0.8, "currently_pushed": True},
]
SOURCE = [{"tool": "get_order", "fact": "汽轮机轴振升高"}]
TURBINE = {"role": "汽轮机专工", "own_unit": "must", "other_units": "reference", "evidence": SOURCE}
BOILER = {"role": "锅炉专工", "own_unit": "none", "other_units": "none", "evidence": SOURCE}
RISK = {"level": "普通", "reason": "轴振升高", "evidence": SOURCE}


class OrderReviewTests(unittest.TestCase):
    def review(self, decisions, *, risk=RISK, questions=None, prediction=None, order=ORDER):
        # Replace the external SDK/model boundary. Tool reads, submitted decisions, validation,
        # urgency handling and person-level aggregation below run through the production entry.
        agent = object.__new__(dispatch.RoleDispatchAgent)
        agent.cfg, agent.model = object(), "scripted"
        submitted = {"roles": deepcopy(decisions), "urgency": deepcopy(risk), "questions": questions or []}

        def bind(specs, box, trace, submit, labels):
            return (box, {spec["name"] for spec in specs})

        async def investigate(tools, trace, query):
            box, tool_names = tools
            for name in ("get_order", "get_push_policy", "role_members"):
                if name in tool_names:
                    data, _ = box.run(name, {})
                    trace.used.add(name)
                    trace.outputs[name] = str(data)
                    trace.steps.append({"tool": name})
                    trace.calls += 1
                else:
                    self.assertIn(f'"{name}"', query)
                    self.assertIn(name, trace.used)
            trace.decision = submitted

        with ExitStack() as stack:
            for name, replacement in (("wrap_tools", bind), ("build_agent", lambda cfg, uid, prompt, tools: tools),
                                      ("invoke_traced", investigate), ("_run_coro", asyncio.run)):
                stack.enter_context(patch.object(dispatch, name, replacement))
            return agent.run(order, prediction, USERS, lambda k: [], lambda ids: [])

    def test_one_audit_checks_a_rejected_candidate_and_a_selected_candidate(self):
        run = self.review([TURBINE, BOILER])
        self.assertEqual([p["user_id"] for p in run["missed"]], ["t"])
        self.assertEqual([p["user_id"] for p in run["extra"]], ["b"])
        self.assertEqual(run["tool_calls"], 0)
        self.assertEqual([s["tool"] for s in run["steps"]], ["get_order", "get_push_policy", "role_members"])
        self.assertFalse(run["requires_human"])

    def test_omitted_duplicate_and_unsupported_role_decisions_require_a_person(self):
        invalid = dict(TURBINE, evidence=[{"tool": "search_similar", "fact": "没有查过"}])
        foreign = dict(BOILER, role="未在册")
        for decisions in ([BOILER, foreign], [TURBINE, TURBINE, BOILER], [invalid, BOILER]):
            with self.subTest(decisions=decisions):
                run = self.review(decisions)
                self.assertEqual([p["user_id"] for p in run["needs_human"]], ["t"])
                self.assertEqual(run["missed"], [])
                self.assertNotIn("未在册", run["roles"])

    def test_follow_up_question_keeps_valid_recipient_decisions(self):
        question = "请在检修时核实轴振测点的具体型号。"
        run = self.review([TURBINE, BOILER], questions=[question])
        self.assertEqual(run["questions"], [question])
        self.assertEqual({p["user_id"]: p["decision"] for p in run["people"]}, {"t": "must", "b": "none"})
        self.assertEqual(run["needs_human"], [])
        self.assertFalse(run["requires_human"])

    def test_missing_unit_priority_or_unconfirmed_defect_hold_all_recipients(self):
        for order, prediction in (
            (ORDER, {"defect_review": {"status": "unknown"}, "effective_level": None}),
            (dict(ORDER, unit_no=None), None),
            (dict(ORDER, level=None), None),
        ):
            with self.subTest(order=order, prediction=prediction):
                run = self.review([TURBINE, BOILER], order=order, prediction=prediction)
                self.assertEqual({p["user_id"] for p in run["needs_human"]}, {"t", "b"})
                self.assertTrue(run["questions"])
                self.assertEqual(run["push_count"], 0)

    def test_follow_up_blocks_only_the_named_role_and_scope(self):
        uncertain = dict(TURBINE, own_unit="needs_human", own_unit_reason="需确认是轴振异常还是仪表故障")
        run = self.review([uncertain, BOILER], questions=["需要查清轴振测点。"])
        self.assertEqual([p["user_id"] for p in run["needs_human"]], ["t"])
        self.assertEqual([p["user_id"] for p in run["extra"]], ["b"])
        decision = run["roles"]["汽轮机专工"]["result"]["decisions"]
        self.assertEqual(decision["own_unit"]["reason"], uncertain["own_unit_reason"])
        self.assertEqual(decision["other_units"]["decision"], "reference")

    def test_incomplete_risk_review_can_keep_a_known_grade_and_valid_roles(self):
        run = self.review([TURBINE, BOILER], risk={})
        self.assertEqual(run["urgency"]["status"], "incomplete")
        self.assertEqual(run["level"], "普通")
        self.assertEqual(run["push_count"], 1)
        self.assertEqual(run["needs_human"], [])

    def test_unrepresented_scope_does_not_hold_the_order(self):
        run = self.review([dict(TURBINE, other_units="needs_human"), BOILER])
        self.assertEqual(run["needs_human"], [])
        self.assertFalse(run["requires_human"])

    def test_reference_does_not_push_to_a_local_recipient(self):
        run = self.review([TURBINE, dict(BOILER, own_unit="reference")])
        self.assertEqual({p["user_id"]: p["decision"] for p in run["people"]}, {"t": "must", "b": None})
        self.assertEqual([p["user_id"] for p in run["needs_human"]], ["b"])

    def test_other_unit_cannot_be_mandatory_under_local_role_policy(self):
        run = self.review([dict(TURBINE, other_units="must"), BOILER])
        decisions = run["roles"]["汽轮机专工"]["result"]["decisions"]
        self.assertEqual(decisions["own_unit"]["decision"], "must")
        self.assertIsNone(decisions["other_units"]["decision"])
        self.assertFalse(run["requires_human"])

    def test_confirmed_urgent_rule_survives_a_question_and_missing_role_decisions(self):
        run = self.review([], questions=["需要核实设备"], prediction={"effective_level": "紧急"})
        self.assertEqual(set(run["fast_path"]["people"]), {"t", "b"})
        self.assertEqual(run["push_count"], 2)

    def test_risk_raised_only_in_review_needs_confirmation(self):
        run = self.review([TURBINE, BOILER], risk=dict(RISK, level="紧急", level_span="轴振升高"))
        self.assertEqual(run["urgency"]["level"], "紧急")
        self.assertEqual(run["level"], "普通")
        self.assertTrue(run["suspected_emergency"]["flag"])
        self.assertFalse(run["fast_path"]["triggered"])

    def test_single_review_cannot_dispatch_an_emergency_only_recipient(self):
        turbine = dict(TURBINE, devices=[{"code": "TURBINE", "span": "汽轮机"}])
        boiler = dict(BOILER, own_unit="must", own_unit_reason="本机组紧急须知晓",
                      devices=[{"code": "TURBINE", "span": "汽轮机"}])
        run = self.review([turbine, boiler], risk=dict(RISK, level="紧急", level_span="轴振升高"))
        self.assertEqual([p["user_id"] for p in run["people"] if p["decision"] == "must"], ["t"])
        self.assertIn("b", run["suspected_emergency"]["would_notify"])

    def test_rejecting_suspected_emergency_keeps_existing_roles_and_advisory_questions(self):
        question = "继续核对轴振测点的型号。"
        run = self.review([TURBINE, BOILER], risk=dict(RISK, level="紧急", level_span="轴振升高"),
                          questions=[question])
        result = dispatch.confirm_emergency(run, ORDER, USERS, confirmed=False, reviewer="值班员")
        self.assertEqual(result["suspected_emergency"]["status"], "rejected")
        self.assertEqual(result["questions"], [question])
        self.assertEqual({p["user_id"]: p["decision"] for p in result["people"]}, {"t": "must", "b": "none"})
        self.assertFalse(result["requires_human"])

    def test_stored_observations_are_visible_to_the_reviewer(self):
        observations = [{"device": "汽轮机", "component": "轴瓦", "symptom": "轴振升高"}]
        for order, prediction in [(dict(ORDER, observations=observations), {}),
                                  (ORDER, {"observations": observations}),
                                  (ORDER, {"analysis": {"observations": observations}})]:
            with self.subTest(order=order, prediction=prediction):
                self.assertEqual(dispatch.order_view(order, prediction)[0].get("observations"), observations)
