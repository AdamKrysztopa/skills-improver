"""The 1.6 detector budget and notices: rolling windows, shared state, never silent, no invented history."""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOOK = (Path(__file__).resolve().parent.parent / "plugins" / "skill-improver" / "skills"
        / "skill-improver" / "assets" / "lessons-loop" / "hooks" / "lesson_detect.py")
_spec = importlib.util.spec_from_file_location("lesson_detect", HOOK)
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)

KEY = "sk-or-v1-" + "ef56" * 16
HOUR, DAY = 3600.0, 86400.0
T0 = 1_700_000_000.0


def failure(i, sid="week", *, tool_use_id=None):
    payload = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "pytest tests/test_x.py"},
               "error": "Exit code 1\n" + "kind-" + "abcdefghijklmnopqrstuvwxyz"[i % 26] * (3 + i // 26)}
    if tool_use_id:
        payload["tool_use_id"] = tool_use_id
    return payload


class Scores:
    def __init__(self, score=0.1, error=None):
        self.score, self.error, self.calls = score, error, []

    def __call__(self, provider, key, body):
        self.calls.append((provider, key, body))
        if self.error:
            raise D.JevError(self.error)
        return self.score


class Harness(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.project = self.tmp / "proj"
        (self.project / ".claude" / "hooks").mkdir(parents=True)
        (self.project / ".claude" / "hooks" / "lesson_detect.py").write_text("")
        self.state = self.tmp / "state"
        self.env = {"OPENROUTER_API_KEY": KEY}

    def hook(self, event, payload, transport, at, *, env=None, runtime="claude", state=None, project=None):
        return D.run(event, payload, "openrouter", env=self.env if env is None else env,
                     project_dir=project or self.project, state_dir=state or self.state, now=T0 + at,
                     transport=transport, runtime=runtime)

    def doc(self, state=None):
        return D.load_state((state or self.state) / D.STATE_FILE, now=T0)

    def configure(self, **limits):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / D.CONFIG_FILE).write_text(json.dumps(limits))

    @staticmethod
    def text(out):
        return out["hookSpecificOutput"]["additionalContext"] if out else ""


class MultiDay(Harness):
    def test_one_session_over_three_days_resumes_after_the_window_and_warns_once(self):
        scores, outs = Scores(0.1), []
        for i in range(36):
            outs.append(self.hook("PostToolUseFailure", failure(i), scores, i * 300))
        self.assertEqual(len(scores.calls), D.MAX_CALLS)
        exhausted = [self.text(o) for o in outs if o]
        self.assertEqual(len(exhausted), 1)
        self.assertIn(f"all {D.MAX_CALLS} calls of the last 24h used", exhausted[0])
        self.assertIn("Next slot", exhausted[0])
        self.assertIn("lessons_graph.py capture --entry -", exhausted[0])
        before = len(scores.calls)
        self.assertIsNone(self.hook("PostToolUseFailure", failure(40), scores, DAY + 2 * HOUR))
        self.assertEqual(len(scores.calls), before + 1)
        loud = Scores(0.95)
        nudge = self.hook("PostToolUseFailure", failure(50), loud, 4 * DAY)
        self.assertIn("Possible lesson", self.text(nudge))
        self.assertEqual(len(self.doc()["sessions"]), 1)

    def test_no_rolling_day_ever_holds_more_calls_than_the_cap(self):
        scores = Scores(0.1)
        stamps = []
        for i in range(400):
            before = len(scores.calls)
            at = i * 17 * 60
            self.hook("PostToolUseFailure", failure(i), scores, at)
            if len(scores.calls) > before:
                stamps.append(at)
        for start in stamps:
            self.assertLessEqual(len([t for t in stamps if start <= t < start + DAY]), D.MAX_CALLS)
        self.assertGreater(len(stamps), D.MAX_CALLS * 3)

    def test_a_trickle_of_refilled_slots_does_not_repeat_the_notice(self):
        self.configure(max_calls=3)
        scores, notices = Scores(0.1), []

        def event(i, at):
            out = self.hook("PostToolUseFailure", failure(i), scores, at)
            if out:
                notices.append((at, self.text(out)))

        for i, at in enumerate((0, 600, 1200)):
            event(i, at)
        event(3, 1800)
        self.assertEqual(len(notices), 1)
        for n in range(6):
            event(10 + 2 * n, DAY + 10 * 60 + n * 1200)
            event(11 + 2 * n, DAY + 10 * 60 + n * 1200 + 60)
        self.assertEqual(len(notices), 2, "one announcement a day later, then none while slots refill and empty")
        self.assertGreater(notices[1][0], DAY)
        event(40, DAY + 8 * HOUR)
        event(41, DAY + 8 * HOUR + 60)
        self.assertEqual(len(notices), 3)

    def test_the_session_nudge_cap_is_rolling_and_announced_once(self):
        scores = Scores(0.95)
        out = [self.hook("PostToolUseFailure", failure(i), scores, i * 700) for i in range(5)]
        nudges = [o for o in out if "Possible lesson" in self.text(o)]
        self.assertEqual(len(nudges), D.MAX_NUDGES)
        capped = [self.text(o) for o in out if o and "used up" in self.text(o)]
        self.assertEqual(len(capped), 1)
        again = self.hook("PostToolUseFailure", failure(60), scores, DAY + 700)
        self.assertIn("Possible lesson", self.text(again))

    def test_caps_follow_the_projects_config(self):
        self.configure(max_calls=2, max_nudges=1)
        scores = Scores(0.95)
        outs = [self.hook("PostToolUseFailure", failure(i), scores, i * 700) for i in range(3)]
        self.assertIn("Possible lesson", self.text(outs[0]))
        self.assertIn("used up", self.text(outs[1]))
        self.assertEqual(len(scores.calls), 1)


class Spend(Harness):
    def test_two_linked_worktrees_share_one_budget_and_monorepo_sub_roots_do_not(self):
        main = self.tmp / "main"
        (main / ".git").mkdir(parents=True)
        for sub in ("pkg/a", "pkg/b"):
            (main / sub / ".claude" / "hooks").mkdir(parents=True)
            (main / sub / ".claude" / "hooks" / "lesson_detect.py").write_text("")
        meta = main / ".git" / "worktrees" / "w"
        meta.mkdir(parents=True)
        (meta / "commondir").write_text("../..\n")
        wt = self.tmp / "wt"
        (wt / "pkg/a/.claude/hooks").mkdir(parents=True)
        (wt / "pkg/a/.claude/hooks/lesson_detect.py").write_text("")
        (wt / ".git").write_text(f"gitdir: {meta}\n")
        xdg = {"XDG_STATE_HOME": str(self.tmp / "xdg")}
        dirs = {name: D.R.state_dir(path, xdg) for name, path in
                (("main_a", main / "pkg/a"), ("wt_a", wt / "pkg/a"), ("main_b", main / "pkg/b"))}
        self.assertEqual(dirs["main_a"], dirs["wt_a"])
        self.assertNotEqual(dirs["main_a"], dirs["main_b"])
        scores = Scores(0.1)
        shared = dirs["main_a"]
        shared.mkdir(parents=True)
        (shared / D.CONFIG_FILE).write_text(json.dumps({"max_calls": 2}))
        self.hook("PostToolUseFailure", failure(0, "m"), scores, 0, state=shared, project=main / "pkg/a")
        self.hook("PostToolUseFailure", failure(1, "w"), scores, 1, state=shared, project=wt / "pkg/a")
        out = self.hook("PostToolUseFailure", failure(2, "m"), scores, 2, state=shared, project=main / "pkg/a")
        self.assertEqual(len(scores.calls), 2)
        self.assertIn("all 2 calls", self.text(out))

    def test_a_lock_that_cannot_be_taken_spends_nothing_and_stays_quiet(self):
        scores = Scores(0.9)

        class Refused:
            def __enter__(self):
                return False

            def __exit__(self, *exc):
                return False

        with mock.patch.object(D, "locked", lambda *a, **k: Refused()):
            self.assertIsNone(self.hook("PostToolUseFailure", failure(0), scores, 0))
        self.assertEqual(scores.calls, [])

    def test_state_from_an_older_detector_is_ignored_not_converted(self):
        self.state.mkdir(parents=True)
        old = {"v": 2, "window": [{"k": "fail", "key": "x"}], "fired": ["s"], "nudges": 3, "cooldown_until": T0 + 9e6,
               "calls": 30, "errs": 0, "paused_until": T0 + 9e6, "blocked": True, "last": None, "pending": []}
        (self.state / "week.json").write_text(json.dumps(old))
        (self.state / D.STATE_FILE).write_text(json.dumps(old))
        scores = Scores(0.95)
        out = self.hook("PostToolUseFailure", failure(0), scores, 0)
        self.assertIn("Possible lesson", self.text(out))
        self.assertEqual(len(scores.calls), 1)
        self.assertEqual(self.doc()["v"], D.STATE_VERSION)

    def test_a_duplicate_registration_is_one_event(self):
        scores = Scores(0.1)
        event = failure(0, tool_use_id="toolu_dup")
        self.hook("PostToolUseFailure", event, scores, 0)
        self.hook("PostToolUseFailure", event, scores, 0.5)
        self.assertEqual(len(scores.calls), 1)
        self.assertEqual(self.doc()["skips"]["duplicate"], 1)
        self.hook("PostToolUseFailure", failure(1, tool_use_id="toolu_other"), scores, 1)
        self.assertEqual(len(scores.calls), 2)

    def test_an_identical_prompt_is_deduplicated_only_within_two_seconds(self):
        scores = Scores(0.1)
        prompt = {"session_id": "p", "prompt": "no, we use alembic, not raw sql"}
        self.hook("UserPromptSubmit", prompt, scores, 0)
        self.hook("UserPromptSubmit", prompt, scores, 1)
        self.assertEqual(len(scores.calls), 1)
        self.hook("UserPromptSubmit", prompt, scores, 60)
        self.assertEqual(len(scores.calls), 2)

    def test_window_events_older_than_six_hours_are_not_sent(self):
        scores = Scores(0.1)
        self.hook("PostToolUseFailure", failure(0), scores, 0)
        self.hook("PostToolUseFailure", failure(1), scores, 7 * HOUR)
        events = scores.calls[-1][2]["state"]["events"]
        self.assertEqual(len(events), 1)
        self.assertTrue(all("t" not in e for e in events))

    def test_the_state_document_is_private_and_holds_no_key_or_event_text_of_the_key(self):
        self.hook("PostToolUseFailure", failure(0), Scores(0.1), 0)
        path = self.state / D.STATE_FILE
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.assertEqual(self.state.stat().st_mode & 0o077, 0)
        self.assertNotIn(KEY, path.read_text())


class Blocked(Harness):
    def fail_with(self, kind, at, sid="a", key=KEY, i=0):
        return self.hook("PostToolUseFailure", failure(i, sid), Scores(error=kind), at, env={"OPENROUTER_API_KEY": key})

    def test_a_block_clears_when_the_key_changes(self):
        out = self.fail_with("auth", 0)
        self.assertIn("rejected the API key", self.text(out))
        scores = Scores(0.1)
        self.assertIsNone(self.hook("PostToolUseFailure", failure(1, "a"), scores, 60))
        self.assertEqual(scores.calls, [])
        self.hook("PostToolUseFailure", failure(2), scores, 120, env={"OPENROUTER_API_KEY": KEY + "-new"})
        self.assertEqual(len(scores.calls), 1)
        self.assertIsNone(self.doc()["blocked"])

    def test_a_block_is_retried_after_six_hours_without_repeating_the_notice(self):
        self.fail_with("credit", 0)
        self.assertIsNotNone(self.doc()["blocked"])
        out = self.fail_with("credit", 6 * HOUR + 1, i=1)
        self.assertIsNone(out, "the same episode is not announced twice")
        block = self.doc()["blocked"]
        self.assertEqual(block["since"], T0)
        self.assertGreater(block["retry_at"], T0 + 6 * HOUR)

    def test_a_successful_retry_tells_only_the_sessions_that_were_told(self):
        self.fail_with("credit", 0, sid="told")
        scores = Scores(0.1)
        self.hook("PostToolUseFailure", failure(1, "bystander"), Scores(0.1), 10, env={})
        late = self.hook("PostToolUseFailure", failure(2, "third"), scores, 6 * HOUR + 5)
        self.assertIsNone(late)
        again = self.hook("UserPromptSubmit", {"session_id": "told", "prompt": "carry on with the work please"},
                          scores, 6 * HOUR + 60)
        self.assertIn("resumed", self.text(again))
        quiet = self.hook("UserPromptSubmit", {"session_id": "third", "prompt": "and now the next thing"},
                          scores, 6 * HOUR + 120)
        self.assertNotIn("resumed", self.text(quiet))

    def test_a_credit_block_after_an_auth_block_is_a_new_episode(self):
        self.fail_with("auth", 0)
        changed = self.fail_with("credit", 7 * HOUR, key=KEY + "-2", i=1)
        self.assertIn("no credit left", self.text(changed))


class Outbox(Harness):
    def test_a_delivered_notice_leaves_the_outbox_empty(self):
        self.configure(max_calls=1)
        scores = Scores(0.1)
        self.hook("PostToolUseFailure", failure(0), scores, 0)
        out = self.hook("PostToolUseFailure", failure(1), scores, 60)
        self.assertIn("used", self.text(out))
        session = next(iter(self.doc()["sessions"].values()))
        self.assertEqual(session["outbox"], [])

    def test_antigravity_defers_a_nudge_from_post_tool_use_to_the_next_pre_invocation(self):
        base = {"conversationId": "g1", "workspacePaths": [str(self.project)], "cwd": str(self.project),
                "lastUserInput": "fix the failing test", "executionId": "e1"}
        post = {**base, "hookEventName": "PostToolUse", "error": "exit status 1",
                "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "pytest -x"}}}
        pre = {**base, "hookEventName": "PreInvocation", "invocationNum": 2}
        scores = Scores(0.95)
        self.assertEqual(self.hook(None, post, scores, 0, runtime="antigravity"), {})
        out = self.hook(None, pre, scores, 5, runtime="antigravity")
        self.assertIn("Possible lesson", out["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(self.hook(None, pre, scores, 6, runtime="antigravity"), {})
        stale = self.hook(None, {**post, "toolCall": {**post["toolCall"], "id": "t2",
                                                    "args": {"CommandLine": "pytest -x other"}},
                                 "error": "exit status 2"}, scores, DAY, runtime="antigravity")
        self.assertEqual(stale, {})
        late = self.hook(None, {**pre, "lastUserInput": "next request"}, Scores(0.1), DAY + 13 * HOUR,
                         runtime="antigravity")
        self.assertEqual(late, {}, "a queued message older than twelve hours is dropped, not delivered")

    def test_antigravity_scores_a_prompt_once_per_turn_not_once_per_model_call(self):
        base = {"conversationId": "g1", "workspacePaths": [str(self.project)], "cwd": str(self.project),
                "lastUserInput": "no, use alembic here instead", "executionId": "e1", "hookEventName": "PreInvocation"}
        scores = Scores(0.1)
        for n, at in ((1, 0), (2, 10), (3, 20)):
            self.hook(None, {**base, "invocationNum": n}, scores, at, runtime="antigravity")
        self.assertEqual(len(scores.calls), 1)
        self.hook(None, {**base, "invocationNum": 1}, scores, 700, runtime="antigravity")
        self.assertEqual(len(scores.calls), 2, "the counter restarting marks a new turn even with the same text")

    def test_an_ambiguous_antigravity_workspace_is_counted_not_scored(self):
        payload = {"hookEventName": "PostToolUse", "conversationId": "g1", "cwd": "/elsewhere",
                   "workspacePaths": ["/a", "/b"], "error": "exit status 1",
                   "toolCall": {"id": "t", "name": "run_command", "args": {"CommandLine": "x"}}}
        scores = Scores(0.9)
        self.assertEqual(self.hook(None, payload, scores, 0, runtime="antigravity"), {})
        self.assertEqual((scores.calls, self.doc()["skips"]), ([], {"workspace_ambiguous": 1}))

    def test_codex_context_free_failures_are_counted(self):
        base = {"session_id": "x", "cwd": str(self.project), "hook_event_name": "PostToolUse", "tool_name": "Bash",
                "tool_input": {"command": "make"}, "tool_use_id": "c1", "tool_response": {"mystery": True}}
        self.assertIsNone(self.hook(None, base, Scores(0.9), 0, runtime="codex"))
        self.assertEqual(self.doc()["skips"], {"unparsed_failure": 1})


if __name__ == "__main__":
    unittest.main()
