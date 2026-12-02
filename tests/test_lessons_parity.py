"""The same event through Claude Code, Codex and Antigravity must reach the same decision, and every entry point must fail open."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ASSETS = (Path(__file__).resolve().parent.parent / "plugins" / "skill-improver" / "skills"
          / "skill-improver" / "assets" / "lessons-loop")
HOOK = ASSETS / "hooks" / "lesson_detect.py"
_spec = importlib.util.spec_from_file_location("lesson_detect", HOOK)
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)

KEY = "sk-or-v1-" + "9a8b" * 16
T0 = 1_700_000_000.0
CORRECTION = "no, we use alembic migrations here, never raw sql"


class Recorder:
    def __init__(self, scores):
        self.scores, self.bodies = list(scores), []

    def __call__(self, provider, key, body):
        self.bodies.append(body)
        return self.scores.pop(0)


class Parity(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.project = self.tmp / "proj"
        self.project.mkdir()

    def envelopes(self):
        project = str(self.project)
        codex = {"session_id": "s", "cwd": project, "model": "m", "permission_mode": "default",
                 "transcript_path": None, "turn_id": "t"}
        agy = {"conversationId": "s", "workspacePaths": [project], "cwd": project, "lastUserInput": CORRECTION,
               "executionId": "e"}
        return {
            "claude": [
                ("UserPromptSubmit", {"session_id": "s", "cwd": project, "prompt": CORRECTION}),
                ("PostToolUseFailure", {"session_id": "s", "cwd": project, "tool_name": "Bash",
                                        "tool_input": {"command": "pytest tests/test_a.py"},
                                        "tool_use_id": "u1", "error": "Exit code 1"}),
                ("UserPromptSubmit", {"session_id": "s", "cwd": project, "prompt": "ok, carry on with the plan"}),
            ],
            "codex": [
                ("UserPromptSubmit", {**codex, "prompt": CORRECTION}),
                ("PostToolUse", {**codex, "tool_name": "Bash", "tool_use_id": "u1",
                                 "tool_input": {"command": "pytest tests/test_a.py"},
                                 "tool_response": "Process exited with code 1\nOutput:\n"}),
                ("UserPromptSubmit", {**codex, "prompt": "ok, carry on with the plan"}),
            ],
            "antigravity": [
                ("PreInvocation", {**agy, "invocationNum": 1}),
                ("PostToolUse", {**agy, "error": "exit status 1",
                                 "toolCall": {"id": "u1", "name": "run_command",
                                              "args": {"CommandLine": "pytest tests/test_a.py"}}}),
                ("PreInvocation", {**agy, "lastUserInput": "ok, carry on with the plan", "executionId": "e2",
                                   "invocationNum": 1}),
            ],
        }

    def play(self, runtime, steps):
        recorder = Recorder([0.2, 0.9, 0.1])
        state = self.tmp / ("state-" + runtime)
        replies = [D.run(event, payload, "openrouter", env={"OPENROUTER_API_KEY": KEY}, project_dir=self.project,
                         state_dir=state, now=T0 + i * 700, transport=recorder, runtime=runtime)
                   for i, (event, payload) in enumerate(steps)]
        return recorder.bodies, replies

    @staticmethod
    def delivered(runtime, reply):
        if not reply:
            return ""
        if runtime == "antigravity":
            return "".join(step["systemMessage"]["systemMessage"] for step in reply.get("injectSteps", []))
        return reply["hookSpecificOutput"]["additionalContext"]

    def test_the_same_correction_and_failure_give_identical_requests_and_the_same_nudge(self):
        results = {runtime: self.play(runtime, steps) for runtime, steps in self.envelopes().items()}
        bodies = {runtime: result[0] for runtime, result in results.items()}
        self.assertEqual(len(bodies["claude"]), 3)
        self.assertEqual(bodies["codex"], bodies["claude"])
        self.assertEqual(bodies["antigravity"], bodies["claude"])
        texts = {runtime: [self.delivered(runtime, r) for r in result[1]] for runtime, result in results.items()}
        self.assertEqual(texts["claude"][0], "")
        self.assertIn("Possible lesson", texts["claude"][1])
        self.assertEqual(texts["codex"][1], texts["claude"][1])
        self.assertEqual(texts["antigravity"][2], texts["claude"][1], "agy delivers at the next PreInvocation")
        self.assertEqual(texts["antigravity"][1], "")

    def test_each_runtime_gets_its_own_reply_shape(self):
        replies = {runtime: self.play(runtime, steps)[1] for runtime, steps in self.envelopes().items()}
        self.assertEqual(replies["claude"][1]["hookSpecificOutput"]["hookEventName"], "PostToolUseFailure")
        self.assertEqual(replies["codex"][1]["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertEqual(replies["antigravity"][1], {})
        self.assertEqual(list(replies["antigravity"][2]), ["injectSteps"])


class EntryPoint(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.project = self.tmp / "proj"
        self.project.mkdir()
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.tmp / "home"),
                    "XDG_STATE_HOME": str(self.tmp / "xdg"), "TMPDIR": str(self.tmp)}

    def run_hook(self, stdin, *argv, script=HOOK, env=None):
        return subprocess.run([sys.executable, "-I", str(script), *argv], input=stdin, capture_output=True,
                              text=True, env=env or self.env, cwd=self.tmp, timeout=30)

    def test_claude_without_a_key_prints_one_notice_and_exits_zero(self):
        payload = {"hook_event_name": "PostToolUseFailure", "session_id": "s", "cwd": str(self.project),
                   "tool_name": "Bash", "tool_input": {"command": "make"}, "error": "Exit code 2\nboom"}
        proc = self.run_hook(json.dumps(payload), "openrouter", env={**self.env, "CLAUDE_PROJECT_DIR": str(self.project)})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        reply = json.loads(proc.stdout)
        self.assertIn("no OPENROUTER_API_KEY is visible", reply["hookSpecificOutput"]["additionalContext"])
        again = self.run_hook(json.dumps(payload), "openrouter", env={**self.env, "CLAUDE_PROJECT_DIR": str(self.project)})
        self.assertEqual((again.returncode, again.stdout), (0, ""))

    def test_codex_carries_notices_on_post_tool_use_and_prints_nothing_on_stop(self):
        base = {"session_id": "s", "cwd": str(self.project), "model": "m", "permission_mode": "default",
                "transcript_path": None, "turn_id": "t"}
        post = {**base, "hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "make"},
                "tool_use_id": "c1", "tool_response": "Process exited with code 2\nOutput:\nboom\n"}
        proc = self.run_hook(json.dumps(post), "openrouter", "--runtime", "codex")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        reply = json.loads(proc.stdout)
        self.assertEqual(reply["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertIn("systemMessage", reply)
        stop = self.run_hook(json.dumps({**base, "hook_event_name": "Stop", "last_assistant_message": "done",
                                         "stop_hook_active": False}), "openrouter", "--runtime", "codex")
        self.assertEqual((stop.returncode, stop.stdout), (0, ""))

    def test_antigravity_always_prints_valid_json(self):
        cases = (
            ("garbage", "{}"),
            ("[]", "{}"),
            (json.dumps({"hookEventName": "Stop", "conversationId": "g"}), '{"decision": ""}'),
            (json.dumps({"hookEventName": "PostToolUse", "conversationId": "g", "cwd": str(self.project)}), "{}"),
            (json.dumps({"hookEventName": "SessionStart", "conversationId": "g", "cwd": str(self.project)}), "{}"),
        )
        for stdin, expected in cases:
            with self.subTest(stdin=stdin[:30]):
                proc = self.run_hook(stdin, "openrouter", "--runtime", "antigravity")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout), json.loads(expected))

    def test_antigravity_pre_invocation_delivers_the_no_key_notice_as_an_inject_step(self):
        payload = {"hookEventName": "PreInvocation", "conversationId": "g", "cwd": str(self.project),
                   "workspacePaths": [str(self.project)], "lastUserInput": CORRECTION, "executionId": "e",
                   "invocationNum": 1}
        proc = self.run_hook(json.dumps(payload), "openrouter", "--runtime", "antigravity")
        step = json.loads(proc.stdout)["injectSteps"][0]["systemMessage"]
        self.assertIn("no OPENROUTER_API_KEY is visible to this antigravity session", step["systemMessage"])
        self.assertEqual(step["metadata"]["user_markdown"], step["systemMessage"])

    def test_a_half_installed_loop_without_the_runtime_module_still_exits_zero(self):
        lone = self.tmp / "hooks" / "lesson_detect.py"
        lone.parent.mkdir()
        shutil.copy(HOOK, lone)
        claude = self.run_hook("{}", "openrouter", script=lone)
        agy = self.run_hook(json.dumps({"hookEventName": "Stop"}), "openrouter", "--runtime", "antigravity", script=lone)
        self.assertEqual((claude.returncode, claude.stdout), (0, ""))
        self.assertEqual((agy.returncode, json.loads(agy.stdout)), (0, {"decision": ""}))

    def test_an_unknown_runtime_or_provider_is_silent(self):
        for argv in (("openrouter", "--runtime", "vim"), ("nope",), ()):
            proc = self.run_hook(json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": CORRECTION}), *argv)
            self.assertEqual((proc.returncode, proc.stdout), (0, ""))

    def test_the_hook_loads_its_sibling_when_run_isolated_from_another_directory(self):
        proc = self.run_hook("", "--status", "typesafe")
        self.assertIn(proc.returncode, (0, 1))
        self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
