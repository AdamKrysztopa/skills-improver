#!/usr/bin/env python3
"""Hook: Jev-assisted lesson detection (optional).

Watches a small, redacted window of recent events and asks Jev one question: does
this look like a lesson worth capturing? Jev only scores. On a high score the hook
tells the agent to run the `lessons` skill; the agent writes the entry, and the queue,
drain and archive take over unchanged.

One engine serves Claude Code, Codex and Antigravity: `lessons_runtime.py` (beside this file)
reduces each runtime's payload to the same event and renders the reply in the shape that runtime
accepts. State is one JSON document per repository under `$XDG_STATE_HOME/lessons-loop/<key>/`,
shared by every session, worktree and runtime of that loop. Calls are budgeted over a rolling 24
hours, and when detection stops for any reason the session is told once, with the time it resumes.

Hook mode fails open: every error path exits 0 and prints nothing a session could trip on
(Antigravity gets `{}`, or `{"decision": ""}` for Stop, because it needs valid JSON).
`--status [provider] [--probe]` is the one exception: it is run by a person, reports on stderr and
exits 1 when anything is wrong, including its own failure.

Measurement is off unless SKILL_IMPROVER_JEV_EVAL names a file: then one JSON line per Jev call,
nudge and queue write is appended there, and nothing else about the hook's behaviour changes.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import importlib.util
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None


def _load_sibling(name: str):
    path = Path(__file__).resolve().with_name(name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


try:
    R = _load_sibling("lessons_runtime")
except Exception:  # a half-installed loop must not break the session
    R = None
try:
    P = _load_sibling("lesson_providers")
except Exception:
    P = None

if P is not None:
    JevError = P.JevError
    PROVIDERS = {name: (row["endpoint"], row["default_model"], row["env_vars"][0]) for name, row in P.REGISTRY.items()}
else:
    class JevError(Exception):
        """A failed decision call; `kind` is auth, credit, transient, malformed or refusal."""

        def __init__(self, kind: str):
            super().__init__(kind)
            self.kind = kind

    PROVIDERS = {}

WORTHY_MIN = 0.6
WINDOW = 8
WINDOW_MAX_AGE_S = 6 * 3600
COOLDOWN_S = 600
MAX_NUDGES = 3
MAX_CALLS = 30
BUDGET_S = 86400
FIRED_TTL_S = 86400
SESSION_TTL_S = 7 * 86400
NOTICE_DEBOUNCE_S = 6 * 3600
OUTBOX_TTL_S = 12 * 3600
BLOCK_S = 6 * 3600
TIMEOUT_S = 2.0
LOCK_TIMEOUT_S = 1.0
STALE_S = 10
PAUSE_S = 1800
STATE_VERSION = 3
LEGACY_STATE_VERSIONS = (1, 2)
RUNTIME_CONTRACT = 4
PROVIDERS_CONTRACT = 1
LEASE_S = 30
SEEN_KEEP_S = 600
PROMPT_KEEP_S = WINDOW_MAX_AGE_S
PROMPT_KEYS_MAX = 256
MAX_STATE_BYTES = 512 * 1024
LOAD_LIMIT_BYTES = 1 << 20
MAX_TIME = 1e11
STATE_FILE = "jev-state.json"
CONFIG_FILE = "config.json"
RUNTIME_NAMES = ("claude", "codex", "antigravity")
EVAL_ENV = "SKILL_IMPROVER_JEV_EVAL"
EVENTS = (("PostToolUse", "Bash|Edit|Write|MultiEdit"), ("PostToolUseFailure", None), ("UserPromptSubmit", None))
PROJECT_SETTINGS = (".claude/settings.json", ".claude/settings.local.json")
_DEFAULT_USER_SETTINGS = Path.home() / ".claude" / "settings.json"
USER_SETTINGS = _DEFAULT_USER_SETTINGS
CAPTURE_COMMAND = "python3 scripts/lessons_graph.py capture --entry -"
SKILL_PATH = ".claude/skills/lessons/SKILL.md"
FAKE_ENV = "SKILL_IMPROVER_JEV_FAKE_SCORE"
FAKE_KEY = "fake-score-no-network"

QUESTION = (
    "Does this event history show a mistake, wrong assumption, drifted document or missing "
    "safeguard whose cause would likely recur in future work on this project unless it is "
    "written down as a lesson? Strong signals: the same failure surviving several fix attempts, "
    "the user correcting the same thing more than once, a documented claim or safeguard that "
    "does not do what it says. Routine iteration, typos, expected failing tests and one-off "
    "command errors are not lessons."
)

_SECRET = re.compile(
    r"""(?ix)
      (?:bearer|basic)\s+\S+
    | ["']?\b[\w-]*(?:key|token|secret|passw(?:or)?d|pwd)["']?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;&]+)
    | \b[A-Za-z0-9+/]{32,}={0,2}\b
    """
)
_EDIT_TOOLS = ("Edit", "Write", "MultiEdit")


def redact(text: str, limit: int) -> str:
    """Strip secret-shaped values, then truncate.

    Args:
        text: Raw text from a tool call or prompt.
        limit: Maximum characters kept after redaction.

    Returns:
        The redacted, truncated text.
    """
    return _SECRET.sub("[redacted]", text)[:limit]


def _relative(path: str, cwd: object) -> str:
    if isinstance(cwd, str) and cwd and path.startswith(cwd.rstrip("/") + "/"):
        return path[len(cwd.rstrip("/")) + 1:]
    return path


def _tool_key(tool: str, tool_input: dict, cwd: object) -> tuple[str, str]:
    command = tool_input.get("command")
    if tool == "Bash" and isinstance(command, str):
        return redact("Bash:" + " ".join(command.split()[:2]), 100), command
    path = tool_input.get("file_path")
    target = _relative(path, cwd) if isinstance(path, str) else ""
    return redact(f"{tool}:{target}", 200), target


_GRAPH_INVOCATION = re.compile(r"""(?:^|[\s/'"])(?:lessons_graph\.py|-[IBESsu]*m\s+['"]?lessons_graph)['"]?(?=\s|$)([^;&|\n]*)""")
_CAPTURE_ARGUMENT = re.compile(r"""(?:^|\s)['"]?(?:capture|--entry)['"]?(?=\s|=|$)""")
_CAPTURE_RECEIPT = re.compile(r"LESSONS_CAPTURE_V1 (q-[0-9a-f]{32}) (.{2,962})")


def capture_invocation(command):
    if not isinstance(command, str):
        return False
    command = command.replace(chr(92) + chr(10), "")
    return any(_CAPTURE_ARGUMENT.search(match[1]) for match in _GRAPH_INVOCATION.finditer(command))


def is_capture_command(payload):
    tool_input = payload.get("tool_input")
    return (payload.get("tool_name") == "Bash" and isinstance(tool_input, dict)
            and capture_invocation(tool_input.get("command")))


def capture_receipt(payload):
    result = payload.get("tool_response")
    if isinstance(result, dict):
        if result.get("interrupted") or result.get("exitCode", 0) != 0:
            return None
        result = result.get("stdout")
    if not isinstance(result, str):
        return None
    match = _CAPTURE_RECEIPT.fullmatch(result.rstrip("\r\n"))
    if not match:
        return None
    try:
        title = json.loads(match[2])
    except ValueError:
        return None
    if isinstance(title, str) and 1 <= len(title) <= 160 and len(title.splitlines()) == 1:
        return match[1], title
    return None


def is_capture_event(event, payload):
    return is_capture_command(payload) or (event == "PostToolUse" and payload.get("tool_name") == "Bash"
                                           and capture_receipt(payload) is not None)


def normalize(event: str, payload: dict) -> dict | None:
    """Reduce a hook payload to the compact event Jev sees, or None to skip it.

    Args:
        event: Hook event name.
        payload: The hook's stdin JSON.

    Returns:
        An event dict, or None for noise: interrupts, empty errors, short prompts and
        slash commands, and tools that carry no signal.
    """
    if event == "UserPromptSubmit":
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or len(prompt.strip()) < 12 or prompt.lstrip().startswith("/"):
            return None
        return {"k": "prompt", "text": redact(prompt.strip(), 300)}

    if is_capture_event(event, payload):
        return None
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    if not isinstance(tool, str) or not isinstance(tool_input, dict):
        return None
    key, target = _tool_key(tool, tool_input, payload.get("cwd"))

    if event == "PostToolUseFailure":
        error = payload.get("error")
        if not isinstance(error, str) or not error.strip() or payload.get("is_interrupt"):
            return None
        return {"k": "fail", "key": key, "cmd": redact(target, 100), "err": redact(error, 200)}
    if event == "PostToolUse" and tool == "Bash":
        return {"k": "ok", "key": key, "cmd": redact(target, 100)}
    if event == "PostToolUse" and tool in _EDIT_TOOLS:
        return {"k": "edit", "key": key.split(":", 1)[1]}
    return None


_FENCE = re.compile(r"(`{3,}|~{3,}).*?(?:\1|\Z)", re.S)


def normalize_reply(payload: dict) -> dict | None:
    """The assistant's last reply as a short context event, or None when it must not be sent.

    Code blocks become `[code]`, secrets are redacted, and the text is cut to 240 characters. A reply
    written under a continuation (a Stop hook already kept the agent going) or carrying a capture
    receipt is skipped. The event is context only: it never triggers a call.
    """
    text = payload.get("reply")
    if not isinstance(text, str) or payload.get("continuation") or "LESSONS_CAPTURE_V1" in text:
        return None
    text = " ".join(_FENCE.sub(" [code] ", text).split())
    return {"k": "reply", "text": redact(text, 240)} if text else None


def push(window: list[dict], ev: dict) -> list[dict]:
    """Append an event, keeping only the newest WINDOW events."""
    return (window + [ev])[-WINDOW:]


def signature(ev: dict) -> str:
    """A stable fingerprint for 'the same problem again': digits and paths stripped."""
    basis = ev.get("err") or ev.get("text") or ev.get("key") or ""
    basis = re.sub(r"0x[0-9a-f]+|\d+", "#", basis.lower())
    return re.sub(r"(/[\w.\-]+)+", "<path>", basis)[:80]


def build_body(model: str, window: list[dict], trigger: str) -> dict:
    """The Jev request body: one compact window, one yes/no question."""
    return {
        "model": model,
        "state": {"trigger": trigger, "events": _wire_events(window)},
        "questions": {"worthy": {"type": "noul", "instructions": QUESTION}},
    }


def _wire_events(window: list[dict]) -> list[dict]:
    return [{k: v for k, v in ev.items() if k != "t"} for ev in window if not capture_invocation(ev.get("cmd"))]


def plan_body(plan, window: list[dict], trigger: str) -> dict:
    """The request body `plan` expects for one window: the same events and question on every wire."""
    return plan.body(_wire_events(window), trigger, QUESTION)


def resolve_plan(provider: str, config: dict | None = None):
    """The provider's plan under the project's config.

    The legacy endpoint honours PROVIDERS, which tests redirect, and a `WORTHY_MIN` edited in this file
    (it survives an upgrade's three-way merge) stays the threshold there until the config sets one.
    """
    plan = P.resolve(provider, config)
    if plan.wire == "systemone":
        plan.endpoint = PROVIDERS[provider][0]
        if "threshold" not in (config or {}) and WORTHY_MIN != P.DEFAULT_THRESHOLD:
            plan.threshold = WORTHY_MIN
    return plan


def eligible(sig: str, session: dict, *, now: float, max_nudges: int = MAX_NUDGES) -> bool:
    """True when a nudge for this problem could still be emitted: not a repeat, not cooling, under the cap."""
    fired = session["fired"].get(sig)
    recent = [t for t in session["nudge_ts"] if now - t < BUDGET_S]
    return (fired is None or now - fired >= FIRED_TTL_S) and len(recent) < max_nudges \
        and now >= session["cooldown_until"]


def mark_fired(session: dict, sig: str, *, now: float) -> None:
    """Record a nudge so it is not repeated and the cooldown starts."""
    session["fired"] = {s: t for s, t in session["fired"].items() if now - t < FIRED_TTL_S}
    session["fired"][sig] = now
    session["nudge_ts"] = [t for t in session["nudge_ts"] if now - t < BUDGET_S] + [now]
    session["cooldown_until"] = now + COOLDOWN_S


def nudge_text(trigger: str, n_events: int, *, nudge_id: str = "", handoff: str = "") -> str:
    """The text the agent sees: stated as project fact, because Claude Code documents that text framed
    as an out-of-band command can trip prompt-injection defences and be shown to the user instead.

    `handoff` is `subagent` or `worktree` when the session is not the lead's own checkout: a subagent
    returns the lesson to its lead, a worktree session may do either.
    """
    what = "a tool failure" if trigger == "fail" else "your last prompt"
    text = (
        f"Possible lesson: the lesson detector Jev scored the last {n_events} events, ending at {what}, as "
        "likely worth capturing (Jev only detects; it never writes lessons). This project records a "
        "mistake whose cause would recur with the `lessons` skill, at the moment it is caught: one "
        "queue entry — What happened / Generalises to / Candidate home. The skill's filter applies: a "
        "cause that cannot be written as a one-sentence rule is routine and gets no entry."
    )
    tag = f" nudge {nudge_id}" if nudge_id else ""
    option = f" --nudge-id {nudge_id}" if nudge_id else ""
    command = f"{CAPTURE_COMMAND} --op-id <a fresh id>{option}"
    if handoff == "subagent":
        return text + (
            f" You are a subagent: do not capture into the lead's queue. If it qualifies, return it in your "
            f"`Lessons` handoff (the evidence, the one-sentence rule, a candidate home, a fresh op-id{tag}) and "
            f"the lead captures it once, in the integration checkout; the entry format is in `{SKILL_PATH}`.")
    own = (f" If it qualifies, write it as `{SKILL_PATH}` describes and run `{command}`; keep the receipt it prints.")
    if handoff == "worktree":
        return text + own + (" This is a linked worktree: if a lead integrates your work, return it in your "
                             f"`Lessons` handoff instead (evidence, rule, candidate home, op-id{tag}) and the lead "
                             "captures it once.")
    return text + own


# --- credentials --------------------------------------------------------------

def credential_snapshot(env: dict, project_dir: Path, places: list | None = None) -> dict:
    """The credentials this hook run can see, read once: {"env": {name: value}, "files": [{name: value}]}.

    One snapshot serves both the request and the scrubbing, so a `.env` rewritten mid-run cannot put a
    different key in the request than the one scrubbed from the stored window.
    """
    return {"env": {name: env[name] for name in P.KEY_NAMES if isinstance(env.get(name), str)},
            "files": [P.dotenv_values(place / ".env") for place in
                      (_dotenv_places(project_dir) if places is None else places)]}


def find_key(provider: str, env: dict, project_dir: Path, places: list | None = None,
             snapshot: dict | None = None) -> str | None:
    """Find the provider's API key: the process environment, then the seeded root's `.env`, then the main checkout's.

    Args:
        provider: A key of PROVIDERS.
        env: The process environment.
        project_dir: Any directory inside the project; the credential is looked up at its seeded root,
            never in the directory itself, because an agent's working directory is not the project.
        snapshot: A `credential_snapshot` to read from instead of the file system.

    Returns:
        The key, or None. Only the provider's own variable is ever read from `.env`. A linked
        worktree falls back to the main checkout's counterpart root, which git does not copy into it.
    """
    snapshot = snapshot or credential_snapshot(env, project_dir, places)
    names = P.REGISTRY[provider]["env_vars"]
    for name in names:
        if snapshot["env"].get(name):
            return snapshot["env"][name]
    for values in snapshot["files"]:
        for name in names:
            if values.get(name):
                return values[name]
    return None


def _dotenv_places(project_dir: Path) -> list:
    """The directories whose `.env` may hold a key: the seeded root, then the main checkout's."""
    try:
        root = R.seeded_root(project_dir) if R else None
        places = [root or Path(project_dir), R.main_checkout(project_dir) if R else None]
    except OSError:
        places = [Path(project_dir)]
    return list(dict.fromkeys(p for p in places if p is not None))


def known_keys(env: dict, project_dir: Path, places: list | None = None, snapshot: dict | None = None) -> list:
    """Every credential value this hook can see for any provider, longest first.

    Not only the selected provider's: a reply or prompt that quotes another provider's key must not
    leave it in a stored window or send it to a different provider.
    """
    snapshot = snapshot or credential_snapshot(env, project_dir, places)
    found = set(snapshot["env"].values())
    for values in snapshot["files"]:
        found.update(values.values())
    found.update({v.strip() for v in found})
    return sorted((v for v in found if len(v) >= 8), key=len, reverse=True)


def scrub_value(value, secrets: list):
    """`value` (text, or lists and dicts of it) with every secret replaced by [redacted], before any truncation."""
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[redacted]")
        return value
    if isinstance(value, list):
        return [scrub_value(v, secrets) for v in value]
    if isinstance(value, dict):
        return {k: scrub_value(v, secrets) for k, v in value.items()}
    return value


def key_fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


# --- Jev client ---------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the Authorization header to another host; treat it as an error."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class _HttpFailure(Exception):
    """An HTTP error status whose body, when one was needed, was read inside the deadline."""

    def __init__(self, status: int, body: bytes):
        super().__init__(status)
        self.status, self.body = status, body


_BODY_STATUSES = (400, 403, 429)


def _fetch(request, timeout: float, opener) -> bytes:
    """Open and read one response inside a single wall-clock deadline.

    Socket timeouts apply to each operation, so a server that keeps trickling bytes could hold a
    hook far past `timeout`. The work runs in a daemon thread that is abandoned at the deadline;
    an error response is read and closed there too, and only for the statuses a body can change.
    """
    box: dict = {}

    def work() -> None:
        try:
            with (opener or _OPENER.open)(request, timeout=timeout) as response:
                chunks, size = [], 0
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    size += len(chunk)
                    if size > 1 << 20:
                        raise TimeoutError("response too large")
                box["raw"] = b"".join(chunks)
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                if exc.code in _BODY_STATUSES:
                    body = exc.read(4096)
            except (OSError, http.client.HTTPException):
                pass
            finally:
                with contextlib.suppress(Exception):
                    exc.close()
            box["exc"] = _HttpFailure(exc.code, body)
        except BaseException as exc:  # handed to the caller, which classifies it
            box["exc"] = exc

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError("response did not finish in time")
    if "exc" in box:
        raise box["exc"]
    return box["raw"]


def call_jev(provider: str, key: str, body: dict, *, timeout: float = TIMEOUT_S, opener=None,
             plan=None) -> float:
    """POST one request to the provider and return the probability that the window is lesson-worthy.

    Args:
        provider: A key of PROVIDERS.
        key: The API key.
        body: A request body built for `plan` (build_body for the default plan).
        timeout: Seconds before giving up, for the whole exchange.
        opener: Injected for tests; defaults to a urllib opener that never follows redirects.
        plan: The provider plan; defaults to the provider's registry plan.

    Returns:
        The probability in [0, 1] that the answer is TRUE, never a confidence.

    Raises:
        JevError: On any failure, classified by `kind`. Its message never carries the key.
    """
    plan = plan or resolve_plan(provider)
    try:
        request = urllib.request.Request(plan.endpoint, json.dumps(body).encode("utf-8"), plan.headers(key),
                                         method="POST")
        raw = _fetch(request, timeout, opener)
    except JevError:
        raise
    except _HttpFailure as failure:
        raise JevError(plan.classify(failure.status, failure.body)) from None
    except (UnicodeEncodeError, ValueError):
        raise JevError("auth") from None
    except (OSError, http.client.HTTPException):
        raise JevError("transient") from None
    except Exception:
        raise JevError("transient") from None
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise JevError("malformed") from None
    return plan.score(parsed)


call_jev.wire_aware = True


def _send(transport, provider: str, key: str, body: dict, plan) -> float:
    """Call the transport; the real one is told which plan the body was built for, test doubles are not."""
    if getattr(transport, "wire_aware", False):
        return transport(provider, key, body, plan=plan)
    return transport(provider, key, body)


# --- configuration as Claude Code sees it -------------------------------------

def claude_config_dir(env: dict | None = None) -> Path:
    """Claude Code's profile: `CLAUDE_CONFIG_DIR` when it names an absolute path, else `~/.claude`."""
    value = str((os.environ if env is None else env).get("CLAUDE_CONFIG_DIR") or "")
    return Path(value) if os.path.isabs(value) else Path.home() / ".claude"


def settings_env(project_dir: Path, user_settings: Path | None = None) -> dict:
    """The `env` blocks Claude Code exports to hooks: user, project, then personal project settings."""
    merged: dict = {}
    user = USER_SETTINGS if USER_SETTINGS != _DEFAULT_USER_SETTINGS else claude_config_dir() / "settings.json"
    for path in (user_settings or user, *(Path(project_dir) / rel for rel in PROJECT_SETTINGS)):
        try:
            block = json.loads(path.read_text(encoding="utf-8")).get("env", {})
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(block, dict):
            merged.update({k: v for k, v in block.items() if isinstance(v, str)})
    return merged


def registered_events(project_dir: Path) -> dict:
    """{provider: {event, ...}} for every hook in the project's settings that runs this detector."""
    found: dict = {}
    for rel in PROJECT_SETTINGS:
        try:
            hooks = json.loads((Path(project_dir) / rel).read_text(encoding="utf-8")).get("hooks", {})
            for event, groups in hooks.items():
                for group in groups:
                    for hook in group.get("hooks", []):
                        match = re.search(r"lesson_detect\.py\"?\s+(\w+)", str(hook.get("command", "")))
                        if match and match.group(1) in PROVIDERS:
                            found.setdefault(match.group(1), set()).add(event)
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return found


# --- shared state -------------------------------------------------------------

class StateError(Exception):
    """The state document exists but cannot be trusted: nothing may be spent against it."""


def new_state() -> dict:
    """An empty project state: the rolling budget, the blocks and every session."""
    return {"v": STATE_VERSION, "call_ts": [], "pending": [], "errs": 0, "paused_until": 0, "paused_id": "",
            "blocked": {}, "last": None, "skips": {}, "sessions": {}}


def new_session(now: float = 0) -> dict:
    """An empty per-conversation record inside the project state."""
    return {"window": [], "fired": {}, "nudge_ts": [], "cooldown_until": 0, "outbox": [], "told": {},
            "seen": {}, "last_prompt_key": "", "prompt_keys": {}, "last_invocation": -1, "last_seen": now}


def _number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and abs(value) < MAX_TIME)


def _valid(entry: object, spec: dict) -> bool:
    """True for a dict holding every field of `spec` with its type ("num" or str)."""
    return isinstance(entry, dict) and all(
        name in entry and (_number(entry[name]) if kind == "num" else isinstance(entry[name], str))
        for name, kind in spec.items())


_BLOCK = {"id": "", "gen": "num", "kind": "", "since": "num", "provider": "", "key_fp": "", "retry_at": "num"}
_OUTBOX = {"id": "", "kind": "", "ep": "", "text": "", "t": "num"}
_TOLD = {"ep": "", "t": "num"}
_PENDING = {"id": "", "t": "num"}
_LAST = {"t": "num", "outcome": ""}
MAX_BLOCKS = 8
BLOCK_KEEP_S = 7 * 86400


def _coerce(data: dict, template: dict) -> dict:
    out = {}
    for name, default in template.items():
        value = data.get(name, default)
        if default is None:
            ok = value is None or isinstance(value, dict)
        elif _number(default):
            ok = _number(value)
        elif isinstance(default, str):
            ok = isinstance(value, str)
        else:
            ok = isinstance(value, type(default))
        out[name] = value if ok else default
    return out


def _clean_session(raw: object, now: float) -> dict:
    data = _coerce(raw if isinstance(raw, dict) else {}, new_session(now))
    data["window"] = [e for e in data["window"] if isinstance(e, dict) and _number(e.get("t"))
                      and now - e["t"] < WINDOW_MAX_AGE_S]
    data["nudge_ts"] = [t for t in data["nudge_ts"] if _number(t)]
    data["fired"] = {k: v for k, v in data["fired"].items() if _number(v)}
    data["outbox"] = [m for m in data["outbox"] if _valid(m, _OUTBOX)]
    for entry in data["outbox"]:
        for extra in ("lease", "until", "charge"):
            if extra in entry and not _number(entry[extra]):
                del entry[extra]
    data["prompt_keys"] = _recent_prompts({k: v for k, v in data["prompt_keys"].items() if isinstance(k, str)
                                           and _number(v)}, now)
    data["told"] = {k: v for k, v in data["told"].items() if _valid(v, _TOLD)}
    for told in data["told"].values():
        if not _number(told.get("gen", 0)):
            told["gen"] = 0
        if not isinstance(told.get("key", ""), str):
            told["key"] = ""
    data["seen"] = {k: v for k, v in data["seen"].items() if _number(v) and now - v < SEEN_KEEP_S}
    return data


def _recent_prompts(keys: dict, now: float) -> dict:
    """Identified prompts seen within the replay window, newest PROMPT_KEYS_MAX of them."""
    live = sorted(((k, t) for k, t in keys.items() if now - t < PROMPT_KEEP_S), key=lambda kt: kt[1])
    return dict(live[-PROMPT_KEYS_MAX:])


def _read_private(path: Path, limit: int = LOAD_LIMIT_BYTES) -> str | None:
    """The text of a private regular file this user owns; None when it does not exist."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StateError(f"{path.name} cannot be opened") from exc
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise StateError(f"{path.name} is not a private file of this user")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise StateError(f"{path.name} is too large")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StateError(f"{path.name} is not text") from exc


def prune_blocks(blocked: dict, now: float) -> dict:
    """Drop long-expired blocks, then expired ones beyond MAX_BLOCKS; a block still in force is never dropped."""
    kept = {k: b for k, b in blocked.items() if now < b["retry_at"] + BLOCK_KEEP_S}
    for key in sorted((k for k, b in kept.items() if now >= b["retry_at"]), key=lambda k: kept[k]["retry_at"]):
        if len(kept) <= MAX_BLOCKS:
            break
        del kept[key]
    return kept


def read_state(path: Path, *, now: float) -> tuple[dict, str]:
    """Load the project state through the one validated read path. Returns (state, "absent"|"legacy"|"current").

    A missing file, or one written by a supported earlier version, is an empty state. Anything else that
    is not a sound current document raises StateError: starting empty there would hand out a fresh paid
    quota. Accounting fields (calls, reservations, errors, pause, blocks) must be well formed; advisory
    fields (windows, notices, identities, skip counts) are repaired instead.
    """
    raw = _read_private(path)
    if raw is None:
        return new_state(), "absent"
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise StateError(f"{path.name} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise StateError(f"{path.name} is not a state document")
    version = data.get("v")
    if type(version) is int and version in LEGACY_STATE_VERSIONS:
        return new_state(), "legacy"
    if type(version) is not int or version != STATE_VERSION:
        raise StateError(f"{path.name} has an unsupported version")
    template = new_state()
    for name in ("call_ts", "pending", "blocked", "sessions"):
        if not isinstance(data.get(name), type(template[name])):
            raise StateError(f"{path.name} has a missing or damaged {name}")
    for name in ("errs", "paused_until"):
        if not _number(data.get(name)):
            raise StateError(f"{path.name} has a missing or damaged {name}")
    state = _coerce(data, template)
    if not all(_number(t) for t in state["call_ts"]) or not all(_valid(p, _PENDING) for p in state["pending"]) \
            or not all(isinstance(k, str) and _valid(b, _BLOCK) for k, b in state["blocked"].items()):
        raise StateError(f"{path.name} has damaged accounting")
    state["blocked"] = prune_blocks(state["blocked"], now)
    state["last"] = state["last"] if _valid(state["last"], _LAST) else None
    state["skips"] = {k: v for k, v in state["skips"].items() if isinstance(v, int) and not isinstance(v, bool)}
    sessions = {k: _clean_session(v, now) for k, v in state["sessions"].items() if isinstance(k, str)}
    state["sessions"] = {k: s for k, s in sessions.items() if now - s["last_seen"] <= SESSION_TTL_S}
    return state, "current"


def load_state(path: Path, *, now: float) -> dict:
    """The project state (see `read_state`)."""
    return read_state(path, now=now)[0]


def _live(session: dict, reference: float) -> bool:
    """A session whose accounting still matters: a nudge charge in the rolling day, a cooldown, a queued
    or acknowledged notice. Dropping it would hand out its allowance again or lose what it was owed."""
    return bool(session["outbox"] or session["told"] or session["cooldown_until"] > reference
                or any(reference - t < BUDGET_S for t in session["nudge_ts"]))


def _bounded(state: dict) -> dict:
    """The state trimmed to MAX_STATE_BYTES by dropping advisory data only, never charges or blocks.

    Order: event identities, event windows, then whole sessions with no live accounting, least recently
    seen first. A session with a live nudge charge, cooldown or notice is never dropped. If that is
    still too big the caller refuses to replace the readable file (see `save_state`).
    """
    def size() -> int:
        return len(json.dumps(state))

    if size() <= MAX_STATE_BYTES:
        return state
    reference = max((x["last_seen"] for x in state["sessions"].values()), default=0)
    for session in state["sessions"].values():
        _expire_outbox(session, reference)
    if size() <= MAX_STATE_BYTES:
        return state
    for field in ("seen", "prompt_keys", "window"):
        for session in state["sessions"].values():
            session[field] = [] if field == "window" else {}
        if size() <= MAX_STATE_BYTES:
            return state
    for key in sorted(state["sessions"], key=lambda k: state["sessions"][k]["last_seen"]):
        if _live(state["sessions"][key], reference):
            continue
        del state["sessions"][key]
        if size() <= MAX_STATE_BYTES:
            break
    return state


def save_state(path: Path, state: dict) -> None:
    """Write state atomically with owner-only permissions, bounded in size (see `_bounded`)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name("%s.%d.%d.tmp" % (path.name, os.getpid(), threading.get_ident()))
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        text = json.dumps(_bounded(state))
        if len(text) > LOAD_LIMIT_BYTES:
            raise OSError("state would be too large to read back; the previous file is kept")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(str(tmp), str(path))
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def load_config(state_dir: Path) -> dict:
    """The project's config.json, reduced to the fields the detector reads, each checked for type.

    `provider` is a known provider or "off" and is absent when the project never chose one; `runtimes`
    says where detection may run (each true unless the file says false). An untrusted or unreadable
    file is treated as absent: the defaults apply, and nothing in it is spent on.
    """
    try:
        raw = json.loads(_read_private(Path(state_dir) / CONFIG_FILE) or "{}")
    except (StateError, ValueError, RecursionError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    config = {"max_calls": MAX_CALLS, "max_nudges": MAX_NUDGES, "include_reply": raw.get("include_reply") is True}
    flags = raw.get("runtimes") if isinstance(raw.get("runtimes"), dict) else {}
    config["runtimes"] = {name: flags.get(name) is not False for name in RUNTIME_NAMES}
    if raw.get("provider") == "off" or raw.get("provider") in PROVIDERS:
        config["provider"] = raw["provider"]
    for name in ("max_calls", "max_nudges"):
        value = raw.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            config[name] = value
    if isinstance(raw.get("model"), str) and raw["model"].strip():
        config["model"] = raw["model"].strip()
    if _number(raw.get("threshold")) and 0 < raw["threshold"] < 1:
        config["threshold"] = float(raw["threshold"])
    return config


def effective_provider(argv_provider: str, config: dict, runtime: str) -> str:
    """The provider this hook may call, or "" for none.

    The project's config is the consent record: "off" or a runtime switched off there stops every call,
    and a provider named there wins over the one on a pre-1.6 hook command line.
    """
    if config.get("provider") == "off" or not config["runtimes"].get(runtime, True):
        return ""
    return config.get("provider") or argv_provider


def load_limits(state_dir: Path) -> dict:
    """The call and nudge caps: the project's config.json when it sets them, else the defaults."""
    config = load_config(state_dir)
    return {"max_calls": config["max_calls"], "max_nudges": config["max_nudges"]}


@contextlib.contextmanager
def locked(path: Path, *, timeout: float = LOCK_TIMEOUT_S):
    """Serialise one read-modify-write of `path` across parallel hooks. Yields False when it cannot.

    A lock that cannot be taken (timeout, a filesystem without flock, no fcntl, a lock file that is
    not ours) yields False: the caller must not spend, because an unserialised budget could be overspent.
    """
    if fcntl is None:
        yield False
        return
    lock = path.with_suffix(".lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(str(lock), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError:
        yield False
        return
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        yield False
        return
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                yield False
                return
            time.sleep(0.01)
        except OSError:
            os.close(fd)
            yield False
            return
    try:
        yield True
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def default_state_dir(project_dir: Path | str | None = None) -> Path:
    """This repository's state directory under XDG state home: shared by its worktrees, outside the repo."""
    return R.state_dir(project_dir or os.environ.get("CLAUDE_PROJECT_DIR") or ".")


def _sweep(state_dir: Path, now: float) -> None:
    for old in Path(state_dir).glob("*.tmp"):
        try:
            if now - old.stat().st_mtime > 3600:
                old.unlink()
        except OSError:
            pass


# --- optional measurement -----------------------------------------------------

def _noop(_record: dict) -> None:
    return None


def _quiet(*_args, **_fields) -> None:
    return None


def eval_logger(env: dict, project_dir: Path, session: str, now: float):
    """A function that appends one record to the file SKILL_IMPROVER_JEV_EVAL names, or a no-op.

    Records carry counts, scores and event kinds, plus the title line of a queue entry; never a
    prompt, command, error text or key. Any failure to write is swallowed.
    """
    target = env.get(EVAL_ENV)
    if not target:
        return _noop
    path = Path(project_dir) / target

    def log(record: dict) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"t": int(now), "s": session, **record}) + "\n")
        except OSError:
            pass

    return log


def queue_titles(tool_input: dict) -> list[str]:
    """The `### title` lines a queue edit adds, redacted and short."""
    chunks = [tool_input.get("new_string"), tool_input.get("content")]
    chunks += [e.get("new_string") for e in tool_input.get("edits") or [] if isinstance(e, dict)]
    return [redact(line[4:].strip(), 80) for chunk in chunks if isinstance(chunk, str)
            for line in chunk.splitlines() if line.startswith("### ")][:3]


# --- notices ------------------------------------------------------------------

def _when(t: float) -> str:
    moment = datetime.fromtimestamp(t).astimezone()
    return f"{moment.day} {moment:%b %H:%M %Z}".strip()


def next_slot(timestamps: list, cap: int, now: float) -> float:
    """When a rolling budget of `cap` next has room: the call that, once it ages out, leaves `cap - 1`."""
    live = sorted(t for t in timestamps if now - t < BUDGET_S)
    return live[len(live) - cap] + BUDGET_S if cap > 0 and len(live) >= cap else now


def _key_names(provider: str) -> str:
    return " or ".join(P.REGISTRY[provider]["env_vars"])


def _keep_capturing() -> str:
    return f"Keep capturing lessons yourself: {CAPTURE_COMMAND}."


def _notice(kind: str, name: str, *, provider: str, limits: dict, doc: dict, session: dict, runtime: str,
            now: float) -> str:
    if kind == "budget_calls":
        return (f"Lesson detection paused for {name}: all {limits['max_calls']} calls of the last 24h used. "
                f"Next slot {_when(next_slot(doc['call_ts'], limits['max_calls'], now))}. {_keep_capturing()}")
    if kind == "budget_nudges":
        return (f"Lesson detection for this session is used up: {limits['max_nudges']} nudges in the last 24h. "
                f"Next slot {_when(next_slot(session['nudge_ts'], limits['max_nudges'], now))}. {_keep_capturing()}")
    if kind == "paused":
        return (f"Lesson detection paused for {name} after repeated failed calls to {provider}. "
                f"It tries again at {_when(doc['paused_until'])}. {_keep_capturing()}")
    if kind in ("blocked_auth", "blocked_credit"):
        why = "has no credit left" if kind == "blocked_credit" else "rejected the API key"
        return (f"Jev-assisted lesson detection is paused: {provider} {why}. The lessons loop itself is "
                "unaffected. Tell the user; they can top up or replace the key, or turn the feature off by "
                f"re-running /skill-improver:seed-lessons and choosing Off. {_keep_capturing()}")
    if kind == "no_key":
        return (f"Lesson detection is on for {name} but no {_key_names(provider)} is visible to this "
                f"{runtime} session, so nothing is scored. {_keep_capturing()}")
    return f"Lesson detection for {name}: {kind}. {_keep_capturing()}"


_ROLLING = ("budget_calls", "budget_nudges")


def _told_key(kind: str, provider: str) -> str:
    """Notices about a missing key are kept per provider; every other kind has one slot per session."""
    return f"no_key:{provider}" if kind == "no_key" else kind


def _queue(session: dict, kind: str, text: str, now: float, *, user: bool, ep: str = "",
           until: float | None = None, charge: float | None = None) -> None:
    """Queue a message. `until` is when it stops being true; `charge` is the nudge charge it stands for."""
    entry = {"id": uuid.uuid4().hex, "kind": kind, "ep": ep, "text": text, "t": now, "user": user}
    if until is not None:
        entry["until"] = until
    if charge is not None:
        entry["charge"] = charge
    session["outbox"].append(entry)


def _episode(doc: dict, session: dict, reason: str, provider: str, key_fp: str) -> str:
    """The id of the episode a notice belongs to: stable while the condition lasts, new when it recurs."""
    if reason == "no_key":
        return session["told"].get(_told_key(reason, provider), {}).get("ep") or uuid.uuid4().hex
    if reason == "paused":
        return doc["paused_id"]
    if reason.startswith("blocked_"):
        return doc["blocked"].get(_block_key(provider, key_fp), {}).get("id", "")
    return ""


def _drop_pending(session: dict, kind: str) -> None:
    session["outbox"] = [m for m in session["outbox"] if m["kind"] != kind]


def _notify(doc: dict, session: dict, kind: str, now: float, *, ep: str, blockkey: str = "", **context) -> bool:
    """Queue one notice for this session, unless it already has one for this episode. True when one was queued."""
    slot = _told_key(kind, context["provider"])
    gen = doc["blocked"].get(blockkey, {}).get("gen", 0) if blockkey else 0
    told = session["told"].get(slot)
    if told and told["ep"] == ep and not (kind in _ROLLING and now - told["t"] >= NOTICE_DEBOUNCE_S):
        told["gen"] = gen
        return False
    if kind.startswith("blocked_"):
        other = "blocked_credit" if kind == "blocked_auth" else "blocked_auth"
        session["told"].pop(other, None)
        _drop_pending(session, other)
    _drop_pending(session, slot)
    session["told"][slot] = {"ep": ep, "t": now, "key": blockkey, "gen": gen}
    until = None
    if kind == "budget_calls":
        until = next_slot(doc["call_ts"], context["limits"]["max_calls"], now)
    elif kind == "budget_nudges":
        until = next_slot(session["nudge_ts"], context["limits"]["max_nudges"], now)
    _queue(session, slot, _notice(kind, session=session, doc=doc, now=now, **context), now, user=True, ep=ep,
           until=until)
    return True


def _recover(session: dict, name: str, now: float, resolved) -> None:
    """End this session's stop notices that `resolved(slot, told)` says are over.

    Only a session that was shown the notice is told it is over; one that never saw it just forgets it.
    """
    shown = False
    for slot, told in list(session["told"].items()):
        if (slot.startswith("no_key") or slot.startswith("blocked_")) and resolved(slot, told):
            del session["told"][slot]
            _drop_pending(session, slot)
            shown = shown or bool(told.get("delivered"))
    if shown and not any(m["kind"] == "resume" for m in session["outbox"]):
        _queue(session, "resume", f"Lesson detection resumed for {name}.", now, user=True)


def _release(session: dict, entry: dict) -> None:
    """A nudge that was earned but never delivered gives its charge back."""
    charge = entry.get("charge")
    if charge is not None and charge in session["nudge_ts"]:
        session["nudge_ts"].remove(charge)


def _retire(session: dict, entry: dict) -> None:
    """Drop a queued message that is no longer true and forget that its session was told, so a
    condition that lasts is announced again. A nudge that was printed keeps its charge: it may have been shown."""
    if not entry.get("emitted"):
        _release(session, entry)
    told = session["told"].get(entry["kind"])
    if told and told["ep"] == entry["ep"]:
        del session["told"][entry["kind"]]


def _expire_outbox(session: dict, now: float) -> None:
    """Retire notices too old to still be true. Runs before the current event is judged."""
    keep = []
    for entry in session["outbox"]:
        if now - entry["t"] < OUTBOX_TTL_S:
            keep.append(entry)
        else:
            _retire(session, entry)
    session["outbox"] = keep


def _still_true(entry: dict, doc: dict, now: float, session: dict | None = None,
                limits: dict | None = None) -> bool:
    """Whether a queued notice still describes the present: a pause not yet over, a block still held,
    a budget slot not yet reopened and the budget still full."""
    if entry["kind"] == "paused":
        return entry["ep"] == doc["paused_id"] and now < doc["paused_until"]
    if entry["kind"].startswith("blocked_"):
        return any(b["id"] == entry["ep"] and now < b["retry_at"] for b in doc["blocked"].values())
    if "until" in entry and now >= entry["until"]:
        return False
    if limits and entry["kind"] == "budget_calls":
        return len([t for t in doc["call_ts"] if now - t < BUDGET_S]) >= limits["max_calls"]
    if limits and session is not None and entry["kind"] == "budget_nudges":
        return len([t for t in session["nudge_ts"] if now - t < BUDGET_S]) >= limits["max_nudges"]
    return True


def _retire_stale(session: dict, doc: dict, now: float, limits: dict) -> None:
    """Retire queued notices that no longer describe the present. Runs before the current event is judged,
    so a condition that still holds (or holds again) is announced afresh instead of being swallowed."""
    keep = []
    for entry in session["outbox"]:
        if _still_true(entry, doc, now, session, limits):
            keep.append(entry)
        else:
            _retire(session, entry)
    session["outbox"] = keep


def _flush(session: dict, now: float, doc: dict, context: dict | None = None) -> tuple[list[dict], list[str]]:
    """The outbox as messages for this event, leasing each entry for LEASE_S seconds.

    An entry stays queued until the caller confirms delivery. A lease keeps a concurrent carrier from
    printing the same entry; if the first carrier dies, the lease lapses and a later one takes over.
    A deferred nudge is charged when it is shown, so the rolling cap counts when it was shown; showing it
    again after a lapsed lease is another charge and needs room under the cap. A budget notice is worded
    from the ledger as it stands after those charges.
    """
    limits = context["limits"] if context else None
    sending = []
    for entry in list(session["outbox"]):
        if not _still_true(entry, doc, now, session, limits):
            session["outbox"].remove(entry)
            _retire(session, entry)
            continue
        if (entry.get("lease") or 0) > now:
            continue
        if entry.get("charge") is not None:
            if entry.get("emitted"):
                live = [t for t in session["nudge_ts"] if now - t < BUDGET_S]
                if limits and len(live) >= limits["max_nudges"]:
                    continue
            else:
                _release(session, entry)
            session["nudge_ts"].append(now)
            entry["charge"], entry["emitted"] = now, True
        entry["lease"] = now + LEASE_S
        sending.append(entry)
    messages = []
    for entry in sending:
        if entry["kind"] == "budget_nudges" and context:
            entry["until"] = next_slot(session["nudge_ts"], limits["max_nudges"], now)
            entry["text"] = _notice("budget_nudges", context["name"], provider=context["provider"], limits=limits,
                                    doc=doc, session=session, runtime=context["runtime"], now=now)
        messages.append({"text": entry["text"], "user": bool(entry.get("user"))})
    return messages, [entry["id"] for entry in sending]


def acknowledge(state_dir: Path, ids: list, now: float) -> None:
    """Remove delivered notices from their outboxes and record that their sessions were told."""
    if not ids:
        return
    path = Path(state_dir) / STATE_FILE
    with contextlib.suppress(OSError, StateError):
        with locked(path) as ok:
            if not ok:
                return
            doc = load_state(path, now=now)
            for session in doc["sessions"].values():
                for entry in [m for m in session["outbox"] if m["id"] in ids]:
                    session["outbox"].remove(entry)
                    told = session["told"].get(entry["kind"])
                    if told and told["ep"] == entry["ep"]:
                        told["delivered"] = True
            save_state(path, doc)


# --- the hook -----------------------------------------------------------------

def _save(path: Path, state: dict) -> bool:
    try:
        save_state(path, state)
    except OSError:
        return False
    return True


def _skip(doc: dict, reason: str) -> None:
    doc["skips"][reason] = doc["skips"].get(reason, 0) + 1
    if len(doc["skips"]) > 32:
        doc["skips"].pop(next(iter(doc["skips"])))


def _block_key(provider: str, key_fp: str) -> str:
    return f"{provider}:{key_fp}"


def active_block(doc: dict, provider: str, key_fp: str, now: float) -> dict | None:
    """The block recorded for exactly this provider and key, while its retry time is still ahead."""
    block = doc["blocked"].get(_block_key(provider, key_fp))
    return block if block and now < block["retry_at"] else None


def _pause(doc: dict, since: float) -> None:
    """Pause detection for PAUSE_S from `since` (a reaped failure counts from when its reservation expired)."""
    doc["paused_until"], doc["paused_id"], doc["errs"] = since + PAUSE_S, uuid.uuid4().hex, 0


def _reap(doc: dict, now: float) -> None:
    """A reservation never settled means its hook was killed: count it as one error, then maybe pause."""
    dead = [p for p in doc["pending"] if now - p["t"] >= STALE_S]
    doc["pending"] = [p for p in doc["pending"] if now - p["t"] < STALE_S]
    doc["errs"] += len(dead)
    if doc["errs"] >= 3:
        _pause(doc, max((p["t"] + STALE_S for p in dead), default=now))


def _claim(doc: dict, now: float, limits: dict, *, block: dict | None = None,
           seen: dict | None = None) -> str | None:
    """Under the lock: take one call from the rolling budget and return its reservation id, or None.

    The reservation remembers which generation of the credential's block (if any) it saw.
    """
    _reap(doc, now)
    doc["call_ts"] = [t for t in doc["call_ts"] if now - t < BUDGET_S]
    if len(doc["call_ts"]) >= limits["max_calls"]:
        return None
    reservation = uuid.uuid4().hex
    doc["pending"].append({"id": reservation, "t": now, "block": block["id"] if block else "",
                           "gen": block["gen"] if block else 0, "seen": seen or {}})
    doc["call_ts"].append(now)
    return reservation


def _reserve(doc: dict, session: dict, ev: dict, provider: str, key_fp: str, limits: dict,
             now: float) -> tuple[str | None, str | None]:
    """Under the lock: claim one call from the budget, or say why not. Returns (reservation id, reason)."""
    session["nudge_ts"] = [t for t in session["nudge_ts"] if now - t < BUDGET_S]
    if len(session["nudge_ts"]) >= limits["max_nudges"]:
        return None, "budget_nudges"
    if not eligible(signature(ev), session, now=now, max_nudges=limits["max_nudges"]):
        return None, "ineligible"
    block = doc["blocked"].get(_block_key(provider, key_fp))
    if block and now < block["retry_at"]:
        return None, "blocked_" + block["kind"]
    _reap(doc, now)
    if now < doc["paused_until"]:
        return None, "paused"
    observed = {slot: [told["ep"], told.get("gen", 0)] for slot, told in session["told"].items()
                if slot.startswith("blocked_")}
    reservation = _claim(doc, now, limits, block=block, seen=observed)
    return (reservation, None) if reservation else (None, "budget_calls")


def _set_block(doc: dict, kind: str, provider: str, key_fp: str, now: float) -> dict:
    """Record a blocking failure. The episode id is kept while the same kind of failure continues; the
    generation changes every time, so a call that started before this failure cannot lift the block."""
    key = _block_key(provider, key_fp)
    block = doc["blocked"].get(key)
    if not block or block["kind"] != kind:
        block = {"id": uuid.uuid4().hex, "gen": 0, "kind": kind, "since": now, "provider": provider,
                 "key_fp": key_fp, "retry_at": now}
    block["gen"] += 1
    block["retry_at"] = now + BLOCK_S
    doc["blocked"][key] = block
    doc["blocked"] = prune_blocks(doc["blocked"], now)
    return block


def _apply_result(doc: dict, reservation: str, provider: str, key_fp: str, score: float | None,
                  exc: JevError | None, now: float, threshold: float = WORTHY_MIN) -> dict | None:
    """Under the lock: record one call's outcome. None when the reservation was already reaped as killed."""
    pending = next((p for p in doc["pending"] if p["id"] == reservation), None)
    if pending is None:
        return None
    doc["pending"].remove(pending)
    seen = pending.get("seen")
    result = {"block": None, "cleared": None, "paused": False, "seen": seen if isinstance(seen, dict) else {}}
    if exc is not None:
        doc["last"] = {"t": int(now), "outcome": "error:" + exc.kind}
        if exc.kind in ("credit", "auth"):
            result["block"] = _set_block(doc, exc.kind, provider, key_fp, now)
        else:
            doc["errs"] += 1
            if doc["errs"] >= 3:
                _pause(doc, now)
                result["paused"] = True
        return result
    doc["errs"] = 0
    doc["paused_until"], doc["paused_id"] = 0, ""
    doc["last"] = {"t": int(now), "outcome": "positive" if score >= threshold else "negative"}
    block = doc["blocked"].get(_block_key(provider, key_fp))
    if block and (pending.get("block"), pending.get("gen")) == (block["id"], block["gen"]):
        del doc["blocked"][_block_key(provider, key_fp)]
        result["cleared"] = block["id"]
    return result


def recover_after_success(doc: dict, session: dict, provider: str, key_fp: str, cleared: str | None,
                          name: str, now: float, seen: dict | None = None) -> None:
    """After a successful call: end this session's stop notices that the call really settles, and the
    block-notices of other sessions when the call lifted the block they were told about.

    A block this session was told about is over when it was lifted, or when this call used a different
    credential and was reserved while that very notice, at that block generation, was already shown (a
    rotation this session confirmed). A success that started before the notice, or before the block was
    renewed, or that left the block in force, settles nothing.
    """
    here = _block_key(provider, key_fp)

    def mine(slot: str, told: dict) -> bool:
        if slot.startswith("no_key"):
            return slot == _told_key("no_key", provider)
        if told.get("key") != here:
            observed = (seen or {}).get(slot)
            if observed != [told["ep"], told.get("gen", 0)]:
                return False
            live = doc["blocked"].get(told.get("key", ""))
            return not (live and live["id"] == told["ep"] and live["gen"] != observed[1] and now < live["retry_at"])
        return active_block(doc, provider, key_fp, now) is None

    _recover(session, name, now, mine)
    if cleared:
        for other in doc["sessions"].values():
            if other is not session:
                _recover(other, name, now, lambda slot, told: slot.startswith("blocked_") and told["ep"] == cleared)


def _settle(doc: dict, session: dict, reservation: str, ev: dict, *, provider: str, key_fp: str, runtime: str,
            name: str, score: float | None, exc: JevError | None, now: float, limits: dict,
            log=_noop, threshold: float = WORTHY_MIN, note=_quiet, handoff: str = "") -> list[dict]:
    """Under the lock, on freshly re-read state: record the outcome and return the messages it earns.

    `note(stage, **fields)` receives the funnel stages this settles: notices and the nudge."""
    result = _apply_result(doc, reservation, provider, key_fp, score, exc, now, threshold)
    if result is None:
        return []
    context = {"name": name, "provider": provider, "limits": limits, "runtime": runtime}
    if exc is not None:
        log({"e": "call", "trigger": ev["k"], "outcome": "error:" + exc.kind})
        if result["block"]:
            if _notify(doc, session, "blocked_" + exc.kind, now, ep=result["block"]["id"],
                       blockkey=_block_key(provider, key_fp), **context):
                note("notice", kind="blocked_" + exc.kind)
        elif result["paused"]:
            if _notify(doc, session, "paused", now, ep=doc["paused_id"], **context):
                note("notice", kind="paused")
        return []
    log({"e": "call", "trigger": ev["k"], "score": round(score, 3), "outcome": doc["last"]["outcome"]})
    recover_after_success(doc, session, provider, key_fp, result["cleared"], name, now, result["seen"])
    sig = signature(ev)
    if score < threshold or not eligible(sig, session, now=now, max_nudges=limits["max_nudges"]):
        return []
    mark_fired(session, sig, now=now)
    nudge_id = "n-" + uuid.uuid4().hex[:12]
    log({"e": "nudge", "trigger": ev["k"], "events": len(session["window"]), "nudge": nudge_id})
    note("nudged", trigger=ev["k"], nudge=nudge_id)
    return [{"text": nudge_text(ev["k"], len(session["window"]), nudge_id=nudge_id, handoff=handoff),
             "user": False}]


def _fresh(window: list[dict], now: float) -> list[dict]:
    return [e for e in window if now - e.get("t", now) < WINDOW_MAX_AGE_S]


def _duplicate(session: dict, event, now: float) -> bool:
    identity, span = R.event_identity(event)
    seen = session["seen"]
    again = identity in seen and now - seen[identity] <= span
    if not again:
        seen[identity] = now
    for stale in [k for k, t in seen.items() if now - t >= SEEN_KEEP_S]:
        del seen[stale]
    if len(seen) > 64:
        for stale in sorted(seen, key=seen.get)[:len(seen) - 64]:
            del seen[stale]
    return again


def _event_name(runtime: str, payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    name = payload.get("hookEventName" if runtime == "antigravity" else "hook_event_name")
    return name if isinstance(name, str) else ""


def fake_score(env: dict) -> float | None:
    """The fixed score SKILL_IMPROVER_JEV_FAKE_SCORE names, for a no-cost canary of the whole path; else None."""
    try:
        value = float(env.get(FAKE_ENV, ""))
    except (TypeError, ValueError):
        return None
    return value if 0.0 <= value <= 1.0 else None


def run_event(event: str | None, payload: dict, provider: str, *, env: dict, project_dir: Path,
              state_dir: Path, now: float, transport=call_jev, runtime: str = "claude",
              limits: dict | None = None) -> tuple[dict | None, list[str]]:
    """Handle one hook event. Returns (hook output, ids of the queued notices that output carries).

    The notices stay queued until `acknowledge` is called with their ids, after the output is written:
    a hook killed before that point repeats them rather than losing them. Every stage the event passes
    through is also written, without any content, to the daily funnel next to the state document.
    A fake score makes the funnel records verification records, so a canary never counts as work.
    """
    funnel: list[dict] = []
    try:
        return _run_event(event, payload, provider, env=env, project_dir=project_dir, state_dir=state_dir,
                          now=now, transport=transport, runtime=runtime, limits=limits, funnel=funnel)
    finally:
        if funnel and R is not None:
            R.funnel_append(state_dir, funnel, now=now,
                            env={**env, R.VERIFY_ENV: "1"} if fake_score(env) is not None else env)


def _run_event(event, payload, provider, *, env, project_dir, state_dir, now, transport, runtime, limits, funnel):
    tags: dict = {}

    def note(stage: str, **fields) -> None:
        funnel.append({"stage": stage, "runtime": runtime, **tags, **fields})

    raw = dict(payload) if isinstance(payload, dict) else {}
    if event:
        raw["hookEventName" if runtime == "antigravity" else "hook_event_name"] = event
    ev = R.parse(runtime, raw)
    if ev is None:
        return R.render(runtime, _event_name(runtime, raw), []), []
    session_id = re.sub(r"[^\w.-]", "_", str(ev.session))[:64]
    log = eval_logger(env, project_dir, session_id[:36], now)
    quiet = (R.render(runtime, ev.name, []), [])
    note("delivered", event=ev.name)
    if is_capture_event(ev.name, ev.payload):
        note("skipped", reason="capture_event")
        if ev.name == "PostToolUse" and env.get(EVAL_ENV):
            receipt = capture_receipt(ev.payload)
            if receipt:
                queue_id, title = receipt
                log({"e": "queue_write", "queue_id": queue_id, "titles": [redact(title, 80)]})
        return quiet

    try:
        R.ensure_private_dir(state_dir)
    except OSError:
        note("skipped", reason="state_unavailable")
        return quiet
    path = Path(state_dir) / STATE_FILE
    config = load_config(state_dir)
    limits = limits or {"max_calls": config["max_calls"], "max_nudges": config["max_nudges"]}
    plan = resolve_plan(provider, config)
    tags.update({"provider": plan.provider, "model": plan.model, "threshold": plan.threshold,
                 "calibrated": plan.calibrated})
    plain_log = log

    def log(record: dict) -> None:
        plain_log({**tags, **record} if record.get("e") in ("call", "nudge") else record)

    skey = R.session_key(runtime, ev.session)
    name = R.project_name(project_dir)
    places = _dotenv_places(project_dir)
    snapshot = credential_snapshot(env, project_dir, places)
    key = find_key(provider, env, project_dir, places, snapshot)
    canary = fake_score(env)
    if canary is not None:
        key, transport = key or FAKE_KEY, lambda *_args, **_kwargs: canary
    key_fp = key_fingerprint(key) if key else ""
    context = {"name": name, "provider": provider, "limits": limits, "runtime": runtime}
    secrets = known_keys(env, project_dir, places, snapshot)
    ev.payload = scrub_value(ev.payload, secrets)
    replies = config["include_reply"]

    def outgoing(events: list) -> list:
        return [e for e in scrub_value(events, secrets) if replies or e.get("k") != "reply"]

    def skip(doc: dict, reason: str) -> None:
        _skip(doc, reason)
        note("skipped", reason=reason)

    with locked(path) as ok:
        if not ok:
            note("skipped", reason="state_locked")
            return quiet
        try:
            doc = load_state(path, now=now)
        except StateError:
            note("skipped", reason="state_unreadable")
            return quiet
        session = doc["sessions"].setdefault(skey, new_session(now))
        session["last_seen"] = now
        session["window"] = outgoing(_fresh(session["window"], now))
        for each in doc["sessions"].values():
            _expire_outbox(each, now)
            _retire_stale(each, doc, now, limits)
        repeat = _duplicate(session, ev, now)
        effective, compact, reservation, reason = ev.effective, None, None, None
        if repeat:
            skip(doc, "duplicate")
        else:
            if ev.name == "PreInvocation":
                if ev.execution:
                    fresh = bool(ev.prompt_key) and ev.prompt_key not in session["prompt_keys"]
                else:
                    fresh = bool(ev.prompt_key) and (ev.prompt_key != session["last_prompt_key"]
                                                     or 0 <= ev.invocation < session["last_invocation"])
                if fresh:
                    session["prompt_keys"][ev.prompt_key] = now
                session["prompt_keys"] = _recent_prompts(session["prompt_keys"], now)
                session["last_prompt_key"], session["last_invocation"] = ev.prompt_key, ev.invocation
                effective = "UserPromptSubmit" if fresh else "PreInvocation"
            for why in (["workspace_ambiguous"] if ev.ambiguous else []) + ([ev.skip] if ev.skip else []):
                skip(doc, why)
            if ev.name == "Stop":
                compact = normalize_reply(ev.payload) if config["include_reply"] and not ev.ambiguous else None
            else:
                compact = None if ev.ambiguous else normalize(effective, ev.payload)
            if compact is not None and compact["k"] == "ok" and ev.skip:
                compact["k"] = "ran"
            trigger = compact is not None and compact["k"] in ("fail", "prompt")
            if compact is not None and key:
                compact["t"] = now
                session["window"] = push(session["window"], compact)
            if trigger and not key:
                reason = "no_key"
            elif trigger:
                reservation, reason = _reserve(doc, session, compact, provider, key_fp, limits, now)
        if reason:
            skip(doc, reason)
            if reason != "ineligible" and _notify(
                    doc, session, reason, now, ep=_episode(doc, session, reason, provider, key_fp),
                    blockkey=_block_key(provider, key_fp), **context):
                note("notice", kind=reason)
        window = outgoing(session["window"])
        messages, ids = ([], []) if reservation or not ev.carrier else _flush(session, now, doc, context)
        if not _save(path, doc):
            note("skipped", reason="state_unwritable")
            return quiet
    corpus = env.get("SKILL_IMPROVER_JEV_CORPUS")
    if corpus and compact is not None and compact["k"] in ("fail", "prompt"):
        try:
            fd = os.open(str(Path(project_dir) / corpus), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"t": int(now), "g": capture_group(project_dir, session_id),
                                         "trigger": compact["k"],
                                         "window": [{k: v for k, v in e.items() if k != "t"} for e in window]}) + "\n")
        except OSError:
            pass
    if compact is not None and compact["k"] == "edit" and os.path.basename(compact["key"]) == "lessons.md":
        log({"e": "queue_write", "titles": queue_titles(ev.payload["tool_input"])})
    if reservation:
        score, exc = None, None
        try:
            score = _send(transport, provider, key, plan_body(plan, window, compact["k"]), plan)
        except JevError as caught:
            exc = caught
        note("called", trigger=compact["k"],
             outcome="error:" + exc.kind if exc else "positive" if score >= plan.threshold else "negative")
        handoff = "subagent" if ev.subagent else "worktree" if R.linked_worktree(project_dir) else ""
        with locked(path) as ok:
            if ok:
                try:
                    doc = load_state(path, now=now)
                except StateError:
                    return quiet
                session = doc["sessions"].setdefault(skey, new_session(now))
                earned = _settle(doc, session, reservation, compact, provider=provider, key_fp=key_fp,
                                 runtime=runtime, name=name, score=score, exc=exc, now=now, limits=limits, log=log,
                                 threshold=plan.threshold, note=note, handoff=handoff)
                messages, ids = _flush(session, now, doc, context) if ev.carrier else ([], [])
                for message in earned:
                    if ev.carrier:
                        messages.append(message)
                    else:
                        _queue(session, "nudge", message["text"], now, user=False, charge=now)
                if not _save(path, doc):
                    return quiet
    _sweep(state_dir, now)
    return (R.render(runtime, ev.name, messages) if messages or runtime == "antigravity" else None), ids


def run(event: str | None, payload: dict, provider: str, *, env: dict, project_dir: Path, state_dir: Path,
        now: float, transport=call_jev, runtime: str = "claude", limits: dict | None = None,
        pending_ack: list | None = None) -> dict | None:
    """Handle one hook event and return the hook's output (see `run_event`).

    Args:
        event: Hook event name, when the payload does not carry it.
        payload: The hook's stdin JSON.
        provider: A key of PROVIDERS.
        env: The process environment.
        project_dir: The project root.
        state_dir: Where this repository's state document lives.
        now: Current time in seconds.
        transport: Injected Jev call; defaults to call_jev.
        runtime: claude, codex or antigravity.
        limits: The call and nudge caps; read from the state directory's config when omitted.
        pending_ack: When a list, the ids of the notices the output carries are appended to it and
            left queued; the caller must pass them to `acknowledge` once the output is written.
            When None, they are acknowledged at once.

    Returns:
        The hook's JSON output, or None when there is nothing to say (Antigravity always gets a
        valid object). Without a state document that can be locked, read and written, the caps
        cannot be enforced, so the detector stays inactive rather than call unbounded.
    """
    out, ids = run_event(event, payload, provider, env=env, project_dir=project_dir, state_dir=state_dir,
                         now=now, transport=transport, runtime=runtime, limits=limits)
    if pending_ack is not None:
        pending_ack.extend(ids)
    else:
        acknowledge(state_dir, ids, now)
    return out


def capture_group(project_dir: Path, session: str) -> str:
    """An opaque id shared by every window one session captures, so a benchmark can keep them together."""
    return hashlib.sha256(f"{Path(project_dir).resolve()}\0{session}".encode("utf-8")).hexdigest()[:12]


def probe_call(provider: str, key: str, state_path: Path, *, limits: dict, now: float, name: str,
               transport=call_jev, plan=None) -> tuple[str, float | None]:
    """One diagnostic call, counted in the rolling budget like any other and settled under the lock.

    Returns (outcome, next slot): "ok" (the request succeeded and its result was recorded), a JevError kind
    (recorded), "budget" when the 24h cap is used up, "busy" when the state lock cannot be taken, "state"
    when the state document cannot be trusted, or "unsaved" when a request was sent but its result could
    not be recorded (lock busy, reservation gone, or the write failed). A matching block does not stop the
    probe; a successful probe lifts it.
    """
    key_fp = key_fingerprint(key)
    plan = plan or resolve_plan(provider, load_config(state_path.parent))
    try:
        R.ensure_private_dir(state_path.parent)
        with locked(state_path) as ok:
            if not ok:
                return "busy", None
            doc = load_state(state_path, now=now)
            block = doc["blocked"].get(_block_key(provider, key_fp))
            reservation = _claim(doc, now, limits, block=block)
            if reservation is None:
                return "budget", next_slot(doc["call_ts"], limits["max_calls"], now)
            save_state(state_path, doc)
    except (OSError, StateError):
        return "state", None
    outcome = "ok"
    try:
        _send(transport, provider, key, plan_body(plan, [{"k": "ok", "key": "probe"}], "fail"), plan)
        score = 0.0
    except JevError as exc:
        score, outcome, failure = None, exc.kind, exc
    try:
        with locked(state_path) as ok:
            if not ok:
                return "unsaved", None
            doc = load_state(state_path, now=now)
            result = _apply_result(doc, reservation, provider, key_fp, score,
                                   None if outcome == "ok" else failure, now)
            if result is None:
                return "unsaved", None
            if result["cleared"]:
                for session in doc["sessions"].values():
                    _recover(session, name, now,
                             lambda slot, told: slot.startswith("blocked_") and told["ep"] == result["cleared"])
            save_state(state_path, doc)
    except (OSError, StateError):
        return "unsaved", None
    return outcome, None


def _directory_problem(directory: Path) -> str | None:
    """Why an existing state directory is not trustworthy, or None (a missing one is fine: nothing ran yet)."""
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return f"{directory.name} cannot be inspected"
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        return f"{directory.name} is not a private directory of this user"
    return None


_BINARIES = {"claude": "claude", "codex": "codex", "antigravity": "agy"}
_MARKERS = ("lesson_detect.py", "lessons_dispatch.py")


CODEX_OFFLINE_ARGV = ("codex", "-c", 'cli_auth_credentials_store="ephemeral"', "app-server")
_CODEX_SECRET_ENV = frozenset(P.KEY_NAMES if P else ()) | {"CODEX_API_KEY", "CODEX_ACCESS_TOKEN"}


def _codex_hooks_list(cwd: Path, timeout: float = 3.0, argv: tuple = CODEX_OFFLINE_ARGV) -> list:
    """Codex's own view of its hooks (with trust status) for `cwd`, asked of `codex app-server`.

    The real CODEX_HOME is kept, because trust is recorded against its paths, but credentials are not:
    the credential store is forced to memory (the default would open `auth.json` and may fetch signed-in
    cloud configuration before answering) and API keys are dropped from the child's environment.
    Raises OSError, ValueError or TimeoutError when Codex cannot be asked. Nothing is written by us and
    no network is used; the server is stopped as soon as it answers.
    """
    import select
    env = {k: v for k, v in os.environ.items() if k not in _CODEX_SECRET_ENV}
    proc = subprocess.Popen(list(argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, bufsize=0, cwd=str(cwd), env=env)
    try:
        deadline = time.monotonic() + timeout
        for message in ({"id": 1, "method": "initialize",
                         "params": {"clientInfo": {"name": "lessons-loop-status", "version": "1"}}},
                        {"method": "initialized"},
                        {"id": 2, "method": "hooks/list", "params": {"cwds": [str(cwd)]}}):
            proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        proc.stdin.flush()
        fd, buffered = proc.stdout.fileno(), bytearray()
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("codex did not answer hooks/list")
            ready, _, _ = select.select([fd], [], [], min(left, 0.2))
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                raise TimeoutError("codex closed its output before answering hooks/list")
            buffered.extend(chunk)
            while (newline := buffered.find(b"\n")) >= 0:
                line = bytes(buffered[:newline])
                del buffered[:newline + 1]
                reply = json.loads(line) if line.strip() else {}
                if isinstance(reply, dict) and reply.get("id") == 2:
                    return [hook for entry in reply["result"]["data"] for hook in entry["hooks"]]
    finally:
        proc.kill()
        proc.wait()
        proc.stdin.close()
        proc.stdout.close()


def codex_trust(cwd: Path, asked, config_toml: Path | None) -> dict:
    """Whether the loop's Codex hooks are trusted: asked of Codex when possible, else only presence of its config."""
    if asked is not None:
        try:
            ours = [h for h in asked(cwd) if any(m in str(h.get("command", "")) for m in _MARKERS)]
        except (OSError, ValueError, KeyError, TypeError, TimeoutError, subprocess.SubprocessError):
            ours = None
        if ours is not None:
            if not ours:
                return {"status": "not registered", "hooks": 0}
            if all(h.get("enabled") is False for h in ours):
                return {"status": "disabled", "hooks": len(ours)}
            states = {h.get("trustStatus") for h in ours}
            for worst in ("modified", "untrusted"):
                if worst in states:
                    return {"status": worst, "hooks": len(ours)}
            return {"status": "trusted", "hooks": len(ours)}
    if config_toml is not None and config_toml.is_file():
        return {"status": "trust unverified", "hooks": None}
    return {"status": "unknown", "hooks": None}


def _mentions_loop(path: Path | None) -> bool | None:
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(marker in text for marker in _MARKERS)


def _enabled_plugins(path: Path) -> dict:
    try:
        found = json.loads(path.read_text(encoding="utf-8")).get("enabledPlugins")
    except (OSError, ValueError, AttributeError, TypeError):
        return {}
    return found if isinstance(found, dict) else {}


def _plugin_applies(entry: dict, project_dir: Path | None) -> bool:
    """Whether an install record covers `project_dir`: a user-scope install covers every project, a project or
    local one only the checkout (or its primary checkout) it was installed for."""
    scope = entry.get("scope", "user")
    if scope == "user":
        return True
    where = entry.get("projectPath")
    if scope not in ("project", "local") or project_dir is None or not isinstance(where, str):
        return False
    here = Path(project_dir).resolve()
    places = [here, *here.parents]
    primary = R.main_checkout(here) if R is not None else None
    if primary is not None:
        places += [primary, *primary.parents]
    return Path(where).resolve() in places


def claude_plugin(claude_dir: Path, project_dir: Path | None = None) -> dict | None:
    """The skill-improver plugin whose hooks Claude Code runs in `project_dir`, or None when it is absent, off
    there or too old.

    Read from Claude Code's own records (`plugins/installed_plugins.json` and `enabledPlugins`, user settings
    first, then the project's `settings.json` and `settings.local.json`, each overriding the one before): an
    install counts only when its scope covers the project, something enables it, and its `hooks/hooks.json`
    names the dispatcher.
    """
    try:
        plugins = json.loads((claude_dir / "plugins" / "installed_plugins.json").read_text(encoding="utf-8"))["plugins"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    layers = [_enabled_plugins(claude_dir / "settings.json")]
    if project_dir is not None:
        layers += [_enabled_plugins(Path(project_dir) / ".claude" / name) for name in ("settings.json", "settings.local.json")]
    found = None
    for key, entries in plugins.items() if isinstance(plugins, dict) else ():
        if key.split("@")[0] != "skill-improver" or not isinstance(entries, list):
            continue
        state = None
        for layer in layers:
            if isinstance(layer.get(key), bool):
                state = layer[key]
        if state is not True:
            continue
        for entry in entries:
            if not isinstance(entry, dict) or not _plugin_applies(entry, project_dir):
                continue
            where = entry.get("installPath")
            try:
                names_dispatcher = isinstance(where, str) and "lessons_dispatch.py" in (
                    Path(where) / "hooks" / "hooks.json").read_text(encoding="utf-8")
            except OSError:
                continue
            if names_dispatcher:
                found = {"key": key, "version": str(entry.get("version", "")), "path": where}
    return found


_DUPLICATE_MARKERS = ("lesson_detect.py", "lessons_for_agents.py", "session_start_lessons.py", "project-lessons.py")


def _hook_commands(path: Path, *, named: bool = False) -> list:
    """[(where, command)] for every hook command in a Claude, Codex or Antigravity hooks file.

    `where` is the event, or `name/event` for Antigravity's named sets. Unreadable files give [].
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    found = []

    def walk(label, node):
        if isinstance(node, dict):
            if isinstance(node.get("command"), str):
                found.append((label, node["command"]))
            for child in node.values():
                if isinstance(child, (dict, list)):
                    walk(label, child)
        elif isinstance(node, list):
            for child in node:
                walk(label, child)

    top = data.get("hooks", data) if isinstance(data, dict) else {}
    for key, child in (top.items() if isinstance(top, dict) else ()):
        if named and isinstance(child, dict):
            for event, groups in child.items():
                walk(f"{key}/{event}", groups)
        else:
            walk(key, child)
    return found


def find_duplicates(project_dir: Path, *, codex_home: Path, gemini_dir: Path, claude_dir: Path | None = None) -> list:
    """Other registrations that deliver the same lessons or detection as the loop's own hooks.

    Each row: {runtime, where, what, step, scope}. Only the loop's own entries (the dispatcher) are never
    listed. A user-wide registration counts only for a project that has the script it runs, and its step
    says what else may rely on it. Nothing here is removed by the installer, which prints `step` for the
    owner to follow; until then the dispatcher leaves the events these registrations serve to them.
    """
    rows = []
    project = Path(project_dir)
    files = [("codex", project / ".codex" / "hooks.json", False, "project"), ("codex", codex_home / "hooks.json", False, "user"),
             ("antigravity", project / ".agents" / "hooks.json", True, "project"),
             ("antigravity", gemini_dir / "hooks.json", True, "user")]
    for rel in PROJECT_SETTINGS:
        files.append(("claude", project / rel, False, "project"))
    if claude_dir is not None:
        files.append(("claude", claude_dir / "settings.json", False, "user"))
    for runtime, path, named, scope in files:
        for where, command in _hook_commands(path, named=named):
            if "lessons_dispatch.py" in command:
                continue
            marker = next((m for m in _DUPLICATE_MARKERS if m in command), None)
            if marker is None or (runtime == "claude" and marker in ("lesson_detect.py", "session_start_lessons.py")):
                continue
            if scope == "user" and marker != "project-lessons.py" and not (project / ".claude" / "hooks" / marker).is_file():
                continue
            key = where.split("/")[0] if named else None
            if scope == "project":
                step = (f'remove the "{key}" entry from {path}' if key else
                        f"remove the hook that runs {marker} ({where}) from {path}")
            else:
                what = f'the "{key}" set' if key else "the hook"
                step = (f"{what} in {path} runs {marker} for every project that has it; "
                        "remove it only once each of them has the loop's own hook")
            rows.append({"runtime": runtime, "where": str(path), "what": f"{where} runs {marker}", "step": step,
                         "scope": scope})
    return rows


def _age(now: float, then: float) -> str:
    seconds = max(0, int(now - then))
    return f"{seconds}s ago" if seconds < 120 else f"{seconds // 60}m ago" if seconds < 7200 else f"{seconds // 3600}h ago"


def status_report(provider: str | None, *, env: dict, project_dir: Path, state_dir: Path, now: float,
                  probe: bool, transport=call_jev, user_settings: Path | None = None, codex_hooks=None,
                  codex_home: Path | None = None, gemini_dir: Path | None = None, which=shutil.which,
                  claude_dir: Path | None = None, engine_dir: Path | None = None) -> dict:
    """The detector's status for this project over the last 24h, as data: `rc`, `text` and the fields behind them.

    Never contains a key or a key fingerprint. Offline unless `probe` is set, and the probe is one counted
    call for the one provider selected. `codex_hooks(cwd)` asks Codex for its hooks (None: do not ask).
    """
    lines, problems = [], 0
    data: dict = {"provider": None, "keys": [], "runtimes": {}, "budget": {}, "state": "ok", "episodes": [],
                  "probe": None, "skips": {}}
    registered = registered_events(project_dir)
    config = load_config(state_dir)
    plugin = claude_plugin(claude_dir or (user_settings.parent if user_settings else claude_config_dir()), project_dir)
    data["config"] = {"provider": config.get("provider"), "runtimes": config["runtimes"],
                      "include_reply": config["include_reply"]}
    root = R.seeded_root(project_dir) or Path(project_dir)
    rows = {
        "claude": {"registered": bool(registered) or bool(plugin)},
        "codex": {"registered": _mentions_loop(codex_home / "hooks.json" if codex_home else None)
                  or _mentions_loop(Path(project_dir) / ".codex" / "hooks.json")},
        "antigravity": {"registered": _mentions_loop(gemini_dir / "hooks.json" if gemini_dir else None)
                        or _mentions_loop(Path(project_dir) / ".agents" / "hooks.json")},
    }
    codex_cwd = root if root.is_dir() else Path(project_dir)
    rows["codex"]["available"] = bool(which(_BINARIES["codex"]))
    rows["codex"]["trust"] = codex_trust(codex_cwd, codex_hooks if rows["codex"]["available"] else None,
                                         (codex_home / "config.toml") if codex_home else None)
    for name, row in rows.items():
        row["enabled"] = bool(row["registered"]) and config["runtimes"].get(name, True) is not False and (
            name != "codex" or row["trust"]["status"] != "disabled")
    elsewhere = [name for name in ("codex", "antigravity") if rows[name]["enabled"]]
    disabled = [name for name in ("codex", "antigravity") if rows[name]["registered"] and not rows[name]["enabled"]]
    disabled_note = f" ({' and '.join(disabled)} registered but disabled)" if disabled else ""
    off = provider is None and config.get("provider") == "off"
    if provider is None and config.get("provider") in PROVIDERS:
        provider = config["provider"]
    if provider is None and len(registered) == 1 and not off:
        provider = next(iter(registered))
    if off:
        lines.append("detector: off — the project's config.json says provider off, so nothing is sent from any runtime "
                     "(turn it on with seed_lessons.py --detector-provider <provider>)")
    elif provider is None:
        if len(registered) > 1:
            lines.append(f"hooks: registered for {' and '.join(sorted(registered))} — name one: --status <provider>")
        elif elsewhere or plugin:
            lines.append("hooks: registered for " + ", ".join((["Claude Code"] if plugin else []) + elsewhere) +
                         " but no provider is chosen in the project's config — detection is off (enable it with "
                         "seed_lessons.py --detector-provider openrouter|typesafe|openai|gemini)")
        else:
            lines.append("hooks: not registered in .claude/settings.json or settings.local.json" + disabled_note +
                         " and no provider is chosen in the project's config — detection is off (enable it with "
                         "seed_lessons.py --detector-provider openrouter|typesafe|openai|gemini)")
        problems += 1
    state_path = Path(state_dir) / STATE_FILE
    limits = load_limits(state_dir)
    plan = key = None
    key_fp = ""
    claude_env = settings_env(project_dir, user_settings)
    hook_env = {**claude_env, **{k: v for k, v in env.items() if v}}
    if provider is not None:
        missing = [event for event, _ in EVENTS if event not in registered.get(provider, set())]
        if plugin and config.get("provider") == provider:
            lines.append(f"hooks: Claude Code plugin {plugin['key']} {plugin['version']} routes events through the "
                         "dispatcher" + (f"; a local registration for {provider} also exists (both run, duplicates are dropped)"
                                         if provider in registered else ""))
        elif provider not in registered and elsewhere:
            lines.append(f"hooks: not registered for {provider} in Claude Code; registered for " + ", ".join(elsewhere))
        elif provider not in registered:
            lines.append(f"hooks: not registered for {provider}{disabled_note} — detection through it is off")
            problems += 1
        elif missing:
            lines.append(f"hooks: {provider} is registered without {', '.join(missing)}")
            problems += 1
        else:
            lines.append(f"hooks: registered for {provider}")
    version = getattr(R, "ENGINE_VERSION", "")
    engine_dir = engine_dir if engine_dir is not None else Path.home() / ".local" / "share" / "skill-improver" / "lib" / version
    installed = (engine_dir / "lesson_detect.py").is_file()
    data["engine"] = {"version": version, "dir": str(engine_dir), "installed": installed}
    wanted = bool(rows["codex"]["registered"] or rows["antigravity"]["registered"])
    lines.append(f"engine: Codex and Antigravity run the shipped engine v{version} ({engine_dir}, "
                 f"{'installed' if installed else 'NOT installed' + (' — run seed_lessons.py --upgrade' if wanted else '')}), "
                 "the Claude plugin its own copy; local edits to .claude/hooks apply to Claude Code only")
    lines.append("config: provider " + str(config.get("provider") or "not set (command line)") + " · runtimes " +
                 ", ".join(f"{name} {'on' if on else 'off'}" for name, on in config["runtimes"].items()) +
                 f" · replies {'sent' if config['include_reply'] else 'not sent'}")
    if provider is not None:
        plan = resolve_plan(provider, config)
        data["provider"] = plan.describe()
        lines.append(f"provider: {plan.provider} · model {plan.model} · threshold {plan.threshold} "
                     f"({'calibrated' if plan.calibrated else 'uncalibrated'}) · wire {plan.wire} · contract from "
                     f"{'a live call' if plan.contract == 'live' else 'vendor documentation, not yet probed'}")
        key = find_key(provider, hook_env, project_dir)
        key_fp = key_fingerprint(key) if key else ""
        if not key:
            lines.append(f"key: no {_key_names(provider)} in the environment, "
                         "Claude Code settings or .env")
            problems += 1
        else:
            lines.append(f"key: found for {provider}")
    main = R.main_checkout(project_dir)
    places = [("worktree .env", root)] + ([("main-checkout .env", main)] if main and main != root else [])
    discovery = P.discover_keys(env, places, claude_env)
    data["keys"] = discovery
    found = [f"{row['name']} via " + ", ".join(src["where"] + (" (Claude Code only)" if src["claude_code_only"] else "")
                                                for src in row["sources"]) for row in discovery if row["visible"]]
    lines.append("keys visible (presence only): " + ("; ".join(found) if found else "none"))
    probe_line = None
    if probe and key:
        outcome, slot = probe_call(provider, key, state_path, limits=limits, now=now,
                                   name=R.project_name(project_dir), transport=transport, plan=plan)
        probe_line = {"ok": "probe: ok",
                      "budget": f"probe: not sent, all {limits['max_calls']} calls of the last 24h are used; "
                                f"next slot {_when(slot or now)}",
                      "busy": "probe: not sent, the state lock is held elsewhere",
                      "state": "probe: not sent, the state document cannot be trusted",
                      "unsaved": "probe: sent, but its result could not be recorded (lock busy or write failed); "
                                 "the call counts against the budget, rerun to confirm"}.get(outcome, f"probe: {outcome}")
        data["probe"] = outcome
        problems += outcome != "ok"
    problem = _directory_problem(Path(state_dir))
    try:
        if problem:
            raise StateError(problem)
        doc, found_state = read_state(state_path, now=now)
        if found_state == "legacy":
            data["state"] = "legacy"
            lines.append("state: written by another version of the detector; the next hook run rebuilds it")
            problems += 1
    except StateError as exc:
        doc = new_state()
        data["state"] = "untrusted"
        lines.append(f"state: {exc}; detection spends nothing until it is checked or removed")
        problems += 1
    sessions = [s for s in doc["sessions"].values() if now - s["last_seen"] <= BUDGET_S]
    calls = [t for t in doc["call_ts"] if now - t < BUDGET_S]
    nudges = sum(len([t for t in s["nudge_ts"] if now - t < BUDGET_S]) for s in sessions)
    lines.append(f"last 24h: {len(sessions)} session(s), {len(calls)} call(s), {nudges} nudge(s)")
    data["budget"] = {"calls": len(calls), "max_calls": limits["max_calls"], "nudges": nudges,
                      "max_nudges": limits["max_nudges"], "sessions": len(sessions),
                      "next_slot": next_slot(calls, limits["max_calls"], now) if len(calls) >= limits["max_calls"] else None}
    if len(calls) >= limits["max_calls"]:
        lines.append(f"budget: all {limits['max_calls']} calls used; "
                     f"next slot {_when(next_slot(calls, limits['max_calls'], now))}")
        problems += 1
    if not sessions and provider is not None:
        lines.append("no detector hook has run here in the last 24h — use a new session, then rerun")
        problems += 1
    last = doc["last"]
    data["last"] = last
    if last:
        lines.append(f"last call: {int(now) - last['t']}s ago, {last['outcome']}")
        if last["outcome"].startswith("error:"):
            problems += 1
    for block in doc["blocked"].values():
        if provider is None or block["provider"] != provider or now >= block["retry_at"]:
            continue
        if block["key_fp"] == key_fp:
            lines.append(f"paused by a {block['kind']} error from {provider} since {_when(block['since'])}; "
                         f"retries at {_when(block['retry_at'])}")
            data["episodes"].append({"kind": "blocked_" + block["kind"], "since": block["since"],
                                     "retry_at": block["retry_at"]})
            problems += 1
        else:
            lines.append(f"a {block['kind']} block is recorded for a different {provider} key; it does not apply here")
    if now < doc["paused_until"]:
        lines.append(f"paused after repeated failed calls until {_when(doc['paused_until'])}")
        data["episodes"].append({"kind": "paused", "until": doc["paused_until"]})
        problems += 1
    if probe_line:
        lines.append(probe_line)
    lines.append("runtimes: Claude Code and Antigravity score prompts and tool failures; Codex 0.172.0 passes "
                 "raw command output without an exit status, so there only prompts are scored")
    for name, row in rows.items():
        row["available"] = bool(which(_BINARIES[name]))
        mine = [s for k, s in doc["sessions"].items() if k.startswith(name + ":")]
        row["last_event"] = max((s["last_seen"] for s in mine), default=None)
        row["keys_visible"] = [r["name"] for r in discovery if r["visible"] and any(
            not (name != "claude" and src["claude_code_only"]) for src in r["sources"])]
    for name, row in rows.items():
        trust = row.get("trust")
        parts = [f"available {'yes' if row['available'] else 'no'}",
                 "registered " + {True: "yes", False: "no", None: "not checked"}[row["registered"]]]
        if trust:
            parts.append(f"trust {trust['status']}")
            if trust["status"] in ("untrusted", "modified"):
                parts.append("run /hooks in Codex and trust the lessons hooks once")
                problems += 1
        parts.append("last event " + (_age(now, row["last_event"]) if row["last_event"] else "never"))
        parts.append(f"keys visible: {len(row['keys_visible'])}")
        lines.append(f"  {name:<12} " + " · ".join(parts))
    data["runtimes"] = rows
    duplicates = find_duplicates(project_dir, codex_home=codex_home or Path.home() / ".codex",
                                 gemini_dir=gemini_dir or Path.home() / ".gemini" / "config",
                                 claude_dir=claude_dir or (user_settings.parent if user_settings else None))
    data["duplicates"] = duplicates
    for row in duplicates:
        lines.append(f"duplicate ({row['runtime']}): {row['what']} in {row['where']} — {row['step']}")
    data["skips"] = dict(doc["skips"])
    if doc["skips"]:
        lines.append("skipped: " + ", ".join(f"{k} {v}" for k, v in sorted(doc["skips"].items())))
    data["problems"] = problems
    return {"rc": 1 if problems else 0, "text": "\n".join(lines), **data}


def status(provider: str | None, **kwargs) -> tuple[int, str]:
    """(exit code, report) for this project's detector. See `status_report`."""
    report = status_report(provider, **kwargs)
    return report["rc"], report["text"]


def _status_cli(args: list[str]) -> int:
    unknown = next((a for a in args if a not in ("--probe", "--json") and a not in PROVIDERS), None)
    if unknown is not None:
        print(f"status: unknown argument {unknown}", file=sys.stderr)
        return 1
    try:
        provider = next((a for a in args if a in PROVIDERS), None)
        project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or ".").resolve()
        home = Path.home()
        report = status_report(provider, env=dict(os.environ), project_dir=project,
                               state_dir=default_state_dir(project), now=time.time(), probe="--probe" in args,
                               codex_hooks=_codex_hooks_list,
                               codex_home=Path(os.environ.get("CODEX_HOME") or home / ".codex"),
                               gemini_dir=home / ".gemini" / "config")
    except Exception as exc:  # type name only: str(exc) could carry a key
        print(f"status: internal error ({type(exc).__name__})", file=sys.stderr)
        return 1
    if "--json" in args:
        print(json.dumps({k: v for k, v in report.items() if k != "text"}, indent=2, sort_keys=True))
    else:
        print(report["text"])
    return report["rc"]


def _arguments(argv: list[str]) -> tuple[str, str]:
    runtime, provider = "", ""
    items = iter(argv)
    for item in items:
        if item == "--runtime":
            runtime = next(items, "")
        elif item in PROVIDERS:
            provider = item
    return runtime, provider


def _host_runtime(payload: dict) -> str:
    """The runtime a hook registered without --runtime (before 1.6) is running in. Only Codex puts a turn id in
    its payloads, so a call that carries one is Codex's and must answer to Codex's consent, not Claude's."""
    if not isinstance(payload, dict):
        return "claude"
    return "codex" if "turn_id" in payload else "antigravity" if "hookEventName" in payload else "claude"


def _check() -> int:
    """Exit 0 and print `ok` only when this file and the runtime module beside it handle an ordinary
    event end to end: a scored failure must come out as a nudge, with an offline stand-in for Jev."""
    if R is None or getattr(R, "CONTRACT", 0) != RUNTIME_CONTRACT:
        return 1
    if P is None or getattr(P, "CONTRACT", 0) != PROVIDERS_CONTRACT or not P.self_test():
        return 1
    try:
        with tempfile.TemporaryDirectory() as scratch:
            project = Path(scratch) / "project"
            project.mkdir()
            out = run(None, {"hook_event_name": "PostToolUseFailure", "session_id": "check", "cwd": str(project),
                             "tool_name": "Bash", "tool_input": {"command": "make check"},
                             "error": "Exit code 2\nboom"},
                      "openrouter", env={"OPENROUTER_API_KEY": "check-key-" + "0" * 16}, project_dir=project,
                      state_dir=Path(scratch) / "state", now=time.time(), transport=lambda *a: 0.99)
    except Exception:
        return 1
    if not out or "Possible lesson" not in out["hookSpecificOutput"]["additionalContext"]:
        return 1
    print("ok")
    return 0


def main() -> int:
    """Entry point: `lesson_detect.py [<provider>] [--runtime claude|codex|antigravity]`, payload on stdin.

    The provider comes from the project's config; one on the command line is only the fallback for a
    project that has no config yet.

    Always exits 0. `--status` is the exception and never fails open: see `_status_cli`. `--check` is
    run by the installer to prove the detector and its runtime module load together.
    """
    if len(sys.argv) > 1 and sys.argv[1] == "--status":
        return _status_cli(sys.argv[2:])
    if sys.argv[1:] == ["--check"]:
        return _check()
    runtime, provider = _arguments(sys.argv[1:])
    payload: dict = {}
    out, delivered, state, now = None, [], None, time.time()
    try:
        loaded = json.load(sys.stdin)
        payload = loaded if isinstance(loaded, dict) else {}
        runtime = runtime or _host_runtime(payload)
        if R is not None and runtime in R.RUNTIMES and payload:
            project = Path(R.project_dir(runtime, payload, os.environ) or ".")
            state = default_state_dir(project)
            provider = effective_provider(provider, load_config(state), runtime)
            if provider:
                out = run(None, payload, provider, env=dict(os.environ), project_dir=project,
                          state_dir=state, now=now, runtime=runtime, pending_ack=delivered)
    except Exception:  # fail open: a detector must never break the session it watches
        out = None
    if out is None and runtime == "antigravity":
        out = {"decision": ""} if payload.get("hookEventName") == "Stop" else {}
    if out is not None:
        json.dump(out, sys.stdout)
        sys.stdout.write("\n")
        sys.stdout.flush()
    if delivered and state is not None:
        acknowledge(state, delivered, now)
    return 0


if __name__ == "__main__":
    sys.exit(main())
