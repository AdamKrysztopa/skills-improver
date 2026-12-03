"""Parallel hook invocations must not lose events or overspend the call/nudge budget."""

from __future__ import annotations

import hermetic  # noqa: F401
import errno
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

ENV = {"OPENROUTER_API_KEY": "sk-or-v1-" + "cd34" * 16}


def bash_ok(i: int) -> dict:
    return {"hook_event_name": "PostToolUse", "session_id": "s1", "tool_name": "Bash",
            "tool_input": {"command": f"echo step-{i}"}, "tool_response": {}}


def bash_fail(i: int) -> dict:
    return {"hook_event_name": "PostToolUseFailure", "session_id": "s1", "tool_name": "Bash",
            "tool_input": {"command": f"pytest tests/test_{i}.py"}, "error": f"AssertionError in case {i}"}


class Concurrency(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.now = time.time()
        real = D.load_state

        def slow_load(path, *, now):
            data = real(path, now=now)
            time.sleep(0.05)
            return data

        p = mock.patch.object(D, "load_state", slow_load)
        p.start()
        self.addCleanup(p.stop)
        # The slowed loads can outlast the real 1 s lock timeout on a loaded CI runner, dropping a call.
        real_locked = D.locked
        lk = mock.patch.object(D, "locked", lambda path, timeout=10.0: real_locked(path, timeout=timeout))
        lk.start()
        self.addCleanup(lk.stop)

    def fire(self, payloads, transport=None):
        outs = [None] * len(payloads)

        def one(i, payload):
            outs[i] = D.run(payload["hook_event_name"], payload, "openrouter", env=ENV,
                            project_dir=self.root, state_dir=self.state, now=self.now,
                            transport=transport or (lambda *a: 0.0))

        threads = [threading.Thread(target=one, args=(i, p)) for i, p in enumerate(payloads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return outs

    def test_parallel_events_are_all_kept(self):
        self.fire([bash_ok(i) for i in range(6)])
        self.assertEqual(len(_only_session(self.state, self.now)["window"]), 6)

    def test_parallel_failures_nudge_once_and_count_every_call(self):
        calls = []

        def transport(*args):
            calls.append(1)
            time.sleep(0.05)
            return 0.95

        outs = self.fire([bash_fail(i) for i in range(4)], transport)
        doc = _load(self.state, self.now)
        self.assertEqual(sum(o is not None for o in outs), 1, "cooldown must hold across parallel hooks")
        self.assertEqual(len(_only_session(self.state, self.now)["nudge_ts"]), 1)
        self.assertEqual(len(doc["call_ts"]), len(calls))

    def test_without_fcntl_the_hook_cannot_lock_so_it_neither_records_nor_spends(self):
        calls = []
        with mock.patch.object(D, "fcntl", None):
            outs = self.fire([bash_fail(0)], lambda *a: calls.append(1) or 0.9)
        self.assertEqual((outs, calls), ([None], []))
        self.assertFalse((self.state / D.STATE_FILE).exists())

    def test_in_flight_calls_are_not_errors(self):
        calls = []

        def transport(*args):
            calls.append(1)
            time.sleep(0.3)
            return 0.1

        self.fire([bash_fail(i) for i in range(4)], transport)
        doc = _load(self.state, self.now)
        self.assertEqual(len(calls), 4)
        self.assertEqual(doc["paused_until"], 0)
        self.assertEqual(doc["pending"], [])

    def test_stale_reservations_become_errors_one_each_even_with_equal_timestamps(self):
        doc, session = D.new_state(), D.new_session(self.now)
        doc["pending"] = [{"id": "a", "t": self.now - D.STALE_S}, {"id": "b", "t": self.now - D.STALE_S},
                          {"id": "c", "t": self.now - 1}]
        ev = {"k": "fail", "key": "Bash", "err": "x"}
        D._reserve(doc, session, ev, "openrouter", "fp", D.load_limits(self.state), self.now)
        self.assertEqual(doc["errs"], 2)
        self.assertEqual([p["t"] for p in doc["pending"][:1]], [self.now - 1])
        self.assertEqual(len(doc["pending"]), 2)

    def test_settling_one_of_two_equal_time_reservations_leaves_the_other(self):
        doc, session = D.new_state(), D.new_session(self.now)
        limits = D.load_limits(self.state)
        ev = {"k": "fail", "key": "Bash", "err": "x"}
        first, _ = D._reserve(doc, session, ev, "openrouter", "fp", limits, self.now)
        second, _ = D._reserve(doc, {**D.new_session(self.now)}, {**ev, "err": "y"}, "openrouter", "fp", limits, self.now)
        D._settle(doc, session, first, ev, provider="openrouter", key_fp="fp",
                  runtime="claude", name="p", score=0.1, exc=None, now=self.now, limits=limits)
        self.assertEqual([p["id"] for p in doc["pending"]], [second])

    def test_a_settlement_for_a_reaped_reservation_is_ignored(self):
        doc, session = D.new_state(), D.new_session(self.now)
        limits = D.load_limits(self.state)
        ev = {"k": "fail", "key": "Bash", "err": "x"}
        reservation, _ = D._reserve(doc, session, ev, "openrouter", "fp", limits, self.now)
        D._reap(doc, self.now + D.STALE_S)
        self.assertEqual((doc["pending"], doc["errs"]), ([], 1))
        made = D._settle(doc, session, reservation, ev, provider="openrouter", key_fp="fp", runtime="claude",
                         name="p", score=None, exc=D.JevError("transient"), now=self.now + 30, limits=limits)
        self.assertEqual((made, doc["errs"], doc["last"]), ([], 1, None), "one killed hook is one error, not two")
        late = D._settle(doc, session, reservation, ev, provider="openrouter", key_fp="fp", runtime="claude",
                         name="p", score=0.99, exc=None, now=self.now + 31, limits=limits)
        self.assertEqual((late, session["nudge_ts"]), ([], []))

    def test_a_held_lock_excludes_and_times_out_without_spending(self):
        target = self.state / D.STATE_FILE
        with D.locked(target) as first:
            self.assertTrue(first)
            with D.locked(target, timeout=0.05) as second:
                self.assertFalse(second)

    def test_a_lock_file_that_others_can_write_is_refused(self):
        self.state.mkdir(parents=True)
        lock = self.state / "jev-state.lock"
        lock.write_text("")
        lock.chmod(0o666)
        with D.locked(self.state / D.STATE_FILE) as ok:
            self.assertFalse(ok)
        lock.chmod(0o600)
        with D.locked(self.state / D.STATE_FILE) as ok:
            self.assertTrue(ok)

    def test_a_filesystem_without_flock_fails_closed(self):
        calls = []
        with mock.patch.object(D.fcntl, "flock", side_effect=OSError(errno.ENOLCK, "no locks")):
            outs = self.fire([bash_fail(0)], lambda *a: calls.append(1) or 0.9)
        self.assertEqual((outs, calls), ([None], []))

    def test_stray_temp_files_are_swept_after_an_hour(self):
        self.state.mkdir(parents=True)
        stray = self.state / "jev-state.json.1.2.tmp"
        stray.write_text("{}")
        old = self.now - 7200
        os.utime(stray, (old, old))
        D._sweep(self.state, self.now)
        self.assertFalse(stray.exists())

    def test_parallel_auth_failures_warn_once(self):
        def transport(*args):
            time.sleep(0.2)
            raise D.JevError("auth")

        outs = self.fire([bash_fail(i) for i in range(2)], transport)
        self.assertEqual(sum(o is not None for o in outs), 1)


def _load(state: Path, now: float) -> dict:
    return D.load_state(state / D.STATE_FILE, now=now)


def _only_session(state: Path, now: float) -> dict:
    sessions = _load(state, now)["sessions"]
    assert len(sessions) == 1, sessions
    return next(iter(sessions.values()))


if __name__ == "__main__":
    unittest.main()
