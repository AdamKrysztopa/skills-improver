"""Lessons Loop 1.6 M2: decision-model providers, thresholds, key discovery, reply opt-in and the rebuilt status.

Vendor request and response shapes come from vendor documentation (cited in lesson_providers.py); nothing
here touches the network.
"""

from __future__ import annotations

import hermetic  # noqa: F401
import importlib.util
import io
import json
import os
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

HOOKS = (Path(__file__).resolve().parent.parent / "plugins" / "skill-improver" / "skills" / "skill-improver"
         / "assets" / "lessons-loop" / "hooks")
_spec = importlib.util.spec_from_file_location("lesson_detect", HOOKS / "lesson_detect.py")
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)
P = D.P
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "runtimes" / "codex-0.172.0"
T0 = 1_700_000_000.0
KEYS = {"openrouter": "sk-or-v1-" + "aa11" * 16, "typesafe": "ts-" + "bb22" * 16, "openai": "sk-proj-" + "cc33" * 16,
        "gemini": "AIza" + "dd44" * 12}
WINDOW = [{"k": "prompt", "text": "no, we use alembic here"}, {"k": "fail", "key": "Bash:pytest", "err": "Exit code 1"}]

NOUL = {"answers": {"worthy": {"type": "noul", "noul": 0.2, "confidence": 0.95}}}
PREDICATE = {"answers": [{"type": "predicate", "name": "other", "probability": 0.99},
                         {"type": "predicate", "name": "worthy", "probability": 0.2}]}


class Response:
    def __init__(self, payload):
        self.raw = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        data, self.raw = self.raw, b""
        return data


class Capture:
    """An opener that records the request and answers with canned JSON or an HTTP error."""

    def __init__(self, payload=None, status=None, body=b""):
        self.payload, self.status, self.body, self.requests = payload, status, body, []

    def __call__(self, request, timeout):
        self.requests.append(request)
        if self.status:
            raise urllib.error.HTTPError(request.full_url, self.status, "x", {}, io.BytesIO(self.body))
        return Response(self.payload)

    @property
    def sent(self):
        request = self.requests[-1]
        return request.full_url, {k.lower(): v for k, v in request.header_items()}, json.loads(request.data)


def call(provider, payload=None, *, config=None, status=None, body=b""):
    plan = D.resolve_plan(provider, config)
    opener = Capture(payload, status, body)
    result = D.call_jev(provider, KEYS[provider], D.plan_body(plan, WINDOW, "fail"), opener=opener, plan=plan)
    return result, opener


class Registry(unittest.TestCase):
    def test_four_providers_five_key_names_and_the_defaults_the_plan_names(self):
        self.assertEqual(sorted(P.REGISTRY), ["gemini", "openai", "openrouter", "typesafe"])
        self.assertEqual(P.KEY_NAMES, ("OPENROUTER_API_KEY", "TYPESAFE_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY",
                                       "GOOGLE_API_KEY"))
        self.assertEqual(P.REGISTRY["gemini"]["env_vars"], ("GEMINI_API_KEY", "GOOGLE_API_KEY"))
        self.assertEqual([D.resolve_plan(p).model for p in ("openrouter", "typesafe", "openai", "gemini")],
                         ["jev-1.13", "jev-1.13.0", "gpt-6-luna", "gemini-decision-1"])

    def test_the_names_the_installer_and_tests_import_are_unchanged(self):
        self.assertEqual(D.PROVIDERS["openrouter"], ("https://openrouter.ai/api/v1/systemone", "jev-1.13",
                                                     "OPENROUTER_API_KEY"))
        self.assertEqual(D.PROVIDERS["typesafe"][0], "https://api.typesafe.ai/v1/systemone")
        self.assertIs(D.JevError, P.JevError)

    def test_openrouter_keeps_systemone_until_a_model_is_picked_then_uses_the_decisions_endpoint(self):
        legacy = D.resolve_plan("openrouter")
        self.assertEqual((legacy.wire, legacy.endpoint, legacy.model), ("systemone", D.PROVIDERS["openrouter"][0],
                                                                        "jev-1.13"))
        same = D.resolve_plan("openrouter", {"model": "jev-1.13"})
        self.assertEqual(same.wire, "systemone")
        picked = D.resolve_plan("openrouter", {"model": "typesafe/jev-1.13"})
        self.assertEqual((picked.wire, picked.endpoint), ("decisions", "https://openrouter.ai/api/alpha/decisions"))
        self.assertEqual(D.resolve_plan("typesafe", {"model": "jev-1.14"}).wire, "systemone")

    def test_another_providers_model_and_threshold_are_not_applied_to_this_one(self):
        openrouter = {"provider": "openrouter", "model": "typesafe/jev-1.13", "threshold": 0.9}
        other = D.resolve_plan("openai", openrouter)
        self.assertEqual((other.model, other.threshold), (P.REGISTRY["openai"]["default_model"], P.DEFAULT_THRESHOLD))
        self.assertEqual(D.resolve_plan("gemini", openrouter).model, P.REGISTRY["gemini"]["default_model"])
        own = D.resolve_plan("openrouter", openrouter)
        self.assertEqual((own.model, own.threshold), ("typesafe/jev-1.13", 0.9))
        free = D.resolve_plan("openai", {"model": "gpt-x", "threshold": 0.7})
        self.assertEqual((free.model, free.threshold), ("gpt-x", 0.7), "a config that names no provider applies to any")

    def test_every_wire_builds_and_reads_offline(self):
        self.assertTrue(P.self_test())


class Wires(unittest.TestCase):
    def test_systemone_body_and_auth_are_exactly_what_1_5_1_sent(self):
        score, opener = call("openrouter", NOUL)
        url, headers, body = opener.sent
        self.assertEqual(url, "https://openrouter.ai/api/v1/systemone")
        self.assertEqual(headers["authorization"], "Bearer " + KEYS["openrouter"])
        self.assertEqual(body, D.build_body("jev-1.13", WINDOW, "fail"))
        self.assertNotIn("provider", body)
        self.assertEqual(score, 0.2)

    def test_openrouter_decisions_denies_data_collection(self):
        score, opener = call("openrouter", NOUL, config={"model": "typesafe/jev-1.13"})
        url, headers, body = opener.sent
        self.assertEqual(url, "https://openrouter.ai/api/alpha/decisions")
        self.assertEqual(headers["authorization"], "Bearer " + KEYS["openrouter"])
        self.assertEqual(body["provider"], {"data_collection": "deny"})
        self.assertEqual((body["model"], body["state"]["trigger"]), ("typesafe/jev-1.13", "fail"))
        self.assertEqual(body["questions"]["worthy"]["type"], "noul")
        self.assertEqual(score, 0.2)

    def test_typesafe_is_systemone_on_its_own_host(self):
        score, opener = call("typesafe", NOUL)
        url, headers, body = opener.sent
        self.assertEqual((url, body["model"]), ("https://api.typesafe.ai/v1/systemone", "jev-1.13.0"))
        self.assertEqual(headers["authorization"], "Bearer " + KEYS["typesafe"])

    def test_openai_sends_a_serialised_window_and_one_predicate_and_reads_the_named_probability(self):
        score, opener = call("openai", PREDICATE)
        url, headers, body = opener.sent
        self.assertEqual(url, "https://api.openai.com/v1/decisions")
        self.assertEqual(headers["authorization"], "Bearer " + KEYS["openai"])
        self.assertEqual(body["model"], "gpt-6-luna")
        self.assertEqual(json.loads(body["input"])["events"], WINDOW)
        (question,) = body["questions"]
        self.assertEqual((question["type"], question["name"]), ("predicate", "worthy"))
        self.assertEqual(score, 0.2, "the answer named worthy, not the first one")

    def test_gemini_uses_its_own_header_and_the_map_shape(self):
        score, opener = call("gemini", NOUL)
        url, headers, body = opener.sent
        self.assertEqual(url, "https://generativelanguage.googleapis.com/v1beta/decisions")
        self.assertEqual(headers["x-goog-api-key"], KEYS["gemini"])
        self.assertNotIn("authorization", headers)
        self.assertEqual((body["model"], list(body["questions"])), ("gemini-decision-1", ["worthy"]))
        self.assertEqual(json.loads(body["input"])["trigger"], "fail")
        self.assertEqual(score, 0.2)

    def test_every_wire_carries_the_same_events_and_question(self):
        bodies = {p: D.plan_body(D.resolve_plan(p), WINDOW, "fail") for p in P.REGISTRY}
        for provider in ("openai", "gemini"):
            self.assertEqual(json.loads(bodies[provider]["input"])["events"], WINDOW)
        self.assertEqual(bodies["openrouter"]["state"]["events"], WINDOW)
        question = bodies["typesafe"]["questions"]["worthy"]["instructions"]
        self.assertEqual(question, bodies["gemini"]["questions"]["worthy"]["instructions"])
        self.assertEqual(question, bodies["openai"]["questions"][0]["instructions"])

    def test_the_probability_of_true_is_read_never_the_confidence(self):
        for provider, payload in (("openrouter", NOUL), ("typesafe", NOUL), ("gemini", NOUL), ("openai", PREDICATE)):
            with self.subTest(provider=provider):
                self.assertEqual(call(provider, payload)[0], 0.2)
        flipped = {"answers": {"worthy": {"type": "noul", "noul": 0.97, "confidence": 0.03}}}
        self.assertEqual(call("gemini", flipped)[0], 0.97)

    def test_a_refusal_is_its_own_error_and_a_missing_or_wild_answer_is_malformed(self):
        refusals = {"openrouter": {"answers": {"worthy": {"type": "refusal"}}},
                    "gemini": {"answers": {"worthy": {"type": "refusal"}}},
                    "openai": {"answers": [{"type": "refusal", "name": "worthy"}]}}
        for provider, payload in refusals.items():
            with self.subTest(provider=provider), self.assertRaises(D.JevError) as caught:
                call(provider, payload)
            self.assertEqual(caught.exception.kind, "refusal")
        for provider, payload in (("openai", {"answers": []}), ("openai", {"answers": [{"name": "worthy"}]}),
                                  ("openai", {"answers": [{"name": "worthy", "probability": 7}]}),
                                  ("gemini", {"answers": {}}), ("gemini", {"answers": {"worthy": {"noul": True}}}),
                                  ("gemini", {"answers": {"worthy": {"noul": "high"}}}), ("typesafe", [1]),
                                  ("openrouter", {"answers": {"worthy": {"noul": 1.5}}})):
            with self.subTest(provider=provider, payload=payload), self.assertRaises(D.JevError) as caught:
                call(provider, payload)
            self.assertEqual(caught.exception.kind, "malformed")

    def test_http_failures_map_per_provider_and_never_carry_the_key_or_the_body(self):
        quota = json.dumps({"error": {"code": "insufficient_quota", "message": "x"}}).encode()
        invalid = json.dumps({"error": {"status": "INVALID_ARGUMENT", "details": [{"reason": "API_KEY_INVALID"}]}}).encode()
        cases = (("openai", 401, b"", "auth"), ("openai", 429, quota, "credit"), ("openai", 429, b"rate", "transient"),
                 ("openai", 500, b"", "transient"), ("gemini", 400, invalid, "auth"), ("gemini", 400, b"bad", "transient"),
                 ("gemini", 403, b"", "auth"), ("gemini", 429, b"RESOURCE_EXHAUSTED", "transient"),
                 ("openrouter", 402, b"", "credit"), ("openrouter", 401, b"", "auth"), ("openrouter", 524, b"", "transient"),
                 ("typesafe", 402, b"", "credit"), ("typesafe", 529, b"", "transient"))
        for provider, status, body, kind in cases:
            with self.subTest(provider=provider, status=status):
                with self.assertRaises(D.JevError) as caught:
                    call(provider, status=status, body=body, config={"model": "a/b"} if provider == "openrouter" else None)
                self.assertEqual(caught.exception.kind, kind)
                self.assertNotIn(KEYS[provider], repr(caught.exception))

    def test_a_response_that_is_not_json_is_malformed(self):
        plan = D.resolve_plan("gemini")

        class Text(Response):
            def __init__(self):
                self.raw = b"<html>"

        with self.assertRaises(D.JevError) as caught:
            D.call_jev("gemini", KEYS["gemini"], D.plan_body(plan, WINDOW, "fail"), opener=lambda r, timeout: Text(),
                       plan=plan)
        self.assertEqual(caught.exception.kind, "malformed")


class Thresholds(unittest.TestCase):
    def test_only_jev_1_13_is_calibrated_and_every_plan_says_so(self):
        self.assertEqual(D.resolve_plan("openrouter").describe()["calibrated"], True)
        self.assertEqual(D.resolve_plan("typesafe").describe()["calibrated"], True)
        for provider in ("openai", "gemini"):
            plan = D.resolve_plan(provider)
            self.assertEqual((plan.threshold, plan.calibrated), (0.6, False))
        other = D.resolve_plan("openrouter", {"model": "liquid/d1.3-ultra"})
        self.assertEqual((other.threshold, other.calibrated), (0.6, False))

    def test_a_configured_threshold_applies_but_calibration_follows_the_model(self):
        plan = D.resolve_plan("gemini", {"threshold": 0.8})
        self.assertEqual((plan.threshold, plan.calibrated), (0.8, False))
        for wild in (0, 1, 1.5, True, "0.8", None):
            self.assertEqual(D.resolve_plan("gemini", {"threshold": wild}).threshold, 0.6)

    def test_catalog_is_read_keyless_with_prices(self):
        listing = json.dumps({"data": [{"id": "liquid/d1.2", "pricing": {"prompt": "0.00000002", "completion": "0"}},
                                       {"id": "free/x:free", "pricing": {"prompt": "0"}}, {"pricing": {}}]}).encode()
        seen = []
        rows = P.catalog(lambda url: seen.append(url) or listing)
        self.assertEqual(seen, ["https://openrouter.ai/api/v1/models?output_modalities=decisions"])
        self.assertEqual(rows, [("liquid/d1.2", 2e-8), ("free/x:free", 0.0)])


class Harness(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.project = self.tmp / "proj"
        (self.project / ".claude" / "hooks").mkdir(parents=True)
        (self.project / ".claude" / "hooks" / "lesson_detect.py").write_text("")
        self.state = self.tmp / "state"

    def config(self, **fields):
        self.state.mkdir(parents=True, exist_ok=True)
        path = self.state / D.CONFIG_FILE
        path.write_text(json.dumps(fields))
        path.chmod(0o600)

    def run_hook(self, event, payload, transport, at=0, *, provider="openrouter", runtime="claude", env=None):
        return D.run(event, payload, provider, env=env or {"OPENROUTER_API_KEY": KEYS["openrouter"]},
                     project_dir=self.project, state_dir=self.state, now=T0 + at, transport=transport, runtime=runtime)

    def doc(self):
        return D.load_state(self.state / D.STATE_FILE, now=T0)


class Recorder:
    def __init__(self, score=0.1):
        self.score, self.calls = score, []

    def __call__(self, provider, key, body):
        self.calls.append((provider, key, body))
        return self.score


FAIL = {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": "pytest -x"}, "error": "Exit code 1\nboom"}


class EngineWires(Harness):
    def test_the_engine_builds_the_body_for_the_configured_provider_and_model(self):
        for provider, env, shape in (("openai", "OPENAI_API_KEY", "predicate"), ("gemini", "GEMINI_API_KEY", "noul")):
            with self.subTest(provider=provider):
                self.state = self.tmp / ("state-" + provider)
                recorder = Recorder()
                self.run_hook("PostToolUseFailure", FAIL, recorder, provider=provider, env={env: KEYS[provider]})
                (_, key, body), = recorder.calls
                self.assertEqual(key, KEYS[provider])
                questions = body["questions"]
                self.assertEqual((questions[0] if isinstance(questions, list) else questions["worthy"])["type"], shape)
        self.state = self.tmp / "state-or"
        self.config(model="vendor/model-1")
        recorder = Recorder()
        self.run_hook("PostToolUseFailure", FAIL, recorder)
        self.assertEqual(recorder.calls[0][2]["provider"], {"data_collection": "deny"})

    def test_gemini_reads_gemini_api_key_before_google_api_key(self):
        self.assertEqual(D.find_key("gemini", {"GOOGLE_API_KEY": "g", "GEMINI_API_KEY": "m"}, self.project), "m")
        self.assertEqual(D.find_key("gemini", {"GOOGLE_API_KEY": "g"}, self.project), "g")
        (self.project / ".env").write_text("GOOGLE_API_KEY=from-dotenv\n")
        self.assertEqual(D.find_key("gemini", {}, self.project), "from-dotenv")

    def test_the_threshold_decides_the_nudge_and_the_records_say_which_model_decided(self):
        eval_log = self.tmp / "eval.jsonl"
        self.config(model="vendor/model-1", threshold=0.9)
        env = {"OPENROUTER_API_KEY": KEYS["openrouter"], D.EVAL_ENV: str(eval_log)}
        self.assertIsNone(self.run_hook("PostToolUseFailure", FAIL, Recorder(0.8), env=env))
        out = self.run_hook("PostToolUseFailure", {**FAIL, "error": "Exit code 1\nkind two"}, Recorder(0.95),
                            at=2000, env=env)
        self.assertIn("Possible lesson", out["hookSpecificOutput"]["additionalContext"])
        rows = [json.loads(line) for line in eval_log.read_text().splitlines()]
        tagged = [r for r in rows if r["e"] in ("call", "nudge")]
        self.assertTrue(tagged)
        for row in tagged:
            self.assertEqual((row["provider"], row["model"], row["threshold"], row["calibrated"]),
                             ("openrouter", "vendor/model-1", 0.9, False))

    def test_an_openai_refusal_pauses_after_three_and_never_blocks(self):
        def refuse(provider, key, body):
            raise D.JevError("refusal")

        for i in range(4):
            self.run_hook("PostToolUseFailure", {**FAIL, "error": f"Exit code 1\nrefused {i}"}, refuse, provider="openai",
                          env={"OPENAI_API_KEY": KEYS["openai"]})
        doc = self.doc()
        self.assertEqual(doc["blocked"], {})
        self.assertGreater(doc["paused_until"], T0)
        self.assertEqual(doc["last"]["outcome"], "error:refusal")

    def test_the_legacy_systemone_default_is_unchanged_for_an_installed_loop_with_no_config(self):
        recorder = Recorder()
        self.run_hook("PostToolUseFailure", FAIL, recorder)
        body = recorder.calls[0][2]
        self.assertEqual((sorted(body), body["model"]), (["model", "questions", "state"], "jev-1.13"))
        self.assertEqual(body["questions"]["worthy"]["type"], "noul")


class Discovery(Harness):
    def test_presence_is_reported_with_its_source_and_never_a_value(self):
        (self.project / ".env").write_text("OPENAI_API_KEY=" + KEYS["openai"] + "\n")
        env = {"OPENROUTER_API_KEY": KEYS["openrouter"]}
        rows = P.discover_keys(env, [("worktree .env", self.project)], {"GEMINI_API_KEY": KEYS["gemini"]})
        by = {r["name"]: r for r in rows}
        self.assertEqual([r["name"] for r in rows], list(P.KEY_NAMES))
        self.assertEqual(by["OPENROUTER_API_KEY"]["sources"], [{"where": "environment", "claude_code_only": False}])
        self.assertEqual(by["OPENAI_API_KEY"]["sources"], [{"where": "worktree .env", "claude_code_only": False}])
        self.assertEqual(by["GEMINI_API_KEY"]["sources"], [{"where": "Claude Code settings", "claude_code_only": True}])
        self.assertFalse(by["TYPESAFE_API_KEY"]["visible"])
        self.assertFalse(any(v in json.dumps(rows) for v in KEYS.values()))

    def test_status_text_json_and_state_never_hold_a_key_value(self):
        (self.project / ".env").write_text("OPENAI_API_KEY=" + KEYS["openai"] + "\n")
        self.state.mkdir(mode=0o700)
        env = {"OPENROUTER_API_KEY": KEYS["openrouter"], "GEMINI_API_KEY": KEYS["gemini"]}
        report = D.status_report("openrouter", env=env, project_dir=self.project, state_dir=self.state, now=T0,
                                 probe=True, transport=lambda *a, **k: 0.1,
                                 user_settings=Path("/nonexistent/settings.json"))
        blob = report["text"] + json.dumps({k: v for k, v in report.items() if k != "text"}, default=str)
        blob += (self.state / D.STATE_FILE).read_text()
        for value in KEYS.values():
            self.assertNotIn(value, blob)
            self.assertNotIn(D.key_fingerprint(value), blob)
        self.assertIn("OPENAI_API_KEY via worktree .env", report["text"])
        self.assertIn("GEMINI_API_KEY via environment", report["text"])

    def test_codex_and_antigravity_do_not_count_a_claude_code_only_key_as_visible(self):
        self.state.mkdir(mode=0o700)
        settings = self.tmp / "settings.json"
        settings.write_text(json.dumps({"env": {"OPENROUTER_API_KEY": KEYS["openrouter"]}}))
        report = D.status_report("openrouter", env={}, project_dir=self.project, state_dir=self.state, now=T0,
                                 probe=False, user_settings=settings)
        rows = report["runtimes"]
        self.assertEqual(rows["claude"]["keys_visible"], ["OPENROUTER_API_KEY"])
        self.assertEqual((rows["codex"]["keys_visible"], rows["antigravity"]["keys_visible"]), ([], []))
        self.assertIn("(Claude Code only)", report["text"])


class ReplyContext(Harness):
    def stop(self, text, **extra):
        return {"session_id": "s", "hook_event_name": "Stop", "last_assistant_message": text, **extra}

    def test_it_is_off_by_default_and_never_reaches_the_provider(self):
        self.run_hook(None, self.stop("I changed the migration."), Recorder())
        recorder = Recorder()
        self.run_hook("PostToolUseFailure", FAIL, recorder, at=5)
        events = recorder.calls[0][2]["state"]["events"]
        self.assertNotIn("reply", [e["k"] for e in events])

    def test_when_opted_in_a_short_redacted_reply_without_code_becomes_context_only(self):
        self.config(include_reply=True)
        secret = "OPENROUTER_API_KEY=" + KEYS["openrouter"]
        text = "Done. Here is the change:\n```python\nprint('x')\n```\nAnd " + secret + " " + "word " * 100
        calls = Recorder()
        self.assertIsNone(self.run_hook(None, self.stop(text), calls))
        self.assertEqual(calls.calls, [], "a reply never triggers a call")
        recorder = Recorder()
        self.run_hook("PostToolUseFailure", FAIL, recorder, at=5)
        reply = next(e for e in recorder.calls[0][2]["state"]["events"] if e["k"] == "reply")
        self.assertLessEqual(len(reply["text"]), 240)
        self.assertIn("[code]", reply["text"])
        self.assertNotIn("print", reply["text"])
        self.assertNotIn(KEYS["openrouter"], json.dumps(recorder.calls[0][2]))

    def test_continuation_replies_and_capture_receipts_are_skipped(self):
        self.config(include_reply=True)
        self.assertIsNone(D.normalize_reply({"reply": "x", "continuation": True}))
        self.assertIsNone(D.normalize_reply({"reply": "LESSONS_CAPTURE_V1 q-" + "0" * 32 + ' "T"'}))
        self.assertIsNone(D.normalize_reply({"reply": None}))
        self.assertEqual(D.normalize_reply({"reply": "```\nonly code\n```"})["text"], "[code]")
        self.assertEqual(D.normalize_reply({"reply": "```\nopen fence"})["text"], "[code]")

    def test_every_runtime_hands_over_its_own_stop_fields(self):
        R = D.R
        claude = R.parse("claude", {"hook_event_name": "Stop", "session_id": "s", "last_assistant_message": "hi",
                                    "stop_hook_active": True})
        codex = R.parse("codex", {"hook_event_name": "Stop", "session_id": "s", "cwd": "/p",
                                  "last_assistant_message": "hi", "stop_hook_active": False})
        agy = R.parse("antigravity", {"hookEventName": "Stop", "conversationId": "g", "cwd": "/p",
                                      "finalModelOutput": "hi", "continuationActive": True})
        self.assertEqual([(e.payload["reply"], e.payload["continuation"]) for e in (claude, codex, agy)],
                         [("hi", True), ("hi", False), ("hi", True)])
        self.assertEqual((R.render("codex", "Stop", [{"text": "x"}]), R.render("antigravity", "Stop", [])),
                         (None, {"decision": ""}))


class CodexTrust(unittest.TestCase):
    hooks = json.loads((FIXTURES / "hooks-list.response.json").read_text())["result"]["data"][0]["hooks"]

    def ask(self, hooks):
        return lambda cwd: hooks

    def test_the_recorded_hooks_list_reply_reads_as_untrusted(self):
        self.assertEqual(D.codex_trust(Path("/p"), self.ask(self.hooks), None), {"status": "untrusted", "hooks": 1})

    def test_trusted_modified_and_foreign_hooks(self):
        trusted = [{**self.hooks[0], "trustStatus": "trusted"}]
        modified = trusted + [{**self.hooks[0], "trustStatus": "modified"}]
        foreign = [{**self.hooks[0], "command": "bash herdr.sh", "trustStatus": "untrusted"}]
        self.assertEqual(D.codex_trust(Path("/p"), self.ask(trusted), None)["status"], "trusted")
        self.assertEqual(D.codex_trust(Path("/p"), self.ask(modified), None)["status"], "modified")
        self.assertEqual(D.codex_trust(Path("/p"), self.ask(foreign), None)["status"], "not registered")

    def test_when_codex_cannot_be_asked_the_config_decides_unverified_or_unknown(self):
        def broken(cwd):
            raise TimeoutError("slow")

        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            self.assertEqual(D.codex_trust(Path("/p"), broken, config)["status"], "unknown")
            config.write_text("")
            self.assertEqual(D.codex_trust(Path("/p"), broken, config)["status"], "trust unverified")
            self.assertEqual(D.codex_trust(Path("/p"), None, config)["status"], "trust unverified")


class StatusRows(Harness):
    def report(self, **kwargs):
        self.state.mkdir(mode=0o700, exist_ok=True)
        D.save_state(self.state / D.STATE_FILE, {**D.new_state(), "call_ts": [T0 - 60],
                                                 "sessions": {"claude:a": D.new_session(T0 - 120),
                                                              "codex:b": D.new_session(T0 - 30)}})
        return D.status_report("openrouter", env={"OPENROUTER_API_KEY": KEYS["openrouter"]}, project_dir=self.project,
                               state_dir=self.state, now=T0, probe=False, user_settings=Path("/nonexistent/s.json"),
                               **kwargs)

    def test_each_runtime_gets_a_row_and_the_provider_line_names_model_threshold_and_calibration(self):
        report = self.report(which=lambda name: "/bin/" + name if name != "agy" else None)
        self.assertIn("provider: openrouter · model jev-1.13 · threshold 0.6 (calibrated)", report["text"])
        rows = report["runtimes"]
        self.assertEqual((rows["claude"]["available"], rows["antigravity"]["available"]), (True, False))
        self.assertEqual(rows["codex"]["last_event"], T0 - 30)
        self.assertIsNone(rows["antigravity"]["last_event"])
        self.assertIn("last event 2m ago", report["text"])

    def test_registration_is_read_from_the_runtimes_own_files_by_marker_only(self):
        codex_home, gemini = self.tmp / "codex", self.tmp / "gemini"
        codex_home.mkdir(), gemini.mkdir()
        (codex_home / "hooks.json").write_text('{"hooks": {"x": "python3 /a/lessons_dispatch.py codex"}}')
        (gemini / "hooks.json").write_text('{"herdr": {}}')
        (codex_home / "auth.json").write_text("{}")
        report = self.report(codex_home=codex_home, gemini_dir=gemini)
        self.assertEqual((report["runtimes"]["codex"]["registered"], report["runtimes"]["antigravity"]["registered"]),
                         (True, False))

    def test_an_untrusted_codex_hook_is_a_problem_with_the_exact_step(self):
        hooks = json.loads((FIXTURES / "hooks-list.response.json").read_text())["result"]["data"][0]["hooks"]
        report = self.report(codex_hooks=lambda cwd: hooks, which=lambda name: "/bin/" + name)
        self.assertEqual(report["runtimes"]["codex"]["trust"]["status"], "untrusted")
        self.assertIn("run /hooks in Codex and trust the lessons hooks once", report["text"])
        self.assertEqual(report["rc"], 1)

    def test_status_is_offline_unless_a_probe_is_asked_for_and_the_probe_is_one_counted_call(self):
        sent = []
        self.report()
        self.assertEqual(sent, [])
        self.state.mkdir(mode=0o700, exist_ok=True)
        D.save_state(self.state / D.STATE_FILE, {**D.new_state(), "sessions": {"claude:a": D.new_session(T0)}})
        def aware(provider, key, body, plan=None):
            sent.append((provider, plan.wire))
            return 0.3

        aware.wire_aware = True
        D.status_report("gemini", env={"GEMINI_API_KEY": KEYS["gemini"]}, project_dir=self.project,
                        state_dir=self.state, now=T0, probe=True, user_settings=Path("/nonexistent/s.json"),
                        transport=aware)
        self.assertEqual(sent, [("gemini", "gemini")])
        self.assertEqual(len(self.doc()["call_ts"]), 1)


class Pair(unittest.TestCase):
    def test_the_check_needs_the_provider_module_at_the_right_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            import shutil
            import subprocess
            import sys
            for name in ("lesson_detect.py", "lessons_runtime.py", "lesson_providers.py"):
                shutil.copy(HOOKS / name, tmp)
            run = lambda: subprocess.run([sys.executable, "-I", str(Path(tmp) / "lesson_detect.py"), "--check"],
                                         capture_output=True, text=True, timeout=30)
            self.assertEqual((run().returncode, run().stdout.strip()), (0, "ok"))
            providers = Path(tmp) / "lesson_providers.py"
            providers.write_text(providers.read_text().replace("CONTRACT = 1", "CONTRACT = 10", 1))
            self.assertEqual(run().returncode, 1)
            providers.unlink()
            self.assertEqual(run().returncode, 1)


if __name__ == "__main__":
    unittest.main()
