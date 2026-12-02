#!/usr/bin/env python3
"""Decision-model providers for the Lessons Loop detector: the registry, the wire shapes, the error
mapping and key discovery. Standard library only; nothing here touches the network on its own.

Every provider is asked one yes/no question and the detector reads the probability that the answer is
TRUE. Three wire shapes carry four providers:

    systemone  POST {model, state, questions{worthy: noul}}               answers.worthy.noul
    decisions  the same body plus provider.data_collection = "deny"       answers.worthy.noul
    openai     POST {model, input, questions[predicate]}                  answers[name=worthy].probability
    gemini     POST {model, input, questions{worthy: noul}}               answers.worthy.noul

Vendor contracts come from vendor documentation, not from a live call; `contract` in each registry
row says so, and `--status --probe` is the live check:
    OpenRouter  https://openrouter.ai/docs/api/api-reference/alphadecisions/submit-a-decisions-request
    OpenAI      https://developers.openai.com/api/reference/resources/decisions/methods/create
    Gemini      https://aistudio.google.com/docs/models/gemini-decision-1
"""

from __future__ import annotations

import json
import re
from pathlib import Path

CONTRACT = 1


class JevError(Exception):
    """A failed decision call. `kind` is auth, credit, transient, malformed or refusal; never carries the key."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


DEFAULT_THRESHOLD = 0.6
MODEL_THRESHOLDS = {"jev-1.13": (0.6, True), "jev-1.13.0": (0.6, True)}

REGISTRY = {
    "openrouter": {
        "endpoint": "https://openrouter.ai/api/v1/systemone", "wire": "systemone", "default_model": "jev-1.13",
        "env_vars": ("OPENROUTER_API_KEY",), "contract": "docs",
        "decisions_endpoint": "https://openrouter.ai/api/alpha/decisions",
        "catalog": "https://openrouter.ai/api/v1/models?output_modalities=decisions",
    },
    "typesafe": {
        "endpoint": "https://api.typesafe.ai/v1/systemone", "wire": "systemone", "default_model": "jev-1.13.0",
        "env_vars": ("TYPESAFE_API_KEY",), "contract": "live",
    },
    "openai": {
        "endpoint": "https://api.openai.com/v1/decisions", "wire": "openai", "default_model": "gpt-6-luna",
        "env_vars": ("OPENAI_API_KEY",), "contract": "docs",
    },
    "gemini": {
        "endpoint": "https://generativelanguage.googleapis.com/v1beta/decisions", "wire": "gemini",
        "default_model": "gemini-decision-1", "env_vars": ("GEMINI_API_KEY", "GOOGLE_API_KEY"), "contract": "docs",
    },
}
KEY_NAMES = tuple(dict.fromkeys(name for row in REGISTRY.values() for name in row["env_vars"]))
QUESTION_NAME = "worthy"


class Plan:
    """What one provider and model mean for a call: where, how, and how its answer is read."""

    def __init__(self, provider: str, model: str, wire: str, endpoint: str, threshold: float, calibrated: bool):
        self.provider, self.model, self.wire, self.endpoint = provider, model, wire, endpoint
        self.threshold, self.calibrated = threshold, calibrated

    @property
    def env_vars(self) -> tuple:
        return REGISTRY[self.provider]["env_vars"]

    @property
    def contract(self) -> str:
        return REGISTRY[self.provider]["contract"]

    def describe(self) -> dict:
        return {"provider": self.provider, "model": self.model, "wire": self.wire, "threshold": self.threshold,
                "calibrated": self.calibrated, "contract": self.contract}

    def headers(self, key: str) -> dict:
        auth = {"x-goog-api-key": key} if self.wire == "gemini" else {"Authorization": "Bearer " + key}
        return {**auth, "Content-Type": "application/json"}

    def body(self, events: list, trigger: str, question: str) -> dict:
        """The request body for one window of compact events."""
        if self.wire in ("systemone", "decisions"):
            body = {"model": self.model, "state": {"trigger": trigger, "events": events},
                    "questions": {QUESTION_NAME: {"type": "noul", "instructions": question}}}
            if self.wire == "decisions":
                body["provider"] = {"data_collection": "deny"}
            return body
        window = json.dumps({"trigger": trigger, "events": events}, ensure_ascii=False)
        if self.wire == "openai":
            return {"model": self.model, "input": window,
                    "questions": [{"type": "predicate", "name": QUESTION_NAME, "instructions": question}]}
        return {"model": self.model, "input": window,
                "questions": {QUESTION_NAME: {"type": "noul", "instructions": question}}}

    def score(self, response: object) -> float:
        """The probability that the answer is TRUE. Raises JevError("refusal" or "malformed")."""
        if not isinstance(response, dict):
            raise JevError("malformed")
        answers = response.get("answers")
        if self.wire == "openai":
            answer = next((a for a in answers if isinstance(a, dict) and a.get("name") == QUESTION_NAME), None) \
                if isinstance(answers, list) else None
            field = "probability"
        else:
            answer = answers.get(QUESTION_NAME) if isinstance(answers, dict) else None
            field = "noul"
        if not isinstance(answer, dict):
            raise JevError("malformed")
        if answer.get("type") == "refusal":
            raise JevError("refusal")
        value = answer.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
            raise JevError("malformed")
        return float(value)

    def classify(self, status: int, body: bytes) -> str:
        """The error kind for an HTTP failure. The body is only inspected, never kept or shown."""
        if status == 401:
            return "auth"
        if status == 402:
            return "credit"
        text = body[:4096].decode("utf-8", "replace") if body else ""
        if self.provider == "openai" and status == 429 and "insufficient_quota" in text:
            return "credit"
        if self.provider == "gemini" and (status == 403 or (status == 400 and re.search(
                r"API_KEY_INVALID|API key not valid|API key expired", text))):
            return "auth"
        return "transient"


def resolve(provider: str, config: dict | None = None) -> Plan:
    """The plan for `provider` under the project's config.

    OpenRouter keeps its existing `systemone` endpoint and `jev-1.13` model until the config names another
    model; any other model goes to the `decisions` endpoint with data collection denied.
    """
    row, config = REGISTRY[provider], config or {}
    model = config.get("model") if isinstance(config.get("model"), str) and config.get("model") else None
    wire, endpoint = row["wire"], row["endpoint"]
    if provider == "openrouter" and model not in (None, row["default_model"]):
        wire, endpoint = "decisions", row["decisions_endpoint"]
    model = model or row["default_model"]
    threshold, calibrated = MODEL_THRESHOLDS.get(model, (DEFAULT_THRESHOLD, False))
    configured = config.get("threshold")
    if isinstance(configured, (int, float)) and not isinstance(configured, bool) and 0 < configured < 1:
        threshold = float(configured)
    return Plan(provider, model, wire, endpoint, threshold, calibrated)


def catalog(opener, *, limit: int = 60) -> list:
    """Decision models OpenRouter lists, as (id, prompt price per token). Keyless; `opener(url)` returns bytes."""
    data = json.loads(opener(REGISTRY["openrouter"]["catalog"])).get("data", [])
    rows = []
    for model in data:
        price = (model.get("pricing") or {}).get("prompt")
        rows.append((model.get("id"), float(price) if isinstance(price, str) and price else None))
    return [row for row in rows if isinstance(row[0], str)][:limit]


# --- key discovery -----------------------------------------------------------

def dotenv_value(path: Path, name: str) -> str | None:
    """The last assignment of `name` in a `.env` file, or None."""
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    found = None
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[7:]
        var, _, value = line.partition("=")
        if var.strip() == name:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            found = value or None
    return found


def discover_keys(env: dict, places: list, settings_env: dict | None = None) -> list:
    """Which known key variables are visible, and where. Presence only: no value is returned.

    `places` is [(label, directory)] in lookup order. A key in Claude Code's settings is reported but
    flagged as visible to Claude Code only.
    """
    rows = []
    for name in KEY_NAMES:
        sources = []
        if env.get(name):
            sources.append({"where": "environment", "claude_code_only": False})
        for label, directory in places:
            if dotenv_value(Path(directory) / ".env", name):
                sources.append({"where": label, "claude_code_only": False})
        if settings_env and settings_env.get(name):
            sources.append({"where": "Claude Code settings", "claude_code_only": True})
        providers = [p for p, row in REGISTRY.items() if name in row["env_vars"]]
        rows.append({"name": name, "providers": providers, "visible": bool(sources), "sources": sources})
    return rows


def self_test() -> bool:
    """Offline proof that every wire builds a request and reads a canned answer as the probability of TRUE."""
    canned = {
        "systemone": {"answers": {QUESTION_NAME: {"type": "noul", "noul": 0.7, "confidence": 0.99}}},
        "decisions": {"answers": {QUESTION_NAME: {"type": "noul", "noul": 0.7, "confidence": 0.99}}},
        "openai": {"answers": [{"type": "predicate", "name": QUESTION_NAME, "probability": 0.7}]},
        "gemini": {"answers": {QUESTION_NAME: {"type": "noul", "noul": 0.7, "confidence": 0.99}}},
    }
    for provider in REGISTRY:
        plan = resolve(provider)
        plans = [plan] + ([resolve(provider, {"model": "vendor/other-1"})] if provider == "openrouter" else [])
        for each in plans:
            body = each.body([{"k": "ok", "key": "x"}], "fail", "q?")
            if not isinstance(body, dict) or each.score(canned[each.wire]) != 0.7:
                return False
    return True
