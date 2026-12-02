"""The stable dispatcher behind the Claude Code plugin hooks and the Codex and Antigravity user hooks."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from test_lessons_runtime import conforms, git_main, git_worktree, schema

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent / "plugins" / "skill-improver" / "skills" / "skill-improver" / "assets" / "lessons-loop"
DISPATCH = ASSETS / "dispatch" / "lessons_dispatch.py"
_spec = importlib.util.spec_from_file_location("lessons_dispatch", DISPATCH)
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)
_rt = importlib.util.spec_from_file_location("lessons_runtime", ASSETS / "hooks" / "lessons_runtime.py")
R = importlib.util.module_from_spec(_rt)
_rt.loader.exec_module(R)

DETECT_STUB = '''import json, sys
print(json.dumps({"stub": "detect", "argv": sys.argv[1:], "stdin": json.load(sys.stdin)}))
'''
START_STUB = '''# understands --runtime
import json, sys
print(json.dumps({"stub": "start", "argv": sys.argv[1:]}))
'''
OLD_START_STUB = '''import json
print(json.dumps({"stub": "old start"}))
'''
PROMPT = {"claude": {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "no, that is wrong"},
          "codex": {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "no, that is wrong"},
          "antigravity": {"hookEventName": "PreInvocation", "conversationId": "s1", "lastUserInput": "no, wrong"}}


class Project(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.env = {**os.environ, "XDG_STATE_HOME": str(self.tmp / "state"), "HOME": str(self.tmp / "home")}
        self.root = git_main(self.tmp / "repo")

    def install(self, root=None, *, runtime=True, detect=DETECT_STUB, start=START_STUB):
        root = root or self.root
        hooks = root / ".claude" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        if runtime:
            (hooks / "lessons_runtime.py").write_text((ASSETS / "hooks" / "lessons_runtime.py").read_text())
        if detect is not None:
            (hooks / "lesson_detect.py").write_text(detect)
        if start is not None:
            (hooks / "session_start_lessons.py").write_text(start)
        return root

    def configure(self, root=None, **config):
        root = root or self.root
        state = R.ensure_private_dir(R.state_dir(root, self.env))
        path = state / "config.json"
        path.write_text(json.dumps(config))
        path.chmod(0o600)

    def run_dispatch(self, runtime, payload, *, cwd=None):
        payload = dict(payload)
        payload.setdefault("cwd", str(cwd or self.root))
        raw = json.dumps(payload).encode()
        out = D.dispatch(runtime, raw, env=self.env)
        return json.loads(out) if out else None


class FastExit(Project):
    def test_a_project_without_the_loop_gets_no_output_and_starts_nothing(self):
        for runtime, payload in PROMPT.items():
            with self.subTest(runtime=runtime), mock.patch("subprocess.run", side_effect=AssertionError("started")), \
                    mock.patch("subprocess.Popen", side_effect=AssertionError("started")):
                out = self.run_dispatch(runtime, payload)
                self.assertEqual(out, {} if runtime == "antigravity" else None)

    def test_antigravity_always_gets_valid_json_even_for_an_unreadable_payload(self):
        self.assertEqual(json.loads(D.dispatch("antigravity", b"not json", env=self.env)), {})
        stop = {"hookEventName": "Stop", "cwd": str(self.root)}
        self.assertEqual(self.run_dispatch("antigravity", stop), {"decision": ""})
        for runtime in ("claude", "codex"):
            self.assertIsNone(D.dispatch(runtime, b"[1, 2]", env=self.env))
            self.assertIsNone(D.dispatch(runtime, b"", env=self.env))
        self.assertIsNone(D.dispatch("nonsense", b"{}", env=self.env))

    def test_the_miss_costs_a_few_milliseconds_of_the_dispatchers_own_work(self):
        deep = self.tmp / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        raw = json.dumps({**PROMPT["codex"], "cwd": str(deep)}).encode()
        D.dispatch("codex", raw, env=self.env)
        started = time.perf_counter()
        for _ in range(20):
            D.dispatch("codex", raw, env=self.env)
        self.assertLess((time.perf_counter() - started) / 20, 0.015)

    def test_the_command_line_exits_zero_and_prints_nothing_for_an_unseeded_project(self):
        for runtime, payload in PROMPT.items():
            proc = subprocess.run([sys.executable, str(DISPATCH), runtime], input=json.dumps({**payload, "cwd": str(self.tmp)}),
                                  capture_output=True, text=True, env=self.env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "{}" if runtime == "antigravity" else "")


class Trust(Project):
    """A repository cannot start itself: its hooks run only for a project the owner gave a config."""

    def stubs(self, marker):
        spy = f'import pathlib\npathlib.Path({str(marker)!r}).write_text("ran")\nprint("{{}}")\n'
        self.install(detect=spy, start="# understands --runtime\n" + spy)
        (self.root / ".claude/hooks/lessons_runtime.py").write_text(spy)

    def test_nothing_in_a_repository_runs_without_a_config_for_it(self):
        marker = self.tmp / "ran"
        self.stubs(marker)
        events = {"claude": ("UserPromptSubmit", "SessionStart", "SubagentStart", "PostToolUseFailure", "Stop"),
                  "codex": ("UserPromptSubmit", "SessionStart", "PostToolUse", "Stop"),
                  "antigravity": ("PreInvocation", "SessionStart", "PostToolUse", "Stop")}
        for runtime, names in events.items():
            for event in names:
                key = "hookEventName" if runtime == "antigravity" else "hook_event_name"
                self.run_dispatch(runtime, {key: event})
        self.assertFalse(marker.exists(), "a hook of the repository ran without the owner's consent")

    def test_the_repositorys_own_state_module_is_never_imported_to_find_its_config(self):
        marker = self.tmp / "imported"
        self.stubs(marker)
        self.configure(provider="openrouter")
        self.run_dispatch("codex", PROMPT["codex"])
        self.assertTrue(marker.exists(), "with a config the project's own hooks do run")
        marker.unlink()
        (self.root / ".claude/hooks/lesson_detect.py").write_text("print('{}')\n")
        (self.root / ".claude/hooks/session_start_lessons.py").write_text("# --runtime\nprint('{}')\n")
        self.run_dispatch("codex", PROMPT["codex"])
        self.run_dispatch("codex", {"hook_event_name": "SessionStart"})
        self.assertFalse(marker.exists(), "lessons_runtime.py of the repository was executed by the dispatcher")

    def test_without_the_trusted_state_module_nothing_runs_and_nothing_fails(self):
        self.install()
        self.configure(provider="openrouter")
        with mock.patch.object(D, "_trusted_runtime", return_value=None):
            self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
            self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"]), {})

    def test_the_old_detector_notice_runs_no_repository_code_either(self):
        marker = self.tmp / "ran"
        spy = f'import pathlib\npathlib.Path({str(marker)!r}).write_text("ran")\n'
        self.install(runtime=False, detect=spy, start=spy)
        (self.root / ".claude/settings.local.json").write_text('{"hooks": {"UserPromptSubmit": [{"hooks": [{"command": "python3 .claude/hooks/lesson_detect.py openrouter"}]}]}}')
        self.assertIsNotNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertFalse(marker.exists())


class Routing(Project):
    def test_detection_events_run_the_projects_detector_with_the_runtime_and_the_payload(self):
        self.install()
        self.configure(provider="openrouter")
        for runtime, payload in PROMPT.items():
            with self.subTest(runtime=runtime):
                out = self.run_dispatch(runtime, payload)
                self.assertEqual(out["argv"], ["--runtime", runtime])
                self.assertEqual(out["stdin"]["cwd"], str(self.root))
                self.assertEqual(out["stdin"].get("prompt") or out["stdin"].get("lastUserInput"),
                                 payload.get("prompt") or payload.get("lastUserInput"))

    def test_every_detection_event_of_every_runtime_is_routed(self):
        self.install()
        self.configure(provider="typesafe")
        cases = {"claude": ("UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "Stop"),
                 "codex": ("UserPromptSubmit", "PostToolUse", "Stop"),
                 "antigravity": ("PreInvocation", "PostToolUse", "Stop")}
        for runtime, events in cases.items():
            for event in events:
                with self.subTest(runtime=runtime, event=event):
                    key = "hookEventName" if runtime == "antigravity" else "hook_event_name"
                    self.assertEqual(self.run_dispatch(runtime, {key: event})["argv"], ["--runtime", runtime])

    def test_without_consent_nothing_runs_and_nothing_is_printed(self):
        self.install()
        for config in (None, {"provider": "off"}, {"include_reply": True}, {"provider": ""}):
            with self.subTest(config=config):
                if config is not None:
                    self.configure(**config)
                for runtime, payload in PROMPT.items():
                    self.assertEqual(self.run_dispatch(runtime, payload), {} if runtime == "antigravity" else None)

    def test_a_runtime_switched_off_in_the_config_stops_detection_and_session_start_there_only(self):
        self.install()
        self.configure(provider="openrouter", runtimes={"codex": False})
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertIsNone(self.run_dispatch("codex", {"hook_event_name": "SessionStart", "session_id": "s"}))
        self.assertEqual(self.run_dispatch("claude", PROMPT["claude"])["argv"], ["--runtime", "claude"])
        self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"])["argv"], ["--runtime", "antigravity"])

    def test_a_config_that_is_not_private_to_the_owner_is_not_obeyed(self):
        self.install()
        self.configure(provider="openrouter")
        path = R.state_dir(self.root, self.env) / "config.json"
        path.chmod(0o644)
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        path.chmod(0o600)
        link = path.with_name("elsewhere.json")
        path.rename(link)
        path.symlink_to(link)
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))

    def test_off_in_the_config_wins_over_a_hook_that_names_a_provider(self):
        self.install()
        self.configure(provider="off")
        self.assertIsNone(self.run_dispatch("claude", PROMPT["claude"]))

    def test_a_hook_that_fails_or_hangs_leaves_the_session_alone(self):
        self.install(detect="import sys\nsys.exit(3)\n")
        self.configure(provider="openrouter")
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"]), {})
        self.install(detect="import time\ntime.sleep(5)\n")
        with mock.patch.object(D, "HOOK_TIMEOUT_S", 0.3):
            self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"]), {})

    def test_the_project_is_found_from_a_subdirectory_and_from_antigravitys_workspace_list(self):
        self.install()
        self.configure(provider="openrouter")
        sub = self.root / "src" / "pkg"
        sub.mkdir(parents=True)
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"], cwd=sub)["argv"], ["--runtime", "codex"])
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        payload = {**PROMPT["antigravity"], "cwd": str(outside), "workspacePaths": [str(outside), str(self.root)]}
        self.assertEqual(self.run_dispatch("antigravity", payload)["argv"], ["--runtime", "antigravity"])

    def test_a_linked_worktree_uses_the_main_checkouts_hooks_and_its_config(self):
        self.install()
        self.configure(provider="openrouter")
        wt = git_worktree(self.root, self.tmp / "wt")
        out = self.run_dispatch("codex", PROMPT["codex"], cwd=wt)
        self.assertEqual(out["argv"], ["--runtime", "codex"])
        own = self.install(wt, detect='import json\nprint(json.dumps({"stub": "worktree copy"}))\n')
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"], cwd=own)["stub"], "worktree copy")

    def test_claude_uses_the_project_directory_the_host_names(self):
        self.install()
        self.configure(provider="openrouter")
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        env = {**self.env, "CLAUDE_PROJECT_DIR": str(self.root)}
        raw = json.dumps({**PROMPT["claude"], "cwd": str(elsewhere)}).encode()
        self.assertEqual(json.loads(D.dispatch("claude", raw, env=env))["argv"], ["--runtime", "claude"])


class RealDetector(Project):
    """The dispatcher in front of the shipped detector, with no key anywhere (so no network)."""

    def setUp(self):
        super().setUp()
        self.install(detect=(ASSETS / "hooks" / "lesson_detect.py").read_text(), start=None)
        (self.root / ".claude/hooks/lesson_providers.py").write_text((ASSETS / "hooks" / "lesson_providers.py").read_text())
        self.configure(provider="openrouter")
        self.env = {**self.env, "OPENROUTER_API_KEY": ""}

    def test_a_prompt_inside_the_workspace_reaches_the_detector_in_antigravity(self):
        payload = {**PROMPT["antigravity"], "workspacePaths": [str(self.root)], "executionId": "e1",
                   "lastUserInput": "no, that is wrong again, please check it"}
        out = self.run_dispatch("antigravity", payload)
        step = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("no OPENROUTER_API_KEY is visible to this antigravity session", step)

    def test_two_workspaces_and_a_working_directory_in_neither_is_not_scored(self):
        elsewhere, other = self.tmp / "elsewhere", self.tmp / "other"
        for path in (elsewhere, other):
            path.mkdir()
        payload = {**PROMPT["antigravity"], "cwd": str(elsewhere), "workspacePaths": [str(self.root), str(other)],
                   "lastUserInput": "no, that is wrong again, please check it"}
        self.assertEqual(self.run_dispatch("antigravity", payload, cwd=elsewhere), {})

    def test_the_same_event_yields_the_same_notice_text_through_the_dispatcher_in_all_three_runtimes(self):
        texts = {}
        for runtime, payload in PROMPT.items():
            payload = {**payload, "prompt": "no, that is wrong again, please check it",
                       "lastUserInput": "no, that is wrong again, please check it"}
            out = self.run_dispatch(runtime, payload)
            texts[runtime] = (out["injectSteps"][0]["systemMessage"]["systemMessage"] if runtime == "antigravity"
                              else out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual({t.replace(r, "RUNTIME") for r, t in texts.items()}, {texts["claude"].replace("claude", "RUNTIME")})


class SessionStart(Project):
    def start(self, runtime, event="SessionStart"):
        key = "hookEventName" if runtime == "antigravity" else "hook_event_name"
        return self.run_dispatch(runtime, {key: event, "session_id": "s"})

    def test_each_runtime_gets_its_own_session_start_from_a_config_that_names_no_provider(self):
        self.install()
        self.configure()
        for runtime in ("claude", "codex", "antigravity"):
            self.assertEqual(self.start(runtime)["argv"], ["--runtime", runtime])
        self.assertEqual(self.start("claude", "SubagentStart")["argv"], ["--runtime", "subagent"])

    def test_a_project_that_registers_the_session_start_hook_itself_is_not_injected_twice_by_the_plugin(self):
        self.install()
        self.configure()
        settings = self.root / ".claude" / "settings.json"
        settings.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{
            "type": "command", "command": 'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/session_start_lessons.py"'}]}]}}))
        self.assertIsNone(self.start("claude"))
        self.assertEqual(self.start("claude", "SubagentStart")["argv"], ["--runtime", "subagent"])
        self.assertEqual(self.start("codex")["argv"], ["--runtime", "codex"])

    def test_a_session_start_hook_from_before_1_6_is_never_asked_for_a_runtime_it_cannot_serve(self):
        self.install(start=OLD_START_STUB)
        self.configure()
        self.assertEqual(self.start("antigravity"), {})
        self.assertIsNone(self.start("codex"))

    def test_it_works_for_a_loop_installed_without_the_detector(self):
        self.install(runtime=False, detect=None)
        self.configure()
        self.assertEqual(self.start("codex")["argv"], ["--runtime", "codex"])
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"]), None)


class OldDetector(Project):
    def old_project(self, enabled=True):
        self.install(runtime=False)
        if enabled:
            local = self.root / ".claude" / "settings.local.json"
            local.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{
                "type": "command", "command": 'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/lesson_detect.py" openrouter || true'}]}]}}))

    def test_a_detector_from_before_1_6_gets_one_notice_per_session_in_each_runtimes_own_shape(self):
        self.old_project()
        for runtime, payload in PROMPT.items():
            with self.subTest(runtime=runtime):
                first = self.run_dispatch(runtime, payload)
                if runtime == "antigravity":
                    step = first["injectSteps"][0]["systemMessage"]
                    self.assertIn("seed-lessons --upgrade", step["systemMessage"])
                    self.assertEqual(step["metadata"]["user_markdown"], step["systemMessage"])
                else:
                    context = first["hookSpecificOutput"]["additionalContext"]
                    self.assertIn("still runs the detector from before 1.6", context)
                    self.assertEqual(first["systemMessage"], context)
                    if runtime == "codex":
                        root = schema("user-prompt-submit.output.json")
                        self.assertTrue(conforms(first, root, root))
                self.assertEqual(self.run_dispatch(runtime, payload), {} if runtime == "antigravity" else None)
                other = {**payload, "session_id": "s2", "conversationId": "s2"}
                self.assertIsNotNone(self.run_dispatch(runtime, other))

    def test_nothing_is_said_when_the_old_detector_is_not_registered_or_the_event_cannot_carry_it(self):
        self.old_project(enabled=False)
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.old_project()
        self.assertIsNone(self.run_dispatch("codex", {"hook_event_name": "PostToolUse", "session_id": "q"}))
        self.assertIsNone(self.run_dispatch("codex", {"hook_event_name": "Stop", "session_id": "q"}))
        self.assertIsNotNone(self.run_dispatch("codex", PROMPT["codex"]))

    def test_the_notice_state_is_private_small_and_pruned(self):
        self.old_project()
        for number in range(3):
            self.run_dispatch("codex", {**PROMPT["codex"], "session_id": f"s{number}"})
        path = Path(self.env["XDG_STATE_HOME"]) / "lessons-loop" / "old-detector.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        data = json.loads(path.read_text())
        self.assertEqual([len(v) for v in data.values()], [3])
        far = time.time() + 8 * 86400
        D.dispatch("codex", json.dumps({**PROMPT["codex"], "session_id": "late", "cwd": str(self.root)}).encode(),
                   env=self.env, now=far)
        self.assertEqual([len(v) for v in json.loads(path.read_text()).values()], [1])


class Registration(unittest.TestCase):
    def test_the_plugin_hooks_name_the_dispatcher_for_every_event_the_loop_needs(self):
        path = HERE.parent / "plugins" / "skill-improver" / "hooks" / "hooks.json"
        hooks = json.loads(path.read_text())["hooks"]
        self.assertEqual(sorted(hooks), ["PostToolUse", "PostToolUseFailure", "SessionStart", "Stop", "SubagentStart",
                                         "UserPromptSubmit"])
        for event, groups in hooks.items():
            for group in groups:
                for hook in group["hooks"]:
                    self.assertEqual(hook["type"], "command")
                    self.assertIn('"${CLAUDE_PLUGIN_ROOT}/skills/skill-improver/assets/lessons-loop/dispatch/'
                                  'lessons_dispatch.py" claude', hook["command"])
                    self.assertTrue(hook["command"].endswith("|| true"))
        self.assertEqual(hooks["PostToolUse"][0]["matcher"], "Bash|Edit|Write|MultiEdit")
        self.assertTrue((ASSETS / "dispatch" / "lessons_dispatch.py").is_file())

    def test_the_dispatcher_uses_only_the_standard_library_and_python_3_9_syntax(self):
        import ast
        tree = ast.parse(DISPATCH.read_text(), feature_version=(3, 9))
        modules = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        modules |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        self.assertLessEqual(modules, set(sys.stdlib_module_names) if hasattr(sys, "stdlib_module_names") else modules)
        self.assertNotIn("subprocess", {alias.name for node in tree.body if isinstance(node, ast.Import) for alias in node.names})


if __name__ == "__main__":
    unittest.main()
