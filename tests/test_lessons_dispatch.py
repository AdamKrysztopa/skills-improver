"""The stable dispatcher behind the Claude Code plugin hooks and the Codex and Antigravity user hooks.

The dispatcher runs only installer-owned code: the engine directory beside it (or the plugin's own assets). A
repository supplies data, never code, so none of these tests lets a file of the project run.
"""

from __future__ import annotations

import hermetic  # noqa: F401
import importlib.util
import json
import os
from pathlib import Path
import py_compile
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from lessons_env import ASSETS, engine_copy, write_consent, write_manifest
from test_lessons_runtime import conforms, git_main, git_worktree, schema

HERE = Path(__file__).resolve().parent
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
START_STUB = EMIT + '''import sys
emit({"stub": "start", "argv": sys.argv[1:]})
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
SPIED_FILES = (".claude/hooks/lesson_detect.py", ".claude/hooks/lessons_runtime.py", ".claude/hooks/lesson_providers.py",
               ".claude/hooks/session_start_lessons.py", "scripts/lessons_archive.py", "scripts/lessons_catch.py",
               "scripts/lessons_graph.py")


def event_key(runtime):
    return "hookEventName" if runtime == "antigravity" else "hook_event_name"


class Project(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.env = {**os.environ, "XDG_STATE_HOME": str(self.tmp / "state"), "HOME": str(self.tmp / "home"),
                    "CODEX_HOME": str(self.tmp / "home" / ".codex")}
        self.root = git_main(self.tmp / "repo")
        self.engine = engine_copy(self.tmp / "engine", lesson_detect=DETECT_STUB, session_start_lessons=START_STUB)

    def install(self, root=None, **manifest):
        """The loop's data in a checkout, and the loop's own hook files (which the dispatcher must never run)."""
        root = root or self.root
        write_manifest(root, **manifest)
        hooks = root / ".claude" / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        for name in ("lesson_detect.py", "session_start_lessons.py", "lessons_runtime.py"):
            (hooks / name).write_text("# the project's own copy\n")
        return root

    def spy_on_the_repository(self, root=None, name="repo-code-ran"):
        """Replace every code file of the loop in a checkout with one that leaves a marker when it runs."""
        root = root or self.root
        marker = self.tmp / name
        spy = f"import pathlib\npathlib.Path({str(marker)!r}).write_text('ran')\n"
        for rel in SPIED_FILES:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(spy)
        return marker

    def configure(self, root=None, **config):
        write_consent(R, root or self.root, self.env, **config)

    def dispatch(self, runtime, payload, *, cwd=None, env=None, engine=None):
        payload = dict(payload)
        payload.setdefault("cwd", str(cwd or self.root))
        raw = json.dumps(payload).encode()
        return D.dispatch(runtime, raw, env=env or self.env, engine=[self.engine] if engine is None else engine)

    def run_dispatch(self, runtime, payload, **kwargs):
        out = self.dispatch(runtime, payload, **kwargs)
        return unwrap(json.loads(out)) if out else None

    def start(self, runtime, event="SessionStart", **kwargs):
        return self.run_dispatch(runtime, {event_key(runtime): event, "session_id": "s", "conversationId": "s"}, **kwargs)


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
        D.dispatch("codex", raw, env=self.env, engine=[self.engine])
        started = time.perf_counter()
        for _ in range(20):
            D.dispatch("codex", raw, env=self.env, engine=[self.engine])
        self.assertLess((time.perf_counter() - started) / 20, 0.015)

    def test_the_command_line_exits_zero_and_prints_nothing_for_an_unseeded_project(self):
        for runtime, payload in PROMPT.items():
            proc = subprocess.run([sys.executable, str(DISPATCH), runtime], input=json.dumps({**payload, "cwd": str(self.tmp)}),
                                  capture_output=True, text=True, env=self.env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "{}" if runtime == "antigravity" else "")


class OnlyInstallerCode(Project):
    """A repository supplies data; nothing in it runs, with or without consent."""

    def test_nothing_runs_without_a_config_for_the_project(self):
        self.install()
        marker = self.spy_on_the_repository()
        events = {"claude": ("UserPromptSubmit", "SessionStart", "SubagentStart", "PostToolUseFailure", "Stop"),
                  "codex": ("UserPromptSubmit", "SessionStart", "PostToolUse", "Stop"),
                  "antigravity": ("PreInvocation", "SessionStart", "PostToolUse", "Stop")}
        with mock.patch("subprocess.run", side_effect=AssertionError("started")):
            for runtime, names in events.items():
                for event in names:
                    self.run_dispatch(runtime, {event_key(runtime): event})
        self.assertFalse(marker.exists())

    def test_with_consent_the_engines_files_run_and_the_repositorys_never_do(self):
        self.install()
        marker = self.spy_on_the_repository()
        self.configure(provider="openrouter")
        for runtime in ("claude", "codex", "antigravity"):
            self.assertEqual(self.run_dispatch(runtime, PROMPT[runtime])["stub"], "detect", runtime)
            self.assertEqual(self.start(runtime)["stub"], "start", runtime)
        self.assertFalse(marker.exists(), "a file of the repository ran")

    def test_the_real_engine_never_imports_a_module_a_checkout_carries_nor_its_cached_bytecode(self):
        engine = engine_copy(self.tmp / "real-engine")
        self.install()
        marker = self.spy_on_the_repository()
        for module in ("json", "lessons_catch", "lessons_archive", "lessons_graph", "lesson_providers", "lessons_runtime"):
            source = self.root / "scripts" / f"{module}.py"
            source.write_text(f"import pathlib\npathlib.Path({str(marker)!r}).write_text('ran')\n")
            py_compile.compile(str(source), cfile=str(source.parent / "__pycache__" / f"{module}.{sys.implementation.cache_tag}.pyc"))
        (self.root / "docs").mkdir()
        (self.root / "docs" / "lessons.md").write_text("# Lessons — queue\n\n## Open\n\n### A cache key without the mtime\n")
        (self.root / "docs" / "LESSONS-ARCHIVE.md").write_text("# Lessons — archive\n\n## Applied\n")
        self.configure(provider="openrouter")
        env = {**self.env, "OPENROUTER_API_KEY": "", "PYTHONPATH": str(self.root / "scripts")}
        raw = json.dumps({"hook_event_name": "SessionStart", "session_id": "s", "cwd": str(self.root)}).encode()
        out = json.loads(D.dispatch("codex", raw, env=env, engine=[engine]))
        self.assertIn("A cache key without the mtime", out["hookSpecificOutput"]["additionalContext"])
        prompt = json.dumps({**PROMPT["codex"], "prompt": "no, that is wrong again, please check it", "cwd": str(self.root)}).encode()
        out = json.loads(D.dispatch("codex", prompt, env=env, engine=[engine]))
        self.assertIn("OPENROUTER_API_KEY", out["hookSpecificOutput"]["additionalContext"])
        self.assertFalse(marker.exists(), "something of the repository was imported or run")

    def test_a_drain_that_edits_the_projects_hooks_and_scripts_does_not_silence_session_start(self):
        self.install()
        self.configure(provider="openrouter")
        before = self.start("codex")
        self.assertEqual(before["stub"], "start")
        for rel in SPIED_FILES:
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# amended by a drain\n")
        (self.root / ".claude" / "settings.json").write_text("{}")
        for runtime in ("claude", "codex", "antigravity"):
            self.assertEqual(self.start(runtime)["stub"], "start", runtime)
            self.assertEqual(self.run_dispatch(runtime, PROMPT[runtime])["stub"], "detect", runtime)
        self.assertEqual(self.start("claude", "SubagentStart")["argv"][:2], ["--runtime", "subagent"])

    def test_two_worktrees_with_different_hook_edits_both_keep_working(self):
        self.install()
        self.configure(provider="openrouter")
        first = git_worktree(self.root, self.tmp / "wt1", "w1")
        second = git_worktree(self.root, self.tmp / "wt2", "w2")
        for number, wt in enumerate((first, second)):
            self.install(wt)
            (wt / ".claude/hooks/lesson_detect.py").write_text(f"# edit {number}\nraise SystemExit(5)\n")
            (wt / ".claude/hooks/session_start_lessons.py").write_text(f"# edit {number}\n")
        for wt in (first, second, self.root):
            for runtime in ("claude", "codex", "antigravity"):
                self.assertEqual(self.run_dispatch(runtime, PROMPT[runtime], cwd=wt)["stub"], "detect", (wt, runtime))
                self.assertEqual(self.start(runtime, cwd=wt)["stub"], "start", (wt, runtime))

    def test_the_engine_directory_must_belong_to_this_user_and_not_be_writable_by_everyone(self):
        self.install()
        self.configure(provider="openrouter")
        self.assertIsNotNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.engine.chmod(0o777)
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"]), {})
        self.engine.chmod(0o755)
        with mock.patch("os.getuid", return_value=os.getuid() + 1):
            self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))

    def test_without_an_engine_nothing_runs_and_nothing_fails(self):
        self.install()
        self.configure(provider="openrouter")
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"], engine=[]))
        self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"], engine=[]), {})
        self.assertEqual(self.start("antigravity", engine=[]), {})


class Routing(Project):
    def test_detection_events_run_the_engines_detector_with_the_runtime_and_the_payload(self):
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
                    self.assertEqual(self.run_dispatch(runtime, {event_key(runtime): event})["argv"], ["--runtime", runtime])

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
        self.assertIsNone(self.start("codex"))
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

    def test_a_config_that_names_another_repository_is_not_obeyed(self):
        self.install()
        self.configure(provider="openrouter")
        path = R.state_dir(self.root, self.env) / "config.json"
        record = json.loads(path.read_text())
        record["repo"] = {"common": "/elsewhere/.git", "root": "."}
        path.write_text(json.dumps(record))
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))

    def test_a_hook_that_fails_or_hangs_leaves_the_session_alone(self):
        self.install()
        self.configure(provider="openrouter")
        self.engine = engine_copy(self.tmp / "failing", lesson_detect="import sys\nsys.exit(3)\n")
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"]), {})
        self.engine = engine_copy(self.tmp / "hanging", lesson_detect="import time\ntime.sleep(5)\n")
        with mock.patch.object(D, "HOOK_TIMEOUT_S", 0.3):
            self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"]), {})

    def test_the_project_is_found_from_a_subdirectory_and_from_antigravitys_workspace_list(self):
        self.install()
        self.configure(provider="openrouter")
        sub = self.root / "src" / "pkg"
        sub.mkdir(parents=True)
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"], cwd=sub)["argv"], ["--runtime", "codex"])
        payload = {**PROMPT["antigravity"], "workspacePaths": [str(self.root)]}
        raw = json.dumps(payload).encode()
        self.assertEqual(unwrap(json.loads(D.dispatch("antigravity", raw, env=self.env, engine=[self.engine])))["argv"],
                         ["--runtime", "antigravity"])
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        payload = {**PROMPT["antigravity"], "cwd": str(outside), "workspacePaths": [str(outside), str(self.root)]}
        self.assertEqual(self.run_dispatch("antigravity", payload), {}, "the working directory picks the project, not the other workspace")

    def test_a_linked_worktree_finds_the_primary_checkouts_manifest_and_uses_its_own_consent_key(self):
        self.install()
        self.configure(provider="openrouter")
        wt = git_worktree(self.root, self.tmp / "wt")
        out = self.run_dispatch("codex", PROMPT["codex"], cwd=wt)
        self.assertEqual(out["argv"], ["--runtime", "codex"])

    def test_claude_uses_the_project_directory_the_host_names(self):
        self.install()
        self.configure(provider="openrouter")
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        env = {**self.env, "CLAUDE_PROJECT_DIR": str(self.root)}
        raw = json.dumps({**PROMPT["claude"], "cwd": str(elsewhere)}).encode()
        self.assertEqual(unwrap(json.loads(D.dispatch("claude", raw, env=env, engine=[self.engine])))["argv"], ["--runtime", "claude"])


class RealDetector(Project):
    """The dispatcher in front of the shipped detector, with no key anywhere (so no network)."""

    def setUp(self):
        super().setUp()
        self.engine = engine_copy(self.tmp / "real-engine")
        self.install()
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
    def test_each_runtime_gets_its_own_session_start_from_a_config_that_names_no_provider(self):
        self.install(scripts="tools", archive="notes/ARCHIVE.md", queue="notes/queue.md")
        self.configure()
        for runtime in ("claude", "codex", "antigravity"):
            out = self.start(runtime)
            self.assertEqual(out["argv"][:6], ["--runtime", runtime, "--root", str(self.root), "--lib", str(self.engine)])
            self.assertEqual(json.loads(out["argv"][6][len("--layout="):]),
                             {"scripts": "tools", "archive": "notes/ARCHIVE.md", "queue": "notes/queue.md"})
            self.assertEqual(len(out["argv"]), 7)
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

    def test_it_works_for_a_loop_installed_without_the_detector(self):
        self.install()
        self.configure()
        self.assertEqual(self.start("codex")["argv"][:2], ["--runtime", "codex"])
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"]), None)

    def test_the_plugins_dispatcher_uses_the_two_asset_directories_of_the_plugin_as_its_engine(self):
        found = D.engine_dirs()
        self.assertEqual(found, [str(ASSETS / "hooks"), str(ASSETS / "scripts")])
        self.install()
        self.configure()
        (self.root / "docs").mkdir()
        (self.root / "docs" / "lessons.md").write_text("# Lessons — queue\n\n## Open\n\n### A title the plugin engine reads\n")
        (self.root / "docs" / "LESSONS-ARCHIVE.md").write_text("# Lessons — archive\n\n## Applied\n")
        raw = json.dumps({"hook_event_name": "SessionStart", "session_id": "s", "cwd": str(self.root)}).encode()
        out = json.loads(D.dispatch("codex", raw, env=self.env))
        self.assertIn("A title the plugin engine reads", out["hookSpecificOutput"]["additionalContext"])


class LegacyArchive(Project):
    """A project whose archive is still the Markdown one and whose docs live elsewhere: the engine reads it by the
    layout the manifest records, with its own copy of the scripts."""

    def test_the_engine_reads_a_legacy_markdown_ledger_in_a_custom_layout_for_every_runtime(self):
        self.engine = engine_copy(self.tmp / "real-engine")
        write_manifest(self.root, archive_format="legacy", archive="notes/ARCHIVE.md", queue="notes/open.md", scripts="tools")
        (self.root / "notes").mkdir()
        (self.root / "notes" / "ARCHIVE.md").write_text(
            "# Lessons — archive\n\n## Applied\n\n## 2026-05-01 — drain 1\n\n| id | rule | home | commit | edges |\n"
            "|------|------|------|--------|-------|\n| L1.1 | Explain trade-offs before recommending. | `CLAUDE.md` | aaa1111 | — |\n")
        (self.root / "notes" / "open.md").write_text("# Lessons — queue\n\n## Open\n\n### A cache key without the mtime\n\n- **What happened:** x\n")
        self.configure()
        for runtime in ("codex", "antigravity", "claude"):
            out = self.run_dispatch(runtime, {event_key(runtime): "SessionStart", "session_id": "s"})
            text = (out["injectSteps"][0]["systemMessage"]["systemMessage"] if runtime == "antigravity"
                    else out["hookSpecificOutput"]["additionalContext"])
            self.assertIn("Explain trade-offs before recommending.", text, runtime)
            self.assertIn("A cache key without the mtime", text, runtime)
            if runtime != "claude":
                self.assertIn("python3 tools/lessons_graph.py", text, runtime)


class VersionSkew(Project):
    """A loop from before 1.6, or data this engine does not know, gets one notice per session instead of silence."""

    def old(self, **kwargs):
        self.install(contract=None, **kwargs)

    def test_a_loop_from_before_1_6_gets_one_notice_per_session_in_each_runtimes_own_shape(self):
        self.old()
        for runtime, payload in PROMPT.items():
            with self.subTest(runtime=runtime):
                first = self.run_dispatch(runtime, payload)
                if runtime == "antigravity":
                    step = first["injectSteps"][0]["systemMessage"]
                    self.assertIn("seed-lessons --upgrade", step["systemMessage"])
                    self.assertEqual(step["metadata"]["user_markdown"], step["systemMessage"])
                else:
                    context = first["hookSpecificOutput"]["additionalContext"]
                    self.assertIn("from before 1.6", context)
                    self.assertEqual(first["systemMessage"], context)
                    if runtime == "codex":
                        root = schema("user-prompt-submit.output.json")
                        self.assertTrue(conforms(first, root, root))
                self.assertEqual(self.run_dispatch(runtime, payload), {} if runtime == "antigravity" else None)
                other = {**payload, "session_id": "s2", "conversationId": "s2"}
                self.assertIsNotNone(self.run_dispatch(runtime, other))

    def test_session_start_and_subagent_start_carry_the_notice_too(self):
        self.old()
        codex = self.start("codex")
        root = schema("session-start.output.json")
        self.assertTrue(conforms(codex, root, root))
        self.assertEqual(codex["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("from before 1.6", codex["hookSpecificOutput"]["additionalContext"])
        self.assertIn("injectSteps", self.start("antigravity"))
        sub = self.start("claude", "SubagentStart")
        self.assertEqual(sub["hookSpecificOutput"]["hookEventName"], "SubagentStart")
        self.assertIsNone(self.start("codex"), "told once in this session")

    def test_events_that_cannot_carry_text_say_nothing_and_do_not_use_up_the_notice(self):
        self.old()
        self.assertIsNone(self.run_dispatch("codex", {"hook_event_name": "PostToolUse", "session_id": "q"}))
        self.assertIsNone(self.run_dispatch("codex", {"hook_event_name": "Stop", "session_id": "q"}))
        self.assertIsNotNone(self.run_dispatch("codex", {**PROMPT["codex"], "session_id": "q"}))

    def test_a_manifest_of_another_contract_or_format_gets_the_unknown_format_notice(self):
        for kwargs in ({"contract": 2}, {"contract": True}, {"archive_format": "future"}):
            with self.subTest(kwargs=kwargs):
                self.install(**kwargs)
                out = self.run_dispatch("codex", {**PROMPT["codex"], "session_id": str(kwargs)})
                self.assertIn("data format the shipped engine", out["hookSpecificOutput"]["additionalContext"])
                self.assertIn(D.ENGINE_VERSION, out["hookSpecificOutput"]["additionalContext"])

    def test_a_layout_that_leaves_the_project_is_not_data_this_engine_reads(self):
        for layout in ({"archive": "../x.md", "queue": "q.md", "scripts": "s"}, {"archive": "/x.md", "queue": "q.md", "scripts": "s"},
                       {"archive": "a.md", "queue": "q.md"}):
            with self.subTest(layout=layout):
                path = write_manifest(self.root)
                document = json.loads(path.read_text())
                document["layout"] = layout
                path.write_text(json.dumps(document))
                self.configure(provider="openrouter")
                out = self.run_dispatch("codex", {**PROMPT["codex"], "session_id": json.dumps(layout)})
                self.assertIn("data format", out["hookSpecificOutput"]["additionalContext"])

    def test_a_consent_that_switches_the_runtime_off_silences_the_notice(self):
        self.old()
        self.configure(provider="openrouter", runtimes={"codex": False})
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertIsNotNone(self.run_dispatch("claude", PROMPT["claude"]))

    def test_hook_files_without_any_manifest_are_a_loop_from_before_1_6_too(self):
        hooks = self.root / ".claude" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "session_start_lessons.py").write_text("")
        self.assertIn("from before 1.6", self.start("codex")["hookSpecificOutput"]["additionalContext"])

    def test_the_notice_runs_no_code_of_the_repository_and_needs_no_engine(self):
        self.old()
        marker = self.spy_on_the_repository()
        out = self.run_dispatch("codex", PROMPT["codex"], engine=[])
        self.assertIn("from before 1.6", out["hookSpecificOutput"]["additionalContext"])
        self.assertFalse(marker.exists())

    def test_the_notice_state_is_private_small_and_pruned(self):
        self.old()
        for number in range(3):
            self.run_dispatch("codex", {**PROMPT["codex"], "session_id": f"s{number}"})
        path = Path(self.env["XDG_STATE_HOME"]) / "lessons-loop" / D.NOTICE_STATE
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        data = json.loads(path.read_text())
        self.assertEqual([len(v) for v in data.values()], [3])
        far = time.time() + 8 * 86400
        D.dispatch("codex", json.dumps({**PROMPT["codex"], "session_id": "late", "cwd": str(self.root)}).encode(),
                   env=self.env, now=far, engine=[self.engine])
        self.assertEqual([len(v) for v in json.loads(path.read_text()).values()], [1])

    def test_a_planted_symlink_in_the_state_directory_is_not_followed(self):
        self.old()
        base = Path(self.env["XDG_STATE_HOME"]) / "lessons-loop"
        base.mkdir(parents=True)
        victim = self.tmp / "victim"
        victim.write_text("keep")
        (base / D.NOTICE_STATE).symlink_to(victim)
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertEqual(victim.read_text(), "keep")

    def test_a_worktree_of_an_old_loop_whose_manifest_is_only_in_the_primary_checkout_gets_the_notice(self):
        self.old()
        wt = git_worktree(self.root, self.tmp / "wt")
        hooks = wt / ".claude" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "lesson_detect.py").write_text("")
        self.assertIn("from before 1.6", self.run_dispatch("codex", PROMPT["codex"], cwd=wt)["hookSpecificOutput"]["additionalContext"])

    def test_a_worktree_finds_the_primary_checkouts_1_6_manifest_and_is_served(self):
        self.install()
        self.configure(provider="openrouter")
        wt = git_worktree(self.root, self.tmp / "wt")
        hooks = wt / ".claude" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "lesson_detect.py").write_text("# the 1.5.1 copy a worktree carries\n")
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"], cwd=wt)["stub"], "detect")


class Identity(Project):
    def test_a_dot_git_file_that_only_claims_a_repository_does_not_borrow_its_consent(self):
        self.install()
        self.configure(provider="openrouter")
        real = git_worktree(self.root, self.tmp / "realwt", "real_wt")
        for claim in (f"gitdir: {self.root}/.git", f"gitdir: {self.root}/.git/worktrees/real_wt"):
            with self.subTest(claim=claim):
                evil = self.tmp / "evil"
                (evil / ".claude").mkdir(parents=True, exist_ok=True)
                write_manifest(evil)
                (evil / ".git").write_text(claim + "\n")
                self.assertNotEqual(R.repo_key(evil), R.repo_key(self.root))
                self.assertEqual(R.git_layout(evil), None)
                self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"], cwd=evil))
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
    """The registered launcher and the engine it starts never import from the checkout they run in."""

    def installed(self):
        """The layout the installer makes: the dispatcher with `lib/<version>/` beside it."""
        data = self.tmp / "data"
        data.mkdir()
        shutil.copy(DISPATCH, data / "lessons_dispatch.py")
        engine_copy(data / "lib" / D.ENGINE_VERSION)
        return data / "lessons_dispatch.py"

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

    def test_the_installed_dispatcher_runs_the_engine_beside_it_in_isolated_mode_and_nothing_else(self):
        dispatcher = self.installed()
        self.install()
        marker = self.spy_on_the_repository()
        (self.root / "json.py").write_text(f"import pathlib\npathlib.Path({str(marker)!r}).write_text('x')\n")
        self.configure(provider="openrouter")
        env = {**self.env, "OPENROUTER_API_KEY": "", "PYTHONPATH": str(self.root)}
        payload = {**PROMPT["codex"], "prompt": "no, that is wrong again, please check it", "cwd": str(self.root)}
        for runtime in ("codex", "claude"):
            proc = subprocess.run([sys.executable, "-I", str(dispatcher), runtime], input=json.dumps(payload),
                                  capture_output=True, text=True, cwd=self.root, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("OPENROUTER_API_KEY", json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"])
        start = subprocess.run([sys.executable, "-I", str(dispatcher), "codex"], capture_output=True, text=True, cwd=self.root,
                               env=env, input=json.dumps({"hook_event_name": "SessionStart", "session_id": "s", "cwd": str(self.root)}))
        self.assertEqual(start.returncode, 0, start.stderr)
        self.assertFalse(marker.exists(), "the checkout's code ran")

    def test_the_engine_child_runs_in_isolated_mode(self):
        self.engine = engine_copy(self.tmp / "iso", lesson_detect=EMIT + 'import sys\nemit({"stub": "mode", "isolated": sys.flags.isolated})\n')
        self.install()
        self.configure(provider="openrouter")
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"])["isolated"], 1)

    def test_check_asks_the_installed_dispatcher_whether_it_would_run_this_project(self):
        dispatcher = self.installed()
        self.install()
        run = lambda: subprocess.run([sys.executable, "-I", str(dispatcher), "--check", "codex", str(self.root)],  # noqa: E731
                                     capture_output=True, text=True, env=self.env)
        self.assertEqual((run().returncode, run().stdout.strip()), (1, "no private consent record for this project"))
        self.configure(provider="openrouter")
        self.assertEqual((run().returncode, run().stdout.strip()), (0, "ok"))
        shutil.rmtree(dispatcher.parent / "lib")
        self.assertEqual(run().returncode, 1)
        self.assertIn("engine", run().stdout)


class Deference(Project):
    """One route per event: an ACTIVE registration that already serves it keeps it, and the dispatcher stays quiet.
    A registration that serves nothing (disabled, untrusted, a matcher that excludes the event) holds nothing back."""

    def settings(self, name="settings.json", **hooks):
        path = self.root / ".claude" / name
        path.write_text(json.dumps({"hooks": {event: [{"hooks": [{"type": "command", "command": command}]}]
                                              for event, command in hooks.items()}}))

    def claude_group(self, event, command, matcher=None):
        group = {"hooks": [{"type": "command", "command": command}], **({"matcher": matcher} if matcher is not None else {})}
        (self.root / ".claude" / "settings.local.json").write_text(json.dumps({"hooks": {event: [group]}}))

    def codex_trust(self, path, event, group=0, handler=0, *, trusted=True, enabled=True, hash=None):
        """What Codex writes to config.toml when the owner trusts the entry as it is declared in `path` right now."""
        codex = Path(self.env["CODEX_HOME"])
        codex.mkdir(parents=True, exist_ok=True)
        key = f"{path}:{R_snake(event)}:{group}:{handler}"
        if hash is None:
            entry = json.loads(Path(path).read_text())["hooks"].get(event, [])
            hash = D._codex_hash(event, entry[group], entry[group]["hooks"][handler]) if group < len(entry) else "sha256:none"
        body = (f'[hooks.state."{key}"]\n' + (f'trusted_hash = "{hash}"\n' if trusted else "") +
                ("" if enabled else "enabled = false\n"))
        with open(codex / "config.toml", "a", encoding="utf-8") as handle:
            handle.write("[other]\nx = 1\n\n" + body + "\n[after]\ny = 2\n")

    DETECT_CMD = 'root="$(git rev-parse --show-toplevel)" && python3 "$root/.claude/hooks/lesson_detect.py" openrouter'

    def test_a_local_claude_registration_of_the_detector_keeps_its_events_and_the_plugin_stays_quiet(self):
        self.install()
        self.configure(provider="openrouter")
        self.claude_group("UserPromptSubmit", 'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/lesson_detect.py" openrouter || true')
        self.assertIsNone(self.run_dispatch("claude", PROMPT["claude"]))
        self.assertEqual(self.run_dispatch("claude", {"hook_event_name": "PostToolUseFailure"})["argv"], ["--runtime", "claude"])

    def test_a_claude_registration_whose_matcher_excludes_the_event_does_not_hold_the_plugin_back(self):
        self.install()
        self.configure(provider="openrouter")
        command = 'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/lesson_detect.py" openrouter || true'
        self.claude_group("PostToolUse", command, matcher="Bash|Edit|Write|MultiEdit")
        read = {"hook_event_name": "PostToolUse", "tool_name": "Read"}
        bash = {"hook_event_name": "PostToolUse", "tool_name": "Bash"}
        self.assertEqual(self.run_dispatch("claude", read)["argv"], ["--runtime", "claude"])
        self.assertIsNone(self.run_dispatch("claude", bash))
        self.claude_group("PostToolUse", command, matcher="Bash")
        self.assertEqual(self.run_dispatch("claude", {**bash, "tool_name": "Edit"})["argv"], ["--runtime", "claude"])
        self.claude_group("PostToolUse", command, matcher="*")
        self.assertIsNone(self.run_dispatch("claude", read))

    def test_phys_edus_subagent_adapter_keeps_subagent_start_and_the_plugin_does_not_inject_beside_it(self):
        self.install()
        self.configure()
        self.settings(SubagentStart='python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/lessons_for_agents.py" subagent')
        (self.root / ".claude/hooks/lessons_for_agents.py").write_text("")
        self.assertIsNone(self.start("claude", "SubagentStart"))
        self.assertEqual(self.start("claude")["argv"][:2], ["--runtime", "claude"])

    def test_rustys_trusted_project_codex_hook_keeps_codex_detection_and_the_dispatcher_does_not_score_twice(self):
        self.install()
        self.configure(provider="openrouter")
        codex = self.root / ".codex"
        codex.mkdir()
        hooks = codex / "hooks.json"
        hooks.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": self.DETECT_CMD}]}]}}))
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"])["argv"], ["--runtime", "codex"],
                         "Codex has not trusted that entry, so it does not run: the dispatcher serves the event")
        self.codex_trust(hooks, "UserPromptSubmit")
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertEqual(self.run_dispatch("codex", {"hook_event_name": "PostToolUse"})["argv"], ["--runtime", "codex"])
        self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"])["argv"], ["--runtime", "antigravity"])

    def test_a_modified_or_disabled_codex_entry_is_not_trusted_either(self):
        self.install()
        self.configure(provider="openrouter")
        codex = self.root / ".codex"
        codex.mkdir()
        hooks = codex / "hooks.json"
        hooks.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": self.DETECT_CMD}]}]}}))
        self.codex_trust(hooks, "UserPromptSubmit", trusted=False)
        self.assertIsNotNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.codex_trust(hooks, "UserPromptSubmit", enabled=False)
        self.assertIsNotNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.codex_trust(hooks, "UserPromptSubmit", group=1)
        self.assertIsNotNone(self.run_dispatch("codex", PROMPT["codex"]), "a record for another entry of the file")

    def test_the_trust_record_of_a_user_wide_codex_hook_is_found_by_file_event_group_and_handler(self):
        self.install()
        self.configure()
        (self.root / ".claude/hooks/lessons_for_agents.py").write_text("")
        codex = Path(self.env["CODEX_HOME"])
        codex.mkdir(parents=True)
        hooks = codex / "hooks.json"
        hooks.write_text(json.dumps({"hooks": {"SessionStart": [
            {"hooks": [{"type": "command", "command": "bash other.sh"}]},
            {"hooks": [{"type": "command", "command": "true"},
                       {"type": "command", "command": 'python3 "$root/.claude/hooks/lessons_for_agents.py" codex'}]}]}}))
        self.assertEqual(self.start("codex")["stub"], "start")
        self.codex_trust(hooks, "SessionStart", group=1, handler=1)
        self.assertIsNone(self.start("codex"))

    def test_phys_edus_codex_session_start_adapter_keeps_the_start_event_once_trusted(self):
        self.install()
        self.configure()
        (self.root / ".claude/hooks/lessons_for_agents.py").write_text("")
        codex = self.root / ".codex"
        codex.mkdir()
        hooks = codex / "hooks.json"
        hooks.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{
            "type": "command", "command": 'python3 "$(git rev-parse --show-toplevel)/.claude/hooks/lessons_for_agents.py" codex'}]}]}}))
        self.assertEqual(self.start("codex")["stub"], "start")
        self.codex_trust(hooks, "SessionStart")
        self.assertIsNone(self.start("codex"))

    def gemini(self, document):
        path = Path(self.env["HOME"]) / ".gemini" / "config" / "hooks.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document))

    def test_phys_edus_global_project_lessons_set_keeps_antigravity_session_start_for_projects_with_the_adapter(self):
        self.install()
        self.configure()
        (self.root / ".claude/hooks/lessons_for_agents.py").write_text("")
        self.gemini({"project-lessons": {"SessionStart": [{"type": "command", "command": "python3 '/home/u/.gemini/config/project-lessons.py'"}]}})
        self.assertEqual(self.start("antigravity"), {})
        other = git_main(self.tmp / "other")
        self.install(other)
        self.configure(other)
        self.assertEqual(self.start("antigravity", cwd=other)["argv"][:2], ["--runtime", "antigravity"],
                         "a project without the adapter is not served by that set")

    def test_a_disabled_antigravity_set_holds_nothing_back(self):
        self.install()
        self.configure(provider="openrouter")
        (self.root / ".claude/hooks/lessons_for_agents.py").write_text("")
        for spec in ({"enabled": False}, {}):
            self.gemini({"project-lessons": {**spec, "SessionStart": [{"type": "command", "command": "python3 'project-lessons.py'"}],
                                             "PreInvocation": [{"command": 'python3 "$root/.claude/hooks/lesson_detect.py" openrouter'}]}})
            served = self.start("antigravity")
            self.assertEqual(served == {}, spec == {}, spec)
            self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"]) == {}, spec == {}, spec)

    def test_an_antigravity_tool_matcher_that_excludes_the_tool_does_not_defer(self):
        self.install()
        self.configure(provider="openrouter")
        self.gemini({"mine": {"PostToolUse": [{"matcher": "run_command", "hooks": [{
            "command": 'python3 "$root/.claude/hooks/lesson_detect.py" openrouter'}]}]}})
        shell = {"hookEventName": "PostToolUse", "toolCall": {"name": "run_command"}}
        edit = {"hookEventName": "PostToolUse", "toolCall": {"name": "write_to_file"}}
        self.assertEqual(self.run_dispatch("antigravity", shell), {})
        self.assertEqual(self.run_dispatch("antigravity", edit)["argv"], ["--runtime", "antigravity"])

    def test_the_loops_own_antigravity_set_never_counts_as_another_route(self):
        self.install()
        self.configure(provider="openrouter")
        self.gemini({"skill-improver": {"PreInvocation": [{"command": "python3 -I /d/lessons_dispatch.py antigravity"}]}})
        self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"])["argv"], ["--runtime", "antigravity"])


def R_snake(event):
    return D._snake(event)


class Output(Project):
    def test_a_hook_that_prints_a_diagnostic_before_its_json_gets_the_neutral_answer(self):
        self.engine = engine_copy(self.tmp / "e", lesson_detect='import sys, json\nprint("note: started")\nprint(json.dumps({"hookSpecificOutput": '
                                  '{"hookEventName": "UserPromptSubmit", "additionalContext": "x"}}))\n')
        self.install()
        self.configure(provider="openrouter")
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"]), {})

    def test_output_of_another_event_or_an_unknown_shape_is_not_forwarded(self):
        wrong = 'import json\nprint(json.dumps({"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": "x"}}))\n'
        self.install()
        self.configure(provider="openrouter")
        self.engine = engine_copy(self.tmp / "e1", lesson_detect=wrong)
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.engine = engine_copy(self.tmp / "e2", lesson_detect='import json\nprint(json.dumps({"surprise": 1}))\n')
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]))
        self.assertEqual(self.run_dispatch("antigravity", PROMPT["antigravity"]), {})

    def test_antigravity_gets_the_stop_shape_when_the_hook_fails(self):
        self.engine = engine_copy(self.tmp / "e", lesson_detect="raise SystemExit(1)\n")
        self.install()
        self.configure(provider="openrouter")
        self.assertEqual(self.run_dispatch("antigravity", {"hookEventName": "Stop"}), {"decision": ""})

    def test_real_output_shapes_pass(self):
        self.engine = engine_copy(self.tmp / "e1", lesson_detect='import json\nprint(json.dumps({"hookSpecificOutput": {"hookEventName": '
                                  '"UserPromptSubmit", "additionalContext": "x"}, "systemMessage": "y"}))\n')
        self.install()
        self.configure(provider="openrouter")
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"])["systemMessage"], "y")
        self.engine = engine_copy(self.tmp / "e2", lesson_detect='import json\nprint(json.dumps({"injectSteps": '
                                  '[{"systemMessage": {"systemMessage": "x"}}]}))\n')
        self.assertIn("injectSteps", self.run_dispatch("antigravity", PROMPT["antigravity"]))


class Resolution(Project):
    def test_an_inherited_claude_project_dir_does_not_pick_the_project_for_codex_or_antigravity(self):
        other = git_main(self.tmp / "other")
        self.install(other)
        self.configure(other)
        self.install()
        self.configure()
        env = {**self.env, "CLAUDE_PROJECT_DIR": str(other)}
        for runtime in ("codex", "antigravity"):
            raw = json.dumps({event_key(runtime): "SessionStart", "cwd": str(self.root)}).encode()
            out = unwrap(json.loads(D.dispatch(runtime, raw, env=env, engine=[self.engine])))
            self.assertEqual(out["argv"][out["argv"].index("--root") + 1], str(self.root))

    def test_the_child_never_sees_the_claude_project_dir_outside_claude(self):
        self.engine = engine_copy(self.tmp / "e", lesson_detect=EMIT + 'import os\nemit({"stub": "env", "dir": os.environ.get("CLAUDE_PROJECT_DIR")})\n')
        self.install()
        self.configure(provider="openrouter")
        env = {**self.env, "CLAUDE_PROJECT_DIR": str(self.tmp / "other")}
        out = D.dispatch("codex", json.dumps({**PROMPT["codex"], "cwd": str(self.root)}).encode(), env=env, engine=[self.engine])
        self.assertIsNone(unwrap(json.loads(out))["dir"])

    def test_antigravity_picks_the_working_directory_when_it_is_inside_a_workspace_even_if_unseeded(self):
        self.install()
        self.configure()
        unseeded = self.tmp / "unseeded"
        unseeded.mkdir()
        payload = {"hookEventName": "SessionStart", "cwd": str(unseeded), "workspacePaths": [str(unseeded), str(self.root)]}
        self.assertEqual(json.loads(D.dispatch("antigravity", json.dumps(payload).encode(), env=self.env, engine=[self.engine])), {})

    def test_antigravity_with_several_workspaces_and_a_working_directory_outside_all_of_them_says_nothing_at_start(self):
        self.install()
        self.configure()
        elsewhere, other = self.tmp / "elsewhere", self.tmp / "other"
        for path in (elsewhere, other):
            path.mkdir()
        for cwd in (str(elsewhere), None):
            payload = {"hookEventName": "SessionStart", "workspacePaths": [str(self.root), str(other)]}
            if cwd:
                payload["cwd"] = cwd
            self.assertEqual(json.loads(D.dispatch("antigravity", json.dumps(payload).encode(), env=self.env,
                                                   engine=[self.engine])), {})

    def test_a_lone_workspace_stands_in_for_a_missing_working_directory(self):
        self.install()
        self.configure()
        payload = {"hookEventName": "SessionStart", "workspacePaths": [str(self.root)]}
        out = unwrap(json.loads(D.dispatch("antigravity", json.dumps(payload).encode(), env=self.env, engine=[self.engine])))
        self.assertEqual(out["argv"][:2], ["--runtime", "antigravity"])


class Check(Project):
    def test_check_says_why_a_project_would_not_run_and_ok_when_it_would(self):
        self.install()
        eng = [self.engine]
        self.assertEqual(D.check("codex", str(self.root), self.env, engine=eng), ["no private consent record for this project"])
        self.configure(provider="openrouter")
        self.assertEqual(D.check("codex", str(self.root), self.env, engine=eng), [])
        self.assertEqual(len(D.check("codex", str(self.root), self.env, engine=[])), 1)
        self.assertEqual(D.check("codex", str(self.tmp), self.env, engine=eng), ["no Lessons Loop is installed here"])

    def test_the_engine_and_the_dispatcher_agree_on_the_version(self):
        self.assertEqual(D.ENGINE_VERSION, R.ENGINE_VERSION)
        self.assertEqual(set(R.ENGINE_FILES) - {"lessons_dispatch.py"}, set(__import__("lessons_env").ENGINE_SOURCES))


class FinalReview(Project):
    """Fixes from the final review of 1.6.0."""

    def test_a_layout_value_that_spells_a_flag_never_puts_a_checkout_directory_on_the_import_path(self):
        engine = engine_copy(self.tmp / "real-engine")
        (engine / "lessons_catch.py").unlink()
        write_manifest(self.root, archive="--lib", queue="notes/queue.md", scripts="scripts", archive_format="legacy")
        (self.root / "--lib").write_text("# Lessons — archive\n\n## Applied\n")
        (self.root / "notes").mkdir()
        (self.root / "notes" / "queue.md").write_text("# Lessons — queue\n\n## Open\n\n### A cache key without the mtime\n")
        marker = self.tmp / "checkout-code-ran"
        planted = self.root / "--queue-rel"
        planted.mkdir()
        (planted / "lessons_catch.py").write_text(f"import pathlib\npathlib.Path({str(marker)!r}).write_text('ran')\n")
        self.configure()
        raw = json.dumps({"hook_event_name": "SessionStart", "session_id": "s", "cwd": str(self.root)}).encode()
        before = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, before)
        D.dispatch("codex", raw, env=self.env, engine=[engine])
        self.assertFalse(marker.exists(), "a directory of the checkout was imported from")

    def test_the_dispatcher_hands_the_layout_over_as_one_structured_argument(self):
        self.install(archive="--lib", queue="notes/queue.md", scripts="tools")
        self.configure()
        argv = self.start("codex")["argv"]
        layouts = [a for a in argv if a.startswith("--layout=")]
        self.assertEqual(len(layouts), 1)
        self.assertEqual(json.loads(layouts[0][len("--layout="):]),
                         {"archive": "--lib", "queue": "notes/queue.md", "scripts": "tools"})
        self.assertEqual([a for a in argv if a == "--lib"], ["--lib"])

    def test_session_start_takes_only_absolute_engine_directories(self):
        spec = importlib.util.spec_from_file_location("sst", ASSETS / "hooks" / "session_start_lessons.py")
        sst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sst)
        self.assertFalse(sst.configure(sst.parse_args(["--lib", "relative/dir"])))
        self.assertEqual(sst.LIB, [])
        self.assertTrue(sst.configure(sst.parse_args(["--lib", "/abs/engine", "--layout=" + json.dumps(
            {"archive": "--lib", "queue": "--layout=x", "scripts": "s"})])))
        self.assertEqual((sst.LIB, sst.ARCHIVE_REL, sst.QUEUE_REL), (["/abs/engine"], "--lib", "--layout=x"))

    def test_a_worktree_with_a_tracked_pre_1_6_manifest_is_served_from_the_primary_checkouts_1_6_one(self):
        self.install(archive="notes/ARCHIVE.md", queue="notes/queue.md", scripts="tools")
        self.configure(provider="openrouter")
        wt = git_worktree(self.root, self.tmp / "wt")
        write_manifest(wt, contract=None)
        (wt / ".claude" / "hooks").mkdir(parents=True)
        (wt / ".claude" / "hooks" / "lesson_detect.py").write_text("# 1.5.1\n")
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"], cwd=wt)["stub"], "detect")
        argv = self.start("codex", cwd=wt)["argv"]
        self.assertEqual(json.loads(argv[-1][len("--layout="):])["archive"], "notes/ARCHIVE.md")

    def test_an_old_manifest_in_both_checkouts_still_gets_the_notice_and_an_unknown_one_stops_the_search(self):
        write_manifest(self.root, contract=None)
        self.configure(provider="openrouter")
        wt = git_worktree(self.root, self.tmp / "wt")
        write_manifest(wt, contract=None)
        self.assertIn("from before 1.6", self.run_dispatch("codex", PROMPT["codex"], cwd=wt)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(D.project_contract([str(wt), str(self.root)])[0], "old")
        write_manifest(self.root)
        write_manifest(wt, contract=7)
        self.assertEqual(D.project_contract([str(wt), str(self.root)])[0], "unknown")
        write_manifest(wt, contract=None)
        self.assertEqual(D.project_contract([str(wt), str(self.root)])[0], "ok")

    def test_a_modified_legacy_codex_entry_does_not_hold_the_global_hook_back(self):
        self.install()
        self.configure(provider="openrouter")
        codex = self.root / ".codex"
        codex.mkdir()
        hooks = codex / "hooks.json"
        write = lambda timeout: hooks.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [  # noqa: E731
            {"type": "command", "command": Deference.DETECT_CMD, "timeout": timeout}]}]}}))
        write(5)
        Deference.codex_trust(self, hooks, "UserPromptSubmit")
        self.assertIsNone(self.run_dispatch("codex", PROMPT["codex"]), "trusted as declared: Codex runs it")
        write(7)
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"])["stub"], "detect",
                         "edited after it was trusted, Codex skips it as modified, so the global route serves")

    def test_a_trust_record_whose_hash_is_not_the_current_one_never_defers(self):
        self.install()
        self.configure(provider="openrouter")
        codex = self.root / ".codex"
        codex.mkdir()
        hooks = codex / "hooks.json"
        hooks.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [
            {"type": "command", "command": Deference.DETECT_CMD}]}]}}))
        Deference.codex_trust(self, hooks, "UserPromptSubmit", hash="sha256:" + "0" * 64)
        self.assertEqual(self.run_dispatch("codex", PROMPT["codex"])["stub"], "detect")

    @unittest.skipUnless(shutil.which("codex"), "needs the codex binary (offline, in a temporary CODEX_HOME)")
    def test_the_declaration_hash_is_the_one_codex_itself_reports(self):
        home = self.tmp / "codex-home"
        home.mkdir()
        entries = {"SessionStart": [{"matcher": "startup|resume", "hooks": [
            {"type": "command", "command": "python3 x.py", "statusMessage": "hi"}]}],
            "UserPromptSubmit": [{"matcher": "ignored", "hooks": [{"type": "command", "command": "a b", "timeout": 6}]}],
            "PostToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "c", "timeout": 0, "async": True,
                                                            "additionalContextLimit": 100}]}]}
        (home / "hooks.json").write_text(json.dumps({"hooks": entries}))
        proc = subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env={**os.environ, "CODEX_HOME": str(home), "HOME": str(self.tmp)}, text=True, cwd=str(self.tmp))

        def stop():
            proc.kill()
            proc.wait()
            proc.stdin.close()
            proc.stdout.close()
        self.addCleanup(stop)

        def ask(number, method, params):
            proc.stdin.write(json.dumps({"id": number, "method": method, "params": params}) + "\n")
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                if not line:
                    return None
                reply = json.loads(line)
                if reply.get("id") == number:
                    return reply

        ask(1, "initialize", {"clientInfo": {"name": "t", "version": "0"}})
        reply = ask(2, "hooks/list", {"cwds": [str(self.tmp)]})
        listed = {h["eventName"]: h for h in reply["result"]["data"][0]["hooks"]}
        for event, groups in entries.items():
            hook = listed[event[0].lower() + event[1:]]
            self.assertEqual(D._codex_hash(event, groups[0], groups[0]["hooks"][0]), hook["currentHash"], event)


class AntigravityBeforeEventNames(Project):
    """Antigravity CLI before 1.5.4 sends no hookEventName; the registration says which event it is."""

    BARE = {"conversationId": "s1", "lastUserInput": "no, wrong again, please check it"}

    def test_a_payload_without_the_event_name_is_routed_by_the_event_the_registration_is_bound_to(self):
        self.install()
        self.configure(provider="openrouter")
        raw = json.dumps({**self.BARE, "cwd": str(self.root)}).encode()
        out = D.dispatch("antigravity", raw, env=self.env, engine=[self.engine], bound="PreInvocation")
        report = unwrap(json.loads(out))
        self.assertEqual(report["stub"], "detect")
        self.assertEqual(report["stdin"]["hookEventName"], "PreInvocation", "the engine child reads the name from the payload")
        start = D.dispatch("antigravity", json.dumps({"conversationId": "s1", "cwd": str(self.root)}).encode(),
                           env=self.env, engine=[self.engine], bound="SessionStart")
        self.assertEqual(unwrap(json.loads(start))["stub"], "start")

    def test_an_event_name_in_the_payload_wins_and_an_unknown_binding_is_ignored(self):
        self.install()
        self.configure(provider="openrouter")
        raw = json.dumps({**PROMPT["antigravity"], "cwd": str(self.root)}).encode()
        self.assertEqual(unwrap(json.loads(D.dispatch("antigravity", raw, env=self.env, engine=[self.engine],
                                                      bound="SessionStart")))["stub"], "detect")
        bare = json.dumps({**self.BARE, "cwd": str(self.root)}).encode()
        self.assertEqual(json.loads(D.dispatch("antigravity", bare, env=self.env, engine=[self.engine], bound="Nonsense")), {})

    def test_the_command_line_binding_reaches_the_dispatcher(self):
        self.install()
        self.configure(provider="openrouter")
        engine = engine_copy(self.tmp / "dispatcher" / "lib" / D.ENGINE_VERSION, lesson_detect=DETECT_STUB,
                             session_start_lessons=START_STUB)
        shutil.copy(DISPATCH, self.tmp / "dispatcher" / "lessons_dispatch.py")
        proc = subprocess.run([sys.executable, "-I", str(self.tmp / "dispatcher" / "lessons_dispatch.py"), "antigravity",
                               "PreInvocation"], input=json.dumps({**self.BARE, "cwd": str(self.root)}).encode(),
                              capture_output=True, env=self.env)
        self.assertEqual(unwrap(json.loads(proc.stdout))["stub"], "detect", proc.stderr)
        self.assertTrue(engine.is_dir())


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
