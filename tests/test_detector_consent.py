"""Where a project's consent to send events to a decision-model provider lives, and how every runtime obeys it."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

from lessons_env import isolate

SKILL = Path(__file__).resolve().parent.parent / "plugins" / "skill-improver" / "skills" / "skill-improver"
_spec = importlib.util.spec_from_file_location("seed_lessons", SKILL / "scripts" / "seed_lessons.py")
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)
DETECT = S.load_detector()

OR_KEY = "sk-or-v1-" + "11aa" * 16
OPENAI_KEY = "sk-proj-" + "22bb" * 16
NO_KEYS = {"OPENROUTER_API_KEY": "", "TYPESAFE_API_KEY": "", "OPENAI_API_KEY": "", "GEMINI_API_KEY": "",
           "GOOGLE_API_KEY": ""}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "project"
        self.root.mkdir()
        self.paths = isolate(self, S, tools=("codex", "antigravity"))
        for target, effect in ((DETECT._OPENER, "open"),):
            net = mock.patch.object(target, effect, side_effect=AssertionError("network used"))
            net.start()
            self.addCleanup(net.stop)
        probe = mock.patch.object(S, "jev_probe", mock.Mock())
        probe.start()
        self.addCleanup(probe.stop)

    def run_installer(self, *args, env=None):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, **NO_KEYS, **(env or {})}), \
                contextlib.redirect_stdout(out):
            rc = S.main(["--root", str(self.root), *args])
        return rc, out.getvalue()

    def config(self):
        return json.loads(S.config_path(self.root).read_text(encoding="utf-8"))


class Consent(Base):
    def test_every_choice_is_recorded_in_a_private_config_outside_the_repository(self):
        rc, out = self.run_installer("--seed", "--detector-provider", "openai", "--detector-model", "gpt-6-luna",
                                     "--include-reply", "--runtimes", "claude,codex")
        self.assertEqual(rc, 0, out)
        path = S.config_path(self.root)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        config = self.config()
        self.assertEqual({k: v for k, v in config.items() if k not in ("repo", "code")},
                         {"v": 1, "provider": "openai", "model": "gpt-6-luna", "include_reply": True,
                          "max_calls": 30, "max_nudges": 3,
                          "runtimes": {"claude": True, "codex": True, "antigravity": False}})
        self.assertEqual(config["repo"], DETECT.R.identity(self.root))
        self.assertIn(".claude/hooks/lesson_detect.py", config["code"]["detect"])
        self.assertIn(".claude/hooks/session_start_lessons.py", config["code"]["start"])
        self.assertTrue(all(len(d) == 64 for group in config["code"].values() for d in group.values()))
        self.assertFalse(str(path).startswith(str(self.root)))
        loaded = DETECT.load_config(path.parent)
        self.assertEqual((loaded["provider"], loaded["model"], loaded["include_reply"]), ("openai", "gpt-6-luna", True))
        self.assertEqual(loaded["runtimes"], {"claude": True, "codex": True, "antigravity": False})

    def test_jev_provider_is_an_alias_and_the_default_model_is_the_providers_own(self):
        rc, out = self.run_installer("--seed", "--jev-provider", "gemini")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.config()["provider"], self.config()["model"]), ("gemini", "gemini-decision-1"))
        self.assertFalse(self.config()["include_reply"])

    def test_later_runs_change_only_what_they_name(self):
        self.run_installer("--seed", "--detector-provider", "openrouter", "--include-reply", "--runtimes", "claude")
        self.run_installer("--upgrade", "--detector-model", "vendor/decider-2")
        self.assertEqual((self.config()["provider"], self.config()["model"]), ("openrouter", "vendor/decider-2"))
        self.assertEqual((self.config()["include_reply"], self.config()["runtimes"]["codex"]), (True, False))
        self.run_installer("--upgrade", "--no-include-reply")
        self.assertFalse(self.config()["include_reply"])
        self.run_installer("--upgrade", "--detector-provider", "typesafe")
        self.assertEqual((self.config()["provider"], self.config()["model"]), ("typesafe", "jev-1.13.0"),
                         "a model belongs to its provider and does not follow a switch")
        self.run_installer("--upgrade", "--runtimes", "all")
        self.assertEqual(set(self.config()["runtimes"].values()), {True})

    def test_a_setting_a_user_edited_into_the_config_survives_a_later_run(self):
        self.run_installer("--seed", "--detector-provider", "openrouter")
        path = S.config_path(self.root)
        edited = {**self.config(), "threshold": 0.8, "max_calls": 12}
        path.write_text(json.dumps(edited))
        self.run_installer("--upgrade", "--detector-model", "x/y")
        self.assertEqual((self.config()["threshold"], self.config()["max_calls"]), (0.8, 12))

    def test_the_local_fallback_listens_for_replies_only_when_they_are_wanted(self):
        local = self.root / ".claude/settings.local.json"
        self.run_installer("--seed", "--detector-provider", "openrouter")
        self.assertNotIn("Stop", json.loads(local.read_text())["hooks"])
        self.run_installer("--upgrade", "--include-reply")
        stop = json.loads(local.read_text())["hooks"]["Stop"]
        self.assertTrue(stop[0]["hooks"][0]["command"].endswith("lesson_detect.py\" openrouter || true"))
        self.run_installer("--upgrade", "--no-include-reply")
        self.assertNotIn("Stop", json.loads(local.read_text())["hooks"])

    def test_unknown_runtimes_are_a_usage_error(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.run_installer("--seed", "--runtimes", "claude,vim")

    def test_switches_without_a_provider_record_nothing_and_say_so(self):
        rc, out = self.run_installer("--seed", "--include-reply", "--runtimes", "codex")
        self.assertEqual(rc, 0, out)
        self.assertFalse(S.config_path(self.root).exists())
        self.assertIn("apply once a provider is chosen", out)

    def test_a_dry_run_records_nothing_and_a_rolled_back_run_leaves_no_consent(self):
        rc, out = self.run_installer("--dry-run", "--detector-provider", "openrouter")
        self.assertEqual(rc, 0, out)
        self.assertFalse(S.config_path(self.root).exists())
        self.assertFalse(self.paths.state.exists())


class NothingChosen(Base):
    def test_the_installer_lists_visible_keys_by_name_proposes_models_and_changes_nothing(self):
        self.run_installer("--seed")
        rc, out = self.run_installer("--upgrade", env={"OPENROUTER_API_KEY": OR_KEY, "OPENAI_API_KEY": OPENAI_KEY})
        self.assertEqual(rc, 0, out)
        self.assertIn("DETECTOR PROVIDER — not chosen, so nothing is sent anywhere and this run changed nothing.", out)
        self.assertIn("OPENROUTER_API_KEY", out)
        self.assertIn("OPENAI_API_KEY", out)
        self.assertIn("jev-1.13", out)
        self.assertIn("gpt-6-luna", out)
        self.assertNotIn("gemini-decision-1", out, "only providers whose key is visible are proposed")
        self.assertIn("--list-models", out)
        for secret in (OR_KEY, OPENAI_KEY):
            self.assertNotIn(secret, out)
        self.assertFalse(S.config_path(self.root).exists())
        self.assertFalse((self.root / ".claude/settings.local.json").exists())
        self.assertFalse((self.paths.codex / "hooks.json").exists())

    def test_with_no_key_visible_every_provider_is_listed_with_the_variable_it_needs(self):
        self.run_installer("--seed")
        rc, out = self.run_installer("--upgrade")
        for provider in S.JEV_PROVIDERS:
            self.assertIn(provider, out)
        self.assertIn("(no key visible)", out)
        self.assertIn("keys visible (presence only): none", out)

    def test_list_models_prints_the_catalog_with_prices_and_writes_nothing(self):
        catalog = [("typesafe/jev-1.13", 0.0000005), ("vendor/decider-2", None)]
        out = io.StringIO()
        with mock.patch.object(S, "fetch_catalog", return_value=catalog), contextlib.redirect_stdout(out):
            self.assertEqual(S.main(["--list-models"]), 0)
        self.assertIn("typesafe/jev-1.13", out.getvalue())
        self.assertIn("$0.50", out.getvalue())
        self.assertIn("vendor/decider-2", out.getvalue())
        with mock.patch.object(S, "fetch_catalog", side_effect=OSError("offline")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(S.main(["--list-models"]), 1)


class Obedience(Base):
    """What the installed detector does with the config, in each runtime."""

    def load_installed_detector(self):
        spec = importlib.util.spec_from_file_location("installed_detect", self.root / ".claude/hooks/lesson_detect.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def payload(self, runtime):
        return {"claude": {"hook_event_name": "UserPromptSubmit", "session_id": "s", "cwd": str(self.root),
                           "prompt": "no, that is wrong again"},
                "codex": {"hook_event_name": "UserPromptSubmit", "session_id": "s", "cwd": str(self.root),
                          "prompt": "no, that is wrong again"},
                "antigravity": {"hookEventName": "PreInvocation", "conversationId": "s", "cwd": str(self.root),
                                "lastUserInput": "no, that is wrong again"}}[runtime]

    def invoke(self, module, runtime, argv_provider=None):
        argv = ["lesson_detect.py", *( [argv_provider] if argv_provider else []), "--runtime", runtime]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(sys, "stdin", io.StringIO(json.dumps(self.payload(runtime)))), \
                mock.patch.object(module, "run", return_value=None) as run, contextlib.redirect_stdout(io.StringIO()):
            module.main()
        return run

    def test_the_provider_comes_from_the_config_and_is_called_for_every_enabled_runtime(self):
        self.run_installer("--seed", "--detector-provider", "openai", "--runtimes", "claude,antigravity")
        module = self.load_installed_detector()
        self.assertEqual(self.invoke(module, "claude").call_args[0][2], "openai")
        self.assertEqual(self.invoke(module, "antigravity").call_args[0][2], "openai")
        self.assertFalse(self.invoke(module, "codex").called, "codex is switched off for this project")

    def test_the_config_wins_over_the_provider_on_an_older_hook_command_line(self):
        self.run_installer("--seed", "--detector-provider", "typesafe")
        module = self.load_installed_detector()
        self.assertEqual(self.invoke(module, "claude", "openrouter").call_args[0][2], "typesafe")

    def test_a_command_line_provider_still_works_for_a_project_that_has_no_config_yet(self):
        self.run_installer("--seed", "--detector-provider", "typesafe")
        S.config_path(self.root).unlink()
        module = self.load_installed_detector()
        self.assertEqual(self.invoke(module, "claude", "openrouter").call_args[0][2], "openrouter")
        self.assertFalse(self.invoke(module, "claude").called, "no provider anywhere means no call")

    def test_off_stops_every_runtime_at_once(self):
        self.run_installer("--seed", "--detector-provider", "openrouter")
        module = self.load_installed_detector()
        for runtime in ("claude", "codex", "antigravity"):
            self.assertTrue(self.invoke(module, runtime, "openrouter").called, runtime)
        rc, out = self.run_installer("--upgrade", "--detector-provider", "off")
        self.assertEqual(rc, 0, out)
        module = self.load_installed_detector()
        for runtime in ("claude", "codex", "antigravity"):
            self.assertFalse(self.invoke(module, runtime, "openrouter").called, runtime)
            self.assertFalse(self.invoke(module, runtime).called, runtime)

    def test_status_reads_the_provider_and_the_runtimes_from_the_config(self):
        self.run_installer("--seed", "--detector-provider", "gemini", "--runtimes", "claude")
        state = S.config_path(self.root).parent
        report = DETECT.status_report(None, env={}, project_dir=self.root, state_dir=state, now=1e9, probe=False,
                                      user_settings=self.paths.claude / "settings.json", codex_home=self.paths.codex,
                                      gemini_dir=self.paths.gemini, which=lambda name: None)
        self.assertEqual(report["provider"]["provider"], "gemini")
        self.assertIn("config: provider gemini · runtimes claude on, codex off, antigravity off · replies not sent",
                      report["text"])
        self.run_installer("--upgrade", "--detector-provider", "off")
        off = DETECT.status_report(None, env={}, project_dir=self.root, state_dir=state, now=1e9, probe=False,
                                   user_settings=self.paths.claude / "settings.json", codex_home=self.paths.codex,
                                   gemini_dir=self.paths.gemini, which=lambda name: None)
        self.assertEqual(off["rc"], 0)
        self.assertIn("provider off", off["text"])

    def test_status_recognises_the_plugins_hooks_instead_of_asking_for_a_local_registration(self):
        self.run_installer("--seed", "--detector-provider", "openrouter")
        (self.root / ".claude/settings.local.json").unlink()
        where = self.paths.claude / "plugins" / "cache" / "skills-improver" / "skill-improver" / "1.6.0"
        (where / "hooks").mkdir(parents=True)
        (where / "hooks" / "hooks.json").write_text((SKILL.parent.parent / "hooks" / "hooks.json").read_text())
        (self.paths.claude / "plugins" / "installed_plugins.json").write_text(json.dumps({"plugins": {
            "skill-improver@skills-improver": [{"installPath": str(where), "version": "1.6.0"}]}}))
        (self.paths.claude / "settings.json").write_text(json.dumps({"enabledPlugins": {"skill-improver@skills-improver": True}}))
        report = DETECT.status_report(None, env={}, project_dir=self.root, state_dir=S.config_path(self.root).parent,
                                      now=1e9, probe=False, user_settings=self.paths.claude / "settings.json",
                                      codex_home=self.paths.codex, gemini_dir=self.paths.gemini, which=lambda name: None)
        self.assertIn("hooks: Claude Code plugin skill-improver@skills-improver 1.6.0 routes events", report["text"])
        self.assertNotIn("not registered for openrouter", report["text"])
        self.assertTrue(report["runtimes"]["claude"]["registered"])
        (self.paths.claude / "settings.json").write_text(json.dumps({"enabledPlugins": {"skill-improver@skills-improver": False}}))
        report = DETECT.status_report(None, env={}, project_dir=self.root, state_dir=S.config_path(self.root).parent,
                                      now=1e9, probe=False, user_settings=self.paths.claude / "settings.json",
                                      codex_home=self.paths.codex, gemini_dir=self.paths.gemini, which=lambda name: None)
        self.assertIn("not registered for openrouter", report["text"])

    def test_status_lists_other_registrations_that_duplicate_the_loop_with_the_step_to_remove_them(self):
        self.run_installer("--seed", "--detector-provider", "openrouter")
        (self.root / ".codex").mkdir()
        (self.root / ".codex/hooks.json").write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{
            "type": "command", "command": "python3 .claude/hooks/lessons_for_agents.py codex"}]}]}}))
        report = DETECT.status_report("openrouter", env={}, project_dir=self.root, state_dir=S.config_path(self.root).parent,
                                      now=1e9, probe=False, user_settings=self.paths.claude / "settings.json",
                                      codex_home=self.paths.codex, gemini_dir=self.paths.gemini, which=lambda name: None)
        self.assertEqual([d["runtime"] for d in report["duplicates"]], ["codex"])
        self.assertIn("duplicate (codex): SessionStart runs lessons_for_agents.py", report["text"])
        self.assertIn("remove the hook that runs lessons_for_agents.py", report["text"])

    def status(self, provider=None):
        return DETECT.status_report(provider, env={}, project_dir=self.root, state_dir=S.config_path(self.root).parent,
                                    now=1e9, probe=False, user_settings=self.paths.claude / "settings.json",
                                    codex_home=self.paths.codex, gemini_dir=self.paths.gemini, which=lambda name: None)

    def test_status_still_lists_startup_duplicates_when_detection_is_off(self):
        self.run_installer("--seed", "--detector-provider", "openrouter")
        self.run_installer("--upgrade", "--detector-provider", "off")
        (self.root / ".codex").mkdir()
        (self.root / ".codex/hooks.json").write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{
            "type": "command", "command": "python3 .claude/hooks/lessons_for_agents.py codex"}]}]}}))
        report = self.status()
        self.assertIn("detector: off", report["text"])
        self.assertIn("duplicate (codex): SessionStart runs lessons_for_agents.py", report["text"])

    def test_a_user_wide_set_is_a_duplicate_only_for_projects_that_have_its_script_and_the_step_is_scoped(self):
        gemini = self.paths.gemini
        gemini.mkdir(parents=True)
        (gemini / "hooks.json").write_text(json.dumps({"project-lessons": {"SessionStart": [{
            "type": "command", "command": 'python3 "$(git rev-parse --show-toplevel)/.claude/hooks/lessons_for_agents.py" antigravity'}]}}))
        rows = DETECT.find_duplicates(self.root, codex_home=self.paths.codex, gemini_dir=gemini)
        self.assertEqual(rows, [], "this project has no lessons_for_agents.py, so the set is not about it")
        (self.root / ".claude/hooks").mkdir(parents=True)
        (self.root / ".claude/hooks/lessons_for_agents.py").write_text("")
        rows = DETECT.find_duplicates(self.root, codex_home=self.paths.codex, gemini_dir=gemini)
        self.assertEqual([(r["runtime"], r["scope"]) for r in rows], [("antigravity", "user")])
        self.assertIn("every project that has it", rows[0]["step"])
        self.assertNotIn(f'remove the "project-lessons" entry', rows[0]["step"])

    def test_a_hook_registered_without_runtime_that_gets_a_codex_payload_is_codex(self):
        self.assertEqual(DETECT._host_runtime({"hook_event_name": "UserPromptSubmit", "turn_id": "t", "model": "m"}), "codex")
        self.assertEqual(DETECT._host_runtime({"hook_event_name": "UserPromptSubmit", "session_id": "s"}), "claude")
        self.assertEqual(DETECT._host_runtime({"hookEventName": "PreInvocation"}), "antigravity")
        self.assertEqual(DETECT._arguments(["openrouter"]), ("", "openrouter"))


if __name__ == "__main__":
    unittest.main()
