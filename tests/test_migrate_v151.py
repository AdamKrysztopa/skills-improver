"""Upgrade projects seeded by the v1.5.1 installer from commit 72c043f to 1.6: consent, hooks and merges."""

from __future__ import annotations

import hermetic  # noqa: F401
import json
import shutil
import subprocess
import unittest
from unittest import mock

from test_migrate_v12 import HERE, SKILL, S, MigrationBase, DETECT

FIXTURE = HERE / "fixtures/v1_5_1"
DETECTOR = ".claude/hooks/lesson_detect.py"
SESSION = ".claude/hooks/session_start_lessons.py"
LOCAL = ".claude/settings.local.json"


class SnapshotIsGenuine(unittest.TestCase):
    def test_installer_and_all_assets_match_the_release(self):
        for path in (FIXTURE / "scripts", FIXTURE / "assets" / "lessons-loop"):
            for file in sorted(p for p in path.rglob("*") if p.is_file() and p.suffix != ".pyc"):
                rel = file.relative_to(FIXTURE)
                proc = subprocess.run(["git", "show", f"72c043f:{SKILL.relative_to(HERE.parent) / rel}"],
                                      cwd=HERE, capture_output=True)
                if proc.returncode != 0:
                    self.skipTest("commit 72c043f is not in this clone")
                self.assertEqual(file.read_bytes(), proc.stdout, rel)


class UpgradeFromV151(MigrationBase):
    installer = FIXTURE / "scripts/seed_lessons.py"

    def setUp(self):
        super().setUp()
        self.fake_plugin = None

    def enable_plugin(self):
        claude = self.home / ".claude"
        where = claude / "plugins" / "cache" / "skills-improver" / "skill-improver" / "1.6.0"
        (where / "hooks").mkdir(parents=True)
        (where / "hooks" / "hooks.json").write_text(
            (SKILL.parent.parent / "hooks" / "hooks.json").read_text(encoding="utf-8"), encoding="utf-8")
        (claude / "plugins" / "installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": {
            "skill-improver@skills-improver": [{"scope": "user", "installPath": str(where), "version": "1.6.0"}]}}))
        (claude / "settings.json").write_text(json.dumps({"enabledPlugins": {"skill-improver@skills-improver": True}}))
        loop = where / "skills" / "skill-improver" / "assets" / "lessons-loop"
        loop.mkdir(parents=True)
        for part in ("dispatch", "hooks", "scripts"):
            shutil.copytree(S.ASSETS / part, loop / part, ignore=shutil.ignore_patterns("__pycache__"))

    def config(self):
        return json.loads(S.config_path(self.root).read_text(encoding="utf-8"))

    def test_the_consent_in_settings_local_json_moves_into_the_xdg_config_keeping_openrouter_systemone_jev_1_13(self):
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        local_before = (self.root / LOCAL).read_bytes()
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        config = self.config()
        self.assertEqual((config["provider"], config["model"]), ("openrouter", "jev-1.13"))
        self.assertEqual(config["runtimes"], {"claude": True, "codex": False, "antigravity": False},
                         "a 1.5.1 consent only ever covered Claude Code")
        self.assertIn("moves to the detector config", out)
        self.assertEqual((config["max_calls"], config["max_nudges"], config["include_reply"]), (30, 3, False))
        self.assertEqual(S.config_path(self.root).stat().st_mode & 0o777, 0o600)
        plan = DETECT.resolve_plan("openrouter", DETECT.load_config(S.config_path(self.root).parent))
        self.assertEqual((plan.wire, plan.model, plan.endpoint), ("systemone", "jev-1.13", DETECT.PROVIDERS["openrouter"][0]))
        self.assertEqual((self.root / LOCAL).read_bytes(), local_before, "without the plugin the local hooks keep working")
        self.assertEqual(S.detector_state(self.layout()), ("enabled", "openrouter"))

    def test_the_upgrade_installs_the_new_detector_and_its_modules_and_refreshes_the_session_hook(self):
        self.make_old_project("--seed", "--jev-provider", "typesafe")
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("KEPT AS YOU LEFT THEM", out)
        for name in ("lessons_runtime.py", "lesson_providers.py"):
            self.assertTrue((self.root / ".claude/hooks" / name).is_file(), name)
        self.assertIn("--runtime", (self.root / SESSION).read_text())
        self.assertIn("RUNTIME_CONTRACT", (self.root / DETECTOR).read_text())
        self.assertEqual(self.config()["provider"], "typesafe")
        self.assertEqual(self.config()["model"], "jev-1.13.0")
        self.assert_ledger_intact()

    def test_an_enabled_loop_registers_the_user_hooks_only_for_the_runtimes_the_owner_names(self):
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        with mock.patch.object(S, "tool_available", lambda runtime, dirs: runtime in ("codex", "antigravity")):
            rc, out = self.run_installer("--upgrade")
            self.assertEqual(rc, 0, out)
            self.assertFalse((self.home / ".codex/hooks.json").exists(), "the 1.5.1 consent covered Claude Code only")
            self.assertFalse((self.home / ".gemini/config/hooks.json").exists())
            rc, out = self.run_installer("--upgrade", "--runtimes", "all")
        self.assertEqual(rc, 0, out)
        dirs = S.UserDirs()
        self.assertIn(dirs.commands["codex"], (self.home / ".codex/hooks.json").read_text())
        self.assertIn(dirs.commands["antigravity"], (self.home / ".gemini/config/hooks.json").read_text())
        self.assertTrue((self.home / ".local/share/skill-improver/lessons_dispatch.py").is_file())
        self.probe.assert_not_called()

    def test_a_loop_that_never_enabled_detection_gets_no_config_and_no_user_files(self):
        self.make_old_project("--seed")
        with mock.patch.object(S, "tool_available", lambda runtime, dirs: True):
            rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        self.assertFalse(S.config_path(self.root).exists())
        self.assertFalse((self.home / ".codex").exists())
        self.assertFalse((self.home / ".local/share/skill-improver").exists())
        self.assertIn("DETECTOR PROVIDER — not chosen", out)
        self.assertIn("--detector-provider", out)

    def test_with_the_plugin_active_the_local_registration_is_removed_only_after_the_config_is_in_place(self):
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        settings = json.loads((self.root / LOCAL).read_text())
        settings["permissions"] = {"allow": ["Bash(ls)"]}
        settings["hooks"]["PostToolUse"].insert(0, {"matcher": "Write", "hooks": [{"type": "command", "command": "fmt.sh"}]})
        (self.root / LOCAL).write_text(json.dumps(settings))
        self.enable_plugin()
        rc, out = self.run_installer("--dry-run")
        self.assertIn("plugin hooks run the loop; local registration removed", out)
        self.assertEqual(S.config_path(self.root).exists(), False)
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        after = json.loads((self.root / LOCAL).read_text())
        self.assertEqual(after, {"permissions": {"allow": ["Bash(ls)"]},
                                 "hooks": {"PostToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "fmt.sh"}]}]}})
        self.assertEqual(self.config()["provider"], "openrouter")
        self.assertIn("remove Jev hooks", out)

    def test_with_the_plugin_active_an_unparseable_local_settings_file_still_enables_claude_and_the_report_says_so(self):
        self.make_old_project("--seed")
        self.enable_plugin()
        (self.root / LOCAL).write_text("{oops")
        for runtimes in ((), ("--runtimes", "claude")):
            rc, out = self.run_installer("--upgrade", "--detector-provider", "openrouter", *runtimes)
            self.assertEqual(rc, 0, out)
            self.assertTrue(self.config()["runtimes"]["claude"], "the plugin's hooks run detection for Claude Code")
            self.assertNotIn("NOT enabled for Claude Code", out)
            self.assertNotIn("nothing was recorded", out)
            self.assertNotIn("It is enabled nowhere", out)
            self.assertIn("The plugin's hooks run detection for Claude Code regardless", out)
            self.assertIn("UNPARSEABLE", out)
            self.assertIn("JEV-ASSISTED LESSON DETECTION", out)
        self.assertEqual((self.root / LOCAL).read_text(), "{oops")

    def test_the_manifest_records_the_data_contract_and_layout_the_engine_reads(self):
        self.make_old_project("--seed")
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        manifest = json.loads((self.root / ".claude/lessons-loop.json").read_text())
        self.assertEqual(manifest["contract"], S.DATA_CONTRACT)
        self.assertEqual(manifest["layout"], {"archive": "docs/LESSONS-ARCHIVE.md", "queue": "docs/lessons.md", "scripts": "scripts"})
        self.assertIn("components", manifest)

    def test_the_local_hooks_flag_keeps_the_registration_even_with_the_plugin(self):
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        self.enable_plugin()
        before = (self.root / LOCAL).read_bytes()
        rc, out = self.run_installer("--upgrade", "--claude-local-hooks")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.root / LOCAL).read_bytes(), before)

    def test_an_unparseable_settings_file_is_not_clobbered_when_the_plugin_takes_over(self):
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        (self.root / LOCAL).write_text("{oops")
        self.enable_plugin()
        rc, out = self.run_installer("--upgrade")
        self.assertEqual((self.root / LOCAL).read_text(), "{oops")

    def test_off_after_the_upgrade_stops_sending_everywhere_and_removes_the_local_hooks(self):
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        self.run_installer("--upgrade")
        rc, out = self.run_installer("--upgrade", "--detector-provider", "off")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.config()["provider"], "off")
        self.assertNotIn("hooks", json.loads((self.root / LOCAL).read_text()) if (self.root / LOCAL).exists() else {})
        for runtime in ("claude", "codex", "antigravity"):
            self.assertEqual(DETECT.effective_provider("openrouter", DETECT.load_config(S.config_path(self.root).parent), runtime), "")

    def test_a_two_line_project_edit_survives_the_upgrade(self):
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        path = self.root / DETECTOR
        text = path.read_text(encoding="utf-8")
        edited = text.replace("WORTHY_MIN = 0.6", "WORTHY_MIN = 0.7").replace("COOLDOWN_S = 600", "COOLDOWN_S = 900")
        self.assertNotEqual(edited, text)
        path.write_text(edited, encoding="utf-8")
        self.record_installed_base(path, version="1.5.1")
        rc, out = self.run_installer("--upgrade")
        live = path.read_text(encoding="utf-8")
        staged = list((self.root / S.MERGE_DIR).rglob("ours"))
        kept = "WORTHY_MIN = 0.7" in live and "COOLDOWN_S = 900" in live
        held = any("WORTHY_MIN = 0.7" in f.read_text() and "COOLDOWN_S = 900" in f.read_text() for f in staged)
        self.assertTrue(kept or held, out)
        self.assertNotEqual(live, "", out)

    def test_a_detector_reformatted_throughout_is_staged_with_the_way_to_take_the_shipped_version(self):
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        path = self.root / DETECTOR
        text = path.read_text(encoding="utf-8")
        reformatted = "\n".join(line + "  " if line.startswith(("MAX_", "STATE_", "WORTHY", "COOLDOWN", "TIMEOUT", "WINDOW"))
                                else line for line in text.splitlines()) + "\n"
        reformatted = reformatted.replace("MAX_CALLS = 30", "MAX_CALLS = (30)").replace("MAX_NUDGES = 3", "MAX_NUDGES = (3)")
        path.write_text(reformatted, encoding="utf-8")
        self.record_installed_base(path, version="1.5.1")
        rc, out = self.run_installer("--upgrade")
        self.assertIn("stage merge conflict", out)
        self.assertIn(f"move {DETECTOR} aside and re-run --upgrade", out)
        self.assertEqual(path.read_text(encoding="utf-8"), reformatted, "the project's own file is untouched while staged")
        self.assertTrue(list((self.root / S.MERGE_DIR).rglob("proposed")))
        path.rename(self.root / "aside.py")
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        self.assertEqual(path.read_text(encoding="utf-8"), S.render(self.layout(), {"src": "hooks/lesson_detect.py", "dest": DETECTOR,
                                                                                 "kind": "code", "part": "detector"}))


if __name__ == "__main__":
    unittest.main()
