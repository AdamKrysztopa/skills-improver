"""Installer tests: --jev-provider across every mode, and the guarantees it must not break.

    python3 -m unittest discover -s tests
"""

from __future__ import annotations

import hermetic  # noqa: F401
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from lessons_env import isolate

SKILL = Path(__file__).resolve().parent.parent / "plugins" / "skill-improver" / "skills" / "skill-improver"
_spec = importlib.util.spec_from_file_location("seed_lessons", SKILL / "scripts" / "seed_lessons.py")
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)
DETECT = S.load_detector()

KEY = "sk-or-v1-" + "cd34" * 16
NO_KEYS = {"OPENROUTER_API_KEY": "", "TYPESAFE_API_KEY": ""}
HOOK_REL = ".claude/hooks/lesson_detect.py"
LOCAL = ".claude/settings.local.json"


REAL_PROBE = S.jev_probe


class SeedJevTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        net = mock.patch.object(DETECT._OPENER, "open", side_effect=AssertionError("network used"))
        net.start()
        self.addCleanup(net.stop)
        self.paths = isolate(self, S)
        self.probe = mock.Mock()
        p = mock.patch.object(S, "jev_probe", self.probe)
        p.start()
        self.addCleanup(p.stop)

    def seed(self, *args, env=None):
        out = io.StringIO()
        # an empty global git config: the host machine's own ignore rules must not mask the guarantees
        isolated = {"GIT_CONFIG_GLOBAL": os.devnull, "XDG_CONFIG_HOME": str(self.root.parent / "no-xdg")}
        with mock.patch.dict(os.environ, {**isolated, **NO_KEYS, **(env or {})}), contextlib.redirect_stdout(out):
            rc = S.main(["--root", str(self.root), *args])
        return rc, out.getvalue()

    def read_local(self):
        return json.loads((self.root / LOCAL).read_text())

    def registered_events(self):
        return sorted(self.read_local().get("hooks", {}))

    # --- Jev off: the original behaviour ----------------------------------------
    def test_default_seed_has_no_jev_artefacts_and_makes_no_network_call(self):
        rc, out = self.seed("--seed")
        self.assertEqual(rc, 0, out)
        self.assertFalse((self.root / HOOK_REL).exists())
        self.assertFalse((self.root / LOCAL).exists())
        self.assertNotIn("lesson_detect", (self.root / ".claude/settings.json").read_text())
        self.assertIn("SessionStart", (self.root / ".claude/settings.json").read_text())
        self.assertTrue((self.root / "docs/lessons.md").exists())
        self.assertIn("passed", out)
        self.probe.assert_not_called()

    def test_enabling_the_detector_installs_its_runtime_module_and_verifies_the_pair(self):
        checked = []
        real = S.verify_detector

        def recording(lay):
            checked.append(lay.detector)
            return real(lay)

        with mock.patch.object(S, "verify_detector", recording):
            rc, out = self.seed("--seed", "--jev-provider", "openrouter", env={"OPENROUTER_API_KEY": KEY})
        self.assertEqual(rc, 0, out)
        self.assertEqual(checked, [HOOK_REL])
        self.assertTrue((self.root / ".claude/hooks/lessons_runtime.py").is_file())
        self.assertTrue((self.root / ".claude/hooks/lesson_providers.py").is_file())
        proc = subprocess.run([sys.executable, "-I", str(self.root / HOOK_REL), "--check"], capture_output=True,
                              text=True, timeout=30)
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "ok"), proc.stderr)

    def test_the_installers_connectivity_check_respects_the_projects_exhausted_budget(self):
        xdg = self.root.parent / "xdg-budget"
        state_dir = DETECT.R.state_dir(self.root, {"XDG_STATE_HOME": str(xdg)})
        state_dir.mkdir(parents=True, mode=0o700)
        spent = {**DETECT.new_state(), "call_ts": [time.time() - 60] * DETECT.MAX_CALLS}
        DETECT.save_state(state_dir / DETECT.STATE_FILE, spent)
        with mock.patch.object(S, "jev_probe", REAL_PROBE):
            rc, out = self.seed("--seed", "--probe", "--jev-provider", "openrouter",
                                env={"OPENROUTER_API_KEY": KEY, "XDG_STATE_HOME": str(xdg)})
        self.assertEqual(rc, 0, out)
        self.assertIn("used its rolling 24h allowance", out)
        after = DETECT.load_state(state_dir / DETECT.STATE_FILE, now=time.time())
        self.assertEqual(len(after["call_ts"]), DETECT.MAX_CALLS, "the check was not counted as an extra call")

    def test_the_installers_connectivity_check_is_a_counted_call_when_the_budget_allows(self):
        xdg = self.root.parent / "xdg-counted"
        sent = []

        def transport(provider, key, body):
            sent.append(key)
            return 0.1

        with mock.patch.object(S, "jev_probe", lambda provider, key, root: REAL_PROBE(provider, key, root)), \
                mock.patch.object(DETECT, "call_jev", transport):
            rc, out = self.seed("--seed", "--probe", "--jev-provider", "openrouter",
                                env={"OPENROUTER_API_KEY": KEY, "XDG_STATE_HOME": str(xdg)})
        self.assertEqual((rc, sent), (0, [KEY]), out)
        state_dir = DETECT.R.state_dir(self.root, {"XDG_STATE_HOME": str(xdg)})
        self.assertEqual(len(DETECT.load_state(state_dir / DETECT.STATE_FILE, now=time.time())["call_ts"]), 1)

    def test_dry_run_with_a_provider_writes_nothing_and_calls_nothing(self):
        rc, out = self.seed("--dry-run", "--jev-provider", "openrouter", env={"OPENROUTER_API_KEY": KEY})
        self.assertEqual(rc, 0)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertIn("lesson_detect.py", out)
        self.assertIn("dry run", out)
        self.assertNotIn(KEY, out)
        self.probe.assert_not_called()

    # --- enabling ----------------------------------------------------------------
    def test_seed_with_openrouter_installs_script_and_registers_three_hooks_personally(self):
        rc, out = self.seed("--seed", "--probe", "--jev-provider", "openrouter", env={"OPENROUTER_API_KEY": KEY})
        self.assertEqual(rc, 0, out)
        self.assertTrue((self.root / HOOK_REL).exists())
        self.assertEqual(self.registered_events(), ["PostToolUse", "PostToolUseFailure", "UserPromptSubmit"])
        self.assertNotIn("lesson_detect", (self.root / ".claude/settings.json").read_text())
        cmd = self.read_local()["hooks"]["UserPromptSubmit"][0]["hooks"][0]
        self.assertEqual(cmd["command"], 'python3 "$CLAUDE_PROJECT_DIR/%s" openrouter || true' % HOOK_REL)
        self.assertEqual(self.read_local()["hooks"]["PostToolUse"][0]["matcher"], "Bash|Edit|Write|MultiEdit")
        self.probe.assert_called_once_with("openrouter", KEY, self.root.resolve())
        for f in ("Provider", "Credential", "Connectivity", "Base lessons loop"):
            self.assertIn(f, out)
        self.assertIn("Connectivity : OK", out)
        self.assertIn("--status --probe", out)

    def test_seed_from_session_and_typesafe(self):
        rc, out = self.seed("--seed-from-session", "--probe", "--jev-provider", "typesafe", env={"TYPESAFE_API_KEY": KEY})
        self.assertEqual(rc, 0, out)
        self.assertIn('capture --entry FILE.json', out)
        self.assertEqual(json.loads((self.root / ".claude/lessons-loop.json").read_text())["archive_format"], "native")
        self.assertEqual((self.root / "docs/LESSONS-ARCHIVE.jsonl").read_bytes(), b"")
        cmd = self.read_local()["hooks"]["PostToolUseFailure"][0]["hooks"][0]["command"]
        self.assertTrue(cmd.endswith("lesson_detect.py\" typesafe || true"))
        self.probe.assert_called_once_with("typesafe", KEY, self.root.resolve())

    def git(self, *args):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "XDG_CONFIG_HOME": str(self.root.parent / "no-xdg")}
        return subprocess.run(["git", *args], cwd=self.root, env=env, capture_output=True, text=True).stdout

    def test_the_personal_settings_file_is_ignored_locally_before_it_is_written(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        rc, out = self.seed("--seed", "--jev-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("settings.local.json", self.git("ls-files", "--others", "--exclude-standard"))
        self.assertIn("settings.local.json", (self.root / ".git/info/exclude").read_text())

    def test_a_tracked_personal_settings_file_is_never_registered_into(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".claude").mkdir()
        (self.root / LOCAL).write_text("{}")
        subprocess.run(["git", "add", "-f", LOCAL], cwd=self.root, check=True)
        rc, out = self.seed("--seed", "--jev-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.root / LOCAL).read_text(), "{}")
        self.assertIn("tracked by git", out)
        self.assertTrue((self.root / "docs/lessons.md").exists())

    def test_enabling_switching_and_disabling_never_copy_a_credential_into_a_backup(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".claude").mkdir()
        (self.root / LOCAL).write_text(json.dumps({"env": {"OPENROUTER_API_KEY": KEY}}))
        self.seed("--seed", "--jev-provider", "openrouter")
        self.seed("--upgrade", "--jev-provider", "typesafe")
        self.seed("--upgrade", "--jev-provider", "off")
        holders = [str(f.relative_to(self.root)) for f in self.root.rglob("*")
                   if f.is_file() and ".git/" not in str(f) and KEY in f.read_text(errors="replace")]
        self.assertEqual(holders, [LOCAL])
        self.assertEqual(self.read_local()["env"], {"OPENROUTER_API_KEY": KEY})
        self.assertEqual(self.git("ls-files", "--others", "--exclude-standard").count("settings.local"), 0)

    def test_a_missing_script_can_never_block_a_prompt_or_tool_call(self):
        self.seed("--seed", "--jev-provider", "openrouter")
        command = self.read_local()["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        (self.root / HOOK_REL).unlink()
        proc = subprocess.run(["sh", "-c", command], env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.root)},
                              input="{}", capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)

    def test_the_key_is_never_written_anywhere_in_the_project_or_the_report(self):
        rc, out = self.seed("--seed", "--jev-provider", "openrouter", env={"OPENROUTER_API_KEY": KEY})
        self.assertNotIn(KEY, out)
        for f in self.root.rglob("*"):
            if f.is_file():
                self.assertNotIn(KEY, f.read_text(errors="replace"), str(f))

    def test_key_in_project_dotenv_is_found_and_unignored_dotenv_is_flagged(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".env").write_text("OPENROUTER_API_KEY=%s\n" % KEY)
        rc, out = self.seed("--seed", "--probe", "--jev-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.probe.assert_called_once_with("openrouter", KEY, self.root.resolve())
        self.assertIn(".env", out)
        self.assertIn("not git-ignored", out)
        self.assertNotIn(KEY, out)

    def test_key_in_claude_settings_env_block_counts_as_found(self):
        (self.root / ".claude").mkdir()
        (self.root / LOCAL).write_text(json.dumps({"env": {"OPENROUTER_API_KEY": KEY}}))
        rc, out = self.seed("--seed", "--probe", "--jev-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertIn("found (Claude Code settings)", out)
        self.probe.assert_called_once_with("openrouter", KEY, self.root.resolve())
        self.assertNotIn(KEY, out)
        self.assertEqual(self.read_local()["env"], {"OPENROUTER_API_KEY": KEY})

    def test_ignored_dotenv_is_not_flagged(self):
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        (self.root / ".gitignore").write_text(".env\n")
        (self.root / ".env").write_text("OPENROUTER_API_KEY=%s\n" % KEY)
        rc, out = self.seed("--seed", "--jev-provider", "openrouter")
        self.assertNotIn("not git-ignored", out)

    # --- credentials and connectivity never break the base loop ------------------
    def test_missing_credential_installs_everything_and_says_how_to_enable(self):
        rc, out = self.seed("--seed", "--jev-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertTrue((self.root / "docs/LESSONS-ARCHIVE.md").exists())
        self.assertIn("Credential   : missing", out)
        self.assertIn("OPENROUTER_API_KEY", out)
        self.probe.assert_not_called()

    def test_provider_failures_are_reported_and_never_change_the_exit_code(self):
        cases = {"credit": "no credit", "auth": "rejected", "transient": "unreachable", "malformed": "unexpected"}
        for kind, phrase in cases.items():
            with self.subTest(kind=kind):
                shutil.rmtree(self.root)
                self.root.mkdir()
                self.probe.side_effect = DETECT.JevError(kind)
                rc, out = self.seed("--seed", "--probe", "--jev-provider", "openrouter", env={"OPENROUTER_API_KEY": KEY})
                self.assertEqual(rc, 0, out)
                self.assertIn(phrase, out)

    # --- upgrade safety ----------------------------------------------------------
    def test_upgrade_preserves_ledger_registration_and_provider_and_never_enables(self):
        self.seed("--seed", "--jev-provider", "typesafe", env={"TYPESAFE_API_KEY": KEY})
        self.probe.reset_mock()
        (self.root / "docs/lessons.md").write_text("# Lessons — queue\n\n## Open\n\n### user entry\n")
        (self.root / "docs/LESSONS-ARCHIVE.md").write_text("# archive mine\n")
        before = (self.root / LOCAL).read_text()
        legacy = SKILL / "assets/lessons-loop/legacy/hooks/lesson_detect.v1.3.0.py"
        (self.root / HOOK_REL).write_text(legacy.read_text())
        rc, out = self.seed("--upgrade")
        self.assertEqual(rc, 0, out)
        self.assertIn("user entry", (self.root / "docs/lessons.md").read_text())
        self.assertEqual((self.root / "docs/LESSONS-ARCHIVE.md").read_text(), "# archive mine\n")
        self.assertEqual((self.root / LOCAL).read_text(), before)
        self.assertIn("lesson_detect", (self.root / HOOK_REL).read_text())
        self.assertTrue((self.root / (HOOK_REL + ".bak")).exists())
        self.probe.assert_not_called()

    def test_upgrade_of_a_jev_less_install_does_not_enable_even_with_a_key_present(self):
        self.seed("--seed")
        rc, out = self.seed("--upgrade", env={"OPENROUTER_API_KEY": KEY})
        self.assertEqual(rc, 0, out)
        self.assertFalse((self.root / HOOK_REL).exists())
        self.assertFalse((self.root / LOCAL).exists())
        self.assertIn("JEV-ASSISTED LESSON DETECTION: not enabled", out)
        self.probe.assert_not_called()

    def test_upgrade_can_add_jev_and_can_switch_provider(self):
        self.seed("--seed")
        self.seed("--upgrade", "--jev-provider", "openrouter", env={"OPENROUTER_API_KEY": KEY})
        self.assertTrue((self.root / HOOK_REL).exists())
        self.seed("--upgrade", "--jev-provider", "typesafe", env={"TYPESAFE_API_KEY": KEY})
        cmds = [h["command"] for ev in self.read_local()["hooks"].values() for g in ev for h in g["hooks"]]
        self.assertEqual(len(cmds), 3)
        self.assertTrue(all(c.endswith("typesafe || true") for c in cmds))

    def test_off_removes_only_our_registrations_and_leaves_user_hooks_alone(self):
        (self.root / ".claude").mkdir()
        mine = {"hooks": {"PostToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "fmt.sh"}]}]},
                "permissions": {"allow": ["Bash(ls)"]}}
        (self.root / LOCAL).write_text(json.dumps(mine))
        self.seed("--seed", "--jev-provider", "openrouter")
        self.assertEqual(len(self.read_local()["hooks"]["PostToolUse"]), 2)
        rc, out = self.seed("--upgrade", "--jev-provider", "off")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read_local(), mine)
        self.assertTrue((self.root / HOOK_REL).exists())
        self.assertNotIn("Credential", out)

    def test_enabling_leaves_user_hook_groups_it_does_not_own_untouched(self):
        (self.root / ".claude").mkdir()
        mine = {"hooks": {"PostToolUse": [{"matcher": "X"}, {"matcher": "Y", "hooks": []}]}}
        (self.root / LOCAL).write_text(json.dumps(mine))
        self.seed("--seed", "--jev-provider", "openrouter")
        self.assertEqual(self.read_local()["hooks"]["PostToolUse"][:2], mine["hooks"]["PostToolUse"])
        self.seed("--upgrade", "--jev-provider", "off")
        self.assertEqual(self.read_local(), mine)

    def test_registering_twice_is_idempotent(self):
        self.seed("--seed", "--jev-provider", "openrouter")
        first = (self.root / LOCAL).read_text()
        self.seed("--upgrade", "--jev-provider", "openrouter")
        self.assertEqual((self.root / LOCAL).read_text(), first)

    def test_unparseable_local_settings_are_reported_not_clobbered(self):
        (self.root / ".claude").mkdir()
        (self.root / LOCAL).write_text("{oops")
        rc, out = self.seed("--seed", "--jev-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.root / LOCAL).read_text(), "{oops")
        self.assertIn("UNPARSEABLE", out)
        rc, out = self.seed("--upgrade", "--jev-provider", "off")
        self.assertIn("UNPARSEABLE", out)
        self.assertNotIn("unregistered", out)

    def test_already_installed_gate_is_unchanged(self):
        self.seed("--seed")
        rc, out = self.seed("--seed", "--jev-provider", "openrouter")
        self.assertEqual(rc, 2)
        self.assertIn("--upgrade", out)
        self.assertFalse((self.root / LOCAL).exists())

    def test_unknown_provider_is_rejected_by_the_parser(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.seed("--seed", "--jev-provider", "banana")


if __name__ == "__main__":
    unittest.main()
