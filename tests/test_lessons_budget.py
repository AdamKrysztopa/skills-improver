"""The 1.6 detector budget and notices: rolling windows, shared state, never silent, no invented history."""

from __future__ import annotations

import hermetic  # noqa: F401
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
R = D.R
HOUR, DAY = 3600.0, 86400.0
T0 = 1_700_000_000.0


def private(path, text):
    path.write_text(text)
    path.chmod(0o600)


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
        private(self.state / D.CONFIG_FILE, json.dumps(limits))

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
        (meta / "gitdir").write_text(f"{wt / '.git'}\n")
        xdg = {"XDG_STATE_HOME": str(self.tmp / "xdg")}
        dirs = {name: D.R.state_dir(path, xdg) for name, path in
                (("main_a", main / "pkg/a"), ("wt_a", wt / "pkg/a"), ("main_b", main / "pkg/b"))}
        self.assertEqual(dirs["main_a"], dirs["wt_a"])
        self.assertNotEqual(dirs["main_a"], dirs["main_b"])
        scores = Scores(0.1)
        shared = dirs["main_a"]
        shared.mkdir(parents=True)
        private(shared / D.CONFIG_FILE, json.dumps({"max_calls": 2}))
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
        private(self.state / "week.json", json.dumps(old))
        private(self.state / D.STATE_FILE, json.dumps(old))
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
        self.assertEqual(len(scores.calls), 1, "a different key is not blocked")
        self.assertEqual(len(self.doc()["blocked"]), 1, "and the first key's block is left for that key")
        self.assertIsNone(self.hook("PostToolUseFailure", failure(3, "a"), scores, 180))
        self.assertEqual(len(scores.calls), 1, "the first key stays blocked")

    def test_a_block_is_retried_after_six_hours_without_repeating_the_notice(self):
        self.fail_with("credit", 0)
        self.assertIsNotNone(self.doc()["blocked"])
        out = self.fail_with("credit", 6 * HOUR + 1, i=1)
        self.assertIsNone(out, "the same episode is not announced twice")
        (block,) = self.doc()["blocked"].values()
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
        self.assertEqual(len(scores.calls), 1, "an identified execution is scored once however its calls replay")

    def test_an_ambiguous_antigravity_workspace_is_counted_not_scored(self):
        payload = {"hookEventName": "PostToolUse", "conversationId": "g1", "cwd": "/elsewhere",
                   "workspacePaths": ["/a", "/b"], "error": "exit status 1",
                   "toolCall": {"id": "t", "name": "run_command", "args": {"CommandLine": "x"}}}
        scores = Scores(0.9)
        self.assertEqual(self.hook(None, payload, scores, 0, runtime="antigravity"), {})
        self.assertEqual((scores.calls, self.doc()["skips"]), ([], {"workspace_ambiguous": 1}))

    def test_codex_raw_command_output_is_context_and_never_scored_as_a_failure(self):
        base = {"session_id": "x", "cwd": str(self.project), "hook_event_name": "PostToolUse", "tool_name": "Bash",
                "tool_input": {"command": "make"}, "tool_use_id": "c1",
                "tool_response": "Process exited with code 2\nOutput:\nboom\n"}
        scores = Scores(0.9)
        self.assertIsNone(self.hook(None, base, scores, 0, runtime="codex"))
        self.assertEqual(scores.calls, [])
        self.assertEqual(self.doc()["skips"], {"codex_no_exit_status": 1})


class Rotation(Harness):
    def test_another_keys_reservation_does_not_clear_this_keys_block(self):
        self.fail_with = lambda kind, at, key, i, sid: self.hook(
            "PostToolUseFailure", failure(i, sid), Scores(error=kind), at, env={"OPENROUTER_API_KEY": key})
        self.fail_with("auth", 0, KEY, 0, "a")
        scores = Scores(0.1)
        self.hook("PostToolUseFailure", failure(1, "b"), scores, 60, env={"OPENROUTER_API_KEY": KEY + "-b"})
        self.assertEqual(len(scores.calls), 1)
        before = len(scores.calls)
        self.assertIsNone(self.hook("PostToolUseFailure", failure(2, "a"), scores, 120))
        self.assertEqual(len(scores.calls), before, "worktree A is still held back after B ran")

    def test_a_late_success_does_not_lift_a_block_a_newer_failure_installed(self):
        doc, limits, ev = D.new_state(), D.load_limits(self.state), {"k": "fail", "key": "Bash", "err": "x"}
        session = D.new_session(T0)
        slow, _ = D._reserve(doc, session, ev, "openrouter", "fp", limits, T0)
        fast, _ = D._reserve(doc, D.new_session(T0), {**ev, "err": "y"}, "openrouter", "fp", limits, T0 + 1)
        D._settle(doc, D.new_session(T0), fast, ev, provider="openrouter", key_fp="fp", runtime="claude", name="p",
                  score=None, exc=D.JevError("auth"), now=T0 + 2, limits=limits)
        self.assertEqual(len(doc["blocked"]), 1)
        D._settle(doc, session, slow, ev, provider="openrouter", key_fp="fp", runtime="claude", name="p",
                  score=0.1, exc=None, now=T0 + 3, limits=limits)
        self.assertEqual(len(doc["blocked"]), 1, "the success started before the block existed")

    def test_two_bad_keys_then_a_good_one_still_end_with_a_recovery_line(self):
        def fail(key, at, i):
            out = self.hook("PostToolUseFailure", failure(i, "s"), Scores(error="auth"), at, env={"OPENROUTER_API_KEY": key})
            return self.text(out)

        self.assertIn("rejected the API key", fail("bad-key-one-xxxxxxxx", 0, 0))
        self.assertIn("rejected the API key", fail("bad-key-two-xxxxxxxx", 60, 1))
        good = self.hook("PostToolUseFailure", failure(2, "s"), Scores(0.1), 120,
                         env={"OPENROUTER_API_KEY": "good-key-xxxxxxxxxx"})
        self.assertIn("resumed", self.text(good))

    def test_a_same_kind_block_keeps_one_episode_so_its_recovery_reaches_the_session(self):
        self.hook("PostToolUseFailure", failure(0, "s"), Scores(error="credit"), 0)
        self.hook("PostToolUseFailure", failure(1, "s"), Scores(error="credit"), 6 * HOUR + 1)
        again = self.hook("PostToolUseFailure", failure(2, "s"), Scores(0.1), 12 * HOUR + 10)
        self.assertIn("resumed", self.text(again))
        self.assertEqual(self.doc()["blocked"], {})


class NoKeyScope(Harness):
    def test_a_session_without_a_key_is_not_told_it_resumed_when_another_session_succeeds(self):
        self.hook("PostToolUseFailure", failure(0, "bare"), Scores(0.1), 0, env={})
        self.hook("PostToolUseFailure", failure(1, "keyed"), Scores(0.1), 10)
        bare = next(s for s in self.doc()["sessions"].values() if s["told"].get("no_key:openrouter"))
        self.assertEqual([m["kind"] for m in bare["outbox"]], [])
        still = self.hook("PostToolUseFailure", failure(2, "bare"), Scores(0.1), 20, env={})
        self.assertIsNone(still)

    def test_the_session_hears_it_resumed_after_its_own_successful_call_with_a_key(self):
        self.hook("PostToolUseFailure", failure(0, "s"), Scores(0.1), 0, env={})
        out = self.hook("PostToolUseFailure", failure(1, "s"), Scores(0.1), 10)
        self.assertIn("resumed", self.text(out))
        self.assertNotIn("no OPENROUTER_API_KEY", self.text(out))

    def test_a_notice_that_never_reached_the_model_is_not_followed_by_a_resume(self):
        pending = []
        self.assertIsNotNone(D.run("PostToolUseFailure", failure(0, "s"), "openrouter", env={}, project_dir=self.project,
                                   state_dir=self.state, now=T0, transport=Scores(0.1), pending_ack=pending))
        out = self.hook("PostToolUseFailure", failure(1, "s"), Scores(0.1), 10)
        self.assertNotIn("resumed", self.text(out))


class Delivery(Harness):
    def run_unacked(self, payload, at, transport, pending, env=None):
        return D.run("PostToolUseFailure", payload, "openrouter", env=self.env if env is None else env,
                     project_dir=self.project, state_dir=self.state, now=T0 + at, transport=transport,
                     pending_ack=pending)

    def test_a_notice_stays_queued_until_the_output_is_acknowledged(self):
        first, second = [], []
        out = self.run_unacked(failure(0), 0, Scores(0.1), first, env={})
        self.assertIn("no OPENROUTER_API_KEY", self.text(out))
        self.assertIsNone(self.run_unacked(failure(1), 5, Scores(0.1), [], env={}),
                          "a second carrier within the lease does not print the same notice")
        again = self.run_unacked(failure(2), D.LEASE_S + 5, Scores(0.1), second, env={})
        self.assertEqual(self.text(again), self.text(out), "killed before the write: delivered again, not lost")
        D.acknowledge(self.state, second, T0 + D.LEASE_S + 6)
        self.assertIsNone(self.run_unacked(failure(3), D.LEASE_S + 10, Scores(0.1), [], env={}))
        session = next(iter(self.doc()["sessions"].values()))
        self.assertTrue(session["told"]["no_key:openrouter"]["delivered"])

    def test_an_expired_undelivered_notice_is_announced_again_while_the_condition_lasts(self):
        base = {"conversationId": "g", "workspacePaths": [str(self.project)], "cwd": str(self.project),
                "executionId": "e", "lastUserInput": "fix it now please"}
        post = {**base, "hookEventName": "PostToolUse", "error": "exit status 1",
                "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "make"}}}
        pre = {**base, "hookEventName": "PreInvocation", "invocationNum": 2}
        self.assertEqual(self.hook(None, post, Scores(0.9), 0, runtime="antigravity", env={}), {})
        fresh = self.hook(None, {**pre, "lastUserInput": "a new request after the break"}, Scores(0.1), 13 * HOUR,
                          runtime="antigravity", env={})
        steps = fresh["injectSteps"]
        self.assertEqual(len(steps), 1, "the expired notice is dropped and the lasting condition announced once")
        self.assertIn("no OPENROUTER_API_KEY", steps[0]["systemMessage"]["systemMessage"])

    def test_an_expired_notice_on_a_non_carrier_event_is_still_forgotten(self):
        base = {"conversationId": "g", "workspacePaths": [str(self.project)], "cwd": str(self.project),
                "executionId": "e", "lastUserInput": "fix it now please"}
        post = {**base, "hookEventName": "PostToolUse", "error": "exit status 1",
                "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "make"}}}
        self.hook(None, post, Scores(0.9), 0, runtime="antigravity", env={})
        post2 = {**post, "toolCall": {"id": "t2", "name": "run_command", "args": {"CommandLine": "make again"}}}
        self.assertEqual(self.hook(None, post2, Scores(0.9), 13 * HOUR, runtime="antigravity", env={}), {})
        out = self.hook(None, {**base, "hookEventName": "PreInvocation", "invocationNum": 2}, Scores(0.1),
                        13 * HOUR + 1, runtime="antigravity", env={})
        self.assertEqual(len(out["injectSteps"]), 1)

    def test_a_failed_settlement_write_emits_nothing_and_charges_nothing_then_nudges_once(self):
        real, writes = D.save_state, []

        def flaky(path, doc):
            writes.append(1)
            if len(writes) == 2:
                raise OSError("disk full")
            return real(path, doc)

        with mock.patch.object(D, "save_state", flaky):
            out = self.hook("PostToolUseFailure", failure(0), Scores(0.95), 0)
        self.assertIsNone(out)
        self.assertEqual(next(iter(self.doc()["sessions"].values()))["nudge_ts"], [])
        nudges = [self.hook("PostToolUseFailure", failure(i), Scores(0.95), 700 * i) for i in (1, 2)]
        self.assertEqual(sum("Possible lesson" in self.text(o) for o in nudges), 2)
        self.assertEqual(len(next(iter(self.doc()["sessions"].values()))["nudge_ts"]), 2)

    def test_antigravity_flushes_on_a_fast_second_invocation_of_the_same_turn(self):
        base = {"conversationId": "g", "workspacePaths": [str(self.project)], "cwd": str(self.project),
                "executionId": "e1", "lastUserInput": "fix the failing test please"}
        pre = {**base, "hookEventName": "PreInvocation"}
        post = {**base, "hookEventName": "PostToolUse", "error": "exit status 1",
                "toolCall": {"id": "t", "name": "run_command", "args": {"CommandLine": "pytest -x"}}}
        scores = Scores(0.95)
        self.hook(None, {**pre, "invocationNum": 1}, Scores(0.1), 0.0, runtime="antigravity")
        self.hook(None, post, scores, 0.5, runtime="antigravity")
        second = self.hook(None, {**pre, "invocationNum": 2}, Scores(0.1), 1.2, runtime="antigravity")
        self.assertIn("Possible lesson", second["injectSteps"][0]["systemMessage"]["systemMessage"])
        third = self.hook(None, {**pre, "invocationNum": 3}, Scores(0.1), 1.9, runtime="antigravity")
        self.assertEqual(third, {})
        self.assertNotIn("duplicate", self.doc()["skips"])

    def test_antigravity_counts_an_invocation_number_of_zero_as_a_new_turn(self):
        pre = {"conversationId": "g", "workspacePaths": [str(self.project)], "cwd": str(self.project),
               "lastUserInput": "same words again please", "hookEventName": "PreInvocation"}
        scores = Scores(0.1)
        self.hook(None, {**pre, "invocationNum": 3}, scores, 0, runtime="antigravity")
        self.hook(None, {**pre, "invocationNum": 0}, scores, 700, runtime="antigravity")
        self.assertEqual(len(scores.calls), 2)

    def test_a_repeat_of_the_same_invocation_is_dropped_and_does_not_extend_its_own_window(self):
        pre = {"conversationId": "g", "workspacePaths": [str(self.project)], "cwd": str(self.project),
               "lastUserInput": "one prompt for the turn", "hookEventName": "PreInvocation", "invocationNum": 1,
               "executionId": "e"}
        scores = Scores(0.1)
        for at in (0, 1.5, 3.0):
            self.hook(None, pre, scores, at, runtime="antigravity")
        self.assertEqual(self.doc()["skips"]["duplicate"], 1)
        self.assertEqual(len(scores.calls), 1)


class Round4(Harness):
    def agy(self, kind, **extra):
        base = {"conversationId": "g", "workspacePaths": [str(self.project)], "cwd": str(self.project),
                "executionId": "e", "lastUserInput": "fix the build please"}
        return {**base, "hookEventName": kind, **extra}

    def post(self, n, error="exit status 1"):
        return self.agy("PostToolUse", error=error,
                        toolCall={"id": f"t{n}", "name": "run_command", "args": {"CommandLine": f"make {n}"}})

    def test_overlapping_requests_with_two_keys_do_not_announce_recovery_while_the_new_key_is_blocked(self):
        doc, session = D.new_state(), D.new_session(T0)
        limits = D.load_limits(self.state)
        b_ev, a_ev = ({"k": "fail", "key": "Bash", "err": e} for e in ("b", "a"))
        b, _ = D._reserve(doc, session, b_ev, "openrouter", "b", limits, T0)
        a, _ = D._reserve(doc, session, a_ev, "openrouter", "a", limits, T0 + 1)
        D._settle(doc, session, b, b_ev, provider="openrouter", key_fp="b", runtime="claude", name="p", score=None,
                  exc=D.JevError("auth"), now=T0, limits=limits)
        session["told"]["blocked_auth"]["delivered"] = True
        session["outbox"] = []
        D._settle(doc, session, a, a_ev, provider="openrouter", key_fp="a", runtime="claude", name="p", score=0.1,
                  exc=None, now=T0 + 2, limits=limits)
        self.assertIn("blocked_auth", session["told"])
        self.assertEqual([m for m in session["outbox"] if m["kind"] == "resume"], [])

    def test_a_same_kind_renewal_after_the_request_started_keeps_the_notice_in_force(self):
        doc, session = D.new_state(), D.new_session(T0)
        limits = D.load_limits(self.state)
        first_ev = {"k": "fail", "key": "Bash", "err": "first"}
        first, _ = D._reserve(doc, session, first_ev, "openrouter", "b", limits, T0)
        D._settle(doc, session, first, first_ev, provider="openrouter", key_fp="b", runtime="claude", name="p",
                  score=None, exc=D.JevError("auth"), now=T0, limits=limits)
        session["told"]["blocked_auth"]["delivered"] = True
        later = 7 * HOUR
        retry_ev, a_ev = ({"k": "fail", "key": "Bash", "err": e} for e in ("retry", "a"))
        retry, _ = D._reserve(doc, session, retry_ev, "openrouter", "b", limits, T0 + later)
        a, _ = D._reserve(doc, session, a_ev, "openrouter", "a", limits, T0 + later + 1)
        D._settle(doc, session, retry, retry_ev, provider="openrouter", key_fp="b", runtime="claude", name="p",
                  score=None, exc=D.JevError("auth"), now=T0 + later + 2, limits=limits)
        session["outbox"] = []
        D._settle(doc, session, a, a_ev, provider="openrouter", key_fp="a", runtime="claude", name="p", score=0.1,
                  exc=None, now=T0 + later + 3, limits=limits)
        self.assertIn("blocked_auth", session["told"])
        self.assertEqual([m for m in session["outbox"] if m["kind"] == "resume"], [])

    def test_an_oversized_backlog_of_expired_notices_does_not_strip_live_context(self):
        self.state.mkdir(parents=True)
        doc = D.new_state()
        for i in range(120):
            old = D.new_session(T0 - 20 * HOUR - i)
            old["outbox"] = [{"id": f"{i}-{n}", "kind": "no_key:openrouter", "ep": f"e{i}", "text": "x" * 500,
                              "t": T0 - 20 * HOUR, "user": True} for n in range(10)]
            old["told"] = {"no_key:openrouter": {"ep": f"e{i}", "t": T0 - 20 * HOUR}}
            doc["sessions"][f"claude:old{i}"] = old
        D.save_state(self.state / D.STATE_FILE, doc)
        self.assertGreater(len(json.dumps(doc)), D.MAX_STATE_BYTES)
        scores = Scores(0.1)
        event = failure(0, "now", tool_use_id="same-tool-call")
        self.hook("PostToolUseFailure", event, scores, 0.0)
        self.hook("PostToolUseFailure", event, scores, 0.2)
        self.assertEqual(len(scores.calls), 1, "the replay is still recognised")
        live = self.doc()
        self.assertTrue(next(s for k, s in live["sessions"].items() if s["seen"]) ["seen"])
        self.assertFalse([s for s in live["sessions"].values() if s["outbox"]])

    def test_a_budget_notice_is_dropped_once_the_slot_it_promised_has_reopened(self):
        self.configure(max_calls=1)
        self.state.mkdir(parents=True, exist_ok=True)
        D.save_state(self.state / D.STATE_FILE, {**D.new_state(), "call_ts": [T0 - DAY + 100]})
        scores = Scores(0.1)
        self.assertEqual(self.hook(None, self.post(1), scores, 0, runtime="antigravity"), {})
        queued = next(iter(self.doc()["sessions"].values()))["outbox"]
        self.assertEqual([m["kind"] for m in queued], ["budget_calls"])
        out = self.hook(None, self.agy("PreInvocation", invocationNum=1, lastUserInput="a different request now"),
                        scores, 200, runtime="antigravity")
        self.assertEqual(len(scores.calls), 1, "the slot reopened and the call went out")
        self.assertEqual(out, {}, "so the old exhausted-budget notice is not shown")

    def test_a_deferred_nudge_counts_against_the_cap_from_when_it_was_shown(self):
        self.configure(max_nudges=1)
        scores = Scores(0.95)
        self.hook(None, self.agy("PreInvocation", invocationNum=1), Scores(0.1), -10, runtime="antigravity")
        self.assertEqual(self.hook(None, self.post(1), scores, 0, runtime="antigravity"), {})
        shown = self.hook(None, self.agy("PreInvocation", invocationNum=2), Scores(0.1), 6 * HOUR, runtime="antigravity")
        self.assertIn("Possible lesson", shown["injectSteps"][0]["systemMessage"]["systemMessage"])
        D.acknowledge(self.state, [e["id"] for e in next(iter(self.doc()["sessions"].values()))["outbox"]], T0 + 6 * HOUR)
        self.assertEqual(self.hook(None, self.post(2, "exit status 2"), scores, 25 * HOUR, runtime="antigravity"), {})
        later = self.hook(None, self.agy("PreInvocation", invocationNum=3), Scores(0.1), 25 * HOUR + 5,
                          runtime="antigravity")
        texts = [step["systemMessage"]["systemMessage"] for step in later.get("injectSteps", [])]
        self.assertFalse([t for t in texts if "Possible lesson" in t], "19 hours after the first nudge was shown")

    def test_an_undelivered_deferred_nudge_gives_its_charge_back_when_it_expires(self):
        scores = Scores(0.95)
        self.hook(None, self.agy("PreInvocation", invocationNum=1), Scores(0.1), -10, runtime="antigravity")
        self.hook(None, self.post(1), scores, 0, runtime="antigravity")
        session = next(iter(self.doc()["sessions"].values()))
        self.assertEqual(len(session["nudge_ts"]), 1)
        self.hook(None, self.agy("PreInvocation", invocationNum=2, lastUserInput="back again after a long while"),
                  Scores(0.1), 13 * HOUR, runtime="antigravity")
        session = next(iter(self.doc()["sessions"].values()))
        self.assertEqual(session["nudge_ts"], [])

    def test_a_replayed_invocation_of_an_identified_prompt_is_not_scored_again(self):
        scores = Scores(0.1)
        for n, at in ((1, 0), (2, 10), (1, 700)):
            self.hook(None, self.agy("PreInvocation", invocationNum=n), scores, at, runtime="antigravity")
        self.assertEqual(len(scores.calls), 1)
        self.hook(None, self.agy("PreInvocation", invocationNum=1, executionId="e2"), scores, 1400, runtime="antigravity")
        self.assertEqual(len(scores.calls), 2, "a new execution of the same words is a new turn")
        self.hook(None, self.agy("PreInvocation", invocationNum=1, executionId="e"), scores, 2100, runtime="antigravity")
        self.assertEqual(len(scores.calls), 2, "an earlier execution replayed later is still recognised")


class SharedCaps(Harness):
    def test_subagents_of_one_claude_session_share_its_nudge_cap(self):
        self.configure(max_nudges=1)
        scores = Scores(0.95)
        lead = self.hook("PostToolUseFailure", failure(0, "one"), scores, 0)
        helper = self.hook("PostToolUseFailure", {**failure(1, "one"), "agent_id": "sub"}, scores, 700)
        self.assertIn("Possible lesson", self.text(lead))
        self.assertIn("used up", self.text(helper))
        self.assertEqual(len(self.doc()["sessions"]), 1)


class Hygiene(Harness):
    def test_the_next_slot_after_a_cap_is_lowered_is_when_a_slot_really_frees(self):
        self.assertEqual(D.next_slot([0, HOUR, 2 * HOUR], 2, 23 * HOUR), HOUR + DAY)
        self.assertEqual(D.next_slot([0, HOUR, 2 * HOUR], 3, 23 * HOUR), 0 + DAY)
        self.assertEqual(D.next_slot([0], 3, 5.0), 5.0)
        self.assertEqual(D.next_slot([0, HOUR], 1, 25 * HOUR), HOUR + DAY, "an expired timestamp is never the slot")

    def test_a_lowered_cap_announces_the_slot_that_actually_frees(self):
        scores = Scores(0.1)
        for i, at in enumerate((0, HOUR, 2 * HOUR)):
            self.hook("PostToolUseFailure", failure(i), scores, at)
        self.configure(max_calls=2)
        out = self.hook("PostToolUseFailure", failure(9), scores, 23 * HOUR)
        self.assertIn(D._when(T0 + HOUR + DAY), self.text(out))

    def test_a_lowered_nudge_cap_announces_a_slot_that_frees_and_never_one_in_the_past(self):
        self.configure(max_nudges=3)
        scores = Scores(0.95)
        for i, at in enumerate((0, 50000, 60000)):
            self.hook("PostToolUseFailure", failure(i), scores, at)
        self.configure(max_nudges=2)
        out = self.hook("PostToolUseFailure", failure(9), scores, 87000)
        self.assertIn("used up", self.text(out))
        self.assertIn(D._when(T0 + 50000 + DAY), self.text(out))

    def test_stored_event_text_is_dropped_after_six_hours_even_without_a_key(self):
        self.hook("UserPromptSubmit", {"session_id": "s", "prompt": "remember the private migration detail"},
                  Scores(0.1), 0)
        self.assertTrue(next(iter(self.doc()["sessions"].values()))["window"])
        self.hook("PostToolUse", {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": "ls"}},
                  Scores(0.1), 7 * HOUR, env={})
        self.assertEqual(next(iter(self.doc()["sessions"].values()))["window"], [])


class DotEnv(Harness):
    def worktree(self):
        main = self.tmp / "main"
        (main / ".git").mkdir(parents=True)
        for root in (main / "pkg" / "a",):
            (root / ".claude" / "hooks").mkdir(parents=True)
            (root / ".claude" / "hooks" / "lesson_detect.py").write_text("")
        meta = main / ".git" / "worktrees" / "w"
        meta.mkdir(parents=True)
        (meta / "commondir").write_text("../..\n")
        wt = self.tmp / "wt"
        (wt / "pkg" / "a" / "src").mkdir(parents=True)
        (wt / ".git").write_text(f"gitdir: {meta}\n")
        (meta / "gitdir").write_text(f"{wt / '.git'}\n")
        return main, wt

    def test_the_worktrees_root_env_beats_the_main_checkouts_even_from_a_subdirectory(self):
        main, wt = self.worktree()
        (main / "pkg/a/.env").write_text("OPENROUTER_API_KEY=main-key\n")
        (wt / "pkg/a/.env").write_text("OPENROUTER_API_KEY=worktree-key\n")
        self.assertEqual(D.find_key("openrouter", {}, wt / "pkg/a/src"), "worktree-key")
        (wt / "pkg/a/.env").unlink()
        self.assertEqual(D.find_key("openrouter", {}, wt / "pkg/a/src"), "main-key")
        self.assertEqual(D.find_key("openrouter", {"OPENROUTER_API_KEY": "env-key"}, wt / "pkg/a/src"), "env-key")

    def test_a_nested_env_in_the_agents_working_directory_never_overrides_the_seeded_roots_key(self):
        main, wt = self.worktree()
        (wt / "pkg/a/.env").write_text("OPENROUTER_API_KEY=root-key-0123456789abcdef\n")
        (wt / "pkg/a/src/.env").write_text("OPENROUTER_API_KEY=other-account-0123456789\n")
        for runtime, event, name in (("codex", {"hook_event_name": "UserPromptSubmit", "session_id": "c",
                                                "prompt": "no, we use alembic here, not raw sql"}, "codex"),
                                     ("antigravity", {"hookEventName": "PreInvocation", "conversationId": "g",
                                                      "workspacePaths": [str(wt)], "lastUserInput": "no, use alembic please",
                                                      "invocationNum": 1}, "agy")):
            scores = Scores(0.1)
            cwd = str(wt / "pkg/a/src")
            payload = {**event, "cwd": cwd}
            D.run(None, payload, "openrouter", env={}, project_dir=Path(R.project_dir(runtime, payload, {})),
                  state_dir=self.tmp / ("state-" + name), now=T0, transport=scores, runtime=runtime)
            self.assertEqual([c[1] for c in scores.calls], ["root-key-0123456789abcdef"], runtime)

    def test_a_subdirectory_finds_the_seeded_roots_env_outside_git_too(self):
        root = self.tmp / "plain"
        (root / ".claude" / "hooks").mkdir(parents=True)
        (root / ".claude" / "hooks" / "lesson_detect.py").write_text("")
        (root / "src").mkdir()
        (root / ".env").write_text("OPENROUTER_API_KEY=root-key\n")
        self.assertEqual(D.find_key("openrouter", {}, root / "src"), "root-key")


class Generations(Harness):
    def settle(self, doc, session, rid, ev, score=None, exc=None, at=0, key_fp="fp"):
        return D._settle(doc, session, rid, ev, provider="openrouter", key_fp=key_fp, runtime="claude", name="p",
                         score=score, exc=exc, now=T0 + at, limits=D.load_limits(self.state))

    def reserve(self, doc, session, err, at, key_fp="fp"):
        ev = {"k": "fail", "key": "Bash", "err": err}
        rid, reason = D._reserve(doc, session, ev, "openrouter", key_fp, D.load_limits(self.state), T0 + at)
        self.assertIsNone(reason)
        return rid, ev

    def test_a_stale_success_neither_lifts_nor_announces_over_a_block_in_force(self):
        doc, session = D.new_state(), D.new_session(T0)
        slow, slow_ev = self.reserve(doc, session, "slow", 0)
        fast, fast_ev = self.reserve(doc, D.new_session(T0), "fast", 1)
        self.settle(doc, session, fast, fast_ev, exc=D.JevError("auth"), at=2)
        kind, block = "blocked_auth", next(iter(doc["blocked"].values()))
        self.assertEqual(session["told"][kind]["ep"], block["id"])
        session["told"][kind]["delivered"] = True
        made = self.settle(doc, session, slow, slow_ev, score=0.1, at=3)
        self.assertEqual(made, [])
        self.assertIn(kind, session["told"], "the block is still in force: nothing is over")
        self.assertEqual([m for m in session["outbox"] if m["kind"] == "resume"], [])
        self.assertEqual(len(doc["blocked"]), 1)

    def test_two_retries_of_an_expired_block_cannot_erase_a_block_the_other_renewed(self):
        doc = D.new_state()
        first, second = D.new_session(T0), D.new_session(T0)
        a, ev_a = self.reserve(doc, first, "a", 0)
        self.settle(doc, first, a, ev_a, exc=D.JevError("auth"), at=1)
        later = 7 * HOUR
        r1, ev1 = self.reserve(doc, first, "r1", later)
        r2, ev2 = self.reserve(doc, second, "r2", later + 1)
        self.settle(doc, first, r1, ev1, exc=D.JevError("auth"), at=later + 2)
        block = next(iter(doc["blocked"].values()))
        self.assertEqual(block["gen"], 2)
        self.settle(doc, second, r2, ev2, score=0.1, at=later + 3)
        self.assertEqual(len(doc["blocked"]), 1, "the retry that started before the renewal cannot clear it")

    def test_a_confirmed_rotation_ends_the_sessions_own_notice_but_leaves_the_old_keys_block(self):
        doc, session = D.new_state(), D.new_session(T0)
        a, ev_a = self.reserve(doc, session, "a", 0, key_fp="old")
        self.settle(doc, session, a, ev_a, exc=D.JevError("auth"), at=1, key_fp="old")
        session["told"]["blocked_auth"]["delivered"] = True
        b, ev_b = self.reserve(doc, session, "b", 700, key_fp="new")
        self.settle(doc, session, b, ev_b, score=0.1, at=701, key_fp="new")
        self.assertNotIn("blocked_auth", session["told"])
        self.assertEqual([m["text"] for m in session["outbox"] if m["kind"] == "resume"],
                         ["Lesson detection resumed for p."])
        self.assertIn("openrouter:old", doc["blocked"])

    def test_a_late_success_on_the_previous_key_does_not_end_the_new_keys_block_notice(self):
        doc, session = D.new_state(), D.new_session(T0)
        old, old_ev = self.reserve(doc, session, "old", 0, key_fp="a")
        new, new_ev = self.reserve(doc, session, "new", 1, key_fp="b")
        self.settle(doc, session, new, new_ev, exc=D.JevError("auth"), at=2, key_fp="b")
        session["told"]["blocked_auth"]["delivered"] = True
        session["outbox"] = []
        self.settle(doc, session, old, old_ev, score=0.1, at=3, key_fp="a")
        self.assertIn("blocked_auth", session["told"], "the success predates the notice it would resolve")
        self.assertEqual([m for m in session["outbox"] if m["kind"] == "resume"], [])
        after, after_ev = self.reserve(doc, session, "after", 700, key_fp="a")
        self.settle(doc, session, after, after_ev, score=0.1, at=701, key_fp="a")
        self.assertNotIn("blocked_auth", session["told"], "a request made after the notice does confirm the rotation")

    def test_a_superseded_block_kind_leaves_one_recovery_line_not_two(self):
        doc, session = D.new_state(), D.new_session(T0)
        a, ev_a = self.reserve(doc, session, "a", 0)
        self.settle(doc, session, a, ev_a, exc=D.JevError("auth"), at=1)
        session["told"]["blocked_auth"]["delivered"] = True
        session["outbox"] = []
        c, ev_c = self.reserve(doc, session, "c", 7 * HOUR)
        self.settle(doc, session, c, ev_c, exc=D.JevError("credit"), at=7 * HOUR + 1)
        self.assertEqual(sorted(session["told"]), ["blocked_credit"])
        session["told"]["blocked_credit"]["delivered"] = True
        session["outbox"] = []
        d, ev_d = self.reserve(doc, session, "d", 14 * HOUR)
        self.settle(doc, session, d, ev_d, score=0.1, at=14 * HOUR + 1)
        self.assertEqual(len([m for m in session["outbox"] if m["kind"] == "resume"]), 1)
        self.assertEqual(session["told"], {})

    def test_reservations_reaped_days_later_age_from_their_own_expiry(self):
        doc, session = D.new_state(), D.new_session(T0)
        doc["pending"] = [{"id": str(i), "t": T0, "block": "", "gen": 0} for i in range(3)]
        rid, reason = D._reserve(doc, session, {"k": "fail", "key": "Bash", "err": "x"}, "openrouter", "fp",
                                 D.load_limits(self.state), T0 + 3 * DAY)
        self.assertEqual(reason, None, "the pause those failures earned ended days ago")
        self.assertIsNotNone(rid)
        self.assertEqual(doc["paused_until"], T0 + D.STALE_S + D.PAUSE_S)

    def test_reservations_reaped_inside_the_pause_window_still_pause(self):
        doc, session = D.new_state(), D.new_session(T0)
        doc["pending"] = [{"id": str(i), "t": T0, "block": "", "gen": 0} for i in range(3)]
        rid, reason = D._reserve(doc, session, {"k": "fail", "key": "Bash", "err": "x"}, "openrouter", "fp",
                                 D.load_limits(self.state), T0 + D.STALE_S + 5)
        self.assertEqual((rid, reason), (None, "paused"))

    def test_a_sessions_missing_key_notice_is_kept_per_provider(self):
        scores = Scores(0.1)
        self.hook("PostToolUseFailure", failure(0, "s"), scores, 0, env={})
        typesafe = D.run("PostToolUseFailure", failure(1, "s"), "typesafe",
                         env={"TYPESAFE_API_KEY": "ts-" + "7" * 40}, project_dir=self.project, state_dir=self.state,
                         now=T0 + 10, transport=scores)
        self.assertNotIn("resumed", self.text(typesafe), "a success with another provider settles nothing here")
        session = next(iter(self.doc()["sessions"].values()))
        self.assertIn("no_key:openrouter", session["told"])


class StaleStopNotices(Harness):
    base = None

    def agy(self, kind, **extra):
        base = {"conversationId": "g", "workspacePaths": [str(self.project)], "cwd": str(self.project),
                "executionId": "e", "lastUserInput": "fix the build please"}
        return {**base, "hookEventName": kind, **extra}

    def post(self, n):
        return self.agy("PostToolUse", error="exit status 1",
                        toolCall={"id": f"t{n}", "name": "run_command", "args": {"CommandLine": f"make {n}"}})

    def three_transient_failures_on_a_non_carrier(self):
        for n in range(3):
            self.hook(None, self.post(n), Scores(error="transient"), n * 700, runtime="antigravity")
        self.assertGreater(self.doc()["paused_until"], T0 + 1500)

    def test_a_pause_notice_queued_by_a_non_carrier_is_not_printed_after_the_pause_ended(self):
        self.three_transient_failures_on_a_non_carrier()
        late = self.hook(None, self.agy("PreInvocation", invocationNum=2), Scores(0.1), 3 * HOUR, runtime="antigravity")
        self.assertEqual(late, {}, "paused until 30 minutes after the third failure; it is hours later")
        session = next(iter(self.doc()["sessions"].values()))
        self.assertEqual(session["outbox"], [])

    def test_a_pause_notice_is_not_printed_after_a_successful_call_ended_the_pause(self):
        self.three_transient_failures_on_a_non_carrier()
        probe = D.probe_call("openrouter", KEY, self.state / D.STATE_FILE, limits=D.load_limits(self.state),
                             now=T0 + 3000, name="p", transport=lambda *a: 0.1)
        self.assertEqual(probe[0], "ok")
        soon = self.hook(None, self.agy("PreInvocation", invocationNum=2), Scores(0.1), 3100, runtime="antigravity")
        self.assertEqual(soon, {})

    def test_a_pause_notice_is_still_delivered_while_the_pause_lasts(self):
        self.three_transient_failures_on_a_non_carrier()
        soon = self.hook(None, self.agy("PreInvocation", invocationNum=2), Scores(0.1), 1500 + 10, runtime="antigravity")
        self.assertIn("paused", soon["injectSteps"][0]["systemMessage"]["systemMessage"])


class Leases(Harness):
    def unacked(self, payload, at, pending, env=None):
        return D.run("PostToolUseFailure", payload, "openrouter", env={} if env is None else env,
                     project_dir=self.project, state_dir=self.state, now=T0 + at, transport=Scores(0.1),
                     pending_ack=pending)

    def test_a_duplicate_carrier_still_delivers_a_queued_notice_once_its_lease_lapses(self):
        event = failure(0, "s", tool_use_id="same-call")
        first = self.unacked(event, 0, [])
        self.assertIn("no OPENROUTER_API_KEY", self.text(first))
        self.assertIsNone(self.unacked(event, 1, []), "another carrier inside the lease prints nothing")
        again = self.unacked(event, D.LEASE_S + 5, [])
        self.assertIn("no OPENROUTER_API_KEY", self.text(again), "the exact retry of a dead carrier delivers")
        self.assertEqual(self.doc()["skips"]["duplicate"], 2)

    def test_concurrent_carriers_cannot_both_print_the_same_notice(self):
        import threading
        outs = []

        def carrier(i):
            outs.append(self.unacked(failure(i, "s"), 0, []))

        threads = [threading.Thread(target=carrier, args=(i,)) for i in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum("no OPENROUTER_API_KEY" in self.text(o) for o in outs), 1)


if __name__ == "__main__":
    unittest.main()
