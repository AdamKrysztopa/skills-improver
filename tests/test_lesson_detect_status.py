"""`lesson_detect.py --status`: says whether detection is configured, running and succeeding."""

from __future__ import annotations

import hermetic  # noqa: F401
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

HOOK = (Path(__file__).resolve().parent.parent / "plugins" / "skill-improver" / "skills"
        / "skill-improver" / "assets" / "lessons-loop" / "hooks" / "lesson_detect.py")
_spec = importlib.util.spec_from_file_location("lesson_detect", HOOK)
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)
KEY = "sk-or-v1-" + "cd34" * 16
NOW = time.time()
NO_HOME = Path("/nonexistent/.claude/settings.json")


def register(root: Path, provider: str, events=None, *, env=None) -> None:
    """Write .claude/settings.local.json the way the installer does."""
    hooks = {}
    for event, matcher in D.EVENTS:
        if events is None or event in events:
            group = {"hooks": [{"type": "command", "timeout": 5,
                                "command": f'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/lesson_detect.py" {provider} || true'}]}
            hooks[event] = [{"matcher": matcher, **group} if matcher else group]
    path = root / ".claude" / "settings.local.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"hooks": hooks, **({"env": env} if env else {})}))


class _Busy:
    def __enter__(self):
        return False

    def __exit__(self, *exc):
        return False


class Status(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.state.chmod(0o700)
        register(self.root, "openrouter")

    def status(self, provider="openrouter", env=None, probe=False, **kw):
        return D.status(provider, env={"OPENROUTER_API_KEY": KEY} if env is None else env, project_dir=self.root,
                        state_dir=self.state, now=NOW, probe=probe, user_settings=NO_HOME, **kw)

    def write(self, *, calls=0, nudges=0, sessions=1, age=60, **fields):
        doc = {**D.new_state(), "call_ts": [NOW - age] * calls, **fields}
        for i in range(sessions):
            session = D.new_session(NOW - age)
            session["nudge_ts"] = [NOW - age] * (nudges if i == 0 else 0)
            doc["sessions"][f"claude:s{i}"] = session
        D.save_state(self.state / D.STATE_FILE, doc)

    def test_probing_another_provider_sends_that_providers_own_model(self):
        (self.state / "config.json").write_text(json.dumps(
            {"v": 1, "provider": "openrouter", "model": "typesafe/jev-1.13", "threshold": 0.9}))
        (self.state / "config.json").chmod(0o600)
        sent = []

        def transport(provider, key, body, plan=None):
            sent.append((provider, plan.model))
            return 0.1
        transport.wire_aware = True

        rc, text = self.status("openai", env={"OPENAI_API_KEY": "sk-proj-" + "cc33" * 16}, probe=True, transport=transport)
        self.assertIn("model gpt-6-luna", text)
        self.assertNotIn("typesafe/jev-1.13", text)
        self.assertEqual([m for _, m in sent if m], ["gpt-6-luna"])

    def test_no_key_is_a_problem(self):
        self.write(calls=1, last={"t": int(NOW) - 60, "outcome": "negative"})
        rc, text = self.status(env={})
        self.assertEqual(rc, 1)
        self.assertIn("no OPENROUTER_API_KEY", text)

    def test_recent_success_is_healthy_and_counts_are_shown(self):
        self.write(calls=4, nudges=1, last={"t": int(NOW) - 60, "outcome": "negative"})
        rc, text = self.status()
        self.assertEqual(rc, 0, text)
        self.assertIn("4 call(s)", text)
        self.assertIn("1 nudge(s)", text)
        self.assertNotIn(KEY, text)

    @staticmethod
    def block(kind="auth", *, key=None, since=None, retry=3600, ident="b1"):
        fp = D.key_fingerprint(KEY) if key is None else key
        return {f"openrouter:{fp}": {"id": ident, "gen": 1, "kind": kind, "since": since or NOW - 60, "provider": "openrouter",
                                     "key_fp": fp, "retry_at": NOW + retry}}

    def test_a_block_on_this_key_is_a_problem_and_names_the_retry(self):
        self.write(calls=1, blocked=self.block("credit"), last={"t": int(NOW) - 60, "outcome": "error:credit"})
        rc, text = self.status()
        self.assertEqual(rc, 1)
        self.assertIn("error:credit", text)
        self.assertIn("paused by a credit error from openrouter", text)
        self.assertIn("retries at", text)

    def test_an_expired_block_is_not_reported_as_active(self):
        self.write(calls=1, blocked=self.block(since=NOW - 90000, retry=-60),
                   last={"t": int(NOW) - 60, "outcome": "negative"})
        rc, text = self.status()
        self.assertEqual(rc, 0, text)
        self.assertNotIn("paused by", text)

    def test_a_block_on_another_key_does_not_apply_here(self):
        self.write(calls=1, blocked=self.block(key="old-key-fp"), last={"t": int(NOW) - 60, "outcome": "negative"})
        rc, text = self.status()
        self.assertEqual(rc, 0, text)
        self.assertIn("recorded for a different openrouter key", text)
        self.assertNotIn("paused by", text)

    def test_an_exhausted_budget_names_the_next_slot(self):
        self.write(calls=D.MAX_CALLS, last={"t": int(NOW) - 60, "outcome": "negative"})
        rc, text = self.status()
        self.assertEqual(rc, 1)
        self.assertIn(f"all {D.MAX_CALLS} calls used; next slot", text)

    def test_caps_come_from_the_project_config(self):
        config = self.state / D.CONFIG_FILE
        config.write_text(json.dumps({"max_calls": 5, "max_nudges": 1}))
        config.chmod(0o600)
        self.write(calls=5, last={"t": int(NOW) - 60, "outcome": "negative"})
        rc, text = self.status()
        self.assertEqual(rc, 1)
        self.assertIn("all 5 calls used", text)

    def test_sessions_older_than_a_day_do_not_count_as_running(self):
        self.write(calls=1, age=D.BUDGET_S + 60, last={"t": int(NOW) - 60, "outcome": "negative"})
        rc, text = self.status()
        self.assertEqual(rc, 1)
        self.assertIn("no detector hook has run here", text)

    def test_a_state_document_of_another_version_is_reported(self):
        state = self.state / D.STATE_FILE
        state.write_text(json.dumps({"v": 2, "calls": 1}))
        state.chmod(0o600)
        rc, text = self.status()
        self.assertEqual(rc, 1)
        self.assertIn("written by another version", text)

    def test_an_untrusted_state_document_is_reported_and_never_read_through_a_symlink(self):
        state = self.state / D.STATE_FILE
        elsewhere = self.state / "elsewhere"
        elsewhere.write_text(json.dumps(D.new_state()))
        elsewhere.chmod(0o600)
        state.symlink_to(elsewhere)
        rc, text = self.status()
        self.assertEqual(rc, 1)
        self.assertIn("state: ", text)
        self.assertIn("spends nothing", text)

    def test_the_report_says_what_codex_can_and_cannot_score(self):
        self.write(calls=1, last={"t": int(NOW) - 60, "outcome": "negative"}, skips={"codex_no_exit_status": 7})
        rc, text = self.status()
        self.assertIn("Codex 0.172.0 passes raw command output without an exit status", text)
        self.assertIn("codex_no_exit_status 7", text)

    def test_a_successful_probe_lifts_a_block_on_that_key_and_the_report_is_clean(self):
        self.write(calls=1, blocked=self.block(), last={"t": int(NOW) - 60, "outcome": "error:auth"})
        rc, text = self.status(probe=True, transport=lambda *a: 0.1)
        self.assertEqual(rc, 0, text)
        self.assertIn("probe: ok", text)
        self.assertNotIn("paused by", text)
        self.assertNotIn("error:auth", text)
        self.assertEqual(D.load_state(self.state / D.STATE_FILE, now=NOW)["blocked"], {})

    def test_a_probe_with_a_replacement_key_reports_clean_and_leaves_the_other_keys_block(self):
        self.write(calls=1, blocked=self.block(key="old-key-fp"), last={"t": int(NOW) - 60, "outcome": "negative"})
        rc, text = self.status(probe=True, transport=lambda *a: 0.1)
        self.assertEqual(rc, 0, text)
        self.assertIn("openrouter:old-key-fp", D.load_state(self.state / D.STATE_FILE, now=NOW)["blocked"])

    def test_a_probe_is_a_counted_call_that_respects_the_rolling_cap(self):
        self.write(calls=D.MAX_CALLS - 1, last={"t": int(NOW) - 60, "outcome": "negative"})
        sent = []
        self.status(probe=True, transport=lambda *a: sent.append(1) or 0.1)
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(D.load_state(self.state / D.STATE_FILE, now=NOW)["call_ts"]), D.MAX_CALLS)
        rc, text = self.status(probe=True, transport=lambda *a: sent.append(1) or 0.1)
        self.assertEqual(len(sent), 1, "the 31st call in a rolling day is not sent")
        self.assertEqual(rc, 1)
        self.assertIn(f"probe: not sent, all {D.MAX_CALLS} calls of the last 24h are used", text)

    def test_a_probe_does_not_send_on_untrusted_state(self):
        sent = []
        state = self.state / D.STATE_FILE
        state.write_text("{broken")
        state.chmod(0o600)
        rc, text = self.status(probe=True, transport=lambda *a: sent.append(1) or 0.1)
        self.assertEqual((rc, sent), (1, []))
        self.assertIn("probe: not sent", text)

    def test_a_successful_probe_ends_a_pause_so_the_report_is_clean_and_hooks_may_call(self):
        self.write(calls=3, paused_until=NOW + 1500, paused_id="p1", last={"t": int(NOW) - 60, "outcome": "error:transient"})
        rc, text = self.status(probe=True, transport=lambda *a: 0.1)
        self.assertEqual(rc, 0, text)
        self.assertNotIn("paused after", text)
        self.assertEqual(D.load_state(self.state / D.STATE_FILE, now=NOW)["paused_until"], 0)

    def test_a_probe_is_not_sent_while_the_state_lock_is_held_elsewhere(self):
        self.write(calls=1, last={"t": int(NOW) - 60, "outcome": "negative"})
        sent = []
        with mock.patch.object(D, "LOCK_TIMEOUT_S", 0.05):
            with D.locked(self.state / D.STATE_FILE):
                original = D.locked
                with mock.patch.object(D, "locked", lambda path, timeout=0.05: original(path, timeout=0.05)):
                    rc, text = self.status(probe=True, transport=lambda *a: sent.append(1) or 0.1)
        self.assertEqual((rc, sent), (1, []))
        self.assertIn("state lock is held elsewhere", text)

    def test_a_state_path_swapped_for_a_fifo_is_reported_without_hanging(self):
        os.mkfifo(self.state / D.STATE_FILE, 0o600)
        started = time.monotonic()
        rc, text = self.status()
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(rc, 1)
        self.assertIn("state: ", text)

    def test_a_loose_state_directory_is_reported_by_offline_status(self):
        self.write(calls=1, last={"t": int(NOW) - 60, "outcome": "negative"})
        self.state.chmod(0o755)
        rc, text = self.status()
        self.assertEqual(rc, 1)
        self.assertIn("not a private directory", text)

    def test_a_probe_whose_result_cannot_be_recorded_is_not_reported_ok(self):
        self.write(calls=1, paused_until=NOW + 1500, paused_id="p1", last={"t": int(NOW) - 60, "outcome": "negative"})
        real = D.locked
        entered = []

        def second_lock_busy(path, timeout=D.LOCK_TIMEOUT_S):
            entered.append(1)
            if len(entered) == 2:
                return _Busy()
            return real(path, timeout=timeout)

        with mock.patch.object(D, "locked", second_lock_busy):
            rc, text = self.status(probe=True, transport=lambda *a: 0.1)
        self.assertEqual(rc, 1)
        self.assertIn("probe: sent, but its result could not be recorded", text)
        self.assertNotIn("probe: ok", text)
        after = D.load_state(self.state / D.STATE_FILE, now=NOW)
        self.assertEqual(len(after["pending"]), 1)
        self.assertGreater(after["paused_until"], NOW)

    def test_a_probe_whose_write_fails_after_the_request_is_not_reported_ok(self):
        self.write(calls=1, last={"t": int(NOW) - 60, "outcome": "negative"})
        real, writes = D.save_state, []

        def second_write_fails(path, doc):
            writes.append(1)
            if len(writes) == 2:
                raise OSError("disk full")
            return real(path, doc)

        with mock.patch.object(D, "save_state", second_write_fails):
            rc, text = self.status(probe=True, transport=lambda *a: 0.1)
        self.assertEqual(rc, 1)
        self.assertIn("could not be recorded", text)

    def test_a_probe_that_loses_its_reservation_is_not_reported_ok(self):
        self.write(calls=1, last={"t": int(NOW) - 60, "outcome": "negative"})

        def reaped_meanwhile(*args):
            doc = D.load_state(self.state / D.STATE_FILE, now=NOW)
            doc["pending"] = []
            D.save_state(self.state / D.STATE_FILE, doc)
            return 0.1

        rc, text = self.status(probe=True, transport=reaped_meanwhile)
        self.assertEqual(rc, 1)
        self.assertIn("could not be recorded", text)

    def test_a_failing_probe_records_a_block_for_the_key_it_used(self):
        self.write(calls=1, last={"t": int(NOW) - 60, "outcome": "negative"})

        def credit(*a):
            raise D.JevError("credit")

        rc, text = self.status(probe=True, transport=credit)
        self.assertEqual(rc, 1)
        self.assertIn("probe: credit", text)
        blocks = D.load_state(self.state / D.STATE_FILE, now=NOW)["blocked"]
        self.assertEqual(blocks[f"openrouter:{D.key_fingerprint(KEY)}"]["kind"], "credit")

    def test_probe_failure_is_reported(self):
        def boom(*a, **k):
            raise D.JevError("auth")
        rc, text = self.status(probe=True, transport=boom)
        self.assertEqual(rc, 1)
        self.assertIn("probe: auth", text)

    def test_a_successful_probe_does_not_certify_an_unwired_project(self):
        (self.root / ".claude" / "settings.local.json").unlink()
        rc, text = D.status(None, env={"OPENROUTER_API_KEY": KEY}, project_dir=self.root, state_dir=self.state,
                            now=NOW, probe=True, transport=lambda *a: 0.1, user_settings=NO_HOME)
        self.assertEqual(rc, 1)
        self.assertIn("not registered", text)
        self.assertNotIn("probe: ok", text)

    def test_a_named_provider_that_is_not_registered_is_a_problem(self):
        self.write(calls=1, last={"t": int(NOW) - 60, "outcome": "negative"})
        rc, text = self.status(probe=True, transport=lambda *a: 0.1, env={"OPENROUTER_API_KEY": KEY,
                                                                           "TYPESAFE_API_KEY": KEY},
                               provider="typesafe")
        self.assertEqual(rc, 1)
        self.assertIn("not registered for typesafe", text)

    def test_a_partial_registration_is_a_problem(self):
        register(self.root, "openrouter", events={"PostToolUse"})
        self.write(calls=1, last={"t": int(NOW) - 60, "outcome": "negative"})
        rc, text = self.status()
        self.assertEqual(rc, 1)
        self.assertIn("without PostToolUseFailure, UserPromptSubmit", text)

    def test_no_hook_run_yet_is_reported_as_not_running(self):
        rc, text = self.status(probe=True, transport=lambda *a: 0.1)
        self.assertEqual(rc, 1)
        self.assertIn("no detector hook has run here", text)

    def test_the_registered_provider_and_its_settings_key_are_used_when_none_is_named(self):
        register(self.root, "typesafe", env={"TYPESAFE_API_KEY": KEY})
        self.write(calls=1, last={"t": int(NOW) - 60, "outcome": "negative"})
        seen = []
        rc, text = self.status(provider=None, env={"OPENROUTER_API_KEY": "sk-other"}, probe=True,
                               transport=lambda provider, key, body: seen.append((provider, key)) or 0.1)
        self.assertEqual(rc, 0, text)
        self.assertEqual(seen, [("typesafe", KEY)])
        self.assertIn("hooks: registered for typesafe", text)


class StatusCli(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.state.chmod(0o700)
        register(self.root, "openrouter")
        D.save_state(self.state / D.STATE_FILE, {**D.new_state(), "call_ts": [time.time()],
                                                 "sessions": {"claude:a": D.new_session(time.time())}})

    def run_main(self, *args):
        err, out = io.StringIO(), io.StringIO()
        env = {"CLAUDE_PROJECT_DIR": str(self.root), "OPENROUTER_API_KEY": KEY, "HOME": str(self.root / "home")}
        asked = []
        with mock.patch.object(D.sys, "argv", ["lesson_detect.py", *args]), \
                mock.patch.dict(os.environ, env), \
                mock.patch.object(D, "_codex_hooks_list", lambda cwd: asked.append(cwd) or []), \
                mock.patch.object(D, "default_state_dir", return_value=self.state), \
                mock.patch.object(D, "USER_SETTINGS", NO_HOME), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            rc = D.main()
        return rc, out.getvalue(), err.getvalue()

    def test_an_internal_failure_is_loud_names_only_its_type_and_never_leaks(self):
        with mock.patch.object(D, "status_report", side_effect=TypeError("boom " + KEY)):
            rc, out, err = self.run_main("--status")
        self.assertEqual(rc, 1)
        self.assertIn("status: internal error (TypeError)", err)
        self.assertNotIn(KEY, out + err)

    def test_an_unknown_argument_is_rejected(self):
        rc, out, err = self.run_main("--status", "--probee")
        self.assertEqual(rc, 1)
        self.assertIn("status: unknown argument --probee", err)
        self.assertEqual(out, "")

    def test_json_output_is_one_object_without_any_key_or_fingerprint(self):
        rc, out, _ = self.run_main("--status", "openrouter", "--json")
        report = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertEqual(report["provider"]["model"], "jev-1.13")
        self.assertTrue(report["provider"]["calibrated"])
        self.assertEqual(sorted(report["runtimes"]), ["antigravity", "claude", "codex"])
        self.assertNotIn(KEY, out)
        self.assertNotIn(D.key_fingerprint(KEY), out)
        self.assertNotIn("text", report)

    def test_a_clean_run_prints_the_report(self):
        rc, out, _ = self.run_main("--status", "openrouter")
        self.assertEqual(rc, 0)
        self.assertIn("key: found for openrouter", out)


class Engine(unittest.TestCase):
    def test_the_status_says_which_engine_codex_and_antigravity_run_and_that_local_edits_are_claude_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            engine = tmp / "lib" / D.R.ENGINE_VERSION
            report = D.status_report(None, env={}, project_dir=tmp, state_dir=tmp / "state", now=NOW, probe=False,
                                     user_settings=NO_HOME, codex_home=tmp / "codex", gemini_dir=tmp / "gemini",
                                     which=lambda name: None, engine_dir=engine)
            self.assertIn(f"engine: Codex and Antigravity run the shipped engine v{D.R.ENGINE_VERSION}", report["text"])
            self.assertIn("local edits to .claude/hooks apply to Claude Code only", report["text"])
            self.assertFalse(report["engine"]["installed"])
            engine.mkdir(parents=True)
            (engine / "lesson_detect.py").write_text("")
            again = D.status_report(None, env={}, project_dir=tmp, state_dir=tmp / "state", now=NOW, probe=False,
                                    user_settings=NO_HOME, codex_home=tmp / "codex", gemini_dir=tmp / "gemini",
                                    which=lambda name: None, engine_dir=engine)
            self.assertTrue(again["engine"]["installed"])
            self.assertIn("installed)", again["text"])

    def test_settings_env_and_the_default_profile_follow_claude_config_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile"
            profile.mkdir()
            (profile / "settings.json").write_text(json.dumps({"env": {"OPENAI_API_KEY": "from-the-profile"}}))
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(profile)}):
                self.assertEqual(D.claude_config_dir(), profile)
                self.assertEqual(D.settings_env(Path(tmp) / "project")["OPENAI_API_KEY"], "from-the-profile")
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "not/absolute"}):
                self.assertEqual(D.claude_config_dir(), Path.home() / ".claude")


if __name__ == "__main__":
    unittest.main()
