"""Run with python -B -m unittest discover -s tests -p test_evidenceguard.py."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(os.environ.get("GUARD_ROOT", Path(__file__).resolve().parents[1] /
                           "ecosystem/plugins/evidenceguard/evidenceguard"))
ENGINE = ROOT / "tools/guard.py"


def load():
    spec = importlib.util.spec_from_file_location("eg_tools", ENGINE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def case(fact, text="库存 13 件", **extra):
    return {"outputs": {"a": text, "b": "B 区库存 3 件"},
            "evidence": [{"tool": "a", "fact": fact, **extra}]}


class EvidenceGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = load()

    def check(self, data, expected):
        out = self.g.audit(data)
        self.assertEqual(out["checks"][0]["status"], expected)
        self.assertEqual(out["needs_review"], expected != "ok")
        return out["checks"][0]

    def test_exact(self):
        self.check(case("13 件"), "ok")

    def test_cross_call(self):
        row = self.check(case("3 件"), "cross_call_mismatch")
        self.assertEqual(row["candidate_ids"], ["b"])
        self.assertEqual(row["tool"], "a")

    def test_no_partial_numbers(self):
        self.check(case("3 件", "13 件", quote="3 件"), "quote_boundary")

    def test_quote_limits_scope(self):
        self.check(case("6 件", "A 13 件；B 6 件", quote="A 13 件"), "missing_numbers")

    def test_bad_quote(self):
        self.check(case("13 件", quote="售完"), "quote_mismatch")

    def test_cross_call_quote(self):
        self.check(case("3 件", quote="B 区库存 3 件"), "cross_call_mismatch")

    def test_unknown_even_if_matches_another_source(self):
        data = case("3 件")
        data["evidence"][0]["tool"] = "unknown"
        self.check(data, "unknown_source")

    def test_sign(self):
        self.check(case("5%", "−5％"), "missing_numbers")

    def test_percent(self):
        self.check(case("5", "5%"), "unit_mismatch")

    def test_scale(self):
        self.check(case("1 kW", "1 MW"), "unit_mismatch")

    def test_si_case(self):
        self.check(case("5 mW", "5 MW"), "unit_mismatch")

    def test_unit_missing(self):
        self.check(case("5 kPa", "5"), "unit_mismatch")

    def test_unit_attached(self):
        self.check(case("0.08MPa", "读数 0.08 MPa"), "ok")

    def test_quote_cannot_strip_unit(self):
        self.check(case("5", "5 kPa", quote="5"), "quote_boundary")

    def test_half_up(self):
        self.check(case("98.54%", "98.535％"), "ok")

    def test_keep_integer_exact(self):
        self.check(case("98%", "98.4%"), "missing_numbers")

    def test_thousands(self):
        self.check(case("1200 kg", "1,200 kg"), "ok")

    def test_scientific(self):
        self.check(case("0.001 V", "1e-3 V"), "ok")

    def test_unsupported_unit(self):
        self.check(case("3 xyz", "3 abc"), "unsupported_unit")

    def test_uncheckable(self):
        self.check(case("货物到齐"), "insufficient_evidence")

    def test_quoted_text(self):
        self.check(case("到齐", "货物到齐", quote="货物到齐"), "ok")

    def test_invalid(self):
        for data in (None, {}, case(" "), case("有", quote=""), case("5",""),
                     {"outputs": {}, "evidence": []}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.g.audit(data)

    def test_examples_and_summary(self):
        for name, count in (("pass",0), ("review",4)):
            f = ROOT / "examples" / (name + ".json")
            proc = subprocess.run([sys.executable, "-B", ENGINE],input=f.read_bytes(),
                                  capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, int(bool(count)))
            out = json.loads(proc.stdout)
            self.assertEqual(out["summary"]["review"], count)
            self.assertNotIn("outputs", out)

    def test_duplicate_ids(self):
        r = subprocess.run([sys.executable, "-B", ENGINE],
                           input=b'{"outputs":{"a":"x","a":"y"},"evidence":[{"tool":"a","fact":"y"}]}',
                           capture_output=True, timeout=10)
        self.assertEqual(r.returncode, 2)
        self.assertIn("duplicate", json.loads(r.stdout)["error"])

    def test_chinese_units(self):
        self.check(case("5 千瓦", "5 兆瓦"), "unit_mismatch")
        self.check(case("5 千瓦", "5 kW"), "ok")
        self.check(case("读数 5 毫安", "5 安培"), "unit_mismatch")

    def test_compound_units(self):
        self.check(case("20 m/s", "20 m/s²"), "unsupported_unit")
        self.check(case("20 m²", "20 m"), "unsupported_unit")

    def test_wrong_scale_does_not_round_to_zero(self):
        self.check(case("0.0 MPa", "0.03 MPa"), "missing_numbers")

    def test_contradictory_source_has_priority(self):
        row = self.check(case("13 件", quote="13 件"), "ok")
        self.assertNotIn("candidate_ids",row)

    def test_limit(self):
        with self.assertRaises(ValueError):
            self.g.audit(case("1e9999"))

    def test_tool_specific_view(self):
        out = self.g.audit(case("3 件"), "cross")
        self.assertEqual(out["cross_call_indices"], [0])
        self.assertEqual(out["checks"][0]["candidate_ids"], ["b"])
        out = self.g.audit(case("1 件"), "cross")
        self.assertEqual(out["cross_call_indices"], [])
        self.assertTrue(out["needs_review"])

    def test_partial_source_overlap(self):
        data = case("库存 13 件，合格率 90%")
        data["outputs"]["b"] = "合格率 90%"
        self.check(data, "missing_numbers")

    def test_compatibility(self):
        skill = Path(__file__).resolve().parents[1]/"ecosystem"/"evidencecheck"/"assets"
        for name in ("pass", "review"):
            payload = json.loads((skill / (name+".json")).read_text("utf-8-sig"))
            self.assertEqual(self.g.audit(payload)["needs_review"],name=="review")

    @unittest.skipUnless(importlib.util.find_spec("openjiuwen"), "requires the openJiuwen runtime")
    def test_tools(self):
        async def integration():
            manifest = json.loads((ROOT / "manifest.json").read_text("utf8"))
            self.assertEqual(manifest["package_type"], "plugin")
            names = set()
            for entry in manifest["tools"]:
                self.assertEqual(ROOT / entry["file"], ENGINE)
                tool = getattr(self.g, entry["class"])()
                names.add(tool.card.name)
                data = case("3 件")
                answer = await tool.invoke(data)
                self.assertNotIn("error", answer)
                self.assertEqual(answer, [x async for x in tool.stream(data)][0])
                self.assertIn("error", await tool.invoke({}))
                if tool.card.name == "check_source_traceability":
                    self.assertEqual(answer["checks"][0]["status"],"ok")
                elif tool.card.name == "generate_audit_report":
                    self.assertEqual(answer["summary"]["review"],1)
                elif tool.card.name == "check_numeric_consistency":
                    self.assertEqual(answer["checks"][0]["status"],"missing_numbers")
                else:
                    self.assertEqual(answer["checks"][0]["status"],"cross_call_mismatch")
            self.assertEqual(names, {"verify_evidence", "check_numeric_consistency",
                                     "detect_cross_call_mismatch", "check_source_traceability",
                                     "generate_audit_report"})
        asyncio.run(integration())
