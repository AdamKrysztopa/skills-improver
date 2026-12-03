"""What the installer does when a route cannot be enabled, and which records it accepts as the owner's consent."""

from __future__ import annotations

import hermetic  # noqa: F401
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest import mock

import test_detector_consent as consent
import test_migrate_v151 as v151

DETECT, S, LOCAL = consent.DETECT, consent.S, v151.LOCAL

GIT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull}


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, env={**os.environ, **GIT})


class LegacyConsent(v151.MigrationBase):
    """Only a registration that is the owner's own counts as consent when 1.5.1 settings are read."""

    installer = v151.FIXTURE / "scripts/seed_lessons.py"

    def config(self):
        return json.loads(S.config_path(self.root).read_text(encoding="utf-8"))

    def test_a_tracked_settings_local_json_is_not_taken_as_consent(self):
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        self.git_init()
        git(self.root, "add", "-f", LOCAL)
        git(self.root, "commit", "-q", "-m", "someone committed it")
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        self.assertFalse(S.config_path(self.root).exists(), "a repository file cannot enable paid calls")
        self.assertIn("tracked by git", out)
        self.assertIn("not read as your consent", out)

    def test_a_settings_file_others_can_write_is_not_taken_as_consent(self):
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        (self.root / LOCAL).chmod(0o666)
        rc, out = self.run_installer("--upgrade")
        self.assertFalse(S.config_path(self.root).exists())
        self.assertIn("not private to this user", out)

    def test_a_personal_registration_migrates_for_claude_only_and_says_so(self):
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        self.git_init()
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.config()["runtimes"], {"claude": True, "codex": False, "antigravity": False})
        self.assertIn("moves to the detector config", out)


class FailurePathsNeverEnable(consent.Base):
    def track_local_settings(self):
        git(self.root, "init", "-q")
        local = self.root / ".claude/settings.local.json"
        local.parent.mkdir(parents=True)
        local.write_text("{}")
        git(self.root, "add", "-f", ".claude/settings.local.json")
        git(self.root, "commit", "-q", "-m", "tracked")

    def test_a_refused_local_registration_does_not_enable_claude_and_the_report_says_which_runtimes_are_on(self):
        self.track_local_settings()
        rc, out = self.run_installer("--seed", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertIn("NOT enabled for Claude Code", out)
        self.assertIn("It is enabled for codex, antigravity", out)
        self.assertEqual(self.config()["runtimes"], {"claude": False, "codex": True, "antigravity": True})
        self.assertIn("not enabled: REFUSED", out)

    def test_when_claude_was_the_only_runtime_asked_for_nothing_is_recorded(self):
        self.track_local_settings()
        rc, out = self.run_installer("--seed", "--detector-provider", "openrouter", "--runtimes", "claude")
        self.assertEqual(rc, 0, out)
        self.assertFalse(S.config_path(self.root).exists())
        self.assertIn("enabled nowhere", out)
        self.assertFalse((self.paths.codex / "hooks.json").exists())

    def test_an_unparseable_local_settings_file_does_not_enable_claude_either(self):
        (self.root / ".claude").mkdir()
        (self.root / ".claude/settings.local.json").write_text("{oops")
        rc, out = self.run_installer("--seed", "--detector-provider", "typesafe")
        self.assertEqual(self.config()["runtimes"]["claude"], False)
        self.assertEqual((self.root / ".claude/settings.local.json").read_text(), "{oops")

    def test_runtimes_codex_alone_registers_no_claude_hooks_and_the_table_says_claude_is_off(self):
        rc, out = self.run_installer("--seed", "--detector-provider", "openrouter", "--runtimes", "codex")
        self.assertEqual(rc, 0, out)
        local = self.root / ".claude/settings.local.json"
        self.assertNotIn("lesson_detect.py", local.read_text() if local.exists() else "")
        self.assertIn("claude is switched off for this project", out)

    def test_a_monorepo_sub_root_gets_its_own_consent_record_even_when_the_parent_chose_the_same_provider(self):
        git(self.root, "init", "-q")
        rc, out = self.run_installer("--seed", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        sub = self.root / "pkg" / "a"
        sub.mkdir(parents=True)
        original = self.root
        self.root = sub
        try:
            rc, out = self.run_installer("--seed", "--detector-provider", "openrouter")
        finally:
            self.root = original
        self.assertEqual(rc, 0, out)
        record = S.config_path(sub)
        self.assertTrue(record.exists(), "the sub-root's consent record was skipped")
        self.assertNotEqual(record, S.config_path(self.root))
        self.assertEqual(json.loads(record.read_text())["repo"]["root"], "pkg/a")

    def test_the_uninstall_reports_a_removed_skill_even_when_its_folder_cannot_be_removed(self):
        self.run_installer("--seed")
        skill = self.paths.home / ".agents/skills/lessons-loop"
        (skill / ".DS_Store").write_text("x")
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            S.main(["--uninstall-user-hooks"])
        self.assertIn(f"{skill / 'SKILL.md'} (removed)", out.getvalue())


class PluginScope(consent.Base):
    def plugin(self, entry, enabled=None, project_settings=None):
        claude = self.paths.claude
        where = claude / "plugins" / "cache" / "skill-improver"
        (where / "hooks").mkdir(parents=True, exist_ok=True)
        (where / "hooks" / "hooks.json").write_text('{"hooks": {"Stop": [{"hooks": [{"command": "x lessons_dispatch.py"}]}]}}')
        (claude / "plugins" / "installed_plugins.json").write_text(json.dumps({"plugins": {
            "skill-improver@m": [{"installPath": str(where), "version": "1.6.0", **entry}]}}))
        (claude / "settings.json").write_text(json.dumps({"enabledPlugins": enabled if enabled is not None else {}}))
        if project_settings is not None:
            (self.root / ".claude").mkdir(exist_ok=True)
            (self.root / ".claude/settings.json").write_text(json.dumps({"enabledPlugins": project_settings}))

    def found(self):
        return DETECT.claude_plugin(self.paths.claude, self.root)

    def test_a_plugin_installed_for_another_project_is_not_active_here(self):
        other = self.root.parent / "other"
        other.mkdir()
        self.plugin({"scope": "project", "projectPath": str(other)}, {"skill-improver@m": True})
        self.assertIsNone(self.found())
        self.plugin({"scope": "project", "projectPath": str(self.root)}, {"skill-improver@m": True})
        self.assertIsNotNone(self.found())

    def test_nothing_enabling_it_means_it_is_not_active(self):
        self.plugin({"scope": "user"}, {})
        self.assertIsNone(self.found())
        self.plugin({"scope": "user"}, {"skill-improver@m": True})
        self.assertIsNotNone(self.found())

    def test_a_project_setting_can_switch_a_user_plugin_off_for_this_project_only(self):
        self.plugin({"scope": "user"}, {"skill-improver@m": True}, project_settings={"skill-improver@m": False})
        self.assertIsNone(self.found())

    def test_claude_config_dir_names_the_profile_whose_records_decide_whether_the_plugin_is_active(self):
        self.plugin({"scope": "user"}, {})
        self.assertIsNone(S.claude_plugin(self.root), "not enabled in the default profile")
        other = self.paths.home / "profile2"
        (other / "plugins").mkdir(parents=True)
        (other / "plugins" / "installed_plugins.json").write_text(
            (self.paths.claude / "plugins" / "installed_plugins.json").read_text())
        (other / "settings.json").write_text(json.dumps({"enabledPlugins": {"skill-improver@m": True}}))
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(other)}):
            self.assertIsNotNone(S.claude_plugin(self.root), "enabled in the profile Claude Code actually uses")
            self.assertEqual(S.claude_dir(), other)
            self.assertEqual(DETECT.claude_config_dir(), other)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "relative/dir"}):
            self.assertEqual(S.claude_dir(), self.paths.claude, "only an absolute path names a profile")
            self.assertIsNone(S.claude_plugin(self.root))

    def test_upgrading_a_project_the_plugin_does_not_cover_keeps_its_local_registration(self):
        self.run_installer("--seed", "--detector-provider", "openrouter")
        other = self.root.parent / "other"
        other.mkdir()
        self.plugin({"scope": "project", "projectPath": str(other)}, {"skill-improver@m": True})
        before = (self.root / ".claude/settings.local.json").read_bytes()
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.root / ".claude/settings.local.json").read_bytes(), before)

    def test_a_plugin_that_cannot_run_this_project_does_not_retire_the_local_registration(self):
        self.run_installer("--seed", "--detector-provider", "openrouter")
        self.plugin({"scope": "user"}, {"skill-improver@m": True})
        before = (self.root / ".claude/settings.local.json").read_bytes()
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 1, out)
        self.assertIn("claude:", out)
        self.assertEqual((self.root / ".claude/settings.local.json").read_bytes(), before,
                         "the cutover is rolled back instead of leaving no route")


if __name__ == "__main__":
    unittest.main()
