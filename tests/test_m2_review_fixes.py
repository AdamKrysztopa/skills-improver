"""Regression tests for the Lessons Loop 1.6 M2 review: credential scrubbing, header-unsafe keys, status for
every runtime, error bodies inside the deadline, vendor billing codes, the Codex trust query, reply opt-out,
and the budget and delivery edges of the notice machinery. Nothing here touches the network."""

from __future__ import annotations

import hermetic  # noqa: F401
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import traceback
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import test_lessons_budget as B
import test_lesson_providers as LP
import test_seed_jev as SJ
from lessons_env import isolate

D, P, S = LP.D, LP.P, SJ.S
Scores = B.Scores
KEYS, T0, HOUR, DAY = LP.KEYS, LP.T0, B.HOUR, B.DAY
ORIGINAL_PATH = os.environ["PATH"]
GEMINI_PUNCTUATED = "AIzaSy-abc_def-ghi_jkl-mno_pqr-stu_vwx"


def trace(exc):
    return "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))


class Scrubbing(LP.Harness):
    def sent(self, recorder):
        return json.dumps([call[2] for call in recorder.calls])

    def test_a_key_of_another_provider_is_in_no_stored_window_and_in_no_request(self):
        self.config(include_reply=True)
        (self.project / ".env").write_text("GEMINI_API_KEY=" + GEMINI_PUNCTUATED + "\n")
        env = {"OPENROUTER_API_KEY": KEYS["openrouter"]}
        recorder = LP.Recorder()
        stop = {"session_id": "s", "hook_event_name": "Stop", "last_assistant_message": "the key is " + GEMINI_PUNCTUATED}
        self.run_hook(None, stop, recorder, at=0, env=env)
        first = (self.state / D.STATE_FILE).read_text()
        self.assertIn("the key is", first, "the Stop reply was stored")
        self.assertNotIn(GEMINI_PUNCTUATED, first, "the first Stop write is already scrubbed")
        padded = "word " * 57 + GEMINI_PUNCTUATED
        self.run_hook("UserPromptSubmit", {"session_id": "s", "prompt": padded}, recorder, at=1, env=env)
        self.run_hook("PostToolUseFailure", LP.FAIL, recorder, at=2000, env=env)
        stored = (self.state / D.STATE_FILE).read_text()
        for blob in (self.sent(recorder), stored):
            self.assertNotIn(GEMINI_PUNCTUATED, blob)
            self.assertNotIn(GEMINI_PUNCTUATED[:10], blob, "not even the head of a key cut by truncation")
        self.assertTrue(recorder.calls)

    def test_a_window_stored_before_the_key_was_known_is_scrubbed_before_it_is_sent(self):
        recorder = LP.Recorder()
        self.run_hook("UserPromptSubmit", {"session_id": "s", "prompt": "please use " + GEMINI_PUNCTUATED + " now"},
                      recorder, at=0, env={"OPENROUTER_API_KEY": KEYS["openrouter"]})
        env = {"OPENROUTER_API_KEY": KEYS["openrouter"], "GEMINI_API_KEY": GEMINI_PUNCTUATED}
        recorder = LP.Recorder()
        self.run_hook("PostToolUseFailure", LP.FAIL, recorder, at=2000, env=env)
        self.assertNotIn(GEMINI_PUNCTUATED, self.sent(recorder))
        self.assertNotIn(GEMINI_PUNCTUATED, (self.state / D.STATE_FILE).read_text())


class UnsafeKeys(unittest.TestCase):
    def test_a_key_with_a_line_break_is_an_auth_error_before_any_request_and_never_in_a_message(self):
        for provider in P.REGISTRY:
            for tail in ("\n", "\r\n", " x", "\x00"):
                key = KEYS[provider] + tail
                opener = LP.Capture(LP.NOUL)
                plan = D.resolve_plan(provider)
                with self.subTest(provider=provider, tail=tail), self.assertRaises(D.JevError) as caught:
                    D.call_jev(provider, key, D.plan_body(plan, LP.WINDOW, "fail"), opener=opener, plan=plan)
                self.assertEqual(caught.exception.kind, "auth")
                self.assertEqual(opener.requests, [])
                self.assertNotIn(KEYS[provider], trace(caught.exception))

    def test_a_value_error_from_the_transport_is_an_auth_error_without_the_key_in_the_traceback(self):
        key = KEYS["openrouter"]

        def opener(request, timeout):
            raise ValueError(f"Invalid header value b'Bearer {key}'")

        plan = D.resolve_plan("openrouter")
        with self.assertRaises(D.JevError) as caught:
            D.call_jev("openrouter", key, D.plan_body(plan, LP.WINDOW, "fail"), opener=opener, plan=plan)
        self.assertEqual(caught.exception.kind, "auth")
        self.assertNotIn(key, trace(caught.exception))

    def test_any_other_transport_failure_is_transient_not_an_escaping_exception(self):
        def opener(request, timeout):
            raise RuntimeError("boom " + KEYS["openrouter"])

        plan = D.resolve_plan("openrouter")
        with self.assertRaises(D.JevError) as caught:
            D.call_jev("openrouter", KEYS["openrouter"], D.plan_body(plan, LP.WINDOW, "fail"), opener=opener, plan=plan)
        self.assertEqual(caught.exception.kind, "transient")
        self.assertNotIn(KEYS["openrouter"], trace(caught.exception))


class HookWithUnsafeKey(LP.Harness):
    def test_the_hook_records_the_auth_block_for_a_key_with_a_line_break(self):
        def transport(provider, key, body, plan=None):
            return D.call_jev(provider, key, body, plan=plan, opener=LP.Capture(LP.NOUL))

        transport.wire_aware = True
        self.run_hook("PostToolUseFailure", LP.FAIL, transport, env={"OPENROUTER_API_KEY": KEYS["openrouter"] + "\n"})
        doc = self.doc()
        self.assertEqual([b["kind"] for b in doc["blocked"].values()], ["auth"])
        self.assertEqual(doc["pending"], [])


class HookWithOddBillingBody(LP.Harness):
    def test_an_openrouter_403_with_an_array_limit_source_settles_every_reservation(self):
        body = json.dumps({"error": {"code": 403, "metadata": {"limit_source": ["openrouter_key_limit"]}}}).encode()

        def transport(provider, key, request_body, plan=None):
            return D.call_jev(provider, key, request_body, plan=plan, opener=LP.Capture(status=403, body=body))

        transport.wire_aware = True
        self.run_hook("PostToolUseFailure", LP.FAIL, transport)
        doc = self.doc()
        self.assertEqual(doc["pending"], [])
        self.assertEqual(doc["blocked"], {})
        self.assertEqual(doc["last"]["outcome"], "error:transient")


class DotenvHardening(LP.Harness):
    def test_a_fifo_named_dotenv_is_ignored_without_blocking(self):
        fifo = self.project / ".env"
        os.mkfifo(fifo)
        result = []
        worker = threading.Thread(target=lambda: result.append(P.dotenv_value(fifo, "OPENAI_API_KEY")), daemon=True)
        worker.start()
        worker.join(2)
        blocked = worker.is_alive()
        if blocked:
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            worker.join(5)
        self.assertFalse(blocked, "a FIFO must not be opened for a blocking read")
        self.assertEqual(result, [None])

    def test_a_symlink_to_a_regular_dotenv_is_read_but_one_to_a_fifo_or_an_oversized_file_is_not(self):
        line = "OPENAI_API_KEY=" + KEYS["openai"] + "\n"
        real = self.project / "real.env"
        real.write_text(line)
        env = self.project / ".env"
        env.symlink_to(real)
        self.assertEqual(P.dotenv_value(env, "OPENAI_API_KEY"), KEYS["openai"], "worktrees often link the primary's .env")
        env.unlink()
        fifo = self.project / "fifo.env"
        os.mkfifo(fifo)
        env.symlink_to(fifo)
        result = []
        worker = threading.Thread(target=lambda: result.append(P.dotenv_value(env, "OPENAI_API_KEY")), daemon=True)
        worker.start()
        worker.join(2)
        blocked = worker.is_alive()
        if blocked:
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            worker.join(5)
        self.assertFalse(blocked, "a link to a FIFO must not be opened for a blocking read")
        self.assertEqual(result, [None])
        env.unlink()
        real.write_text(line + "#" * (1 << 20))
        env.symlink_to(real)
        self.assertIsNone(P.dotenv_value(env, "OPENAI_API_KEY"))
        env.unlink()
        env.write_text(line + "#" * (1 << 20))
        self.assertIsNone(P.dotenv_value(env, "OPENAI_API_KEY"))
        env.write_text(line)
        self.assertEqual(P.dotenv_value(env, "OPENAI_API_KEY"), KEYS["openai"])

    def test_each_dotenv_is_opened_once_per_hook_run(self):
        (self.project / ".env").write_text("OPENAI_API_KEY=" + KEYS["openai"] + "\nGEMINI_API_KEY=" +
                                           GEMINI_PUNCTUATED + "\n")
        opened = []
        real_open, real_read = os.open, Path.read_text

        def spy_open(path, *args, **kwargs):
            opened.append(str(path))
            return real_open(path, *args, **kwargs)

        def spy_read(path, *args, **kwargs):
            opened.append(str(path))
            return real_read(path, *args, **kwargs)

        recorder = LP.Recorder()
        with mock.patch("os.open", spy_open), mock.patch.object(Path, "read_text", spy_read):
            self.run_hook("PostToolUseFailure", LP.FAIL, recorder, provider="openai", env={})
        dotenvs = [path for path in opened if path.endswith(".env")]
        self.assertTrue(dotenvs)
        self.assertEqual(len(dotenvs), len(set(dotenvs)), dotenvs)
        self.assertEqual(recorder.calls[0][1], KEYS["openai"])


class InstallerProbe(SJ.unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.paths = isolate(self, S)
        probe = mock.patch.object(S, "jev_probe")
        self.probe = probe.start()
        self.addCleanup(probe.stop)

    def report(self):
        lay = S.Layout(self.root, "docs", "scripts", ".claude/hooks", ".claude/skills", "tests")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": KEYS["openrouter"]}), contextlib.redirect_stdout(out):
            S.jev_report(lay, "openrouter", dry_run=False, probe=True)
        return out.getvalue()

    def test_a_refusal_from_the_probe_is_reported_not_raised(self):
        self.probe.side_effect = S.load_detector().JevError("refusal")
        self.assertIn("declined", self.report())

    def test_an_unexpected_failure_is_reported_by_type_alone_and_never_prints_the_key(self):
        self.probe.side_effect = ValueError("Invalid header value b'Bearer " + KEYS["openrouter"] + "'")
        text = self.report()
        self.assertIn("ValueError", text)
        self.assertNotIn(KEYS["openrouter"], text)


class SlowErrorBody(unittest.TestCase):
    def test_an_error_body_that_trickles_cannot_outlast_the_deadline(self):
        class Trickle(io.BytesIO):
            def read(self, size=-1):
                time.sleep(1.0)
                return b""

        def opener(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 429, "x", {}, Trickle())

        plan = D.resolve_plan("openai")
        started = time.monotonic()
        with self.assertRaises(D.JevError) as caught:
            D.call_jev("openai", KEYS["openai"], D.plan_body(plan, LP.WINDOW, "fail"), opener=opener, plan=plan,
                       timeout=0.1)
        self.assertLess(time.monotonic() - started, 0.6)
        self.assertEqual(caught.exception.kind, "transient")

    def test_the_error_response_is_closed_inside_the_worker(self):
        closed = []

        class Body(io.BytesIO):
            def close(self):
                closed.append(1)
                super().close()

        def opener(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 401, "x", {}, Body(b"nope"))

        plan = D.resolve_plan("openai")
        with self.assertRaises(D.JevError) as caught:
            D.call_jev("openai", KEYS["openai"], D.plan_body(plan, LP.WINDOW, "fail"), opener=opener, plan=plan)
        self.assertEqual((caught.exception.kind, closed), ("auth", [1]))


class Billing(unittest.TestCase):
    def classify(self, provider, status, error=None, text=None):
        body = text if text is not None else json.dumps({"error": error or {}})
        return D.resolve_plan(provider).classify(status, body.encode())

    def test_openai_billing_codes_are_credit_and_throttling_stays_transient(self):
        for code in ("credit_balance_exhausted", "organization_spend_limit_exceeded", "project_spend_limit_exceeded",
                     "api_key_spend_limit_exceeded", "organization_usage_limit_exceeded"):
            self.assertEqual(self.classify("openai", 429, {"code": code}), "credit", code)
        self.assertEqual(self.classify("openai", 429, {"code": "slow_down", "type": "rate_limit_error"}), "transient")
        self.assertEqual(self.classify("openai", 429, text="Rate limit reached for requests"), "transient")

    def test_openrouter_403_budget_blocks_are_credit_and_other_403s_are_not(self):
        for source in ("openrouter_guardrail_budget", "openrouter_workspace_budget", "openrouter_key_limit"):
            self.assertEqual(self.classify("openrouter", 403, {"code": 403, "metadata": {"limit_source": source}}),
                             "credit", source)
        self.assertEqual(self.classify("openrouter", 403, {"code": 403, "message": "Budget limit exceeded (weekly limit)."}),
                         "credit")
        self.assertEqual(self.classify("openrouter", 403, {"code": 403, "message": "input flagged"}), "transient")

    def test_openrouter_403_with_a_limit_source_of_any_other_shape_is_a_plain_error(self):
        for source in (["openrouter_key_limit"], {"a": 1}, 7, None, True):
            with self.subTest(source=source):
                self.assertEqual(self.classify("openrouter", 403, {"code": 403, "metadata": {"limit_source": source}}),
                                 "transient")
        self.assertEqual(self.classify("openrouter", 403, {"code": 403, "metadata": ["x"]}), "transient")

    def test_gemini_403_names_billing_or_the_key_and_400_safety_is_a_refusal(self):
        self.assertEqual(self.classify("gemini", 403, {"status": "PERMISSION_DENIED",
                                                       "message": "Your project has an outstanding balance"}), "credit")
        self.assertEqual(self.classify("gemini", 403, {"status": "PERMISSION_DENIED",
                                                       "message": "Method doesn't allow unregistered callers"}), "auth")
        for code in ("safety", "prohibited_content", "blocklist", "image_safety", "content_blocked"):
            self.assertEqual(self.classify("gemini", 400, {"code": code, "message": "blocked"}), "refusal", code)
        self.assertEqual(self.classify("gemini", 400, {"code": "invalid_argument", "message": "API key not valid"}), "auth")
        self.assertEqual(self.classify("gemini", 400, {"code": "invalid_argument", "message": "too long"}), "transient")


class Catalog(unittest.TestCase):
    def test_models_without_the_decisions_endpoint_and_odd_prices_are_handled(self):
        listing = {"data": [
            {"id": "a/ok", "pricing": {"prompt": "0.000001"}, "endpoints": ["/api/alpha/decisions", "/api/alpha/extractions"]},
            {"id": "b/extract-only", "pricing": {"prompt": "0.1"}, "endpoints": ["/api/alpha/extractions"]},
            {"id": "c/no-list", "pricing": {"prompt": "free"}},
            "junk",
        ]}
        rows = P.catalog(lambda url: json.dumps(listing).encode())
        self.assertEqual(rows, [("a/ok", 1e-06), ("c/no-list", None)])


class StatusRuntimes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.project = self.root / "proj"
        self.project.mkdir()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.codex, self.gemini = self.root / "codex", self.root / "gemini"
        self.codex.mkdir()
        self.gemini.mkdir()

    def report(self, provider=None, **kwargs):
        defaults = dict(env={}, project_dir=self.project, state_dir=self.state, now=T0, probe=False,
                        user_settings=Path("/nonexistent/settings.json"), codex_home=self.codex,
                        gemini_dir=self.gemini, which=lambda name: None)
        return D.status_report(provider, **{**defaults, **kwargs})

    def dispatcher(self, home, runtime):
        (home / "hooks.json").write_text(json.dumps({"hooks": {"Stop": [{"hooks": [{
            "command": f"python3 ~/.local/share/skill-improver/lessons_dispatch.py {runtime}"}]}]}}))

    def test_a_codex_only_setup_gets_its_runtime_row_trust_keys_and_budget_without_a_named_provider(self):
        self.dispatcher(self.codex, "codex")
        hooks = [{"command": "python3 x/lessons_dispatch.py codex", "trustStatus": "untrusted"}]
        report = self.report(which=lambda name: "/bin/codex" if name == "codex" else None,
                             codex_hooks=lambda cwd: hooks, env={"OPENAI_API_KEY": KEYS["openai"]})
        self.assertTrue(report["runtimes"]["codex"]["registered"])
        self.assertEqual(report["runtimes"]["codex"]["trust"]["status"], "untrusted")
        self.assertEqual(report["runtimes"]["codex"]["keys_visible"], ["OPENAI_API_KEY"])
        self.assertTrue(report["budget"])
        self.assertIn("codex", report["text"])
        self.assertIn("no provider is chosen", report["text"])
        self.assertEqual(report["rc"], 1)

    def test_a_disabled_codex_hook_is_not_a_registered_runtime(self):
        self.dispatcher(self.codex, "codex")
        env = {"OPENAI_API_KEY": KEYS["openai"]}
        D.run(None, {**LP.FAIL, "hook_event_name": "PostToolUseFailure"}, "openai", env=env, project_dir=self.project,
              state_dir=self.state, now=T0 - 10, transport=lambda *a: 0.1)
        hook = {"command": "python3 x/lessons_dispatch.py codex", "trustStatus": "trusted"}
        which = lambda name: "/bin/codex" if name == "codex" else None
        enabled = self.report("openai", env=env, which=which, codex_hooks=lambda cwd: [{**hook, "enabled": True}])
        self.assertEqual(enabled["rc"], 0, enabled["text"])
        report = self.report("openai", env=env, which=which, codex_hooks=lambda cwd: [{**hook, "enabled": False}])
        self.assertEqual(report["rc"], 1, report["text"])
        self.assertIn("codex registered but disabled", report["text"])
        self.assertIn("detection through it is off", report["text"])
        self.assertFalse(report["runtimes"]["codex"]["enabled"])

    def test_a_disabled_codex_hook_with_no_provider_chosen_is_a_problem_too(self):
        self.dispatcher(self.codex, "codex")
        hook = {"command": "python3 x/lessons_dispatch.py codex", "trustStatus": "trusted", "enabled": False}
        report = self.report(which=lambda name: "/bin/codex" if name == "codex" else None,
                             codex_hooks=lambda cwd: [hook])
        self.assertIn("registered but disabled", report["text"])
        self.assertEqual(report["rc"], 1)

    def test_an_antigravity_only_setup_is_reported_too(self):
        self.dispatcher(self.gemini, "antigravity")
        report = self.report()
        self.assertTrue(report["runtimes"]["antigravity"]["registered"])
        self.assertEqual(set(report["runtimes"]), {"claude", "codex", "antigravity"})

    def test_an_explicit_provider_is_not_a_missing_registration_when_another_runtime_carries_the_loop(self):
        self.dispatcher(self.codex, "codex")
        report = self.report("openai", env={"OPENAI_API_KEY": KEYS["openai"]})
        self.assertNotIn("detection through it is off", report["text"])
        self.assertIn("not registered for openai in Claude Code; registered for codex", report["text"])
        self.assertEqual(report["provider"]["provider"], "openai")

    def test_a_project_off_still_reports_the_runtimes_and_is_not_a_problem(self):
        self.dispatcher(self.codex, "codex")
        private = self.state / D.CONFIG_FILE
        private.write_text(json.dumps({"provider": "off"}))
        private.chmod(0o600)
        report = self.report()
        self.assertEqual(report["rc"], 0, report["text"])
        self.assertTrue(report["runtimes"]["codex"]["registered"])

    def test_a_normal_checkout_lists_each_env_source_once(self):
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True,
                       env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull})
        (self.project / ".env").write_text("OPENAI_API_KEY=" + KEYS["openai"] + "\n")
        report = self.report("openai")
        row = next(r for r in report["keys"] if r["name"] == "OPENAI_API_KEY")
        self.assertEqual(len(row["sources"]), 1, row)
        self.assertEqual(report["text"].count("OPENAI_API_KEY via"), 1)


FAKE_CODEX = """#!/usr/bin/env python3
import json, os, sys, time
log, mode = os.environ["FAKE_LOG"], os.environ["FAKE_MODE"]
with open(log, "w") as handle:
    json.dump({"argv": sys.argv[1:], "keys": sorted(k for k in os.environ if k.endswith("_API_KEY")),
               "home": os.environ.get("CODEX_HOME")}, handle)
for _ in range(3):
    sys.stdin.readline()
first = json.dumps({"id": 1, "result": {}}) + "\\n"
second = json.dumps({"id": 2, "result": {"data": [{"cwd": ".", "hooks": [
    {"command": "x lessons_dispatch.py", "trustStatus": "trusted"}]}]}}) + "\\n"
out = sys.stdout
if mode == "together":
    out.write(first + second)
elif mode == "split":
    out.write(first + second[:9]); out.flush(); time.sleep(0.3); out.write(second[9:])
elif mode == "partial":
    out.write(first + second[:9]); out.flush(); time.sleep(8)
out.flush()
time.sleep(5)
"""


class CodexQuery(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        fake = self.bin / "codex"
        fake.write_text(FAKE_CODEX)
        fake.chmod(0o755)
        self.log = self.tmp / "log.json"
        env = {"PATH": f"{self.bin}:{ORIGINAL_PATH}", "FAKE_LOG": str(self.log), "OPENAI_API_KEY": "sk-leak-me",
               "CODEX_HOME": str(self.tmp / "home")}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)

    def ask(self, mode, timeout=3.0):
        os.environ["FAKE_MODE"] = mode
        return D._codex_hooks_list(self.tmp, timeout=timeout)

    def test_two_replies_in_one_write_are_both_read(self):
        self.assertEqual(self.ask("together")[0]["trustStatus"], "trusted")

    def test_a_reply_split_across_writes_is_assembled(self):
        self.assertEqual(self.ask("split")[0]["trustStatus"], "trusted")

    def test_a_partial_line_cannot_hold_the_query_past_its_deadline(self):
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            self.ask("partial", timeout=0.6)
        self.assertLess(time.monotonic() - started, 3.0)

    def test_the_query_forces_an_in_memory_credential_store_and_hides_api_keys_but_keeps_codex_home(self):
        self.ask("together")
        seen = json.loads(self.log.read_text())
        self.assertIn('cli_auth_credentials_store="ephemeral"', seen["argv"])
        self.assertEqual(seen["argv"][-1], "app-server")
        self.assertNotIn("OPENAI_API_KEY", seen["keys"])
        self.assertEqual(seen["home"], str(self.tmp / "home"))

    @unittest.skipUnless(shutil.which("codex") and hasattr(os, "mkfifo"), "needs the real codex CLI")
    def test_the_real_codex_answers_without_opening_auth_json(self):
        home = self.tmp / "realhome"
        home.mkdir()
        os.mkfifo(home / "auth.json")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(home), "HOME": str(self.tmp),
                                          "PATH": ORIGINAL_PATH}):
            self.assertIsInstance(D._codex_hooks_list(self.tmp, timeout=15.0), list)


class ReplyOptOut(LP.Harness):
    def stop(self, text):
        return {"session_id": "s", "hook_event_name": "Stop", "last_assistant_message": text}

    def test_turning_replies_off_stops_cached_replies_from_being_sent_or_kept(self):
        self.config(include_reply=True)
        self.run_hook(None, self.stop("I rewrote the migration and it works"), LP.Recorder())
        self.config(include_reply=False)
        recorder = LP.Recorder()
        self.run_hook("PostToolUseFailure", LP.FAIL, recorder, at=5)
        self.assertNotIn("reply", [e["k"] for e in recorder.calls[0][2]["state"]["events"]])
        self.assertNotIn("migration", (self.state / D.STATE_FILE).read_text())

    def test_both_markdown_fence_styles_are_stripped_before_truncation(self):
        self.assertEqual(D.normalize_reply({"reply": "~~~\nsecret code\n~~~ after"})["text"], "[code] after")
        self.assertEqual(D.normalize_reply({"reply": "~~~\nopen"})["text"], "[code]")
        self.assertEqual(D.normalize_reply({"reply": "````\n```\ninner\n```\n```` done"})["text"], "[code] done")
        self.assertEqual(D.normalize_reply({"reply": "```py\nx\n```\nthen ~~~\ny\n~~~ end"})["text"], "[code] then [code] end")


class LegacyThreshold(LP.Harness):
    def test_a_threshold_edited_into_the_hook_is_kept_for_the_legacy_route_until_the_config_sets_one(self):
        with mock.patch.object(D, "WORTHY_MIN", 0.7):
            self.assertEqual(D.resolve_plan("openrouter").threshold, 0.7)
            self.assertEqual(D.resolve_plan("openrouter", {"threshold": 0.65}).threshold, 0.65)
            self.assertEqual(D.resolve_plan("openai").threshold, 0.6)
            self.assertIsNone(self.run_hook("PostToolUseFailure", LP.FAIL, LP.Recorder(0.65)))
        out = self.run_hook("PostToolUseFailure", {**LP.FAIL, "error": "Exit code 1\nanother"}, LP.Recorder(0.65), at=5000)
        self.assertIn("Possible lesson", out["hookSpecificOutput"]["additionalContext"])


class Notices(B.Harness):
    def agy(self, kind, **extra):
        base = {"conversationId": "g", "workspacePaths": [str(self.project)], "cwd": str(self.project),
                "executionId": "e", "lastUserInput": "fix the build please"}
        return {**base, "hookEventName": kind, **extra}

    def post(self, n, error="exit status 1", **extra):
        return self.agy("PostToolUse", error=error, **extra,
                        toolCall={"id": f"t{n}", "name": "run_command", "args": {"CommandLine": f"make {n}"}})

    def pre(self, n, text=None, **extra):
        return self.agy("PreInvocation", invocationNum=1, executionId=f"e{n}",
                        lastUserInput=text or f"request number {n} please", **extra)

    def run_unacked(self, payload, scores, at, delivered):
        return D.run(None, payload, "openrouter", env=self.env, project_dir=self.project, state_dir=self.state,
                     now=T0 + at, transport=scores, runtime="antigravity", pending_ack=delivered)

    @staticmethod
    def steps(out):
        return [s["systemMessage"]["systemMessage"] for s in (out or {}).get("injectSteps", [])]

    def session(self):
        return next(iter(self.doc()["sessions"].values()))

    def test_a_cross_session_renewal_during_a_call_with_another_key_is_not_a_recovery(self):
        doc, session = D.new_state(), D.new_session(T0)
        block = {"id": "b1", "gen": 2, "kind": "auth", "since": T0, "provider": "openrouter", "key_fp": "bb",
                 "retry_at": T0 + 6 * HOUR}
        doc["blocked"]["openrouter:bb"] = block
        told = {"ep": "b1", "t": T0, "key": "openrouter:bb", "gen": 1, "delivered": True}
        session["told"]["blocked_auth"] = dict(told)
        D.recover_after_success(doc, session, "openrouter", "aa", None, "p", T0 + 5, {"blocked_auth": ["b1", 1]})
        self.assertEqual([m for m in session["outbox"] if m["kind"] == "resume"], [], "B was renewed while A was in flight")
        block["gen"] = 1
        session["told"]["blocked_auth"] = dict(told)
        D.recover_after_success(doc, session, "openrouter", "aa", None, "p", T0 + 5, {"blocked_auth": ["b1", 1]})
        self.assertEqual(len([m for m in session["outbox"] if m["kind"] == "resume"]), 1, "an unrenewed rotation still resumes")

    def test_a_deferred_nudge_whose_acknowledgement_was_lost_is_not_printed_again_over_the_cap(self):
        self.configure(max_nudges=1)
        delivered = []
        self.run_unacked(self.pre(0), Scores(0.1), -10, delivered)
        self.assertEqual(self.run_unacked(self.post(1), Scores(0.95), 0, delivered), {})
        first = self.run_unacked(self.pre(1), Scores(0.1), 100, delivered)
        self.assertEqual(sum("Possible lesson" in t for t in self.steps(first)), 1)
        second = self.run_unacked(self.pre(2), Scores(0.1), 100 + 2 * D.LEASE_S, delivered)
        self.assertEqual(sum("Possible lesson" in t for t in self.steps(second)), 0)
        self.assertEqual(len(self.session()["nudge_ts"]), 1)

    def test_a_retry_with_room_under_the_cap_is_charged_as_another_emission(self):
        self.configure(max_nudges=3)
        delivered = []
        self.run_unacked(self.pre(0), Scores(0.1), -10, delivered)
        self.run_unacked(self.post(1), Scores(0.95), 0, delivered)
        self.run_unacked(self.pre(1), Scores(0.1), 100, delivered)
        second = self.run_unacked(self.pre(2), Scores(0.1), 100 + 2 * D.LEASE_S, delivered)
        self.assertEqual(sum("Possible lesson" in t for t in self.steps(second)), 1)
        self.assertEqual(len(self.session()["nudge_ts"]), 2)

    def test_the_budget_notice_printed_with_a_deferred_nudge_names_the_slot_after_the_nudge_is_charged(self):
        self.configure(max_nudges=1)
        self.hook(None, self.pre(0), Scores(0.1), -10, runtime="antigravity")
        self.hook(None, self.post(1), Scores(0.95), 0, runtime="antigravity")
        out = self.hook(None, self.pre(1, "a second request to judge"), Scores(0.1), 6 * HOUR, runtime="antigravity")
        notice = next(t for t in self.steps(out) if "used up" in t)
        self.assertIn(D._when(T0 + 30 * HOUR), notice)
        self.assertNotIn(D._when(T0 + 24 * HOUR), notice)

    def test_a_queued_calls_notice_that_went_stale_does_not_swallow_the_next_announcement(self):
        self.configure(max_calls=1)
        self.state.mkdir(parents=True, exist_ok=True)
        D.save_state(self.state / D.STATE_FILE, {**D.new_state(), "call_ts": [T0 - DAY + 100]})
        self.assertEqual(self.hook(None, self.post(1), Scores(0.1), 0, runtime="antigravity"), {})
        other = self.agy("PreInvocation", conversationId="g2", executionId="x2", invocationNum=1,
                         lastUserInput="a request from another session")
        self.hook(None, other, Scores(0.1), 105, runtime="antigravity")
        out = self.hook(None, self.pre(2, "now ask me again please"), Scores(0.1), 200, runtime="antigravity")
        self.assertTrue(any("all 1 calls" in t for t in self.steps(out)), self.steps(out))

    def test_a_nudges_notice_is_dropped_when_its_deferred_nudge_expired_and_a_new_one_was_earned(self):
        self.configure(max_nudges=1)
        self.hook(None, self.pre(0), Scores(0.1), -10, runtime="antigravity")
        self.hook(None, self.post(1), Scores(0.95), 0, runtime="antigravity")
        self.hook(None, self.post(2, "exit status 2"), Scores(0.95), 11 * HOUR, runtime="antigravity")
        queued = [m["kind"] for m in self.session()["outbox"]]
        self.assertIn("budget_nudges", queued)
        out = self.hook(None, self.pre(3, "a brand new request to judge"), Scores(0.95), 13 * HOUR, runtime="antigravity")
        texts = self.steps(out)
        self.assertTrue(any("Possible lesson" in t for t in texts), texts)
        self.assertFalse(any("used up" in t for t in texts), texts)

    def test_an_identified_prompt_replayed_after_many_newer_ones_is_scored_once(self):
        scores = Scores(0.1)
        for n in range(18):
            self.hook(None, self.pre(n), scores, n * 100, runtime="antigravity")
        self.assertEqual(len(scores.calls), 18)
        self.hook(None, self.pre(0), scores, 18 * 100 + 50, runtime="antigravity")
        self.assertEqual(len(scores.calls), 18, "the replay of prompt 0 is the same prompt")


if __name__ == "__main__":
    unittest.main()
