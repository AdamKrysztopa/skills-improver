"""Tests for the Jev-assisted lesson detector hook (no live network).

    python3 -m unittest discover -s tests
"""

from __future__ import annotations

import hermetic  # noqa: F401
import http.client
import http.server
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

HOOK = (Path(__file__).resolve().parent.parent / "plugins" / "skill-improver" / "skills"
        / "skill-improver" / "assets" / "lessons-loop" / "hooks" / "lesson_detect.py")
_spec = importlib.util.spec_from_file_location("lesson_detect", HOOK)
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)


class CoreTests(unittest.TestCase):
    def test_redact_strips_bearer_and_key_assignments(self):
        out = D.redact("curl -H 'Authorization: Bearer sk-abc123' OPENROUTER_API_KEY=sk-live-999 x", 200)
        self.assertNotIn("sk-abc123", out)
        self.assertNotIn("sk-live-999", out)

    def test_redact_strips_long_opaque_tokens_and_truncates(self):
        out = D.redact("token " + "a1b2c3d4" * 8 + " tail", 40)
        self.assertNotIn("a1b2c3d4a1b2c3d4", out)
        self.assertLessEqual(len(out), 40)

    def test_normalize_skips_noise(self):
        fail = {"tool_name": "Bash", "tool_input": {"command": "x"}}
        self.assertIsNone(D.normalize("UserPromptSubmit", {"prompt": "/clear"}))
        self.assertIsNone(D.normalize("UserPromptSubmit", {"prompt": "ok"}))
        self.assertIsNone(D.normalize("UserPromptSubmit", {"prompt": None}))
        self.assertIsNone(D.normalize("PostToolUseFailure", {**fail, "error": ""}))
        self.assertIsNone(D.normalize("PostToolUseFailure", {**fail, "error": "Exit code 1\nboom", "is_interrupt": True}))
        self.assertIsNone(D.normalize("PostToolUse", {"tool_name": "Read", "tool_input": {"file_path": "/p/a.py"}}))
        self.assertIsNone(D.normalize("SessionStart", {}))

    def test_normalize_failure_prompt_and_success(self):
        fail = D.normalize("PostToolUseFailure", {
            "tool_name": "Bash", "tool_input": {"command": "pytest tests/test_a.py -x"},
            "error": "Exit code 1\nAssertionError: 3 != 4"})
        self.assertEqual((fail["k"], fail["key"]), ("fail", "Bash:pytest tests/test_a.py"))
        self.assertIn("AssertionError", fail["err"])
        prompt = D.normalize("UserPromptSubmit", {"prompt": "no, we use alembic here, not raw sql"})
        self.assertEqual(prompt["k"], "prompt")
        ok = D.normalize("PostToolUse", {"tool_name": "Bash", "tool_input": {"command": "pytest -q"}})
        self.assertEqual((ok["k"], ok["key"]), ("ok", "Bash:pytest -q"))

    def test_normalize_edit_paths_are_project_relative(self):
        ev = D.normalize("PostToolUse", {"tool_name": "Edit", "cwd": "/home/me/proj",
                                         "tool_input": {"file_path": "/home/me/proj/src/a.py"}})
        self.assertEqual(ev, {"k": "edit", "key": "src/a.py"})

    def test_normalize_tolerates_malformed_payloads(self):
        for bad in ({}, {"tool_name": 5}, {"tool_name": "Bash", "tool_input": "x", "error": 3}):
            for event in ("PostToolUse", "PostToolUseFailure", "UserPromptSubmit"):
                D.normalize(event, bad)

    def test_window_bounded_and_oldest_evicted(self):
        w: list = []
        for i in range(20):
            w = D.push(w, {"k": "ok", "key": "Bash:%d" % i})
        self.assertEqual(len(w), D.WINDOW)
        self.assertEqual(w[0]["key"], "Bash:12")

    def test_signature_ignores_numbers_and_paths(self):
        a = D.signature({"k": "fail", "err": "AssertionError: 3 != 4 in /tmp/x/a.py"})
        b = D.signature({"k": "fail", "err": "AssertionError: 9 != 10 in /var/y/b.py"})
        self.assertEqual(a, b)

    def test_eligible_applies_dedupe_cooldown_and_cap(self):
        fresh = {"fired": {}, "nudge_ts": [], "cooldown_until": 0}
        self.assertTrue(D.eligible("s", dict(fresh), now=1000))
        self.assertFalse(D.eligible("s", {**fresh, "fired": {"s": 900}, "nudge_ts": [900]}, now=1000))
        self.assertFalse(D.eligible("t", {**fresh, "nudge_ts": [900], "cooldown_until": 1100}, now=1050))
        self.assertTrue(D.eligible("t", {**fresh, "nudge_ts": [900], "cooldown_until": 1100}, now=1150))
        self.assertFalse(D.eligible("t", {**fresh, "nudge_ts": [900] * D.MAX_NUDGES}, now=1000))

    def test_eligible_forgets_a_fired_signature_and_old_nudges_after_a_day(self):
        session = {"fired": {"s": 1000}, "nudge_ts": [1000] * D.MAX_NUDGES, "cooldown_until": 0}
        self.assertFalse(D.eligible("s", session, now=1000 + D.FIRED_TTL_S - 1))
        self.assertTrue(D.eligible("s", session, now=1000 + D.FIRED_TTL_S))

    def test_mark_fired_records_signature_and_cooldown(self):
        st = D.new_session()
        D.mark_fired(st, "s", now=1000)
        self.assertEqual((st["fired"], st["nudge_ts"], st["cooldown_until"]), ({"s": 1000}, [1000], 1000 + D.COOLDOWN_S))

    def test_body_sends_only_compact_window(self):
        window = [{"k": "fail", "key": "Bash:pytest", "err": "x" * 200}] * D.WINDOW
        body = D.build_body("jev-1.13", window, "fail")
        self.assertLess(len(json.dumps(body)), 4000)
        self.assertEqual(list(body["questions"]), ["worthy"])
        self.assertEqual(body["questions"]["worthy"]["type"], "noul")
        self.assertEqual(body["state"]["trigger"], "fail")

    def test_nudge_names_the_skill_and_leaves_authorship_to_claude(self):
        text = D.nudge_text("fail", 5)
        self.assertIn("`lessons` skill", text)
        self.assertIn("routine", text)
        self.assertNotIn("invoke", text.lower())


KEY = "sk-or-v1-" + "ab12" * 16


def private(path, text):
    path.write_text(text)
    path.chmod(0o600)


def fail_payload(cmd="pytest tests/test_a.py", err="Exit code 1\nAssertionError: 3 != 4", sid="s1"):
    return {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": cmd}, "error": err}


class FakeTransport:
    def __init__(self, *scores, error=None):
        self.scores, self.error, self.bodies, self.keys = list(scores), error, [], []

    def __call__(self, provider, key, body):
        self.bodies.append(body)
        self.keys.append(key)
        if self.error:
            raise D.JevError(self.error)
        return self.scores.pop(0) if len(self.scores) > 1 else self.scores[0]


class IoTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.proj = Path(self._tmp.name) / "proj"
        self.proj.mkdir()
        self.state_dir = Path(self._tmp.name) / "state"
        self.env = {"OPENROUTER_API_KEY": KEY}
        self.now = 1_000_000.0

    def run_hook(self, event, payload, transport, *, env=None, now=None, provider="openrouter"):
        return D.run(event, payload, provider, env=self.env if env is None else env,
                     project_dir=self.proj, state_dir=self.state_dir,
                     now=self.now if now is None else now, transport=transport)

    def seen(self, out):
        return out["hookSpecificOutput"]["additionalContext"] if out else ""

    # --- credentials -----------------------------------------------------------
    def test_no_key_means_no_call_and_one_notice_per_session(self):
        t = FakeTransport(0.9)
        out = self.run_hook("PostToolUseFailure", fail_payload(), t, env={})
        self.assertIn("no OPENROUTER_API_KEY is visible", self.seen(out))
        self.assertIsNone(self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\nother"), t, env={}))
        self.assertEqual(t.bodies, [])
        elsewhere = self.run_hook("PostToolUseFailure", fail_payload(sid="s2"), t, env={})
        self.assertIn("no OPENROUTER_API_KEY is visible", self.seen(elsewhere))

    def test_a_visible_key_after_none_resumes_and_tells_only_the_sessions_told(self):
        t = FakeTransport(0.1)
        self.run_hook("PostToolUseFailure", fail_payload(sid="told"), t, env={})
        self.run_hook("PostToolUseFailure", fail_payload(sid="never"), t, env={"OPENROUTER_API_KEY": KEY})
        later = self.run_hook("UserPromptSubmit", {"session_id": "told", "prompt": "carry on with the migration"}, t)
        self.assertIn("resumed", self.seen(later))
        again = self.run_hook("UserPromptSubmit", {"session_id": "told", "prompt": "and one more request"}, t)
        self.assertNotIn("resumed", self.seen(again))
        self.assertNotIn("resumed", self.seen(self.run_hook(
            "UserPromptSubmit", {"session_id": "never", "prompt": "an unrelated request"}, t)))

    def test_key_from_project_dotenv_and_env_wins(self):
        (self.proj / ".env").write_text("# c\nOTHER=1\r\nexport OPENROUTER_API_KEY='from-dotenv'\r\n")
        self.assertEqual(D.find_key("openrouter", {}, self.proj), "from-dotenv")
        self.assertEqual(D.find_key("openrouter", {"OPENROUTER_API_KEY": "from-env"}, self.proj), "from-env")
        self.assertIsNone(D.find_key("typesafe", {}, self.proj))

    def test_dotenv_double_quotes_and_duplicates(self):
        (self.proj / ".env").write_text('OPENROUTER_API_KEY="first"\nOPENROUTER_API_KEY=second\n')
        self.assertEqual(D.find_key("openrouter", {}, self.proj), "second")

    # --- detection -------------------------------------------------------------
    def test_below_threshold_is_silent_above_nudges_once(self):
        t = FakeTransport(0.3)
        self.assertIsNone(self.run_hook("PostToolUseFailure", fail_payload(), t))
        self.assertEqual(len(t.bodies), 1)
        t = FakeTransport(0.8)
        out = self.run_hook("PostToolUseFailure", fail_payload(cmd="pytest b", err="Exit code 1\nKeyError: 'tenant_id'"), t)
        self.assertIn("`lessons` skill", self.seen(out))
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolUseFailure")
        again = self.run_hook("PostToolUseFailure", fail_payload(cmd="pytest b", err="Exit code 1\nKeyError: 'tenant_id'"), t,
                              now=self.now + 10_000)
        self.assertIsNone(again)

    def test_success_and_edit_events_are_recorded_without_a_call(self):
        t = FakeTransport(0.99)
        ok = {"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "pytest -q"}}
        self.assertIsNone(self.run_hook("PostToolUse", ok, t))
        self.assertEqual(t.bodies, [])

    def test_window_in_request_includes_earlier_events_and_is_bounded(self):
        t = FakeTransport(0.1)
        for i in range(12):
            self.run_hook("PostToolUse", {"session_id": "s1", "tool_name": "Edit",
                                          "tool_input": {"file_path": "f%d.py" % i}}, t)
        self.run_hook("PostToolUseFailure", fail_payload(), t)
        events = t.bodies[0]["state"]["events"]
        self.assertEqual(len(events), D.WINDOW)
        self.assertEqual(events[0], {"k": "edit", "key": "f5.py"})
        self.assertEqual(events[-1]["k"], "fail")

    def test_user_prompt_triggers_a_call_and_can_nudge(self):
        t = FakeTransport(0.9)
        out = self.run_hook("UserPromptSubmit", {"session_id": "s1", "prompt": "no, I told you, alembic only"}, t)
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertEqual(len(t.bodies), 1)

    def test_nudge_cap_and_call_cap(self):
        t = FakeTransport(0.9)
        nudges = 0
        for i in range(6):
            out = self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\nerror kind %s" % ("abcdef"[i] * 3)), t,
                                now=self.now + i * 10_000)
            nudges += bool(out)
        self.assertEqual(nudges, D.MAX_NUDGES + 1)
        self.state_dir = Path(self._tmp.name) / "state-calls"
        t2 = FakeTransport(0.1)
        outs = [self.run_hook("PostToolUseFailure", fail_payload(sid="s2", err="Exit code 1\n%s" % ("x" * i)), t2)
                for i in range(D.MAX_CALLS + 5)]
        self.assertEqual(len(t2.bodies), D.MAX_CALLS)
        notices = [self.seen(o) for o in outs if o]
        self.assertEqual(len(notices), 1)
        self.assertIn("all %d calls of the last 24h used" % D.MAX_CALLS, notices[0])

    def test_calls_that_cannot_nudge_do_not_spend_the_budget(self):
        t = FakeTransport(0.9)
        same = fail_payload(err="Exit code 1\nthe same failure")
        for i in range(D.MAX_CALLS):
            self.run_hook("PostToolUseFailure", same, t, now=self.now + i)
        self.assertEqual(len(t.bodies), 1)
        later = self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\na different problem"), t,
                              now=self.now + D.COOLDOWN_S + 60)
        self.assertIn("`lessons` skill", self.seen(later))
        self.assertEqual(len(t.bodies), 2)

    def test_events_during_cooldown_are_still_recorded_for_the_next_call(self):
        t = FakeTransport(0.9)
        self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\nfirst"), t, now=self.now)
        self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\nsecond"), t, now=self.now + 5)
        self.assertEqual(len(t.bodies), 1)
        self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\nthird"), t, now=self.now + D.COOLDOWN_S + 1)
        errs = [e.get("err", "") for e in t.bodies[1]["state"]["events"]]
        self.assertTrue(any("second" in e for e in errs))

    # --- privacy ---------------------------------------------------------------
    def test_structured_and_quoted_credentials_never_reach_state_or_request(self):
        secrets = ("demo-secret-42", "secret with spaces", "hunter2-hunter2")
        cases = (
            ("curl -d '{\"password\": \"demo-secret-42\"}' https://x", "Exit code 1\nboom"),
            ("python app.py", "Exit code 1\nAPI_KEY = demo-secret-42 rejected"),
            ("PASSWORD='secret with spaces' ./run.sh", "Exit code 1\nboom"),
            ("deploy", 'Exit code 1\n{"client_secret":"hunter2-hunter2","ok":false}'),
        )
        t = FakeTransport(0.1)
        for i, (cmd, err) in enumerate(cases):
            self.run_hook("PostToolUseFailure", fail_payload(cmd=cmd, err=err, sid="sx"), t, now=self.now + i)
        self.run_hook("UserPromptSubmit", {"session_id": "sx", "prompt": "my token: demo-secret-42 and PASSWORD=\"secret with spaces\""}, t)
        stored = "".join(f.read_text() for f in self.state_dir.glob("*.json"))
        self.assertTrue(stored)
        for secret in secrets:
            self.assertNotIn(secret, stored)
            self.assertNotIn(secret, json.dumps(t.bodies))

    def test_redaction_keeps_ordinary_error_text_readable(self):
        out = D.redact("KeyError: 'tenant_id' while loading monkeypatch fixtures; keyboard interrupt", 200)
        self.assertEqual(out, "KeyError: 'tenant_id' while loading monkeypatch fixtures; keyboard interrupt")

    def test_the_actual_key_never_leaves_even_if_it_appears_in_a_command(self):
        t = FakeTransport(0.1)
        self.run_hook("PostToolUseFailure", fail_payload(cmd="echo " + KEY, err="Exit code 1\nbad " + KEY), t)
        self.assertNotIn(KEY, json.dumps(t.bodies))

    def test_inline_secrets_in_commands_are_redacted_in_state_and_request(self):
        t = FakeTransport(0.1)
        cmd = "OPENROUTER_API_KEY=abcd-1234-efgh-5678-ijkl python x.py"
        self.run_hook("PostToolUseFailure", fail_payload(cmd=cmd, err="Exit code 1\nboom"), t)
        stored = "".join(f.read_text() for f in self.state_dir.glob("*.json"))
        self.assertNotIn("abcd-1234", stored)
        self.assertNotIn("abcd-1234", json.dumps(t.bodies))

    # --- failure model ---------------------------------------------------------
    def test_unwritable_state_dir_means_inactive_not_unbounded_calls(self):
        blocker = Path(self._tmp.name) / "blocker"
        blocker.write_text("a file where the state dir should be")
        self.state_dir = blocker / "state"
        t = FakeTransport(0.9)
        for i in range(5):
            self.assertIsNone(self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\ne%d" % i), t))
        self.assertEqual(t.bodies, [])

    def test_a_hook_killed_mid_call_still_counts_toward_the_pause(self):
        class Killed(Exception):
            pass

        def killed(provider, key, body):
            raise Killed()

        for i in range(3):
            with self.assertRaises(Killed):
                self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\nk%d" % i), killed)
        t = FakeTransport(0.9)
        out = self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\nafter"), t,
                            now=self.now + D.STALE_S)
        self.assertIn("paused", self.seen(out))
        self.assertEqual(t.bodies, [])

    def test_save_failure_leaves_no_temp_file_behind(self):
        path = self.state_dir / "x.json"
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                D.save_state(path, D.new_state())
        self.assertEqual(list(self.state_dir.glob("*.tmp")), [])

    def test_credit_or_auth_failure_warns_once_per_session_then_pauses_silently(self):
        for kind in ("credit", "auth"):
            with self.subTest(kind=kind):
                self.state_dir = Path(self._tmp.name) / ("state-" + kind)
                t = FakeTransport(error=kind)
                out = self.run_hook("PostToolUseFailure", fail_payload(), t)
                text = self.seen(out)
                self.assertIn("paused", text)
                self.assertIn("lessons loop itself is unaffected", text)
                self.assertNotIn(KEY, text)
                again = self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\nother"), t)
                self.assertIsNone(again)
                self.assertEqual(len(t.bodies), 1)
                next_session = self.run_hook("PostToolUseFailure", fail_payload(sid="s9", err="Exit code 1\nthird"), t)
                self.assertIn("paused", self.seen(next_session))

    def test_transient_and_malformed_failures_pause_after_three_and_say_so_once(self):
        for kind in ("transient", "malformed"):
            with self.subTest(kind=kind):
                self.state_dir = Path(self._tmp.name) / ("st-" + kind)
                t = FakeTransport(error=kind)
                outs = [self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\ne%d" % i), t)
                        for i in range(6)]
                self.assertEqual([bool(o) for o in outs], [False, False, True, False, False, False])
                self.assertIn("paused", self.seen(outs[2]))
                self.assertEqual(len(t.bodies), 3)
                resumed = self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\nlater"), t,
                                        now=self.now + D.PAUSE_S + 1)
                self.assertIsNone(resumed)
                self.assertEqual(len(t.bodies), 4)

    # --- state -----------------------------------------------------------------
    def test_a_missing_or_older_state_document_is_empty_but_an_unreadable_one_is_never_a_fresh_quota(self):
        path = self.state_dir / D.STATE_FILE
        self.state_dir.mkdir(parents=True)
        self.assertEqual(D.load_state(path, now=self.now), D.new_state())
        private(path, json.dumps({"v": 2, "window": [{"k": "ok"}], "calls": 3}))
        self.assertEqual(D.load_state(path, now=self.now), D.new_state())
        for text in ("{not json", "[]", "\xff"):
            private(path, text)
            with self.assertRaises(D.StateError):
                D.load_state(path, now=self.now)
        private(path, json.dumps(D.new_state()))
        path.chmod(0o644)
        with self.assertRaises(D.StateError):
            D.load_state(path, now=self.now)
        path.unlink()
        path.symlink_to(self.state_dir / "elsewhere")
        (self.state_dir / "elsewhere").write_text("{}")
        with self.assertRaises(D.StateError):
            D.load_state(path, now=self.now)

    def test_an_exhausted_budget_stays_exhausted_when_its_file_becomes_unreadable(self):
        self.state_dir.mkdir(parents=True)
        path = self.state_dir / D.STATE_FILE
        D.save_state(path, {**D.new_state(), "call_ts": [self.now - 60] * D.MAX_CALLS})
        t = FakeTransport(0.9)
        path.chmod(0o644)
        for i in range(3):
            self.assertIsNone(self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\nu%d" % i), t))
        self.assertEqual(t.bodies, [])
        path.chmod(0o600)
        path.write_text("{truncated")
        self.assertIsNone(self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\nafter"), t))
        self.assertEqual(t.bodies, [])

    def test_damaged_accounting_in_a_current_document_fails_closed(self):
        path = self.state_dir / D.STATE_FILE
        self.state_dir.mkdir(parents=True)
        block = {"id": "b", "gen": 1, "kind": "auth", "since": 1.0, "provider": "p", "key_fp": "k", "retry_at": 2.0}
        damaged = (
            {"call_ts": "x"}, {"call_ts": [1.0, None]}, {"call_ts": [1e309]}, {"call_ts": [1.0, True]},
            {"pending": [{"id": 1}]}, {"pending": "x"}, {"errs": "3"}, {"paused_until": 1e309},
            {"blocked": {"p:k": {"kind": "auth"}}}, {"blocked": [block]}, {"blocked": {"p:k": {**block, "retry_at": 1e309}}},
            {"sessions": []},
        )
        for fields in damaged:
            with self.subTest(fields=str(fields)[:60]):
                private(path, json.dumps({**D.new_state(), **fields}))
                with self.assertRaises(D.StateError):
                    D.load_state(path, now=self.now)

    def test_a_document_without_a_supported_version_is_never_taken_as_empty(self):
        path = self.state_dir / D.STATE_FILE
        self.state_dir.mkdir(parents=True)
        for text in ("{}", '{"v": "3"}', '{"v": 4, "call_ts": []}', '{"v": true}', '{"v": 3.5}'):
            with self.subTest(text=text):
                private(path, text)
                with self.assertRaises(D.StateError):
                    D.load_state(path, now=self.now)
        for version in (1, 2):
            private(path, json.dumps({"v": version, "calls": 30}))
            self.assertEqual(D.read_state(path, now=self.now), (D.new_state(), "legacy"))

    def test_a_partial_current_document_never_replenishes_the_quota(self):
        path = self.state_dir / D.STATE_FILE
        self.state_dir.mkdir(parents=True)
        full = D.new_state()
        for missing in ("call_ts", "pending", "errs", "paused_until", "blocked", "sessions"):
            with self.subTest(missing=missing):
                private(path, json.dumps({k: v for k, v in full.items() if k != missing}))
                with self.assertRaises(D.StateError):
                    D.load_state(path, now=self.now)
                t = FakeTransport(0.9)
                self.assertIsNone(self.run_hook("PostToolUseFailure", fail_payload(), t))
                self.assertEqual(t.bodies, [])
        for text in ('{"v": 3}', '{"v": 3.0}'):
            with self.subTest(text=text):
                private(path, text)
                with self.assertRaises(D.StateError):
                    D.load_state(path, now=self.now)

    def test_compaction_never_drops_a_session_with_a_live_nudge_charge_or_a_notice(self):
        self.state_dir.mkdir(parents=True)
        path = self.state_dir / D.STATE_FILE
        doc = D.new_state()
        capped = D.new_session(self.now - 50_000)
        capped["nudge_ts"] = [self.now - 100] * D.MAX_NUDGES
        capped["cooldown_until"] = self.now + 500
        capped["fired"] = {"sig": self.now - 100}
        noticed = D.new_session(self.now - 60_000)
        noticed["outbox"] = [{"id": "n1", "kind": "no_key:openrouter", "ep": "e", "text": "keep me", "t": self.now,
                              "user": True}]
        noticed["told"] = {"no_key:openrouter": {"ep": "e", "t": self.now}}
        doc["sessions"] = {"claude:capped": capped, "claude:noticed": noticed}
        for i in range(60):
            idle = D.new_session(self.now - 10_000 - i)
            idle["fired"] = {f"s{n}": self.now for n in range(40)}
            idle["seen"] = {f"tool:{n}": self.now for n in range(60)}
            doc["sessions"][f"claude:idle{i}"] = idle
        with mock.patch.object(D, "MAX_STATE_BYTES", 6000):
            D.save_state(path, doc)
        kept = D.load_state(path, now=self.now)["sessions"]
        self.assertIn("claude:capped", kept)
        self.assertIn("claude:noticed", kept)
        self.assertEqual(len(kept["claude:capped"]["nudge_ts"]), D.MAX_NUDGES)
        self.assertEqual(kept["claude:noticed"]["outbox"][0]["text"], "keep me")
        self.assertLess(len(kept), 40, "compaction did drop idle sessions")
        self.assertFalse(D.eligible("fresh", kept["claude:capped"], now=self.now))

    def test_a_state_that_cannot_be_made_readable_is_not_written_over_the_good_file(self):
        self.state_dir.mkdir(parents=True)
        path = self.state_dir / D.STATE_FILE
        D.save_state(path, D.new_state())
        before = path.read_bytes()
        doc = D.new_state()
        session = D.new_session(self.now)
        session["outbox"] = [{"id": "x", "kind": "k", "ep": "", "text": "x" * 2000, "t": self.now}] * 800
        doc["sessions"]["claude:big"] = session
        with mock.patch.object(D, "LOAD_LIMIT_BYTES", 100_000), mock.patch.object(D, "MAX_STATE_BYTES", 50_000):
            with self.assertRaises(OSError):
                D.save_state(path, doc)
        self.assertEqual(path.read_bytes(), before)

    def test_mistyped_advisory_fields_heal_without_wedging_the_hook(self):
        path = self.state_dir / D.STATE_FILE
        self.state_dir.mkdir(parents=True)
        private(path, json.dumps({**D.new_state(), "last": {}, "skips": {"a": "x"},
                                  "sessions": {"a": 5, "b": {"window": 7, "outbox": [{"text": "x", "t": "bad"}],
                                                             "told": {"no_key": {}}, "seen": {"k": 1e309}}}}))
        healed = D.load_state(path, now=self.now)
        self.assertEqual((healed["last"], healed["skips"]), (None, {}))
        b = healed["sessions"]["b"]
        self.assertEqual((b["window"], b["outbox"], b["told"], b["seen"]), ([], [], {}, {}))
        self.assertIsNone(self.run_hook("PostToolUseFailure", fail_payload(), FakeTransport(0.1)))

    def test_a_block_in_force_is_never_evicted_by_count_and_expired_ones_make_room(self):
        def block(i, retry):
            return {"id": str(i), "gen": 1, "kind": "auth", "since": float(i), "provider": "p", "key_fp": str(i),
                    "retry_at": retry}

        active = {f"p:{i}": block(i, self.now + 3600) for i in range(12)}
        expired = {f"p:x{i}": block(100 + i, self.now - 60) for i in range(4)}
        ancient = {"p:old": block(999, self.now - 30 * 86400)}
        kept = D.prune_blocks({**active, **expired, **ancient}, self.now)
        self.assertEqual(set(active) - set(kept), set(), "every block still in force survives")
        self.assertFalse(set(expired) & set(kept))
        self.assertNotIn("p:old", kept)
        path = self.state_dir / D.STATE_FILE
        self.state_dir.mkdir(parents=True)
        D.save_state(path, {**D.new_state(), "blocked": active})
        self.assertEqual(len(D.load_state(path, now=self.now)["blocked"]), 12)

    def test_accumulated_state_stays_readable_and_keeps_charges(self):
        self.state_dir.mkdir(parents=True)
        path = self.state_dir / D.STATE_FILE
        doc = {**D.new_state(), "call_ts": [self.now - 60] * D.MAX_CALLS}
        for i in range(100):
            session = D.new_session(self.now - i)
            session["seen"] = {f"claude:s{i}:tool:toolu_{n:032d}": self.now for n in range(128)}
            session["window"] = [{"k": "fail", "key": "Bash:x", "err": "e" * 200, "t": self.now}] * D.WINDOW
            doc["sessions"][f"claude:{i:016d}"] = session
        self.assertGreater(len(json.dumps(doc)), D.LOAD_LIMIT_BYTES)
        D.save_state(path, doc)
        self.assertLessEqual(path.stat().st_size, D.MAX_STATE_BYTES)
        loaded = D.load_state(path, now=self.now)
        self.assertEqual(len(loaded["call_ts"]), D.MAX_CALLS)
        t = FakeTransport(0.9)
        out = self.run_hook("PostToolUseFailure", fail_payload(), t)
        self.assertIn("all %d calls of the last 24h used" % D.MAX_CALLS, self.seen(out))
        self.assertEqual(t.bodies, [], "the cap still holds after trimming")

    def test_event_identities_older_than_ten_minutes_are_forgotten(self):
        t = FakeTransport(0.1)
        for i in range(5):
            self.run_hook("PostToolUseFailure", {**fail_payload(err="Exit code 1\ne%d" % i), "tool_use_id": f"u{i}"},
                          t, now=self.now + i * 900)
        session = next(iter(D.load_state(self.state_dir / D.STATE_FILE, now=self.now + 4 * 900)["sessions"].values()))
        self.assertEqual(len(session["seen"]), 1)

    def test_sessions_unseen_for_a_week_are_pruned(self):
        path = self.state_dir / D.STATE_FILE
        self.state_dir.mkdir(parents=True)
        old, new = D.new_session(self.now - D.SESSION_TTL_S - 1), D.new_session(self.now - 60)
        D.save_state(path, {**D.new_state(), "sessions": {"claude:old": old, "claude:new": new}})
        self.assertEqual(list(D.load_state(path, now=self.now)["sessions"]), ["claude:new"])

    def test_state_file_is_private_and_holds_no_key(self):
        t = FakeTransport(0.1)
        self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\n" + KEY), t)
        files = list(self.state_dir.glob("*.json"))
        self.assertTrue(files)
        for f in files:
            self.assertEqual(f.stat().st_mode & 0o077, 0)
            self.assertNotIn(KEY, f.read_text())

    # --- corpus capture --------------------------------------------------------
    def test_corpus_capture_appends_the_redacted_window_without_the_key(self):
        corpus = Path(self._tmp.name) / "c.jsonl"
        env = {**self.env, "SKILL_IMPROVER_JEV_CORPUS": str(corpus)}
        t = FakeTransport(0.1)
        self.run_hook("PostToolUseFailure", fail_payload(err="Exit code 1\n" + KEY), t, env=env)
        lines = corpus.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        row = json.loads(lines[0])
        self.assertEqual(row["trigger"], "fail")
        self.assertEqual(row["window"][-1]["k"], "fail")
        self.assertRegex(row["g"], r"^[0-9a-f]{12}$")
        self.run_hook("PostToolUseFailure", fail_payload(err="again"), t, env=env)
        self.assertEqual(json.loads(corpus.read_text().splitlines()[1])["g"], row["g"])
        self.assertNotIn(KEY, corpus.read_text())
        self.assertEqual(corpus.stat().st_mode & 0o077, 0)

    def test_corpus_capture_is_off_by_default_and_skips_other_events(self):
        corpus = Path(self._tmp.name) / "c.jsonl"
        t = FakeTransport(0.1)
        self.run_hook("PostToolUseFailure", fail_payload(), t)
        self.assertFalse(corpus.exists())
        env = {**self.env, "SKILL_IMPROVER_JEV_CORPUS": str(corpus)}
        self.run_hook("PostToolUse", {"session_id": "s1", "tool_name": "Bash",
                                      "tool_input": {"command": "pytest -q"}}, t, env=env)
        self.assertFalse(corpus.exists())

    def test_corpus_capture_failure_never_breaks_the_hook(self):
        env = {**self.env, "SKILL_IMPROVER_JEV_CORPUS": str(Path(self._tmp.name) / "missing" / "c.jsonl")}
        t = FakeTransport(0.1)
        self.run_hook("PostToolUseFailure", fail_payload(), t, env=env)
        self.assertEqual(len(t.bodies), 1)

    def test_concurrent_writers_never_leave_invalid_json(self):
        path = self.state_dir / "race.json"
        self.state_dir.mkdir(parents=True)

        def writer(n):
            for i in range(100):
                D.save_state(path, {**D.new_state(), "nudges": n * 1000 + i})

        threads = [threading.Thread(target=writer, args=(n,)) for n in (1, 2)]
        [x.start() for x in threads]
        [x.join() for x in threads]
        self.assertIn("nudges", json.loads(path.read_text()))


class _Handler(http.server.BaseHTTPRequestHandler):
    status, payload, delay, seen, location, gets, drip = 200, {}, 0.0, [], None, [], 0.0

    def do_GET(self):
        type(self).gets.append(self.path)
        self.send_response(204)
        self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append((self.path, self.headers.get("Authorization"), self.headers.get("Content-Type"), body))
        time.sleep(type(self).delay)
        raw = json.dumps(type(self).payload).encode()
        self.send_response(type(self).status)
        if type(self).location:
            self.send_header("Location", type(self).location)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if type(self).drip:
            try:
                for byte in raw:
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(type(self).drip)
            except OSError:
                pass
            return
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


class WireTests(unittest.TestCase):
    """call_jev against a real local socket: the request shape and every error class."""

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:%d/api/v1/systemone" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Handler.status, _Handler.payload, _Handler.delay, _Handler.seen, _Handler.gets = (
            200, {"answers": {"worthy": {"type": "noul", "noul": 0.73}}}, 0.0, [], [])
        patcher = mock.patch.dict(D.PROVIDERS, {"openrouter": (self.url, "jev-1.13", "OPENROUTER_API_KEY")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, **kw):
        return D.call_jev("openrouter", KEY, D.build_body("jev-1.13", [{"k": "ok", "key": "x"}], "fail"), **kw)

    def test_request_shape_and_score(self):
        self.assertAlmostEqual(self.call(), 0.73)
        path, auth, ctype, body = _Handler.seen[0]
        self.assertEqual((path, auth, ctype), ("/api/v1/systemone", "Bearer " + KEY, "application/json"))
        self.assertEqual(body["model"], "jev-1.13")
        self.assertEqual(list(body["questions"]), ["worthy"])

    def test_error_classes(self):
        for status, kind in ((401, "auth"), (402, "credit"), (429, "transient"), (529, "transient"), (500, "transient")):
            with self.subTest(status=status):
                _Handler.status = status
                with self.assertRaises(D.JevError) as cm:
                    self.call()
                self.assertEqual(cm.exception.kind, kind)
                self.assertNotIn(KEY, str(cm.exception))

    def test_malformed_responses(self):
        for payload in ({}, {"answers": {}}, {"answers": {"worthy": {"noul": "high"}}}, {"answers": {"worthy": {"noul": 7}}}, [1]):
            with self.subTest(payload=payload):
                _Handler.payload = payload
                with self.assertRaises(D.JevError) as cm:
                    self.call()
                self.assertEqual(cm.exception.kind, "malformed")

    def test_redirects_are_never_followed_so_the_key_cannot_travel(self):
        _Handler.status, _Handler.location = 302, "/elsewhere"
        self.addCleanup(setattr, _Handler, "location", None)
        with self.assertRaises(D.JevError) as cm:
            self.call()
        self.assertEqual(cm.exception.kind, "transient")
        self.assertEqual(_Handler.gets, [])

    def test_unclassified_transport_errors_are_mapped_not_leaked(self):
        def incomplete(request, timeout):
            raise http.client.IncompleteRead(b"x")

        def bad_header(request, timeout):
            raise UnicodeEncodeError("latin-1", "\u2026", 0, 1, "bad key")

        for opener, kind in ((incomplete, "transient"), (bad_header, "auth")):
            with self.subTest(kind=kind):
                with self.assertRaises(D.JevError) as cm:
                    self.call(opener=opener)
                self.assertEqual(cm.exception.kind, kind)

    def test_a_real_response_that_keeps_making_progress_still_stops_at_the_overall_deadline(self):
        _Handler.drip = 0.15
        self.addCleanup(setattr, _Handler, "drip", 0.0)
        started = time.monotonic()
        with self.assertRaises(D.JevError) as cm:
            self.call(timeout=0.4)
        self.assertEqual(cm.exception.kind, "transient")
        self.assertLess(time.monotonic() - started, 1.0)

    def test_a_response_that_trickles_past_the_deadline_is_transient_not_a_long_hold(self):
        class Trickle:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, size=-1):
                time.sleep(0.05)
                return b"x"

        started = time.monotonic()
        with self.assertRaises(D.JevError) as cm:
            self.call(opener=lambda request, timeout: Trickle(), timeout=0.2)
        self.assertEqual(cm.exception.kind, "transient")
        self.assertLess(time.monotonic() - started, 1.5)

    def test_timeout_and_unreachable_are_transient(self):
        _Handler.delay = 0.5
        with self.assertRaises(D.JevError) as cm:
            self.call(timeout=0.1)
        self.assertEqual(cm.exception.kind, "transient")
        with mock.patch.dict(D.PROVIDERS, {"openrouter": ("http://127.0.0.1:1/x", "m", "OPENROUTER_API_KEY")}):
            with self.assertRaises(D.JevError) as cm:
                self.call(timeout=0.5)
        self.assertEqual(cm.exception.kind, "transient")


class MainTests(unittest.TestCase):
    """The script as Claude Code runs it: stdin JSON in, stdout JSON or nothing, exit 0."""

    def run_main(self, stdin, argv=("lesson_detect.py", "openrouter"), env=None):
        import io, contextlib
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin)), mock.patch("sys.argv", list(argv)), \
                mock.patch.dict(os.environ, env or {}, clear=False), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = D.main()
        return rc, out.getvalue(), err.getvalue()

    def test_garbage_stdin_unknown_provider_and_missing_args_exit_zero_silently(self):
        for stdin, argv in (("not json", None), ("", None), ("[]", None), ("{}", ("x.py",)), ("{}", ("x.py", "nope"))):
            rc, out, err = self.run_main(stdin, argv or ("x.py", "openrouter"))
            self.assertEqual((rc, out), (0, ""))

    def test_any_internal_error_exits_zero_silently(self):
        with mock.patch.object(D, "run", side_effect=RuntimeError("boom " + KEY)):
            rc, out, err = self.run_main(json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "x" * 30}))
        self.assertEqual((rc, out), (0, ""))
        self.assertNotIn(KEY, err)

    def test_emits_hook_json_on_a_nudge(self):
        nudge = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "hi"}}
        with mock.patch.object(D, "run", return_value=nudge):
            rc, out, _ = self.run_main(json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "x" * 30}))
        self.assertEqual((rc, json.loads(out)), (0, nudge))


if __name__ == "__main__":
    unittest.main()
