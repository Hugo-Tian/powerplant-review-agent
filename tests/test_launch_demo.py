"""Offline regression checks for the Windows demo bootstrap."""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from scripts import launch_demo as launch


class DemoLaunchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="验收 (1) ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.front = self.root / "frontend-vue"
        (self.front / "src").mkdir(parents=True)
        for name in ("package.json", "package-lock.json", "index.html", "src/main.js", "vite.config.js"):
            (self.front / name).write_text("test")
        self.runner = Mock()

    def build_files(self):
        dist = self.front / "dist"
        (dist / "assets").mkdir(parents=True, exist_ok=True)
        (dist / "index.html").write_text('<script src="/assets/main.js"></script><link href="/assets/page.css">')
        for name in ("main.js", "page.css"):
            (dist / "assets" / name).write_text("content")

    def fake_build(self, command, **kwargs):
        if command[-2:] == ["run", "build"]:
            self.build_files()

    def prepare(self):
        launch.prepare_frontend(self.front, run=self.runner, npm="npm.cmd")

    def test_clean_build_then_reuse_and_rebuild_after_source_change(self):
        self.runner.side_effect = self.fake_build
        self.prepare()
        commands = [c.args[0][1:] for c in self.runner.call_args_list]
        self.assertEqual(commands[0][0], "ci")
        self.assertEqual(commands[1], ["run", "build"])
        self.assertTrue(all(c.kwargs["check"] for c in self.runner.call_args_list))
        self.assertTrue(all(c.kwargs["cwd"] == self.front for c in self.runner.call_args_list))
        self.runner.reset_mock()
        self.prepare()
        self.runner.assert_not_called()
        (self.front / "src/main.js").write_text("new code")
        self.prepare()
        self.assertEqual(self.runner.call_args.args[0][-2:], ["run", "build"])

    def test_thermal_inputs_invalidate_frontend_build(self):
        sample = self.root / "data" / "synthetic" / "thermal_routes.json"
        sample.parent.mkdir(parents=True)
        sample.write_text("[]")
        original = launch.frontend_digest(self.front)
        sample.write_text("[{}]")
        self.assertNotEqual(original, launch.frontend_digest(self.front))

    def test_partial_assets_or_changed_lockfile_require_rebuild(self):
        self.runner.side_effect = self.fake_build
        self.prepare()
        for path in ("dist/assets/page.css", "package-lock.json"):
            self.runner.reset_mock()
            if path.startswith("dist"):
                (self.front / path).unlink()
            else:
                (self.front / path).write_text("new")
            self.prepare()
            self.assertEqual(self.runner.call_args.args[0][-2:], ["run", "build"])

    def test_missing_build_output_fails_and_is_retried(self):
        with self.assertRaises(RuntimeError):
            self.prepare()
        self.runner.side_effect = self.fake_build
        self.prepare()
        self.assertTrue((self.front / "dist/assets/main.js").exists())

    def test_failure_never_marks_frontend_as_ready(self):
        self.runner.side_effect = RuntimeError("npm failed")
        with self.assertRaisesRegex(RuntimeError, "npm failed"):
            self.prepare()
        self.runner.side_effect = self.fake_build
        self.runner.reset_mock()
        self.prepare()
        self.assertEqual(self.runner.call_args_list[0].args[0][1], "ci")

    def test_backend_rechecks_when_requirements_change_and_preserves_database(self):
        req = self.root / "requirements-openjiuwen.txt"
        req.write_text("example==1")
        db = self.root / "data/demo.sqlite3"
        db.parent.mkdir()
        db.write_bytes(b"existing")
        python = self.root / ".jiuwen-venv/Scripts/python.exe"
        python.parent.mkdir(parents=True)
        python.touch()

        def prepare():
            launch.prepare_backend(self.root, run=self.runner)

        prepare()
        self.assertIn("install", self.runner.call_args_list[0].args[0])
        self.runner.reset_mock()
        prepare()
        self.assertFalse(any("install" in c.args[0] for c in self.runner.call_args_list))
        req.write_text("example==2")
        prepare()
        self.assertTrue(any("install" in c.args[0] for c in self.runner.call_args_list))
        self.assertEqual(db.read_bytes(), b"existing")

    def test_failed_dependency_check_does_not_cache_install(self):
        (self.root / "requirements-openjiuwen.txt").write_text("example==1")
        python = self.root / ".jiuwen-venv/Scripts/python.exe"
        python.parent.mkdir(parents=True)
        python.touch()
        self.runner.side_effect = [None, RuntimeError("pip check")]
        with self.assertRaisesRegex(RuntimeError, "pip check"):
            launch.prepare_backend(self.root, run=self.runner)
        self.runner.side_effect = None
        self.runner.reset_mock()
        launch.prepare_backend(self.root, run=self.runner)
        self.assertIn("install", self.runner.call_args_list[0].args[0])

    @unittest.skipUnless(importlib.util.find_spec("openjiuwen"), "needs openJiuwen runtime")
    def test_check_imports_engine_without_creating_a_database(self):
        db = self.root / "must-not-exist.sqlite3"
        env = dict(os.environ, DEMO_DB_PATH=str(db), AGENT_ENGINE="openjiuwen", PYTHONUTF8="1")
        for name in ("LLM_PROVIDER", "LLM_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
            env.pop(name, None)
        result = subprocess.run(
            [sys.executable, "-W", "ignore", str(launch.ROOT / "scripts/launch_demo.py"), "--check"],
            cwd=self.root, env=env, capture_output=True, encoding="utf-8", timeout=90,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Engine: openjiuwen", result.stdout)
        self.assertIn("LLM disabled", result.stdout)
        self.assertIn("CHECK OK", result.stdout)
        self.assertFalse(db.exists())
