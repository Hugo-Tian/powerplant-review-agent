"""Exercise both the offline Skill and the production review decision."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

from core.agent import unverified_numbers, validate_conclusion

SKILL = Path(__file__).resolve().parents[1] / "ecosystem/evidencecheck"


class EvidenceChecks(unittest.TestCase):
    def test_other_values_are_not_evidence(self):
        for claim, output in [("3", "13"), ("3", "-3"), ("3", "3.2"), ("3", "3%"),
                              ("12", "1,200"), ("55", "0.55"), ("5", "5e2")]:
            with self.subTest(claim=claim, output=output):
                self.assertEqual(unverified_numbers(claim, output), [claim])

    def test_decimal_rounding_and_signs(self):
        self.assertEqual(unverified_numbers("差值 -2.68，数量 1200，占比 3.1%", "-2.675 1,200 3.12%"), [])

    def test_unused_output_is_not_a_source(self):
        result = validate_conclusion(
            {"recommendation": "push", "evidence": [{"tool": "orders", "fact": "共3条"}]},
            {"orders"}, 0.9, {"orders": "13", "unused": "3"})
        self.assertEqual(result["recommendation"], "needs_human")
        self.assertEqual(result["evidence"][0]["unverified"], ["3"])

    def test_malformed_evidence_is_dropped(self):
        for item in [{"tool": ["orders"], "fact": "3"}, {"tool": "orders", "fact": None}]:
            with self.subTest(item=item):
                result = validate_conclusion({"recommendation": "push", "evidence": [item]},
                                             {"orders"}, 0.7, {"orders": "3"})
                self.assertEqual(result["recommendation"], "needs_human")

    def test_non_list_evidence_falls_back_to_manual_review(self):
        result = validate_conclusion({"recommendation": "push", "evidence": True},
                                     {"orders"}, 0.7, {"orders": "3"})
        self.assertEqual(result["recommendation"], "needs_human")

    def run_skill(self, payload, expected):
        proc = subprocess.run([sys.executable, "-I", str(SKILL / "scripts/verify.py")],
                              input=json.dumps(payload).encode(), capture_output=True)
        self.assertEqual(proc.returncode, expected, proc.stderr.decode(errors="replace"))
        return json.loads(proc.stdout)

    def test_strict_mode_binds_to_one_invocation_and_checks_quotes(self):
        payload = {"outputs": {"lookup:1": "库存 13 件", "lookup:2": "库存 3 件"},
                   "evidence": [{"tool": "lookup:1", "fact": "库存 3 件"},
                                {"tool": "lookup:2", "fact": "库存 3 件", "quote": "已售罄"},
                                {"tool": "never", "fact": "库存 13 件"},
                                {"tool": "lookup:1", "fact": "0.5"},
                                {"tool": "lookup:2", "fact": "库存 3 件", "quote": "3 件"}]}
        result = self.run_skill(payload, 1)
        self.assertEqual([row["status"] for row in result["checks"]],
                         ["missing_numbers", "quote_mismatch", "unknown_source", "missing_numbers", "ok"])
        self.assertEqual(result["checks"][0]["missing"], ["3"])
        self.assertTrue(result["needs_review"])

    def test_examples_run_outside_repo(self):
        for name, code in [("pass", 0), ("review", 1)]:
            data = json.loads((SKILL / f"assets/{name}.json").read_text(encoding="utf-8"))
            self.assertEqual(self.run_skill(data, code)["needs_review"], bool(code))

    def test_empty_input_cannot_be_approved(self):
        for invalid in [{}, {"outputs": {}, "evidence": []},
                        {"outputs": {"x": ""}, "evidence": [{"tool": "x", "fact": "ok"}]}]:
            self.assertIn("error", self.run_skill(invalid, 2))
