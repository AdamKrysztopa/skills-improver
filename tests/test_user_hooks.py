"""Registering the dispatcher in ~/.codex/hooks.json and ~/.gemini/config/hooks.json, and the skills that go with it."""

from __future__ import annotations

import hermetic  # noqa: F401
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


CODEX_CMD = "python3 -I /h/.local/share/skill-improver/lessons_dispatch.py codex"
AGY_CMD = "python3 -I /h/.local/share/skill-improver/lessons_dispatch.py antigravity"


class Plans(unittest.TestCase):
    def test_codex_gets_one_appended_group_per_event_and_nothing_else_moves(self):
        changed, merged, notes = S.plan_codex_hooks(copy.deepcopy(CODEX_FILE), CODEX_CMD, install=True)
        self.assertEqual(changed, list(S.CODEX_EVENTS))
        for event, groups in CODEX_FILE["hooks"].items():
            self.assertEqual(merged["hooks"][event][:len(groups)], groups, "existing groups keep their positions")
        self.assertEqual(merged["description"], "mine")
        for event in S.CODEX_EVENTS:
            ours = merged["hooks"][event][-1]["hooks"]
            self.assertEqual(ours, [{"type": "command", "command": CODEX_CMD, "timeout": 10}])
        self.assertNotIn("PostToolUse", {e for e in CODEX_FILE["hooks"]})
        self.assertEqual(len(merged["hooks"]["SessionStart"]), 3)

    def test_the_registered_commands_start_python_isolated_with_an_absolute_path(self):
        dirs = S.UserDirs()
        for name, command in dirs.commands.items():
            self.assertTrue(command.startswith("python3 -I /"), command)
            self.assertTrue(command.endswith(f"lessons_dispatch.py {name}"), command)
            self.assertNotIn("~", command)

    def test_codex_registration_is_idempotent_and_uninstall_removes_only_ours(self):
        _, once, _ = S.plan_codex_hooks(copy.deepcopy(CODEX_FILE), CODEX_CMD, install=True)
        changed, twice, _ = S.plan_codex_hooks(copy.deepcopy(once), CODEX_CMD, install=True)
        self.assertEqual((changed, twice), ([], once))
        gone, restored, notes = S.plan_codex_hooks(copy.deepcopy(once), CODEX_CMD, install=False)
        self.assertEqual(sorted(gone), sorted(S.CODEX_EVENTS))
        self.assertEqual(restored, CODEX_FILE, "events that had no hooks before are gone again")
        self.assertEqual(notes, [])
        self.assertEqual(S.plan_codex_hooks(copy.deepcopy(CODEX_FILE), CODEX_CMD, install=False), ([], CODEX_FILE, []))

    def test_a_foreign_group_added_after_ours_keeps_its_index_when_ours_is_removed(self):
        _, once, _ = S.plan_codex_hooks(copy.deepcopy(CODEX_FILE), CODEX_CMD, install=True)
        later = {"hooks": [{"type": "command", "command": "late.sh"}]}
        once["hooks"]["Stop"].append(copy.deepcopy(later))
        _, merged, notes = S.plan_codex_hooks(copy.deepcopy(once), CODEX_CMD, install=False)
        self.assertEqual(merged["hooks"]["Stop"], [{"hooks": []}, later], "the later group stays at index 1")
        self.assertTrue(any("keeps the trust" in n for n in notes))
        self.assertEqual(merged["hooks"]["SessionStart"], CODEX_FILE["hooks"]["SessionStart"])

    def test_a_foreign_handler_after_ours_in_one_group_is_not_moved_so_ours_stays_and_is_reported(self):
        mixed = {"hooks": {"Stop": [{"hooks": [S._handler(CODEX_CMD), dict(ORCA)]}]}}
        changed, merged, notes = S.plan_codex_hooks(copy.deepcopy(mixed), CODEX_CMD, install=False)
        self.assertEqual((changed, merged), ([], mixed))
        self.assertTrue(any("trust key" in n for n in notes))

    def test_a_foreign_handler_before_ours_in_a_group_is_unaffected_by_removing_ours(self):
        mixed = {"hooks": {"Stop": [{"matcher": "x", "hooks": [dict(ORCA), S._handler(CODEX_CMD)]}]}}
        _, merged, _ = S.plan_codex_hooks(copy.deepcopy(mixed), CODEX_CMD, install=False)
        self.assertEqual(merged, {"hooks": {"Stop": [{"matcher": "x", "hooks": [dict(ORCA)]}]}})

    def test_a_command_of_the_owner_that_merely_wraps_the_dispatcher_is_not_ours_and_is_refused_not_replaced(self):
        wrapped = {"hooks": {"Stop": [{"hooks": [{"type": "command", "timeout": 3, "command":
                                                  "python3 -I /h/.local/share/skill-improver/lessons_dispatch.py codex; other-tool"}]}]}}
        for install in (True, False):
            with self.subTest(install=install), self.assertRaises(ValueError) as caught:
                S.plan_codex_hooks(copy.deepcopy(wrapped), CODEX_CMD, install=install)
            self.assertIn("not the entry this installer writes", str(caught.exception))

    def test_codex_shapes_that_are_not_merged_into_are_refused(self):
        for bad in ({"hooks": []}, {"hooks": {"Stop": {}}}, {"hooks": {"Stop": ["x"]}}, {"hooks": {"Stop": [{"hooks": 1}]}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                S.plan_codex_hooks(bad, CODEX_CMD, install=True)

    def test_antigravity_gets_one_named_set_and_the_others_survive_untouched(self):
        changed, merged, _ = S.plan_agy_hooks(copy.deepcopy(AGY_FILE), AGY_CMD, install=True)
        self.assertEqual(changed, list(S.AGY_EVENTS))
        for name, entry in AGY_FILE.items():
            self.assertEqual(merged[name], entry)
        ours = merged["skill-improver"]
        handler = lambda event: {"type": "command", "command": f"{AGY_CMD} {event}", "timeout": 10}  # noqa: E731
        self.assertEqual(ours["SessionStart"], [handler("SessionStart")])
        self.assertEqual(ours["PreInvocation"], [handler("PreInvocation")])
        self.assertEqual(ours["Stop"], [handler("Stop")])
        self.assertEqual(ours["PostToolUse"], [{"matcher": "*", "hooks": [handler("PostToolUse")]}])
        self.assertEqual(list(merged)[-1], "skill-improver")

    def test_each_antigravity_registration_names_its_event_so_a_payload_without_one_still_routes(self):
        _, merged, _ = S.plan_agy_hooks({}, AGY_CMD, install=True)
        for event in S.AGY_EVENTS:
            commands = [h["command"] for h in S._agy_handlers(merged["skill-improver"][event])]
            self.assertEqual(commands, [f"{AGY_CMD} {event}"])

    def test_an_unbound_antigravity_registration_of_ours_is_rebound_in_place_and_still_uninstalls(self):
        unbound = {"skill-improver": {event: [{"type": "command", "command": AGY_CMD, "timeout": 10}]
                                      for event in S.AGY_EVENTS if event != "PostToolUse"}}
        unbound["skill-improver"]["PostToolUse"] = [{"matcher": "*", "hooks": [{"type": "command", "command": AGY_CMD,
                                                                                "timeout": 10}]}]
        changed, merged, _ = S.plan_agy_hooks(copy.deepcopy(unbound), AGY_CMD, install=True)
        self.assertEqual(changed, list(S.AGY_EVENTS))
        _, fresh, _ = S.plan_agy_hooks({}, AGY_CMD, install=True)
        self.assertEqual(merged, fresh)
        gone, left, _ = S.plan_agy_hooks(copy.deepcopy(unbound), AGY_CMD, install=False)
        self.assertEqual((gone, left), (list(S.AGY_EVENTS), {}))

    def test_antigravity_registration_is_idempotent_keeps_a_user_disable_and_uninstalls_only_itself(self):
        _, once, _ = S.plan_agy_hooks(copy.deepcopy(AGY_FILE), AGY_CMD, install=True)
        self.assertEqual(S.plan_agy_hooks(copy.deepcopy(once), AGY_CMD, install=True), ([], once, []))
        once["skill-improver"]["enabled"] = False
        self.assertEqual(S.plan_agy_hooks(copy.deepcopy(once), AGY_CMD, install=True), ([], once, []))
        gone, restored, _ = S.plan_agy_hooks(copy.deepcopy(once), AGY_CMD, install=False)
        self.assertEqual(restored, AGY_FILE)
        self.assertTrue(gone)
        self.assertEqual(S.plan_agy_hooks(copy.deepcopy(AGY_FILE), AGY_CMD, install=False), ([], AGY_FILE, []))
        with self.assertRaises(ValueError):
            S.plan_agy_hooks({"skill-improver": []}, AGY_CMD, install=True)

    def test_a_handler_the_owner_added_to_our_antigravity_set_survives_install_and_uninstall(self):
        _, once, _ = S.plan_agy_hooks({}, AGY_CMD, install=True)
        mine = {"type": "command", "command": "my-stop.sh"}
        once["skill-improver"]["Stop"].append(mine)
        once["skill-improver"]["Extra"] = [dict(mine)]
        changed, again, _ = S.plan_agy_hooks(copy.deepcopy(once), AGY_CMD, install=True)
        self.assertEqual((changed, again), ([], once))
        _, gone, _ = S.plan_agy_hooks(copy.deepcopy(once), AGY_CMD, install=False)
        self.assertEqual(gone, {"skill-improver": {"Stop": [mine], "Extra": [mine]}})

    def test_an_antigravity_handler_that_only_wraps_the_dispatcher_is_refused(self):
        wrapped = {"skill-improver": {"Stop": [{"type": "command", "command": AGY_CMD + " && other"}]}}
        with self.assertRaises(ValueError):
            S.plan_agy_hooks(copy.deepcopy(wrapped), AGY_CMD, install=True)

    def test_the_shapes_match_what_the_runtimes_documentation_and_status_check_recognise(self):
        _, codex, _ = S.plan_codex_hooks({}, CODEX_CMD, install=True)
        _, agy, _ = S.plan_agy_hooks({}, AGY_CMD, install=True)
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
        with mock.patch.dict(os.environ, isolated), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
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
            self.assertEqual(codex["hooks"][event][-1]["hooks"][0]["command"], S.UserDirs().commands["codex"])
        for name, entry in AGY_FILE.items():
            self.assertEqual(agy[name], entry)
        self.assertEqual(agy["skill-improver"]["Stop"][0]["command"], S.UserDirs().commands["antigravity"] + " Stop")
        dispatcher = self.paths.home / ".local" / "share" / "skill-improver" / "lessons_dispatch.py"
        self.assertEqual(dispatcher.read_text(), (SKILL / "assets/lessons-loop/dispatch/lessons_dispatch.py").read_text())
        self.assertTrue(dispatcher.stat().st_mode & stat.S_IXUSR)
        engine = dispatcher.parent / "lib" / S.engine_version()
        for name, source in S.ENGINE_SOURCES.items():
            self.assertEqual((engine / name).read_text(), source.read_text(),
                             f"{name}: the installer-owned engine is the shipped file, byte for byte")
        self.assertEqual(sorted(p.name for p in engine.iterdir()), sorted(S.ENGINE_SOURCES))
        self.assertFalse((dispatcher.parent / "lessons_runtime.py").exists())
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
        self.assertIn(S.UserDirs().commands["codex"], (self.paths.codex / "hooks.json").read_text())
        dispatcher = self.paths.home / ".local/share/skill-improver/lessons_dispatch.py"
        prompt = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "cwd": str(self.root),
                  "prompt": "no, that is wrong again, please check it"}
        proc = subprocess.run([sys.executable, str(dispatcher), "codex"], input=json.dumps(prompt), capture_output=True,
                              text=True, env={**os.environ, "OPENROUTER_API_KEY": KEY})
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        self.assertFalse((self.paths.state / "lessons-loop" / "skew-notice.json").exists())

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
        self.assertIn(S.UserDirs().commands["codex"], out, "the manual entry is printed")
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

    def test_the_entry_skills_come_with_every_install_for_the_tools_that_exist_and_can_be_refused(self):
        rc, out = self.install("--seed")
        self.assertEqual(rc, 0, out)
        self.assertTrue((self.paths.home / ".agents/skills/lessons-loop/SKILL.md").exists())
        self.assertTrue((self.paths.gemini / "skills/lessons-loop/SKILL.md").exists())
        self.assertFalse((self.paths.codex / "hooks.json").exists(), "skills do not imply hooks or a provider")
        self.assertIn("DETECTOR PROVIDER — not chosen", out, "a fresh seed lists the keys and models it would propose")
        other = self.paths.home / "again"
        other.mkdir()
        with mock.patch.dict(os.environ, {"HOME": str(other)}):
            self.install("--upgrade", "--detector-provider", "openrouter", "--no-user-skills")
        self.assertFalse((other / ".agents").exists())

    def test_a_dry_run_on_a_fresh_project_proposes_a_provider_and_a_model_per_visible_key(self):
        rc, out = self.install("--dry-run", env={"OPENROUTER_API_KEY": KEY})
        self.assertEqual(rc, 0, out)
        self.assertIn("DETECTOR PROVIDER — not chosen", out)
        self.assertIn("openrouter  model jev-1.13", out)
        self.assertNotIn(KEY, out)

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
        self.assertEqual(sorted(p.name for p in (self.paths.home / ".local/share/skill-improver").rglob("*")), [], rc)
        self.assertFalse((self.paths.home / ".agents/skills/lessons-loop").exists())
        self.assertFalse((self.paths.gemini / "skills/lessons-loop").exists())
        self.assertEqual(mine.read_text(), "keep\n")
        again = io.StringIO()
        with contextlib.redirect_stdout(again):
            self.assertEqual(S.main(["--uninstall-user-hooks"]), 0)
        self.assertIn("nothing of ours", again.getvalue())

    def uninstall(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = S.main(["--uninstall-user-hooks", *args])
        return rc, out.getvalue()

    def test_a_dry_run_of_the_uninstall_changes_nothing_and_says_what_it_would_do(self):
        self.put(self.paths.codex / "hooks.json", CODEX_FILE)
        self.install("--seed", "--detector-provider", "openrouter")
        before = {p: p.read_bytes() for p in self.paths.home.rglob("*") if p.is_file()}
        rc, out = self.uninstall("--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("would remove", out)
        self.assertEqual({p: p.read_bytes() for p in self.paths.home.rglob("*") if p.is_file()}, before)

    def test_the_uninstall_keeps_the_dispatcher_while_a_registration_still_names_it(self):
        self.install("--seed", "--detector-provider", "openrouter")
        (self.paths.gemini / "hooks.json").write_text("{broken")
        rc, out = self.uninstall()
        self.assertEqual(rc, 1, out)
        dispatcher = self.paths.home / ".local/share/skill-improver/lessons_dispatch.py"
        self.assertTrue(dispatcher.is_file(), "the registration that remains still runs it")
        self.assertTrue((dispatcher.parent / "lib" / S.engine_version() / "lesson_detect.py").is_file(),
                        "the engine the remaining registration runs stays with it")
        self.assertIn("stays at", out)
        self.assertNotIn(S.UserDirs().commands["codex"], (self.paths.codex / "hooks.json").read_text())
        (self.paths.gemini / "hooks.json").write_text("{}")
        rc, out = self.uninstall()
        self.assertEqual(rc, 0, out)
        self.assertFalse(dispatcher.exists())

    def test_the_uninstall_removes_the_registrations_of_every_codex_profile_it_made(self):
        other = self.paths.home / "other-codex"
        self.install("--seed", "--detector-provider", "openrouter")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(other)}):
            rc, out = self.install("--upgrade", "--detector-provider", "openrouter")
            self.assertEqual(rc, 0, out)
        self.assertIn("lessons_dispatch.py", (other / "hooks.json").read_text())
        rc, out = self.uninstall()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("lessons_dispatch.py", (other / "hooks.json").read_text())
        self.assertNotIn("lessons_dispatch.py", (self.paths.codex / "hooks.json").read_text())
        self.assertFalse((self.paths.home / ".local/share/skill-improver/lessons_dispatch.py").exists())

    def test_the_profile_record_is_written_before_any_hooks_file_so_an_interrupted_install_strands_nothing(self):
        other = self.paths.home / "other-codex"
        order = []
        real_registry, real_hooks = S.record_registry, S.write_hooks_file

        def registry(journal, dirs, registered):
            order.append("registry")
            return real_registry(journal, dirs, registered)

        def hooks(journal, row, *, install):
            order.append("hooks")
            if len(order) > 2:
                raise OSError("interrupted")
            return real_hooks(journal, row, install=install)

        with mock.patch.dict(os.environ, {"CODEX_HOME": str(other)}), mock.patch.object(S, "record_registry", registry), \
                mock.patch.object(S, "write_hooks_file", hooks):
            rc, out = self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(order[0], "registry")
        self.assertEqual(order.count("registry"), 1)
        self.assertEqual(rc, 1, out)

    def test_an_install_that_dies_between_the_hooks_and_the_end_leaves_a_record_that_finds_them(self):
        other = self.paths.home / "other-codex"
        real_verify = S.verify_dispatcher
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(other)}), \
                mock.patch.object(S.Journal, "rollback", lambda journal: None), \
                mock.patch.object(S, "verify_dispatcher", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.install("--seed", "--detector-provider", "openrouter")
        self.assertIn("lessons_dispatch.py", (other / "hooks.json").read_text(), "the hooks were published")
        self.assertIn(str(other / "hooks.json"), (self.paths.home / ".local/share/skill-improver/registered.json").read_text())
        rc, out = self.uninstall()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("lessons_dispatch.py", (other / "hooks.json").read_text())

    def test_the_uninstall_finds_the_hooks_of_this_profile_by_exact_command_when_there_is_no_record(self):
        self.install("--seed", "--detector-provider", "openrouter")
        (self.paths.home / ".local/share/skill-improver/registered.json").unlink()
        self.assertIn(S.UserDirs().commands["codex"], (self.paths.codex / "hooks.json").read_text())
        rc, out = self.uninstall()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("lessons_dispatch.py", (self.paths.codex / "hooks.json").read_text())
        self.assertNotIn("lessons_dispatch.py", (self.paths.gemini / "hooks.json").read_text())
        self.assertFalse((self.paths.home / ".local/share/skill-improver/lib").exists())

    def test_upgrading_replaces_the_engine_of_the_old_version_and_keeps_the_dispatchers_path(self):
        self.install("--seed", "--detector-provider", "openrouter")
        lib = self.paths.home / ".local/share/skill-improver/lib"
        stale = lib / "0.0.1"
        stale.mkdir()
        (stale / "lesson_detect.py").write_text("old")
        rc, out = self.install("--upgrade", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertEqual([p.name for p in lib.iterdir()], [S.engine_version()])

    def test_a_removal_that_would_move_a_foreign_trusted_group_leaves_an_empty_slot_and_says_so(self):
        self.install("--seed", "--detector-provider", "openrouter")
        document = self.read(self.paths.codex / "hooks.json")
        late = {"hooks": [{"type": "command", "command": "late.sh"}]}
        document["hooks"]["Stop"].append(late)
        self.put(self.paths.codex / "hooks.json", document)
        rc, out = self.uninstall()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read(self.paths.codex / "hooks.json")["hooks"]["Stop"], [{"hooks": []}, late])
        self.assertIn("keeps the trust", out)

    def test_a_symlinked_hooks_file_stays_a_symlink_and_its_target_is_what_changes(self):
        target = self.paths.home / "dotfiles" / "codex-hooks.json"
        self.put(target, CODEX_FILE)
        self.paths.codex.mkdir(parents=True)
        (self.paths.codex / "hooks.json").symlink_to(target)
        rc, out = self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertTrue((self.paths.codex / "hooks.json").is_symlink())
        self.assertIn("lessons_dispatch.py", target.read_text())
        rc, out = self.uninstall()
        self.assertTrue((self.paths.codex / "hooks.json").is_symlink())
        self.assertEqual(self.read(target), CODEX_FILE)

    def test_a_hooks_file_is_published_by_one_rename_so_no_reader_ever_finds_it_missing(self):
        self.put(self.paths.codex / "hooks.json", CODEX_FILE)
        real = S.replace_checked
        displaced = []

        def watch(path, *args, **kwargs):
            displaced.append(Path(path).name)
            return real(path, *args, **kwargs)

        with mock.patch.object(S, "replace_checked", watch):
            rc, out = self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("hooks.json", displaced)
        self.assertNotIn("lessons_dispatch.py", displaced)

    def test_the_lock_is_held_from_planning_to_the_end_of_a_rollback(self):
        held = []

        def free():
            with mock.patch.object(S, "INSTALL_LOCK_WAIT_S", 0.05), S.install_lock() as got:
                return got

        real_rollback = S.Journal.rollback

        def rollback(journal):
            held.append(("rollback", not free()))
            return real_rollback(journal)

        def verify(dirs):
            held.append(("verify", not free()))
            return ["the dispatcher broke"]

        with mock.patch.object(S, "verify_dispatcher", verify), mock.patch.object(S.Journal, "rollback", rollback):
            rc, out = self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(rc, 1, out)
        self.assertEqual(held, [("verify", True), ("rollback", True)])
        self.assertTrue(free())

    def test_a_consent_change_made_while_this_run_planned_is_not_overwritten_by_its_stale_plan(self):
        self.install("--seed", "--detector-provider", "openrouter")
        real = S.planned_config

        def plan(*args, **kwargs):
            result = real(*args, **kwargs)
            path = S.config_path(self.root)
            path.write_text(json.dumps({**json.loads(path.read_text()), "provider": "off"}))
            return result

        with mock.patch.object(S, "planned_config", plan):
            rc, out = self.install("--upgrade", "--detector-provider", "typesafe")
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.read(S.config_path(self.root))["provider"], "off", "the other run's revocation stands")

    def test_a_command_of_the_owners_that_only_wraps_the_dispatcher_is_left_alone_and_reported(self):
        wrapped = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command":
                                                  f"{S.UserDirs().commands['codex']} && other-tool"}]}]}}
        self.put(self.paths.codex / "hooks.json", wrapped)
        rc, out = self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read(self.paths.codex / "hooks.json"), wrapped)
        self.assertIn("not the entry this installer writes", out)

    def test_two_installers_cannot_edit_the_files_at_once(self):
        self.put(self.paths.codex / "hooks.json", CODEX_FILE)
        with S.install_lock() as first, mock.patch.object(S, "INSTALL_LOCK_WAIT_S", 0.2):
            self.assertTrue(first)
            rc, out = self.install("--seed", "--detector-provider", "openrouter")
        self.assertEqual(rc, 1, out)
        self.assertIn("another install is changing", out)
        self.assertEqual(self.read(self.paths.codex / "hooks.json"), CODEX_FILE)
        self.assertFalse(S.config_path(self.root).exists())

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
        hook = {"command": S.UserDirs().commands["codex"], "trustStatus": "untrusted"}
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
        self.assertIn(f'the "project-lessons" set in {self.paths.gemini / "hooks.json"} runs project-lessons.py for every project '
                      "that has it; remove it only once each of them has the loop's own hook", out)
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
