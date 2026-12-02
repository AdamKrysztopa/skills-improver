"""Registering the dispatcher in ~/.codex/hooks.json and ~/.gemini/config/hooks.json, and the skills that go with it."""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from lessons_env import isolate

SKILL = Path(__file__).resolve().parent.parent / "plugins" / "skill-improver" / "skills" / "skill-improver"
_spec = importlib.util.spec_from_file_location("seed_lessons", SKILL / "scripts" / "seed_lessons.py")
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)
DETECT = S.load_detector()

KEY = "sk-or-v1-" + "ef56" * 16
NO_KEYS = {"OPENROUTER_API_KEY": "", "TYPESAFE_API_KEY": "", "OPENAI_API_KEY": "", "GEMINI_API_KEY": "",
           "GOOGLE_API_KEY": ""}

ORCA = {"type": "command", "command": ": orca-agent-hook-form=2; true", "timeout": 10}
CODEX_FILE = {"description": "mine", "hooks": {
    "SessionStart": [{"hooks": [{"command": "bash '/h/herdr-agent-state.sh' session", "timeout": 10, "type": "command"}]},
                     {"hooks": [dict(ORCA)]}],
    "UserPromptSubmit": [{"hooks": [dict(ORCA)]}],
    "PreToolUse": [{"hooks": [dict(ORCA)]}],
    "Interrupt": [{"hooks": [dict(ORCA, timeout=3)]}]}}
AGY_FILE = {
    "herdr": {"PreInvocation": [{"command": "bash '/h/herdr.sh' session", "timeout": 10, "type": "command"}]},
    "orca-status": {"PostToolUse": [{"matcher": "*", "hooks": [dict(ORCA)]}], "Stop": [dict(ORCA)]},
    "project-lessons": {"SessionStart": [{"type": "command", "command": "python3 '/h/project-lessons.py'", "timeout": 20}]},
}


class Plans(unittest.TestCase):
    def test_codex_gets_one_appended_group_per_event_and_nothing_else_moves(self):
        changed, merged = S.plan_codex_hooks(copy.deepcopy(CODEX_FILE), install=True)
        self.assertEqual(changed, list(S.CODEX_EVENTS))
        for event, groups in CODEX_FILE["hooks"].items():
            self.assertEqual(merged["hooks"][event][:len(groups)], groups, "existing groups keep their positions")
        self.assertEqual(merged["description"], "mine")
        for event in S.CODEX_EVENTS:
            ours = merged["hooks"][event][-1]["hooks"]
            self.assertEqual(ours, [{"type": "command", "command": S.CODEX_COMMAND, "timeout": 10}])
        self.assertEqual(S.CODEX_COMMAND, "python3 ~/.local/share/skill-improver/lessons_dispatch.py codex")
        self.assertNotIn("PostToolUse", {e for e in CODEX_FILE["hooks"]})
        self.assertEqual(len(merged["hooks"]["SessionStart"]), 3)

    def test_codex_registration_is_idempotent_and_uninstall_removes_only_ours(self):
        _, once = S.plan_codex_hooks(copy.deepcopy(CODEX_FILE), install=True)
        changed, twice = S.plan_codex_hooks(copy.deepcopy(once), install=True)
        self.assertEqual((changed, twice), ([], once))
        gone, restored = S.plan_codex_hooks(copy.deepcopy(once), install=False)
        self.assertEqual(sorted(gone), sorted(S.CODEX_EVENTS))
        self.assertEqual(restored, CODEX_FILE, "events that had no hooks before are gone again")
        self.assertEqual(S.plan_codex_hooks(copy.deepcopy(CODEX_FILE), install=False), ([], CODEX_FILE))

    def test_a_group_that_mixes_a_foreign_hook_with_ours_keeps_the_foreign_one(self):
        mixed = {"hooks": {"Stop": [{"matcher": "x", "hooks": [dict(ORCA), S._handler(S.CODEX_COMMAND)]}]}}
        _, merged = S.plan_codex_hooks(copy.deepcopy(mixed), install=False)
        self.assertEqual(merged, {"hooks": {"Stop": [{"matcher": "x", "hooks": [dict(ORCA)]}]}})

    def test_a_stale_variant_of_our_command_is_corrected_in_place(self):
        stale = {"hooks": {event: [{"hooks": [{"type": "command", "timeout": 3,
                                               "command": "python3 /old/skill-improver/lessons_dispatch.py codex"}]}]
                           for event in S.CODEX_EVENTS}}
        changed, merged = S.plan_codex_hooks(copy.deepcopy(stale), install=True)
        self.assertEqual(changed, list(S.CODEX_EVENTS))
        self.assertEqual({len(g) for g in merged["hooks"].values()}, {1})
        self.assertEqual({g[0]["hooks"][0]["command"] for g in merged["hooks"].values()}, {S.CODEX_COMMAND})

    def test_codex_shapes_that_are_not_merged_into_are_refused(self):
        for bad in ({"hooks": []}, {"hooks": {"Stop": {}}}, {"hooks": {"Stop": ["x"]}}, {"hooks": {"Stop": [{"hooks": 1}]}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                S.plan_codex_hooks(bad, install=True)

    def test_antigravity_gets_one_named_set_and_the_others_survive_untouched(self):
        changed, merged = S.plan_agy_hooks(copy.deepcopy(AGY_FILE), install=True)
        self.assertEqual(changed, list(S.AGY_EVENTS))
        for name, entry in AGY_FILE.items():
            self.assertEqual(merged[name], entry)
        ours = merged["skill-improver"]
        handler = {"type": "command", "command": S.AGY_COMMAND, "timeout": 10}
        self.assertEqual(ours["SessionStart"], [handler])
        self.assertEqual(ours["PreInvocation"], [handler])
        self.assertEqual(ours["Stop"], [handler])
        self.assertEqual(ours["PostToolUse"], [{"matcher": "*", "hooks": [handler]}])
        self.assertEqual(list(merged)[-1], "skill-improver")

    def test_antigravity_registration_is_idempotent_keeps_a_user_disable_and_uninstalls_only_itself(self):
        _, once = S.plan_agy_hooks(copy.deepcopy(AGY_FILE), install=True)
        self.assertEqual(S.plan_agy_hooks(copy.deepcopy(once), install=True), ([], once))
        once["skill-improver"]["enabled"] = False
        self.assertEqual(S.plan_agy_hooks(copy.deepcopy(once), install=True), ([], once))
        gone, restored = S.plan_agy_hooks(copy.deepcopy(once), install=False)
        self.assertEqual(restored, AGY_FILE)
        self.assertTrue(gone)
        self.assertEqual(S.plan_agy_hooks(copy.deepcopy(AGY_FILE), install=False), ([], AGY_FILE))
        with self.assertRaises(ValueError):
            S.plan_agy_hooks({"skill-improver": []}, install=True)

    def test_the_shapes_match_what_the_runtimes_documentation_and_status_check_recognise(self):
        _, codex = S.plan_codex_hooks({}, install=True)
        _, agy = S.plan_agy_hooks({}, install=True)
        for document in (codex, agy):
            self.assertIn("lessons_dispatch.py", json.dumps(document))
        self.assertEqual(sorted(agy["skill-improver"]), sorted(S.AGY_EVENTS))


class Documentation(unittest.TestCase):
    def test_every_flag_the_skills_and_docs_tell_a_reader_to_run_is_one_the_installer_accepts(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            S.main(["--help"])
        accepted = set(__import__("re").findall(r"--[a-z][a-z-]+", out.getvalue()))
        texts = [SKILL / "assets/lessons-loop/user-skills/lessons-loop/SKILL.md", SKILL / "SKILL.md",
                 SKILL.parent.parent / "commands/seed-lessons.md", SKILL.parent.parent.parent.parent / "README.md",
                 SKILL / "references/lessons-loop.md"]
        installer = {"--seed", "--seed-from-session", "--upgrade", "--dry-run", "--resolve-merge", "--root", "--docs-dir",
                     "--scripts-dir", "--tests-dir", "--detector-provider", "--jev-provider", "--detector-model",
                     "--include-reply", "--no-include-reply", "--runtimes", "--claude-local-hooks", "--no-user-hooks",
                     "--user-hooks", "--user-skills", "--no-user-skills", "--uninstall-user-hooks", "--list-models"}
        self.assertLessEqual(installer, accepted | {"--no-include-reply", "--no-user-skills"})
        for path in texts:
            mentioned = set(__import__("re").findall(r"--(?:seed|upgrade|dry-run|detector|jev|include-reply|runtimes|claude-local|"
                                                    r"no-user|user-|uninstall|list-models|resolve)[a-z-]*", path.read_text()))
            self.assertLessEqual(mentioned, accepted | installer, f"{path.name}: {mentioned - accepted - installer}")


class UserWide(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()
        self.paths = isolate(self, S, tools=("claude", "codex", "antigravity"))
        net = mock.patch.object(DETECT._OPENER, "open", side_effect=AssertionError("network used"))
        net.start()
        self.addCleanup(net.stop)
        probe = mock.patch.object(S, "jev_probe", mock.Mock())
        probe.start()
        self.addCleanup(probe.stop)

    def put(self, path, document):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document, indent=2) + "\n")

    def install(self, *args, env=None):
        out = io.StringIO()
        isolated = {"GIT_CONFIG_GLOBAL": os.devnull, **NO_KEYS, **(env or {})}
        with mock.patch.dict(os.environ, isolated), contextlib.redirect_stdout(out):
            rc = S.main(["--root", str(self.root), *args])
        return rc, out.getvalue()

    def read(self, path):
        return json.loads(path.read_text())

    def test_enabling_a_provider_registers_both_tools_and_installs_the_dispatcher_and_the_skills(self):
        self.put(self.paths.codex / "hooks.json", CODEX_FILE)
        self.put(self.paths.gemini / "hooks.json", AGY_FILE)
        rc, out = self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        codex, agy = self.read(self.paths.codex / "hooks.json"), self.read(self.paths.gemini / "hooks.json")
        for event in S.CODEX_EVENTS:
            self.assertEqual(codex["hooks"][event][-1]["hooks"][0]["command"], S.CODEX_COMMAND)
        for name, entry in AGY_FILE.items():
            self.assertEqual(agy[name], entry)
        self.assertEqual(agy["skill-improver"]["Stop"][0]["command"], S.AGY_COMMAND)
        dispatcher = self.paths.home / ".local" / "share" / "skill-improver" / "lessons_dispatch.py"
        self.assertEqual(dispatcher.read_text(), (SKILL / "assets/lessons-loop/dispatch/lessons_dispatch.py").read_text())
        self.assertTrue(dispatcher.stat().st_mode & stat.S_IXUSR)
        self.assertEqual((dispatcher.parent / "lessons_runtime.py").read_text(),
                         (SKILL / "assets/lessons-loop/hooks/lessons_runtime.py").read_text(),
                         "the dispatcher finds a project's config with its own copy of the state module")
        for skill in (self.paths.home / ".agents/skills/lessons-loop/SKILL.md", self.paths.gemini / "skills/lessons-loop/SKILL.md"):
            text = skill.read_text()
            self.assertIn(S.USER_SKILL_MARK, text)
            self.assertIn(str(SKILL / "scripts" / "seed_lessons.py"), text)
            self.assertNotIn("@@SEED_SCRIPT@@", text)
        for name in ("hooks.json.bak",):
            self.assertTrue((self.paths.codex / name).exists() and (self.paths.gemini / name).exists())
        self.assertEqual(json.loads((self.paths.codex / "hooks.json.bak").read_text()), CODEX_FILE)
        self.assertIn("open /hooks in Codex", out)

    def test_a_second_run_changes_no_byte_and_leaves_no_new_backup(self):
        self.install("--seed", "--detector-provider", "openrouter")
        files = [self.paths.codex / "hooks.json", self.paths.gemini / "hooks.json"]
        before = {f: f.read_bytes() for f in files}
        listing = sorted(str(p) for p in self.paths.home.rglob("*"))
        rc, out = self.install("--upgrade", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertEqual({f: f.read_bytes() for f in files}, before)
        self.assertEqual(sorted(str(p) for p in self.paths.home.rglob("*")), listing)

    def test_no_user_hooks_leaves_every_user_file_alone_but_still_records_consent(self):
        self.put(self.paths.codex / "hooks.json", CODEX_FILE)
        rc, out = self.install("--seed", "--detector-provider", "openrouter", "--no-user-hooks")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read(self.paths.codex / "hooks.json"), CODEX_FILE)
        self.assertFalse((self.paths.gemini / "hooks.json").exists())
        self.assertFalse((self.paths.home / ".local/share/skill-improver").exists())
        self.assertEqual(self.read(S.config_path(self.root))["provider"], "openrouter")

    def test_user_hooks_without_a_provider_record_a_config_with_none_so_detection_stays_off(self):
        import subprocess
        import sys
        rc, out = self.install("--seed", "--user-hooks")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("provider", self.read(S.config_path(self.root)))
        self.assertIn(S.CODEX_COMMAND, (self.paths.codex / "hooks.json").read_text())
        dispatcher = self.paths.home / ".local/share/skill-improver/lessons_dispatch.py"
        prompt = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "cwd": str(self.root),
                  "prompt": "no, that is wrong again, please check it"}
        proc = subprocess.run([sys.executable, str(dispatcher), "codex"], input=json.dumps(prompt), capture_output=True,
                              text=True, env={**os.environ, "OPENROUTER_API_KEY": KEY})
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        self.assertFalse((self.paths.state / "lessons-loop" / "old-detector.json").exists())

    def test_a_tool_that_is_not_installed_is_skipped(self):
        with mock.patch.object(S, "tool_available", lambda runtime, dirs: runtime == "codex"):
            rc, out = self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertTrue((self.paths.codex / "hooks.json").exists())
        self.assertFalse((self.paths.gemini / "hooks.json").exists())
        self.assertFalse((self.paths.gemini / "skills").exists())

    def test_a_hooks_file_that_cannot_be_parsed_is_reported_and_left_exactly_as_it_was(self):
        (self.paths.codex).mkdir(parents=True)
        (self.paths.codex / "hooks.json").write_text("{not json")
        self.put(self.paths.gemini / "hooks.json", {"skill-improver": []})
        rc, out = self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.paths.codex / "hooks.json").read_text(), "{not json")
        self.assertEqual(self.read(self.paths.gemini / "hooks.json"), {"skill-improver": []})
        self.assertIn("not valid JSON", out)
        self.assertIn("not an object", out)
        self.assertTrue((self.root / "docs/lessons.md").exists(), "the base loop is unaffected")

    def test_a_user_skill_the_owner_wrote_is_kept_and_ours_is_refreshed_when_it_changes(self):
        mine = self.paths.home / ".agents/skills/lessons-loop/SKILL.md"
        mine.parent.mkdir(parents=True)
        mine.write_text("my own lessons-loop skill\n")
        self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(mine.read_text(), "my own lessons-loop skill\n")
        theirs = self.paths.gemini / "skills/lessons-loop/SKILL.md"
        theirs.write_text(theirs.read_text() + "\nstale\n")
        rc, out = self.install("--upgrade", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("stale", theirs.read_text())

    def test_user_skills_can_be_asked_for_without_a_provider_and_refused_with_one(self):
        rc, out = self.install("--seed", "--user-skills")
        self.assertEqual(rc, 0, out)
        self.assertTrue((self.paths.home / ".agents/skills/lessons-loop/SKILL.md").exists())
        self.assertFalse((self.paths.codex / "hooks.json").exists(), "skills do not imply hooks")
        other = self.paths.home / "again"
        other.mkdir()
        with mock.patch.dict(os.environ, {"HOME": str(other)}):
            self.install("--upgrade", "--detector-provider", "openrouter", "--no-user-skills")
        self.assertFalse((other / ".agents").exists())

    def test_uninstall_removes_only_what_the_installer_added(self):
        self.put(self.paths.codex / "hooks.json", CODEX_FILE)
        self.put(self.paths.gemini / "hooks.json", AGY_FILE)
        self.install("--seed", "--detector-provider", "openrouter")
        mine = self.paths.home / ".agents/skills/other/SKILL.md"
        mine.parent.mkdir(parents=True)
        mine.write_text("keep\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = S.main(["--uninstall-user-hooks"])
        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(self.read(self.paths.codex / "hooks.json"), CODEX_FILE)
        self.assertEqual(self.read(self.paths.gemini / "hooks.json"), AGY_FILE)
        self.assertFalse((self.paths.home / ".local/share/skill-improver").exists())
        self.assertFalse((self.paths.home / ".agents/skills/lessons-loop").exists())
        self.assertFalse((self.paths.gemini / "skills/lessons-loop").exists())
        self.assertEqual(mine.read_text(), "keep\n")
        again = io.StringIO()
        with contextlib.redirect_stdout(again):
            self.assertEqual(S.main(["--uninstall-user-hooks"]), 0)
        self.assertIn("nothing of ours", again.getvalue())

    def test_two_installers_cannot_edit_the_files_at_once(self):
        self.put(self.paths.codex / "hooks.json", CODEX_FILE)
        dirs = S.UserDirs()
        with S.user_lock(dirs) as first, mock.patch.object(S, "USER_LOCK_WAIT_S", 0.2):
            self.assertTrue(first)
            rc, out = self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertIn("another install is editing", out)
        self.assertEqual(self.read(self.paths.codex / "hooks.json"), CODEX_FILE)

    def test_a_failed_check_after_the_user_files_were_written_puts_them_back(self):
        self.put(self.paths.codex / "hooks.json", CODEX_FILE)
        with mock.patch.object(S, "verify_dispatcher", return_value=["the dispatcher broke"]):
            rc, out = self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.read(self.paths.codex / "hooks.json"), CODEX_FILE)
        self.assertFalse((self.paths.home / ".local/share/skill-improver/lessons_dispatch.py").exists())
        self.assertFalse(S.config_path(self.root).exists(), "consent is not recorded for an install that was rolled back")

    def test_a_hooks_file_changed_while_the_installer_ran_is_not_overwritten(self):
        self.put(self.paths.codex / "hooks.json", CODEX_FILE)
        real = S.user_side_plan

        def plan(*args, **kwargs):
            result = real(*args, **kwargs)
            self.put(self.paths.codex / "hooks.json", {"hooks": {"Stop": [{"hooks": [dict(ORCA)]}]}})
            return result

        with mock.patch.object(S, "user_side_plan", plan):
            rc, out = self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read(self.paths.codex / "hooks.json"), {"hooks": {"Stop": [{"hooks": [dict(ORCA)]}]}})
        self.assertIn("could not be written", out)

    def test_the_dry_run_prints_the_runtime_table_and_writes_nothing(self):
        rc, out = self.install("--dry-run", "--detector-provider", "openrouter", env={"OPENROUTER_API_KEY": KEY})
        self.assertEqual(rc, 0, out)
        self.assertIn("RUNTIMES (current -> proposed)", out)
        for name in ("claude", "codex", "antigravity"):
            self.assertIn(name, out)
        self.assertIn("register the dispatcher", out)
        self.assertIn("OPENROUTER_API_KEY", out)
        self.assertNotIn(KEY, out)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(list(self.paths.home.rglob("*")), [])

    def test_the_table_shows_codexs_own_trust_verdict_once_the_dispatcher_is_registered(self):
        self.install("--seed", "--detector-provider", "openrouter")
        hook = {"command": S.CODEX_COMMAND, "trustStatus": "untrusted"}
        with mock.patch.object(S, "ask_codex", return_value=[hook]):
            rc, out = self.install("--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("trust: untrusted", out)
        self.assertIn("open /hooks in Codex and trust", out)
        with mock.patch.object(S, "ask_codex", return_value=[dict(hook, trustStatus="trusted")]):
            rc, out = self.install("--dry-run")
        self.assertIn("trust: trusted", out)
        self.assertNotIn("trust the lessons-loop hooks once", out)

    def test_other_tools_duplicate_registrations_are_reported_with_the_removal_step_and_never_removed(self):
        (self.root / ".codex").mkdir()
        rusty = {"hooks": {"UserPromptSubmit": [{"hooks": [{
            "type": "command", "timeout": 5,
            "command": 'root="$(git rev-parse --show-toplevel)" && python3 "$root/.claude/hooks/lesson_detect.py" openrouter'}]}]}}
        self.put(self.root / ".codex/hooks.json", rusty)
        phys = {"hooks": {"SessionStart": [{"hooks": [{
            "type": "command", "command": 'python3 "$(git rev-parse --show-toplevel)/.claude/hooks/lessons_for_agents.py" codex'}]}]}}
        self.put(self.root / ".codex/hooks.json", {"hooks": {**rusty["hooks"], **phys["hooks"]}})
        self.put(self.paths.gemini / "hooks.json", AGY_FILE)
        before = (self.root / ".codex/hooks.json").read_bytes()
        rc, out = self.install("--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("lesson_detect.py", out)
        self.assertIn("lessons_for_agents.py", out)
        self.assertIn("project-lessons", out)
        self.assertIn(f'remove the hook that runs lesson_detect.py (UserPromptSubmit) from {self.root.resolve() / ".codex/hooks.json"}', out)
        self.assertIn(f'remove the "project-lessons" entry from {self.paths.gemini / "hooks.json"}', out)
        self.assertEqual((self.root / ".codex/hooks.json").read_bytes(), before)
        rc, out = self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual((self.root / ".codex/hooks.json").read_bytes(), before)
        self.assertEqual(self.read(self.paths.gemini / "hooks.json")["project-lessons"], AGY_FILE["project-lessons"])
        self.assertIn("duplicate:", out)

    def test_the_loops_own_registrations_are_not_called_duplicates(self):
        self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(S.duplicates_of(S.detect_layout(mock.Mock(root=str(self.root), docs_dir=None, scripts_dir=None,
                                                                    tests_dir=None)), S.UserDirs()), [])


if __name__ == "__main__":
    unittest.main()
