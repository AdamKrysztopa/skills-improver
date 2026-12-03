"""The content-free detection funnel: what is written, what never is, how capture joins it, and the report."""

from __future__ import annotations

import hermetic  # noqa: F401
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import test_lessons_budget as B
from test_lessons_budget import D, Harness, Scores, failure, private, T0, KEY, DAY
from test_lessons_runtime import git_main, git_worktree, seed
from test_migrate_v12 import SKILL

R = D.R
ASSETS = SKILL / "assets/lessons-loop"
GRAPH = ASSETS / "scripts/lessons_graph.py"
sys.path.insert(0, str(ASSETS / "scripts"))
import lessons_archive as A  # noqa: E402
import lessons_report as report  # noqa: E402


def records(state, **where):
    out = R.funnel_read(state)
    return [r for r in out if all(r.get(k) == v for k, v in where.items())]


class Writer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name).resolve() / "lessons-loop" / "abcd"

    def test_a_record_becomes_one_small_line_of_fixed_fields(self):
        line = R.funnel_line({"stage": "called", "runtime": "claude", "provider": "openrouter",
                              "model": "typesafe/jev-1.13", "threshold": 0.6, "calibrated": True,
                              "trigger": "fail", "outcome": "positive", "prompt": "rm -rf secrets"}, T0, "work")
        data = json.loads(line)
        self.assertLess(len(line), 512)
        self.assertEqual(data["stage"], "called")
        self.assertEqual(data["mode"], "work")
        self.assertNotIn("prompt", data)
        self.assertNotIn(b"secrets", line)

    def test_text_that_is_not_a_short_word_never_reaches_the_file(self):
        for field in ("runtime", "model", "provider", "outcome", "trigger"):
            self.assertIsNone(R.funnel_line({"stage": "called", field: "a prompt with spaces"}, T0, "work"), field)
        self.assertIsNone(R.funnel_line({"stage": "called", "model": "x" * 81}, T0, "work"))
        self.assertIsNone(R.funnel_line({"stage": "nothing"}, T0, "work"))
        self.assertIsNone(R.funnel_line({"stage": "called"}, T0, "other"))
        line = json.loads(R.funnel_line({"stage": "nudged", "nudge": "my secret text"}, T0, "work"))
        self.assertNotIn("nudge", line)

    def test_a_line_that_would_be_too_long_loses_optional_fields_first(self):
        big = {"stage": "called", "runtime": "antigravity", "provider": "p" * 80, "model": "m" * 80,
               "event": "e" * 80, "trigger": "t" * 80, "outcome": "o" * 80, "reason": "r" * 80, "kind": "k" * 80,
               "queue_id": "q" * 80, "threshold": 0.6, "calibrated": False}
        line = R.funnel_line(big, T0, "work")
        self.assertLess(len(line), 512)
        self.assertEqual(json.loads(line)["stage"], "called")

    def test_append_creates_private_files_and_reads_back_in_order(self):
        self.assertTrue(R.funnel_append(self.state, [{"stage": "delivered", "runtime": "codex"},
                                                     {"stage": "skipped", "runtime": "codex", "reason": "no_key"}],
                                        now=T0, env={}))
        directory = self.state / "funnel"
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        (path,) = directory.iterdir()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.name, time.strftime("%Y-%m-%d", time.gmtime(T0)) + ".jsonl")
        self.assertEqual([r["stage"] for r in R.funnel_read(self.state)], ["delivered", "skipped"])

    def test_verification_mode_is_recorded_from_the_environment(self):
        R.funnel_append(self.state, [{"stage": "delivered"}], now=T0, env={"LESSONS_LOOP_VERIFY": "1"})
        R.funnel_append(self.state, [{"stage": "delivered"}], now=T0 + 1, env={"LESSONS_LOOP_VERIFY": "0"})
        self.assertEqual([r["mode"] for r in R.funnel_read(self.state)], ["verification", "work"])

    def test_files_older_than_ninety_days_go_when_a_new_day_starts(self):
        R.funnel_append(self.state, [{"stage": "delivered"}], now=T0 - 100 * DAY, env={})
        R.funnel_append(self.state, [{"stage": "delivered"}], now=T0 - 80 * DAY, env={})
        self.assertEqual(len(list((self.state / "funnel").iterdir())), 2)
        R.funnel_append(self.state, [{"stage": "delivered"}], now=T0, env={})
        names = sorted(p.name for p in (self.state / "funnel").iterdir())
        self.assertEqual(len(names), 2)
        self.assertNotIn(time.strftime("%Y-%m-%d", time.gmtime(T0 - 100 * DAY)) + ".jsonl", names)

    def test_a_symlinked_or_loose_file_is_not_followed_or_read(self):
        R.funnel_append(self.state, [{"stage": "delivered"}], now=T0, env={})
        (path,) = (self.state / "funnel").iterdir()
        elsewhere = self.state / "elsewhere"
        elsewhere.write_text("")
        path.unlink()
        path.symlink_to(elsewhere)
        self.assertFalse(R.funnel_append(self.state, [{"stage": "delivered"}], now=T0, env={}))
        self.assertEqual(elsewhere.read_text(), "")
        path.unlink()
        path.write_text(json.dumps({"v": 1, "t": 1, "mode": "work", "stage": "delivered"}) + "\n")
        path.chmod(0o644)
        self.assertEqual(R.funnel_read(self.state), [])

    def test_bad_lines_are_skipped_not_raised(self):
        R.funnel_append(self.state, [{"stage": "delivered"}], now=T0, env={})
        (path,) = (self.state / "funnel").iterdir()
        with open(path, "ab") as handle:
            handle.write(b"not json\n" + b'{"v":1,"stage":"wat","t":1,"mode":"work"}\n' + b"x" * 600 + b"\n")
        self.assertEqual(len(R.funnel_read(self.state)), 1)

    def test_concurrent_writers_interleave_whole_lines(self):
        def work(n):
            for i in range(40):
                R.funnel_append(self.state, [{"stage": "delivered", "runtime": f"r{n}"}], now=T0, env={})
        threads = [threading.Thread(target=work, args=(n,)) for n in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(R.funnel_read(self.state)), 240)

    def test_detection_enabled_reads_files_and_creates_none(self):
        self.assertFalse(R.detection_enabled(self.state))
        self.assertFalse(self.state.exists())
        self.state.mkdir(parents=True)
        private(self.state / "config.json", json.dumps({"catches": True}))
        self.assertFalse(R.detection_enabled(self.state))
        private(self.state / "config.json", json.dumps({"provider": "openrouter"}))
        self.assertTrue(R.detection_enabled(self.state))
        (self.state / "config.json").unlink()
        self.assertFalse(R.detection_enabled(self.state))
        private(self.state / "jev-state.json", "{}")
        self.assertTrue(R.detection_enabled(self.state))


class Stages(Harness):
    def stages(self):
        return [(r["stage"], r.get("reason") or r.get("outcome") or r.get("kind") or "") for r in records(self.state)]

    def test_a_failure_that_scores_low_is_delivered_and_called_and_nothing_more(self):
        self.hook("PostToolUseFailure", failure(1), Scores(0.1), 0)
        self.assertEqual(self.stages(), [("delivered", ""), ("called", "negative")])
        called = records(self.state, stage="called")[0]
        self.assertEqual((called["runtime"], called["provider"], called["trigger"]), ("claude", "openrouter", "fail"))
        self.assertIn("threshold", called)
        self.assertIn("calibrated", called)
        self.assertIn("model", called)

    def test_a_high_score_writes_a_nudge_with_an_id_the_text_repeats(self):
        out = self.hook("PostToolUseFailure", failure(1), Scores(0.95), 0)
        nudged = records(self.state, stage="nudged")
        self.assertEqual(len(nudged), 1)
        self.assertRegex(nudged[0]["nudge"], r"^n-[0-9a-f]{12}$")
        self.assertIn(f"--nudge-id {nudged[0]['nudge']}", self.text(out))
        self.assertEqual(records(self.state, stage="called")[0]["outcome"], "positive")

    def test_a_provider_error_is_a_called_outcome(self):
        self.hook("PostToolUseFailure", failure(1), Scores(error="transient"), 0)
        self.assertEqual(records(self.state, stage="called")[0]["outcome"], "error:transient")

    def test_every_skip_names_its_reason_and_a_notice_is_its_own_stage(self):
        self.configure(max_calls=1)
        scores = Scores(0.1)
        self.hook("PostToolUseFailure", failure(1), scores, 0)
        self.hook("PostToolUseFailure", failure(2), scores, 60)
        self.assertIn(("skipped", "budget_calls"), self.stages())
        self.assertEqual(records(self.state, stage="notice")[0]["kind"], "budget_calls")

    def test_no_key_is_a_skip_and_a_notice(self):
        self.hook("PostToolUseFailure", failure(1), Scores(0.9), 0, env={})
        self.assertIn(("skipped", "no_key"), self.stages())
        self.assertEqual(records(self.state, stage="notice")[0]["kind"], "no_key")

    def test_a_duplicate_delivery_is_counted_as_delivered_and_skipped(self):
        scores = Scores(0.1)
        payload = failure(1, tool_use_id="same")
        self.hook("PostToolUseFailure", payload, scores, 0)
        self.hook("PostToolUseFailure", payload, scores, 1)
        self.assertEqual(len(records(self.state, stage="delivered")), 2)
        self.assertEqual(len(records(self.state, stage="skipped", reason="duplicate")), 1)

    def test_the_file_holds_no_prompt_command_error_or_key(self):
        payload = failure(1)
        payload["tool_input"]["command"] = "pytest --token hunter2-very-secret tests/test_x.py"
        payload["error"] = "Exit code 1\nAssertionError: the customer list is wrong"
        self.hook("PostToolUseFailure", payload, Scores(0.95), 0)
        blob = b"".join(p.read_bytes() for p in (self.state / "funnel").iterdir())
        for secret in (b"hunter2", b"pytest", b"customer", KEY.encode(), b"AssertionError"):
            self.assertNotIn(secret, blob)
        for line in blob.splitlines():
            self.assertLess(len(line), 512)

    def test_a_funnel_that_cannot_be_written_does_not_break_the_hook(self):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "funnel").write_text("a file where the directory should be")
        out = self.hook("PostToolUseFailure", failure(1), Scores(0.95), 0)
        self.assertIn("Possible lesson", self.text(out))

    def test_verification_runs_are_marked_and_left_out_of_work(self):
        self.hook("PostToolUseFailure", failure(1), Scores(0.1), 0, env={**self.env, "LESSONS_LOOP_VERIFY": "1"})
        self.assertEqual({r["mode"] for r in records(self.state)}, {"verification"})

    def test_each_runtime_is_recorded_under_its_own_name(self):
        self.hook("PostToolUseFailure", failure(1), Scores(0.1), 0)
        codex = {"session_id": "c", "cwd": str(self.project), "hook_event_name": "UserPromptSubmit",
                 "prompt": "no, use alembic for this migration"}
        self.hook(None, codex, Scores(0.1), 60, runtime="codex")
        self.assertEqual({r["runtime"] for r in records(self.state)}, {"claude", "codex"})


class Canary(Harness):
    def test_a_fake_score_needs_no_key_no_network_and_is_marked_verification(self):
        scores = Scores(0.0)
        env = {D.FAKE_ENV: "0.97"}
        out = self.hook("PostToolUseFailure", failure(1), scores, 0, env=env)
        self.assertEqual(scores.calls, [], "the transport was never reached")
        self.assertIn("Possible lesson", self.text(out))
        self.assertEqual({r["mode"] for r in records(self.state)}, {"verification"})
        self.assertEqual(len(records(self.state, stage="nudged")), 1)

    def test_a_low_fake_score_gives_no_nudge(self):
        out = self.hook("PostToolUseFailure", failure(1), Scores(1.0), 0, env={D.FAKE_ENV: "0.1"})
        self.assertIsNone(out)
        self.assertEqual(records(self.state, stage="called")[0]["outcome"], "negative")

    def test_an_invalid_value_is_ignored_and_the_real_path_runs(self):
        for bad in ("high", "1.5", "-1", ""):
            self.assertIsNone(D.fake_score({D.FAKE_ENV: bad}), bad)
        scores = Scores(0.1)
        self.hook("PostToolUseFailure", failure(1), scores, 0, env={D.FAKE_ENV: "nope", "OPENROUTER_API_KEY": KEY})
        self.assertEqual(len(scores.calls), 1)

    def test_the_canary_still_follows_consent_and_budget(self):
        self.configure(max_calls=1)
        env = {D.FAKE_ENV: "0.2"}
        self.hook("PostToolUseFailure", failure(1), Scores(), 0, env=env)
        out = self.hook("PostToolUseFailure", failure(2), Scores(), 60, env=env)
        self.assertIn("all 1 calls", self.text(out))

    def test_the_process_environment_reaches_the_hook(self):
        project = self.tmp / "p2"
        (project / ".claude" / "hooks").mkdir(parents=True)
        (project / ".claude" / "hooks" / "lesson_detect.py").write_text("")
        env = {**os.environ, "XDG_STATE_HOME": str(self.tmp / "xdg"), D.FAKE_ENV: "0.99",
               "CLAUDE_PROJECT_DIR": str(project)}
        for name in ("OPENROUTER_API_KEY", "TYPESAFE_API_KEY"):
            env.pop(name, None)
        payload = {"hook_event_name": "PostToolUseFailure", "session_id": "s", "cwd": str(project),
                   "tool_name": "Bash", "tool_input": {"command": "make"}, "error": "Exit code 2\nboom"}
        proc = subprocess.run([sys.executable, str(B.HOOK), "openrouter"], input=json.dumps(payload),
                              capture_output=True, text=True, env=env, cwd=project, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Possible lesson", proc.stdout)


class NudgeText(unittest.TestCase):
    def test_a_lead_is_told_the_command_the_skill_and_to_keep_the_receipt(self):
        text = D.nudge_text("fail", 5, nudge_id="n-0123456789ab")
        self.assertIn("python3 scripts/lessons_graph.py capture --entry -", text)
        self.assertIn(".claude/skills/lessons/SKILL.md", text)
        self.assertIn("--op-id <a fresh id>", text)
        self.assertIn("--nudge-id n-0123456789ab", text)
        self.assertIn("receipt", text)
        self.assertNotIn("handoff", text)

    def test_a_subagent_returns_the_lesson_and_is_not_told_to_capture(self):
        text = D.nudge_text("prompt", 5, nudge_id="n-0123456789ab", handoff="subagent")
        self.assertIn("`Lessons` handoff", text)
        self.assertIn("n-0123456789ab", text)
        self.assertNotIn("run `python3", text)
        self.assertIn(".claude/skills/lessons/SKILL.md", text)

    def test_a_linked_worktree_may_capture_or_hand_off(self):
        text = D.nudge_text("fail", 5, nudge_id="n-0123456789ab", handoff="worktree")
        self.assertIn("run `python3", text)
        self.assertIn("`Lessons` handoff", text)

    def test_the_text_a_runtime_actually_delivers_follows_who_is_asking(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        main = seed(git_main(self.tmp / "main"))
        tree = seed(git_worktree(main, self.tmp / "tree"))
        state = self.tmp / "state"

        def deliver(project, extra, runtime="claude", sid="s"):
            payload = {"session_id": sid, "cwd": str(project), "tool_name": "Bash",
                       "tool_input": {"command": "pytest"}, "error": "Exit code 1\nboom", **extra}
            out = D.run("PostToolUseFailure", payload, "openrouter", env={"OPENROUTER_API_KEY": KEY},
                        project_dir=project, state_dir=state / sid, now=T0, transport=lambda *a: 0.95,
                        runtime=runtime)
            return out["hookSpecificOutput"]["additionalContext"]

        self.assertNotIn("handoff", deliver(main, {}, sid="lead"))
        self.assertIn("`Lessons` handoff", deliver(main, {"agent_id": "w"}, sid="sub"))
        text = deliver(tree, {}, sid="wt")
        self.assertIn("linked worktree", text)
        self.assertIn("run `python3", text)

    def test_an_antigravity_child_conversation_is_a_subagent(self):
        base = {"hookEventName": "PostToolUse", "conversationId": "c", "cwd": "/p", "workspacePaths": ["/p"],
                "toolCall": {"id": "t", "name": "run_command", "args": {"CommandLine": "make"}}, "error": "exit status 2"}
        self.assertFalse(R.parse("antigravity", base).subagent)
        self.assertTrue(R.parse("antigravity", {**base, "parentConversationId": "lead"}).subagent)
        self.assertTrue(R.parse("codex", {"hook_event_name": "Stop", "session_id": "s", "agent_id": "a"}).subagent)


class CaptureJoin(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / "proj"
        hooks = self.root / ".claude" / "hooks"
        hooks.mkdir(parents=True)
        (hooks / "lessons_runtime.py").write_text((ASSETS / "hooks" / "lessons_runtime.py").read_text())
        (hooks / "lesson_detect.py").write_text("")
        self.queue = self.root / "docs" / "lessons.md"
        self.queue.parent.mkdir()
        self.queue.write_text("# Queue\n\n## Open\n")
        self.archive = self.root / "docs" / "archive.jsonl"
        self.archive.touch()
        self.xdg = self.tmp / "xdg"
        self.env = {**os.environ, "XDG_STATE_HOME": str(self.xdg), "CLAUDE_PROJECT_DIR": str(self.root),
                    "LESSONS_ARCHIVE": str(self.archive), "LESSONS_QUEUE": str(self.queue)}
        self.env.pop("LESSONS_LOOP_VERIFY", None)
        old = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(self.xdg)
        self.addCleanup(lambda: os.environ.__setitem__("XDG_STATE_HOME", old) if old else os.environ.pop("XDG_STATE_HOME"))
        self.state = R.state_dir(self.root)

    def enable(self):
        self.state.mkdir(parents=True)
        self.state.chmod(0o700)
        private(self.state / "config.json", json.dumps({"provider": "openrouter"}))

    def capture(self, title, *flags, env=None):
        proc = subprocess.run([sys.executable, str(GRAPH), "capture", "--entry", "-", *flags],
                              input=json.dumps({"title": title, "body": f"- {title}"}), capture_output=True,
                              text=True, env=env or self.env, cwd=self.root, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip()

    def captured(self):
        return [r for r in R.funnel_read(self.state) if r["stage"] == "captured"]

    def test_nothing_is_written_when_detection_was_never_enabled(self):
        self.capture("One")
        self.assertFalse(self.xdg.exists(), "capture must not create state of its own")

    def test_a_capture_with_a_nudge_id_is_linked_and_one_without_is_unattributed(self):
        self.enable()
        first = self.capture("One", "--nudge-id", "n-0123456789ab")
        second = self.capture("Two")
        rows = self.captured()
        self.assertEqual([(r["queue_id"], r["attribution"]) for r in rows],
                         [(first.split()[1], "linked"), (second.split()[1], "unattributed")])
        self.assertEqual(rows[0]["nudge"], "n-0123456789ab")
        self.assertNotIn("nudge", rows[1])

    def test_a_malformed_nudge_id_is_unattributed_not_an_error(self):
        self.enable()
        self.capture("One", "--nudge-id", "free text here")
        self.assertEqual(self.captured()[0]["attribution"], "unattributed")

    def test_replays_and_duplicates_are_not_counted_twice(self):
        self.enable()
        self.capture("One", "--op-id", "o1")
        self.capture("One", "--op-id", "o1")
        self.capture("Two")
        self.capture("Two")
        self.assertEqual(len(self.captured()), 2)

    def test_the_funnel_row_holds_the_id_and_nothing_of_the_lesson(self):
        self.enable()
        self.capture("A very particular lesson title")
        blob = b"".join(p.read_bytes() for p in (self.state / "funnel").iterdir())
        self.assertNotIn(b"particular", blob)

    def test_verification_mode_marks_the_capture(self):
        self.enable()
        self.capture("One", env={**self.env, "LESSONS_LOOP_VERIFY": "1"})
        self.assertEqual(self.captured()[0]["mode"], "verification")

    def test_a_broken_runtime_module_does_not_stop_the_capture(self):
        self.enable()
        (self.root / ".claude" / "hooks" / "lessons_runtime.py").write_text("raise RuntimeError('broken')\n")
        self.assertTrue(self.capture("One").startswith("LESSONS_CAPTURE_V1"))
        self.assertIn("### One", self.queue.read_text())

    def test_a_missing_funnel_directory_that_is_a_file_does_not_stop_the_capture(self):
        self.enable()
        (self.state / "funnel").write_text("in the way")
        self.assertTrue(self.capture("One").startswith("LESSONS_CAPTURE_V1"))


class Detection(CaptureJoin):
    def put(self, stage, runtime, now, **fields):
        R.funnel_append(self.state, [{"stage": stage, "runtime": runtime, **fields}], now=now, env=fields.pop("env", {}))

    def test_without_detection_the_report_says_so(self):
        out = self.report()
        self.assertIn("Detection", out)
        self.assertIn("never enabled", out)

    def report(self, since=None):
        proc = subprocess.run([sys.executable, str(GRAPH), "report", *(["--since", since] if since else [])],
                              capture_output=True, text=True, env=self.env, cwd=self.root, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_the_section_shows_period_runtimes_denominators_and_calibration(self):
        self.enable()
        now = time.time()
        tags = {"provider": "openrouter", "model": "typesafe/jev-1.13", "threshold": 0.6, "calibrated": True}
        for _ in range(4):
            self.put("delivered", "claude", now, event="PostToolUseFailure")
        self.put("skipped", "claude", now, reason="no_key")
        self.put("called", "claude", now, outcome="positive", trigger="fail", **tags)
        self.put("called", "claude", now, outcome="negative", trigger="fail", **tags)
        self.put("nudged", "claude", now, nudge="n-aaaaaaaaaaaa", trigger="fail", **tags)
        self.put("delivered", "codex", now)
        self.put("notice", "codex", now, kind="budget_calls")
        self.capture("Linked", "--nudge-id", "n-aaaaaaaaaaaa")
        self.capture("Alone")
        self.put("delivered", "claude", now, env={"LESSONS_LOOP_VERIFY": "1"})
        out = self.report()
        section = out.split("Detection", 1)[1]
        self.assertRegex(section, r"Period \d{4}-\d\d-\d\d to \d{4}-\d\d-\d\d UTC")
        self.assertIn("1 verification record(s) left out", section)
        self.assertIn("Scored with openrouter typesafe/jev-1.13 · threshold 0.6 · calibrated", section)
        self.assertIn("claude · 4 delivered · 1 skipped (no_key 1) · 2 called (negative 1, positive 1) · "
                      "1 nudged of 2 called", section)
        self.assertIn("codex · 1 delivered · 0 skipped · 0 called · 0 nudged of 0 called · notices budget_calls 1",
                      section)
        self.assertIn("Captured 2 · linked to a nudge 1 (claude 1) · unattributed 1", section)
        self.assertIn("1 of 1 nudges answered by a linked capture", section)

    def test_uncalibrated_models_are_labelled(self):
        self.enable()
        self.put("called", "codex", time.time(), outcome="negative", provider="openai", model="gpt-6-luna",
                 threshold=0.6, calibrated=False, trigger="fail")
        self.assertIn("openai gpt-6-luna · threshold 0.6 · uncalibrated", self.report())

    def test_old_records_fall_outside_a_recent_window(self):
        self.enable()
        self.put("delivered", "claude", time.time() - 40 * DAY)
        self.put("delivered", "claude", time.time())
        everything = self.report()
        self.assertIn("2 records", everything)
        recent = self.report(since=time.strftime("%Y-%m-%d", time.gmtime(time.time() - 5 * DAY)))
        self.assertIn("claude · 1 delivered", recent.split("Detection", 1)[1])

    def test_the_report_without_records_says_so(self):
        self.enable()
        self.assertIn("No detection records", self.report())


if __name__ == "__main__":
    unittest.main()
