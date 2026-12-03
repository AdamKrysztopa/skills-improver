"""Final review of 1.6.0: root-level layouts, per-event Antigravity registration, credentials scoped to runtimes."""

from __future__ import annotations

import hermetic  # noqa: F401
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from lessons_env import ASSETS, isolate

SKILL = Path(__file__).resolve().parent.parent / "plugins" / "skill-improver" / "skills" / "skill-improver"
_spec = importlib.util.spec_from_file_location("seed_lessons", SKILL / "scripts" / "seed_lessons.py")
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)
_dspec = importlib.util.spec_from_file_location("lessons_dispatch", ASSETS / "dispatch" / "lessons_dispatch.py")
D = importlib.util.module_from_spec(_dspec)
_dspec.loader.exec_module(D)


class Installed(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.root = self.base / "project"
        self.root.mkdir()
        self.paths = isolate(self, S)

    def seed(self, *args, root=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = S.main(["--root", str(root or self.root), *args])
        return rc, out.getvalue()

    def manifest(self):
        return json.loads((self.root / ".claude" / "lessons-loop.json").read_text())


KEY = "sk-or-v1-" + "ab12" * 16
NO_KEYS = {name: "" for name in ("OPENROUTER_API_KEY", "TYPESAFE_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")}


class Credentials(Installed):
    """Setup is offline unless asked, and a credential only counts for the runtimes that can see it."""

    def setUp(self):
        super().setUp()
        self.probe = mock.Mock()
        patch = mock.patch.object(S, "jev_probe", self.probe)
        patch.start()
        self.addCleanup(patch.stop)
        (self.root / ".claude").mkdir()
        (self.root / ".claude" / "settings.local.json").write_text(json.dumps({"env": {"OPENROUTER_API_KEY": KEY}}))

    def enable(self, *args, env=None):
        with mock.patch.dict(os.environ, {**NO_KEYS, "GIT_CONFIG_GLOBAL": os.devnull, **(env or {})}):
            return self.seed("--seed", "--detector-provider", "openrouter", *args)

    def test_setup_makes_no_paid_call_unless_asked(self):
        rc, out = self.enable("--runtimes", "claude")
        self.assertEqual(rc, 0, out)
        self.probe.assert_not_called()
        self.assertNotIn("Connectivity : OK", out)
        self.assertIn("not checked", out)

    def test_a_key_only_claude_code_can_see_is_not_probed_for_a_codex_only_setup(self):
        rc, out = self.enable("--runtimes", "codex", "--probe")
        self.assertEqual(rc, 0, out)
        self.probe.assert_not_called()
        self.assertIn("Credential   : missing", out)
        self.assertNotIn("Connectivity : OK", out)

    def test_a_key_in_the_environment_is_probed_for_a_codex_only_setup_when_asked(self):
        rc, out = self.enable("--runtimes", "codex", "--probe", env={"OPENROUTER_API_KEY": KEY})
        self.assertEqual(rc, 0, out)
        self.probe.assert_called_once()
        self.assertIn("Connectivity : OK", out)

    def test_a_settings_key_with_codex_also_enabled_is_reported_as_claude_only(self):
        rc, out = self.enable("--runtimes", "claude,codex", "--probe")
        self.assertEqual(rc, 0, out)
        self.assertIn("visible to Claude Code only", out)
        self.assertIn("codex", out.split("visible to Claude Code only")[1].splitlines()[0])


class RootLevelLayout(Installed):
    def test_a_ledger_and_scripts_in_the_project_root_give_a_manifest_the_dispatcher_reads(self):
        rc, out = self.seed("--seed", "--docs-dir", ".", "--scripts-dir", ".")
        self.assertEqual(rc, 0, out)
        manifest = self.manifest()
        self.assertEqual(manifest["layout"], {"archive": "LESSONS-ARCHIVE.md", "queue": "lessons.md", "scripts": "."})
        state, layout = D.contract(manifest)
        self.assertEqual(state, "ok", manifest["layout"])
        self.assertEqual(layout["scripts"], ".")

    def test_a_root_level_ledger_found_on_upgrade_is_recorded_without_a_dot_prefix(self):
        (self.root / "LESSONS-ARCHIVE.md").write_text("# Lessons — archive\n\n## Applied\n")
        rc, out = self.seed("--seed")
        self.assertEqual(rc, 0, out)
        self.assertEqual(D.contract(self.manifest())[0], "ok", self.manifest()["layout"])

    def test_a_manifest_the_dispatcher_cannot_read_stops_the_install_and_rolls_it_back(self):
        original = S.DATA_CONTRACT
        S.DATA_CONTRACT = 99
        self.addCleanup(setattr, S, "DATA_CONTRACT", original)
        rc, out = self.seed("--seed")
        self.assertNotEqual(rc, 0, out)
        self.assertIn("dispatcher", out)
        self.assertFalse((self.root / ".claude" / "lessons-loop.json").exists())

    def test_the_dispatcher_and_session_start_accept_the_project_root_as_the_scripts_directory(self):
        spec = importlib.util.spec_from_file_location("sst", ASSETS / "hooks" / "session_start_lessons.py")
        sst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sst)
        self.assertTrue(sst.configure(sst.parse_args(["--lib", "/abs", "--layout=" + json.dumps(
            {"archive": "A.md", "queue": "q.md", "scripts": "."})])))
        self.assertEqual(sst.SCRIPTS_REL, ".")
        self.assertFalse(sst.configure(sst.parse_args(["--lib", "/abs", "--layout=" + json.dumps(
            {"archive": ".", "queue": "q.md", "scripts": "."})])), "the archive is a file, never the root")


if __name__ == "__main__":
    unittest.main()
