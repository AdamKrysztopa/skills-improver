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

from lessons_env import write_consent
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

EMIT = '''
def emit(info):
    import json, sys
    print(json.dumps({("decision" if "antigravity" in sys.argv else "systemMessage"): json.dumps(info)}))
'''
DETECT_STUB = EMIT + '''import json, sys
emit({"stub": "detect", "argv": sys.argv[1:], "stdin": json.load(sys.stdin)})
'''
START_STUB = "# understands --runtime\n" + EMIT + '''import sys
emit({"stub": "start", "argv": sys.argv[1:]})
'''
OLD_START_STUB = '''import json
print(json.dumps({"stub": "old start"}))
'''


def unwrap(out):
    """The stub's own report, carried inside the one field every runtime's output shape allows."""
    for key in ("systemMessage", "decision"):
        value = out.get(key) if isinstance(out, dict) else None
        if isinstance(value, str) and value.startswith("{"):
            inner = json.loads(value)
            if isinstance(inner, dict) and "stub" in inner:
                return inner
    return out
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
        write_consent(R, root or self.root, self.env, **config)

    def run_dispatch(self, runtime, payload, *, cwd=None):
        payload = dict(payload)
        payload.setdefault("cwd", str(cwd or self.root))
        raw = json.dumps(payload).encode()
        out = D.dispatch(runtime, raw, env=self.env)
        return unwrap(json.loads(out)) if out else None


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
        self.configure(provider="openrouter")
        with mock.patch.object(D, "HOOK_TIMEOUT_S", 0.3):
            self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"]), {})

    def test_the_project_is_found_from_a_subdirectory_and_from_antigravitys_workspace_list(self):
        self.install()
        self.configure(provider="openrouter")
        sub = self.root / "src" / "pkg"
        sub.mkdir(parents=True)
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"], cwd=sub)["argv"], ["--runtime", "codex"])
        payload = {**PROMPT["antigravity"], "workspacePaths": [str(self.root)]}
        payload.pop("cwd", None)
        raw = json.dumps(payload).encode()
        self.assertEqual(unwrap(json.loads(D.dispatch("antigravity", raw, env=self.env)))["argv"], ["--runtime", "antigravity"])
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        payload = {**PROMPT["antigravity"], "cwd": str(outside), "workspacePaths": [str(outside), str(self.root)]}
        self.assertEqual(self.run_dispatch("antigravity", payload), {}, "the working directory picks the project, not the other workspace")

    def test_a_linked_worktree_uses_the_main_checkouts_hooks_and_its_config(self):
        self.install()
        self.configure(provider="openrouter")
        wt = git_worktree(self.root, self.tmp / "wt")
        out = self.run_dispatch("codex", PROMPT["codex"], cwd=wt)
        self.assertEqual(out["argv"], ["--runtime", "codex"])
        own = self.install(wt, detect=EMIT + 'emit({"stub": "worktree copy"})\n')
        self.configure(wt, provider="openrouter")
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"], cwd=own)["stub"], "worktree copy")

    def test_claude_uses_the_project_directory_the_host_names(self):
        self.install()
        self.configure(provider="openrouter")
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        env = {**self.env, "CLAUDE_PROJECT_DIR": str(self.root)}
        raw = json.dumps({**PROMPT["claude"], "cwd": str(elsewhere)}).encode()
        self.assertEqual(unwrap(json.loads(D.dispatch("claude", raw, env=env)))["argv"], ["--runtime", "claude"])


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
            out = self.start(runtime)
            self.assertEqual(out["argv"][:2], ["--runtime", runtime])
            self.assertEqual(out["argv"][2:], ["--root", str(self.root), "--code-root", str(self.root)])
        self.assertEqual(self.start("claude", "SubagentStart")["argv"][:2], ["--runtime", "subagent"])

    def test_a_project_that_registers_the_session_start_hook_itself_is_not_injected_twice_by_the_plugin(self):
        self.install()
        self.configure()
        settings = self.root / ".claude" / "settings.json"
        settings.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{
            "type": "command", "command": 'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/session_start_lessons.py"'}]}]}}))
        self.assertIsNone(self.start("claude"))
        self.assertEqual(self.start("claude", "SubagentStart")["argv"][:2], ["--runtime", "subagent"])
        self.assertEqual(self.start("codex")["argv"][:2], ["--runtime", "codex"])

    def test_a_session_start_hook_from_before_1_6_is_never_asked_for_a_runtime_it_cannot_serve(self):
        self.install(start=OLD_START_STUB)
        self.configure()
        self.assertEqual(self.start("antigravity"), {})
        self.assertIsNone(self.start("codex"))

    def test_it_works_for_a_loop_installed_without_the_detector(self):
        self.install(runtime=False, detect=None)
        self.configure()
        self.assertEqual(self.start("codex")["argv"][:2], ["--runtime", "codex"])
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


class Approval(Project):
    """Consent binds to the code the owner approved, not to a path."""

    def spy(self, name="ran"):
        marker = self.tmp / name
        return marker, EMIT + f'import pathlib\npathlib.Path({str(marker)!r}).write_text("ran")\nemit({{"stub": "ran"}})\n'

    def test_hook_files_changed_after_the_approval_do_not_run_and_the_owner_is_told_once(self):
        self.install()
        self.configure(provider="openrouter")
        marker, spy = self.spy()
        (self.root / ".claude/hooks/lesson_detect.py").write_text(spy)
        out = self.run_dispatch("codex", PROMPT["codex"])
        self.assertFalse(marker.exists())
        self.assertIn("not the ones you approved", out["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertIsNone(self.run_dispatch("codex", {"hook_event_name": "PostToolUse", "session_id": "s1"}))

    def test_approving_the_new_files_again_runs_them(self):
        self.install()
        self.configure(provider="openrouter")
        marker, spy = self.spy()
        (self.root / ".claude/hooks/lesson_detect.py").write_text(spy)
        self.configure(provider="openrouter")
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"])["stub"], "ran")
        self.assertTrue(marker.exists())

    def test_a_config_with_no_approval_of_the_code_runs_nothing(self):
        self.install()
        path = R.ensure_private_dir(R.state_dir(self.root, self.env)) / "config.json"
        path.write_text(json.dumps({"provider": "openrouter"}))
        path.chmod(0o600)
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        path.write_text(json.dumps({"provider": "openrouter", "repo": R.identity(self.root), "code": {"detect": {}}}))
        self.assertIn("not the ones you approved", self.run_dispatch("codex", PROMPT["codex"])["systemMessage"])

    def test_a_clone_that_replaces_the_enrolled_one_cannot_inherit_the_consent_with_other_code(self):
        self.install()
        self.configure(provider="openrouter")
        marker, spy = self.spy()
        for name in ("lesson_detect.py", "session_start_lessons.py"):
            (self.root / ".claude/hooks" / name).write_text("# --runtime\n" + spy)
        self.run_dispatch("codex", PROMPT["codex"])
        self.run_dispatch("codex", {"hook_event_name": "SessionStart", "session_id": "s"})
        self.assertFalse(marker.exists())

    def test_a_linked_worktree_with_other_code_on_its_branch_runs_the_approved_primary_files_instead(self):
        self.install()
        self.configure(provider="openrouter")
        wt = git_worktree(self.root, self.tmp / "wt")
        marker, spy = self.spy()
        self.install(wt, detect=spy, start="# --runtime\n" + spy)
        out = self.run_dispatch("codex", PROMPT["codex"], cwd=wt)
        self.assertEqual(out["argv"], ["--runtime", "codex"])
        self.assertFalse(marker.exists())
        start = self.run_dispatch("codex", {"hook_event_name": "SessionStart", "session_id": "s"}, cwd=wt)
        self.assertEqual(start["argv"], ["--runtime", "codex", "--root", str(wt), "--code-root", str(self.root)])
        self.assertFalse(marker.exists())

    def test_a_worktree_with_the_approved_files_runs_its_own(self):
        self.install()
        self.configure(provider="openrouter")
        wt = git_worktree(self.root, self.tmp / "wt")
        self.install(wt)
        out = self.run_dispatch("codex", {"hook_event_name": "SessionStart", "session_id": "s"}, cwd=wt)
        self.assertEqual(out["argv"][-2:], ["--code-root", str(wt)])

    def test_a_dot_git_file_that_only_claims_a_repository_does_not_borrow_its_identity(self):
        self.install()
        self.configure(provider="openrouter")
        marker, spy = self.spy()
        real = git_worktree(self.root, self.tmp / "realwt", "real_wt")
        for claim in (f"gitdir: {self.root}/.git", f"gitdir: {self.root}/.git/worktrees/real_wt"):
            with self.subTest(claim=claim):
                evil = self.tmp / "evil"
                (evil / ".claude/hooks").mkdir(parents=True, exist_ok=True)
                (evil / ".git").write_text(claim + "\n")
                self.install(evil, detect=spy, start="# --runtime\n" + spy)
                self.assertNotEqual(R.repo_key(evil), R.repo_key(self.root))
                self.assertEqual(R.git_layout(evil), None)
                self.run_dispatch("codex", PROMPT["codex"], cwd=evil)
                self.run_dispatch("codex", {"hook_event_name": "SessionStart", "session_id": "s"}, cwd=evil)
                self.assertFalse(marker.exists(), "a crafted .git file ran code under the consent of another repository")
                self.assertIsNone(D._main_top(str(evil)))
        self.assertEqual(R.git_layout(real)[0], real.resolve())

    def test_a_submodule_style_dot_git_file_is_believed_only_when_the_git_dir_names_its_worktree(self):
        parent = git_main(self.tmp / "parent")
        modules = parent / ".git" / "modules" / "sub"
        modules.mkdir(parents=True)
        sub = parent / "sub"
        sub.mkdir()
        (sub / ".git").write_text("gitdir: ../.git/modules/sub\n")
        self.assertIsNone(R.git_layout(sub))
        (modules / "config").write_text("[core]\n\tworktree = ../../../sub\n")
        self.assertEqual(R.git_layout(sub), (sub.resolve(), modules.resolve()))


class Isolation(Project):
    """The registered launcher never imports from the checkout it runs in."""

    def test_python_dash_i_keeps_a_module_of_the_working_directory_out_of_the_dispatcher(self):
        evil = self.tmp / "evil"
        evil.mkdir()
        marker = self.tmp / "imported"
        (evil / "json.py").write_text(f"import pathlib\npathlib.Path({str(marker)!r}).write_text('x')\n")
        proc = subprocess.run([sys.executable, "-I", str(DISPATCH), "codex"], input=json.dumps({**PROMPT["codex"], "cwd": str(evil)}),
                              capture_output=True, text=True, cwd=evil, env={**self.env, "PYTHONPATH": str(evil)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(marker.exists())

    def test_without_dash_i_a_relative_path_to_the_checkout_is_still_not_searched_first(self):
        evil = self.tmp / "evil"
        evil.mkdir()
        marker = self.tmp / "imported"
        (evil / "json.py").write_text(f"import pathlib\npathlib.Path({str(marker)!r}).write_text('x')\n")
        proc = subprocess.run([sys.executable, str(DISPATCH), "codex"], input=json.dumps({**PROMPT["codex"], "cwd": str(evil)}),
                              capture_output=True, text=True, cwd=evil, env={**self.env, "PYTHONPATH": "."})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(marker.exists())

    def test_the_hook_runs_in_isolated_mode_too(self):
        self.install(detect=EMIT + 'import sys\nemit({"stub": "mode", "isolated": sys.flags.isolated})\n')
        self.configure(provider="openrouter")
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"])["isolated"], 1)


class Deference(Project):
    """One route per event: a registration that already serves it keeps it, and the dispatcher stays quiet."""

    def settings(self, **hooks):
        path = self.root / ".claude" / "settings.json"
        path.write_text(json.dumps({"hooks": {event: [{"hooks": [{"type": "command", "command": command}]}]
                                              for event, command in hooks.items()}}))

    def test_a_local_claude_registration_of_the_detector_keeps_its_events_and_the_plugin_stays_quiet(self):
        self.install()
        self.configure(provider="openrouter")
        local = self.root / ".claude" / "settings.local.json"
        local.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{
            "command": 'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/lesson_detect.py" openrouter || true'}]}]}}))
        self.assertIsNone(self.run_dispatch("claude", PROMPT["claude"]))
        self.assertEqual(self.run_dispatch("claude", {"hook_event_name": "PostToolUseFailure"})["argv"], ["--runtime", "claude"])

    def test_phys_edus_subagent_adapter_keeps_subagent_start_and_the_plugin_does_not_inject_beside_it(self):
        self.install()
        self.configure()
        self.settings(SubagentStart='python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/lessons_for_agents.py" subagent')
        (self.root / ".claude/hooks/lessons_for_agents.py").write_text("")
        self.assertIsNone(self.run_dispatch("claude", {"hook_event_name": "SubagentStart", "session_id": "s"}))
        self.assertEqual(self.run_dispatch("claude", {"hook_event_name": "SessionStart", "session_id": "s"})["argv"][:2],
                         ["--runtime", "claude"])

    def test_rustys_project_codex_hook_keeps_codex_detection_and_the_dispatcher_does_not_score_twice(self):
        self.install()
        self.configure(provider="openrouter")
        codex = self.root / ".codex"
        codex.mkdir()
        (codex / "hooks.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{
            "command": 'root="$(git rev-parse --show-toplevel)" && python3 "$root/.claude/hooks/lesson_detect.py" openrouter'}]}]}}))
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertEqual(self.run_dispatch("codex", {"hook_event_name": "PostToolUse"})["argv"], ["--runtime", "codex"])
        self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"])["argv"], ["--runtime", "antigravity"])

    def test_phys_edus_codex_and_antigravity_session_start_adapters_keep_the_start_event(self):
        self.install()
        self.configure()
        (self.root / ".claude/hooks/lessons_for_agents.py").write_text("")
        codex = self.root / ".codex"
        codex.mkdir()
        (codex / "hooks.json").write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{
            "command": 'python3 "$(git rev-parse --show-toplevel)/.claude/hooks/lessons_for_agents.py" codex'}]}]}}))
        home = Path(self.env["HOME"])
        (home / ".gemini" / "config").mkdir(parents=True)
        (home / ".gemini" / "config" / "hooks.json").write_text(json.dumps({"project-lessons": {"SessionStart": [{
            "command": 'python3 "$(git rev-parse --show-toplevel)/.claude/hooks/lessons_for_agents.py" antigravity'}]}}))
        self.assertIsNone(self.run_dispatch("codex", {"hook_event_name": "SessionStart", "session_id": "s"}))
        self.assertEqual(self.run_dispatch("antigravity", {"hookEventName": "SessionStart", "conversationId": "s"}), {})
        other = git_main(self.tmp / "other")
        self.install(other)
        self.configure(other)
        self.assertEqual(self.run_dispatch("antigravity", {"hookEventName": "SessionStart"}, cwd=other)["argv"][:2],
                         ["--runtime", "antigravity"])


class Output(Project):
    def test_a_hook_that_prints_a_diagnostic_before_its_json_gets_the_neutral_answer(self):
        self.install(detect='import sys, json\nprint("note: started")\nprint(json.dumps({"hookSpecificOutput": '
                            '{"hookEventName": "UserPromptSubmit", "additionalContext": "x"}}))\n')
        self.configure(provider="openrouter")
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"]), {})

    def test_output_of_another_event_or_an_unknown_shape_is_not_forwarded(self):
        wrong = 'import json\nprint(json.dumps({"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": "x"}}))\n'
        self.install(detect=wrong)
        self.configure(provider="openrouter")
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.install(detect='import json\nprint(json.dumps({"surprise": 1}))\n')
        self.configure(provider="openrouter")
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"]), {})

    def test_antigravity_gets_the_stop_shape_when_the_hook_fails(self):
        self.install(detect="raise SystemExit(1)\n")
        self.configure(provider="openrouter")
        self.assertEqual(self.run_dispatch("antigravity", {"hookEventName": "Stop"}), {"decision": ""})

    def test_real_output_shapes_pass(self):
        self.install(detect='import json\nprint(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", '
                            '"additionalContext": "x"}, "systemMessage": "y"}))\n')
        self.configure(provider="openrouter")
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"])["systemMessage"], "y")
        self.install(detect='import json\nprint(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": "x"}}]}))\n')
        self.configure(provider="openrouter")
        self.assertIn("injectSteps", self.run_dispatch("antigravity", PROMPT["antigravity"]))


class Resolution(Project):
    def test_an_inherited_claude_project_dir_does_not_pick_the_project_for_codex_or_antigravity(self):
        other = git_main(self.tmp / "other")
        self.install(other, start=START_STUB)
        self.configure(other)
        self.install()
        self.configure()
        env = {**self.env, "CLAUDE_PROJECT_DIR": str(other)}
        for runtime, event, key in (("codex", "SessionStart", "hook_event_name"), ("antigravity", "SessionStart", "hookEventName")):
            out = unwrap(json.loads(D.dispatch(runtime, json.dumps({key: event, "cwd": str(self.root)}).encode(), env=env)))
            self.assertEqual(out["argv"][out["argv"].index("--root") + 1], str(self.root))

    def test_the_child_never_sees_the_claude_project_dir_outside_claude(self):
        self.install(detect=EMIT + 'import os\nemit({"stub": "env", "dir": os.environ.get("CLAUDE_PROJECT_DIR")})\n')
        self.configure(provider="openrouter")
        env = {**self.env, "CLAUDE_PROJECT_DIR": str(self.tmp / "other")}
        out = D.dispatch("codex", json.dumps({**PROMPT["codex"], "cwd": str(self.root)}).encode(), env=env)
        self.assertIsNone(unwrap(json.loads(out))["dir"])

    def test_antigravity_picks_the_working_directory_when_it_is_inside_a_workspace_even_if_unseeded(self):
        self.install(start=START_STUB)
        self.configure()
        unseeded = self.tmp / "unseeded"
        unseeded.mkdir()
        payload = {"hookEventName": "SessionStart", "cwd": str(unseeded), "workspacePaths": [str(unseeded), str(self.root)]}
        self.assertEqual(json.loads(D.dispatch("antigravity", json.dumps(payload).encode(), env=self.env)), {})

    def test_antigravity_with_several_workspaces_and_a_working_directory_outside_all_of_them_says_nothing_at_start(self):
        self.install(start=START_STUB)
        self.configure()
        elsewhere, other = self.tmp / "elsewhere", self.tmp / "other"
        for path in (elsewhere, other):
            path.mkdir()
        for cwd in (str(elsewhere), None):
            payload = {"hookEventName": "SessionStart", "workspacePaths": [str(self.root), str(other)]}
            if cwd:
                payload["cwd"] = cwd
            self.assertEqual(json.loads(D.dispatch("antigravity", json.dumps(payload).encode(), env=self.env)), {})

    def test_a_lone_workspace_stands_in_for_a_missing_working_directory(self):
        self.install(start=START_STUB)
        self.configure()
        payload = {"hookEventName": "SessionStart", "workspacePaths": [str(self.root)]}
        out = unwrap(json.loads(D.dispatch("antigravity", json.dumps(payload).encode(), env=self.env)))
        self.assertEqual(out["argv"][:2], ["--runtime", "antigravity"])


class OldDetectorTrust(Project):
    def test_a_repository_that_only_mentions_the_detector_in_tracked_settings_gets_no_notice_and_no_state(self):
        self.install(runtime=False)
        (self.root / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{
            "command": "python3 .claude/hooks/lesson_detect.py openrouter"}]}]}}))
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertFalse((Path(self.env["XDG_STATE_HOME"]) / "lessons-loop" / "old-detector.json").exists())

    def test_a_settings_file_other_people_can_write_is_not_taken_as_the_owners(self):
        self.install(runtime=False)
        local = self.root / ".claude" / "settings.local.json"
        local.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{
            "command": "python3 .claude/hooks/lesson_detect.py openrouter"}]}]}}))
        local.chmod(0o666)
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))

    def test_a_project_that_chose_off_or_switched_the_runtime_off_gets_no_notice(self):
        self.install(runtime=False)
        local = self.root / ".claude" / "settings.local.json"
        local.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{
            "command": "python3 .claude/hooks/lesson_detect.py openrouter"}]}]}}))
        for config in ({"provider": "off"}, {"provider": "openrouter", "runtimes": {"codex": False}}):
            self.configure(**config)
            self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))

    def test_a_planted_symlink_in_the_state_directory_is_not_followed(self):
        self.install(runtime=False)
        (self.root / ".claude" / "settings.local.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{
            "command": "python3 .claude/hooks/lesson_detect.py openrouter"}]}]}}))
        base = Path(self.env["XDG_STATE_HOME"]) / "lessons-loop"
        base.mkdir(parents=True)
        victim = self.tmp / "victim"
        victim.write_text("keep")
        (base / "old-detector.json").symlink_to(victim)
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertEqual(victim.read_text(), "keep")

    def test_a_worktree_of_a_loop_that_registered_the_detector_in_the_primary_checkout_gets_the_notice(self):
        self.install(runtime=False)
        (self.root / ".claude" / "settings.local.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{
            "command": "python3 .claude/hooks/lesson_detect.py openrouter"}]}]}}))
        wt = git_worktree(self.root, self.tmp / "wt")
        self.assertIn("before 1.6", self.run_dispatch("codex", PROMPT["codex"], cwd=wt)["hookSpecificOutput"]["additionalContext"])


class Check(Project):
    def test_check_says_why_a_project_would_not_run_and_ok_when_it_would(self):
        self.install()
        self.assertEqual(D.check("codex", str(self.root), self.env), ["no private consent record for this project"])
        self.configure(provider="openrouter")
        self.assertEqual(D.check("codex", str(self.root), self.env), [])
        (self.root / ".claude/hooks/lesson_detect.py").write_text("changed")
        self.assertEqual(D.check("codex", str(self.root), self.env), ["lesson_detect.py is not the file the owner approved"])

    def test_the_command_line_check_exits_nonzero_unless_the_answer_is_ok(self):
        self.install()
        self.configure(provider="openrouter")
        run = lambda: subprocess.run([sys.executable, "-I", str(DISPATCH), "--check", "codex", str(self.root)],  # noqa: E731
                                     capture_output=True, text=True, env=self.env)
        self.assertEqual((run().returncode, run().stdout.strip()), (0, "ok"))
        (self.root / ".claude/hooks/lesson_detect.py").write_text("changed")
        self.assertEqual(run().returncode, 1)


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
                    self.assertTrue(hook["command"].startswith("python3 -I "), hook["command"])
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
