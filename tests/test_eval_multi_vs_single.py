"""Holdout scores distinguish an actionable audit decision from waiting for duty staff."""
import unittest
from unittest.mock import patch

from scripts import eval_multi_vs_single as bench


class BenchmarkTests(unittest.TestCase):
    def test_stage_usage_and_pending_before_verifier_are_exported_for_paired_replay(self):
        row = self.score({"people": [], "level": "普通", "status": "ok", "requires_human": True,
                          "usage": {"calls": 2, "input_tokens": 91, "output_tokens": 20, "cache_hit_tokens": 36},
                          "orchestration": {"primary_pending": False, "stage_usage": {"critic": {"calls": 1}},
                                            "critic_questions": ["补充资料？"]}})["per_order"][0]
        self.assertEqual(row["level"], "普通")
        self.assertTrue(row["requires_human"])
        self.assertEqual(row["usage"]["cache_hit_tokens"], 36)
        self.assertFalse(row["primary_pending"])
        self.assertEqual(row["stage_usage"]["critic"]["calls"], 1)
        self.assertEqual(row["critic_questions"], ["补充资料？"])

    def test_offline_route_audit_distinguishes_underreporting_and_filed_emergencies(self):
        cases = [{"event_id": str(i), "title": "发电机冒烟", "content": "运行中冒烟", "unit_no": "#1",
                  "level": level, "true_level": "紧急", "true_devices": ["GENERATOR"]}
                 for i, level in enumerate(("紧急", "普通"))]
        items = bench.prepare_inputs(cases, profiles=bench.evaluation_profiles(True))
        result = bench.route_audit(items)
        self.assertEqual(result["lanes"], {"red": 2})
        self.assertEqual(result["underreported_ids"], ["1"])
        self.assertEqual(result["underreported_outside_red"], [])
        self.assertEqual(len(items[0]["users"]), 5)
        self.assertNotIn("true_level", items[0]["order"])

    def test_counterfactual_duty_review_recalculates_from_roles_instead_of_assuming_all_pending_match(self):
        profile = bench.PROFILES[0]
        run = {"status": "partial", "level": "普通", "people": [{"user_id": profile["user_id"], "decision": None}],
               "roles": {profile["role"]: {"result": {"decisions": {"own_unit": {"decision": "none"}}}}},
               "suspected_emergency": {"flag": True, "status": "pending", "would_notify": [profile["user_id"]]}}
        case = {"event_id": "x", "unit_no": "#1", "title": "汽轮机", "content": "异常", "level": "普通",
                "true_devices": ["TURBINE"]}
        item = {"order": bench.case_to_order(case), "users": [dict(profile, current_score=0.4, currently_pushed=False)],
                "prediction": {}, "case": case}
        with patch.object(bench.OrderReviewAgent, "run", return_value=run):
            result = bench.evaluate_mode("single", [item], type("Config", (), {"model": "offline"})(), 1, profiles=[profile])
        self.assertEqual(result["pending_expected"], 1)
        self.assertEqual(result["simulated_duty_agree"], 0)
        self.assertEqual(result["per_order"][0]["roles"][profile["role"]]["simulated_decision"], "none")

    def test_extended_benchmark_separates_thermal_and_generator_roles(self):
        profiles = bench.evaluation_profiles(True)
        self.assertEqual({p["role"] for p in profiles}, {"汽轮机专工", "锅炉专工", "电气专工", "发电机专工", "热控专工"})
        item = {"case": {"event_id": "h", "unit_no": "#1", "level": "普通", "true_devices": ["INSTRUMENT"]},
                "order": {}, "users": [], "prediction": {}}
        with patch.object(bench.OrderReviewAgent, "run", return_value={"people": []}):
            result = bench.evaluate_mode("single", [item], type("Config", (), {"model": "offline"})(), 1, profiles=profiles)
        self.assertEqual(result["role_total"], 5)
        self.assertTrue(result["per_order"][0]["roles"]["热控专工"]["expected_push"])

    def test_remove_only_synthetic_prefix_and_keep_actual_drill_text(self):
        case = {"title": "【模拟】演练", "content": "本条为虚构演示工单。现场演练，模拟停机。", "true_devices": []}
        order = bench.case_to_order(case, strip_demo=True)
        self.assertEqual((order["title"], order["content"]), ("演练", "现场演练，模拟停机。"))
        self.assertNotIn("true_devices", order)
        self.assertEqual(bench.case_to_order(case)["title"], "【模拟】演练")

    def score(self, report, true_level="紧急"):
        case = {"event_id": "H", "unit_no": "#1", "title": "给水泵异常", "content": "需检查",
                "level": "普通", "true_level": true_level, "true_devices": ["FWP"]}
        item = {"case": case, "order": bench.case_to_order(case), "prediction": {}, "users": []}
        with patch.object(bench.OrderReviewAgent, "run", return_value=report):
            return bench.evaluate_mode("single", [item], type("Config", (), {"model": "offline"})(), workers=1)

    def test_pending_candidates_are_separate_from_final_pushes_and_misses(self):
        turbine, electric, boiler = [p["user_id"] for p in bench.PROFILES]
        run = {"status": "ok", "people": [{"user_id": turbine, "decision": "must"},
                                          {"user_id": electric, "decision": None},
                                          {"user_id": boiler, "decision": "none"}],
               "needs_human": [{"user_id": electric}],
               "suspected_emergency": {"status": "pending", "flag": True, "would_notify": [turbine, electric, boiler]}}
        score = self.score(run)
        self.assertEqual((score["role_agree"], score["pending_expected"], score["missed_push"], score["needs_human"]),
                         (1, 2, 0, 0))
        self.assertEqual(score["per_order"][0]["roles"]["电气专工"]["verdict"], "pending_emergency")
        self.assertEqual((score["immediate_true_push"], score["expected_push_total"]), (1, 3))

    def test_absent_recipients_are_unresolved_even_on_a_negative_reference(self):
        score = self.score({"status": "error", "error": "offline"})
        self.assertEqual((score["role_agree"], score["missed_push"], score["needs_human"]), (0, 0, 3))

    def test_duty_alert_is_scored_once_per_order_independently_of_recipients(self):
        people = [{"user_id": p["user_id"], "decision": "must"} for p in bench.PROFILES]
        for level, flag, expected in (("紧急", False, (1, 0, 0)), ("紧急", True, (1, 1, 0)),
                                      ("高", True, (0, 0, 1))):
            with self.subTest(level=level, flag=flag):
                report = {"status": "ok", "people": people, "suspected_emergency": {
                    "flag": flag, "status": "pending" if flag else None,
                    "would_notify": [p["user_id"] for p in people] if flag else []}}
                run = self.score(report, true_level=level)
                self.assertEqual(tuple(run.get(k) for k in ("emergency_orders", "emergencies_flagged", "non_emergencies_flagged")),
                                 expected)
                self.assertEqual(run["pending_expected"] + run["pending_unexpected"], 0)

    def test_preserves_defect_status_in_model_input_and_excludes_answer_key(self):
        order = bench.case_to_order({"event_id": "normal", "defect_status": "absent", "true_level": "紧急"})
        self.assertEqual(order, {"event_id": "normal", "defect_status": "absent"})

    def test_repeated_accuracy_rounds_only_after_averaging_the_counts(self):
        run = self.score({"status": "ok", "people": []})
        rounds = [dict(run, role_total=72, role_agree=correct, role_accuracy=shown)
                  for correct, shown in ((57, 0.7917), (53, 0.7361), (57, 0.7917))]
        aggregate = bench.summarize_runs("primary_verified", rounds)
        self.assertEqual(aggregate["role_accuracy"], {"mean": 0.7731, "min": 0.7361, "max": 0.7917})
