"""Paired comparisons must use the same decisions, scopes and model traces."""
from copy import deepcopy
import unittest

from scripts import dispatch_ablation as experiment


def sample():
    return {"event_id": "test", "expected_emergency": True, "suspected_emergency": True,
            "level": "普通", "primary_pending": False,
            "roles": {"电气专工": {"decision": "must", "expected_push": True, "verdict": "ok",
                                "simulated_decision": "must"}},
            "initial_decisions": {"电气专工": {"own_unit": "none", "other_units": "none"}},
            "critic_triggered": True, "critic_questions": ["为何？"],
            "critic_revisions": [{"role": "电气专工", "scope": "own_unit", "after": "must"}],
            "tokens": 600, "calls": 6, "stage_usage": {
                "primary": {"input_tokens": 200, "output_tokens": 100, "calls": 3},
                "verifier": {"input_tokens": 50, "output_tokens": 50, "calls": 1},
                "critic": {"input_tokens": 120, "output_tokens": 80, "calls": 2}}}


class PairedTests(unittest.TestCase):
    def test_failed_review_requires_a_reconstructable_manual_fallback(self):
        row = sample()
        row.update(status="partial", error="connection", requires_human=True)
        row["roles"] = {p["role"]: dict(row["roles"]["电气专工"]) for p in experiment.bench.PROFILES}
        row["initial_decisions"] = {p["role"]: {"own_unit": "must"} for p in experiment.bench.PROFILES}
        self.assertEqual(experiment.checked_complete(row, "#1")["error"], "connection")
        for change in ({"status": "error"}, {"requires_human": False}, {"initial_decisions": None},
                       {"stage_usage": {}}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "Model error"):
                experiment.checked_complete(dict(row, **change), "#1")

    def test_matched_exclusion_keeps_other_rounds_and_matches_by_id(self):
        rows = [dict(sample(), event_id=e) for e in ("b", "a", "a", "b")]
        rows[2]["roles"]["电气专工"]["decision"] = None
        rows[2]["roles"]["电气专工"]["verdict"] = "needs_human"
        result = experiment.matched_subset(rows, 2, {(2, "a")})
        self.assertEqual((result["orders"], result["correct"]), (3, 3))

    def test_only_undecided_roles_count_as_other_manual_work(self):
        row = sample()
        self.assertIsNone(experiment.manual_issues([row]))
        row["role_issues"] = {"电气专工": "证据不足"}
        self.assertEqual(experiment.manual_issues([row]), {})
        row["roles"]["电气专工"].update(decision=None, verdict="needs_human")
        other = deepcopy(row)
        other["role_issues"] = {}
        self.assertEqual(experiment.manual_issues([row, other]), {"证据不足": 1, "未记录岗位原因": 1})

    def test_missing_stage_cost_cannot_be_charged_as_a_free_critic(self):
        row = sample()
        row["stage_usage"].pop("critic")
        self.assertIsNone(experiment.replay(row, "#1", "no_critic")["tokens"])

    def test_quoted_price_only_charges_non_cached_input_once(self):
        items = [{"input_tokens": 1000000, "output_tokens": 100000, "cache_hit_tokens": 500000, "calls": 3}]
        cost = experiment.usage_summary(items)
        self.assertEqual(cost["off_peak_cny"], 0.91)
        self.assertEqual(cost["tokens"], 1100000)
        self.assertIsNone(experiment.usage_summary([{}]))
        with self.assertRaises(ValueError):
            experiment.usage_summary([{**items[0], "cache_hit_tokens": 1100000}])

    def test_rerun_disagreement_is_counted_once_per_event_and_role(self):
        rows = [sample() for _ in range(3)]
        rows[1]["roles"]["电气专工"]["decision"] = None
        rows[1]["roles"]["电气专工"]["verdict"] = "pending_emergency"
        rows[2]["suspected_emergency"] = False
        self.assertEqual(experiment.stability(rows), {"unstable_alerts": ["test"], "unstable_roles": 1,
                                                      "unique_orders": 1, "unique_roles": 1})

    def test_routing_substitution_preserves_identical_red_model_draws(self):
        single = [dict(sample(), event_id=e, lane="single", tokens=30) for e in ("a","b","c")]
        full = [dict(sample(), event_id=e, lane="red", tokens=90) for e in ("b","c","a")]
        tiered = [dict(sample(), event_id=e, lane=lane, tokens=n)
                  for e, lane, n in (("a","red",99), ("b","yellow",35), ("c","green",0))]
        combined = experiment.routed_replay(single, full, tiered)
        self.assertEqual({r["event_id"]: r["tokens"] for r in combined}, {"a":90,"b":30,"c":0})

    def test_paired_difference_resamples_whole_events_and_reports_percentage_points(self):
        before = {"a": {"judgments": 9, "correct": 0}, "b": {"judgments": 9, "correct": 9}}
        after = {"b": {"judgments": 9, "correct": 0}, "a": {"judgments": 9, "correct": 9}}
        self.assertEqual(experiment.paired_interval(before, after, "correct"),
                         {"delta_pp": 0, "p025": -100, "p975": 100, "wins": 1, "ties": 0, "losses": 1})

    def test_missing_stage_cost_is_not_silently_counted_as_zero(self):
        row = sample()
        row["stage_usage"]["primary"]["calls"] = 0
        row["roles"] = {p["role"]: row["roles"]["电气专工"] for p in experiment.bench.PROFILES}
        with self.assertRaisesRegex(ValueError, "token accounting"):
            experiment.checked_complete(row, "#1")

    def test_observed_decision_must_match_accepted_edits(self):
        row = sample()
        row["roles"] = {p["role"]: row["roles"]["电气专工"] for p in experiment.bench.PROFILES}
        row["critic_revisions"] = []
        with self.assertRaisesRegex(ValueError, "Cannot reconstruct"):
            experiment.checked_complete(row, "#1")

    def test_no_critic_keeps_pending_and_recalculates_the_duty_decision(self):
        row = sample()
        original = deepcopy(row)
        got = experiment.replay(row, "#1", "no_critic")
        self.assertEqual(got["roles"]["电气专工"], {"decision": None, "expected_push": True,
                         "verdict": "pending_emergency", "simulated_decision": "must"})
        self.assertEqual((got["tokens"], got["calls"]), (400, 4))
        self.assertEqual(row, original)

    def test_primary_alone_does_not_inherit_the_verifier_alert(self):
        got = experiment.replay(sample(), "#1", "primary_alone")
        self.assertEqual(got["roles"]["电气专工"]["verdict"], "missed")
        self.assertEqual(got["roles"]["电气专工"]["simulated_decision"], "none")
        self.assertFalse(got["suspected_emergency"])
        self.assertEqual(got["tokens"], 300)

    def test_other_unit_is_not_covered_by_a_local_emergency(self):
        row = sample()
        row["initial_decisions"]["电气专工"]["other_units"] = "reference"
        got = experiment.replay(row, "#2", "no_critic")
        self.assertEqual(got["roles"]["电气专工"]["decision"], "reference")
        self.assertEqual(got["roles"]["电气专工"]["simulated_decision"], "reference")

    def test_uncertain_role_stays_uncertain_when_duty_rejects_an_alert(self):
        row = sample()
        row["expected_emergency"] = False
        row["initial_decisions"]["电气专工"]["own_unit"] = None
        got = experiment.replay(row, "#1", "no_critic")
        self.assertIsNone(got["roles"]["电气专工"]["simulated_decision"])
        stats = experiment.metrics([got])
        self.assertEqual(stats["simulated_human"], 1)
        self.assertEqual(stats["simulated_correct"], 0)

    def test_old_traces_cannot_support_claims_about_cost_or_primary_alerts(self):
        row = sample()
        del row["stage_usage"], row["primary_pending"]
        self.assertIsNone(experiment.replay(row, "#1", "no_critic")["tokens"])
        with self.assertRaises(ValueError):
            experiment.replay(row, "#1", "primary_alone")

    def test_complete_replay_applies_critic_to_the_right_scope_only(self):
        row = sample()
        got = experiment.replay(row, "#1", "complete")
        self.assertEqual(got["roles"], row["roles"])
        self.assertEqual(experiment.replay(row, "#2", "complete")["roles"]["电气专工"]["verdict"], "missed")

    def test_incomplete_checkpoint_is_not_reported_as_a_full_experiment(self):
        with self.assertRaises(ValueError):
            experiment.analyze({"results": {}, "repeats": 3, "cases": 24}, {})
