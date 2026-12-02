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
import stat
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


def _load_runtime():
    path = Path(__file__).resolve().with_name("lessons_runtime.py")
    spec = importlib.util.spec_from_file_location("lessons_runtime", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


try:
    R = _load_runtime()
except Exception:  # a half-installed loop must not break the session
    R = None

PROVIDERS = {
    "openrouter": ("https://openrouter.ai/api/v1/systemone", "jev-1.13", "OPENROUTER_API_KEY"),
    "typesafe": ("https://api.typesafe.ai/v1/systemone", "jev-1.13.0", "TYPESAFE_API_KEY"),
}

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
RUNTIME_CONTRACT = 2
LEASE_S = 30
SEEN_KEEP_S = 600
MAX_STATE_BYTES = 512 * 1024
LOAD_LIMIT_BYTES = 1 << 20
MAX_TIME = 1e11
STATE_FILE = "jev-state.json"
CONFIG_FILE = "config.json"
EVAL_ENV = "SKILL_IMPROVER_JEV_EVAL"
EVENTS = (("PostToolUse", "Bash|Edit|Write|MultiEdit"), ("PostToolUseFailure", None), ("UserPromptSubmit", None))
PROJECT_SETTINGS = (".claude/settings.json", ".claude/settings.local.json")
USER_SETTINGS = Path.home() / ".claude" / "settings.json"
CAPTURE_COMMAND = "python3 scripts/lessons_graph.py capture --entry -"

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
    events = [{k: v for k, v in ev.items() if k != "t"} for ev in window if not capture_invocation(ev.get("cmd"))]
    return {
        "model": model,
        "state": {"trigger": trigger, "events": events},
        "questions": {"worthy": {"type": "noul", "instructions": QUESTION}},
    }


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


def nudge_text(trigger: str, n_events: int) -> str:
    """The text the agent sees: stated as project fact, because Claude Code documents that text framed
    as an out-of-band command can trip prompt-injection defences and be shown to the user instead."""
    what = "a tool failure" if trigger == "fail" else "your last prompt"
    return (
        f"Possible lesson: the lesson detector Jev scored the last {n_events} events, ending at {what}, as "
        "likely worth capturing (Jev only detects; it never writes lessons). This project records a "
        "mistake whose cause would recur with the `lessons` skill, at the moment it is caught: one "
        "queue entry — What happened / Generalises to / Candidate home. The skill's filter applies: a "
        "cause that cannot be written as a one-sentence rule is routine and gets no entry."
    )


# --- credentials --------------------------------------------------------------

def _dotenv_value(path: Path, name: str) -> str | None:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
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


def find_key(provider: str, env: dict, project_dir: Path) -> str | None:
    """Find the provider's API key: the process environment, then the seeded root's `.env`, then the main checkout's.

    Args:
        provider: A key of PROVIDERS.
        env: The process environment.
        project_dir: Any directory inside the project; the credential is looked up at its seeded root,
            never in the directory itself, because an agent's working directory is not the project.

    Returns:
        The key, or None. Only the provider's own variable is ever read from `.env`. A linked
        worktree falls back to the main checkout's counterpart root, which git does not copy into it.
    """
    name = PROVIDERS[provider][2]
    if env.get(name):
        return env[name]
    try:
        root = R.seeded_root(project_dir) if R else None
        places = [root or Path(project_dir), R.main_checkout(project_dir) if R else None]
    except OSError:
        places = [Path(project_dir)]
    for place in dict.fromkeys(p for p in places if p is not None):
        value = _dotenv_value(place / ".env", name)
        if value:
            return value
    return None


def key_fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


# --- Jev client ---------------------------------------------------------------

class JevError(Exception):
    """A failed Jev call. `kind` is auth, credit, transient or malformed; never carries the key."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


_HTTP_KIND = {401: "auth", 402: "credit"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the Authorization header to another host; treat it as an error."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _fetch(request, timeout: float, opener) -> bytes:
    """Open and read one response inside a single wall-clock deadline.

    Socket timeouts apply to each operation, so a server that keeps trickling bytes could hold a
    hook far past `timeout`. The work runs in a daemon thread that is abandoned at the deadline.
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


def call_jev(provider: str, key: str, body: dict, *, timeout: float = TIMEOUT_S,
             opener=None) -> float:
    """POST one request to Jev and return the `worthy` probability.

    Args:
        provider: A key of PROVIDERS.
        key: The API key.
        body: A request body from build_body.
        timeout: Seconds before giving up.
        opener: Injected for tests; defaults to a urllib opener that never follows redirects.

    Returns:
        The probability in [0, 1] that the window is lesson-worthy.

    Raises:
        JevError: On any failure, classified by `kind`.
    """
    request = urllib.request.Request(
        PROVIDERS[provider][0], json.dumps(body).encode("utf-8"),
        {"Authorization": "Bearer " + key, "Content-Type": "application/json"}, method="POST")
    try:
        raw = _fetch(request, timeout, opener)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise JevError(_HTTP_KIND.get(exc.code, "transient")) from None
    except UnicodeEncodeError:
        raise JevError("auth") from None
    except (OSError, http.client.HTTPException):
        raise JevError("transient") from None
    try:
        score = json.loads(raw)["answers"]["worthy"]["noul"]
    except (ValueError, KeyError, TypeError):
        raise JevError("malformed") from None
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not 0 <= score <= 1:
        raise JevError("malformed")
    return float(score)


# --- configuration as Claude Code sees it -------------------------------------

def settings_env(project_dir: Path, user_settings: Path | None = None) -> dict:
    """The `env` blocks Claude Code exports to hooks: user, project, then personal project settings."""
    merged: dict = {}
    for path in (user_settings or USER_SETTINGS, *(Path(project_dir) / rel for rel in PROJECT_SETTINGS)):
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
            "seen": {}, "last_prompt_key": "", "prompt_keys": [], "last_invocation": -1, "last_seen": now}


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
    data["prompt_keys"] = [k for k in data["prompt_keys"] if isinstance(k, str)][-16:]
    data["told"] = {k: v for k, v in data["told"].items() if _valid(v, _TOLD)}
    for told in data["told"].values():
        if not _number(told.get("gen", 0)):
            told["gen"] = 0
        if not isinstance(told.get("key", ""), str):
            told["key"] = ""
    data["seen"] = {k: v for k, v in data["seen"].items() if _number(v) and now - v < SEEN_KEEP_S}
    return data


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
    for field in ("seen", "window"):
        for session in state["sessions"].values():
            session[field] = {} if field == "seen" else []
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


def load_limits(state_dir: Path) -> dict:
    """The call and nudge caps: the project's config.json when it sets them, else the defaults."""
    limits = {"max_calls": MAX_CALLS, "max_nudges": MAX_NUDGES}
    try:
        config = json.loads(_read_private(Path(state_dir) / CONFIG_FILE) or "{}")
    except (StateError, ValueError):
        return limits
    for name in limits:
        value = config.get(name) if isinstance(config, dict) else None
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            limits[name] = value
    return limits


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
        return (f"Lesson detection is on for {name} but no {PROVIDERS[provider][2]} is visible to this "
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


def _notify(doc: dict, session: dict, kind: str, now: float, *, ep: str, blockkey: str = "", **context) -> None:
    """Queue one notice for this session, unless it already has one for this episode."""
    slot = _told_key(kind, context["provider"])
    gen = doc["blocked"].get(blockkey, {}).get("gen", 0) if blockkey else 0
    told = session["told"].get(slot)
    if told and told["ep"] == ep and not (kind in _ROLLING and now - told["t"] >= NOTICE_DEBOUNCE_S):
        told["gen"] = gen
        return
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
    condition that lasts is announced again."""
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


def _still_true(entry: dict, doc: dict, now: float) -> bool:
    """Whether a queued notice still describes the present: a pause not yet over, a block still held,
    a budget slot not yet reopened."""
    if entry["kind"] == "paused":
        return entry["ep"] == doc["paused_id"] and now < doc["paused_until"]
    if entry["kind"].startswith("blocked_"):
        return any(b["id"] == entry["ep"] and now < b["retry_at"] for b in doc["blocked"].values())
    if "until" in entry:
        return now < entry["until"]
    return True


def _flush(session: dict, now: float, doc: dict) -> tuple[list[dict], list[str]]:
    """The outbox as messages for this event, leasing each entry for LEASE_S seconds.

    An entry stays queued until the caller confirms delivery. A lease keeps a concurrent carrier from
    printing the same entry; if the first carrier dies, the lease lapses and a later one takes over.
    A deferred nudge is charged again at delivery, so the rolling cap counts when it was shown.
    """
    messages, ids = [], []
    for entry in list(session["outbox"]):
        if not _still_true(entry, doc, now):
            session["outbox"].remove(entry)
            _retire(session, entry)
            continue
        if (entry.get("lease") or 0) > now:
            continue
        entry["lease"] = now + LEASE_S
        if entry.get("charge") is not None:
            _release(session, entry)
            session["nudge_ts"].append(now)
            entry["charge"] = now
        messages.append({"text": entry["text"], "user": bool(entry.get("user"))})
        ids.append(entry["id"])
    return messages, ids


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

def _scrub(ev: dict, key: str) -> dict:
    return json.loads(json.dumps(ev).replace(key, "[redacted]")) if len(key) >= 8 else ev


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
                  exc: JevError | None, now: float) -> dict | None:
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
    doc["last"] = {"t": int(now), "outcome": "positive" if score >= WORTHY_MIN else "negative"}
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
            return (seen or {}).get(slot) == [told["ep"], told.get("gen", 0)]
        return active_block(doc, provider, key_fp, now) is None

    _recover(session, name, now, mine)
    if cleared:
        for other in doc["sessions"].values():
            if other is not session:
                _recover(other, name, now, lambda slot, told: slot.startswith("blocked_") and told["ep"] == cleared)


def _settle(doc: dict, session: dict, reservation: str, ev: dict, *, provider: str, key_fp: str, runtime: str,
            name: str, score: float | None, exc: JevError | None, now: float, limits: dict,
            log=_noop) -> list[dict]:
    """Under the lock, on freshly re-read state: record the outcome and return the messages it earns."""
    result = _apply_result(doc, reservation, provider, key_fp, score, exc, now)
    if result is None:
        return []
    context = {"name": name, "provider": provider, "limits": limits, "runtime": runtime}
    if exc is not None:
        log({"e": "call", "trigger": ev["k"], "outcome": "error:" + exc.kind})
        if result["block"]:
            _notify(doc, session, "blocked_" + exc.kind, now, ep=result["block"]["id"],
                    blockkey=_block_key(provider, key_fp), **context)
        elif result["paused"]:
            _notify(doc, session, "paused", now, ep=doc["paused_id"], **context)
        return []
    log({"e": "call", "trigger": ev["k"], "score": round(score, 3), "outcome": doc["last"]["outcome"]})
    recover_after_success(doc, session, provider, key_fp, result["cleared"], name, now, result["seen"])
    sig = signature(ev)
    if score < WORTHY_MIN or not eligible(sig, session, now=now, max_nudges=limits["max_nudges"]):
        return []
    mark_fired(session, sig, now=now)
    log({"e": "nudge", "trigger": ev["k"], "events": len(session["window"])})
    return [{"text": nudge_text(ev["k"], len(session["window"])), "user": False}]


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


def run_event(event: str | None, payload: dict, provider: str, *, env: dict, project_dir: Path,
              state_dir: Path, now: float, transport=call_jev, runtime: str = "claude",
              limits: dict | None = None) -> tuple[dict | None, list[str]]:
    """Handle one hook event. Returns (hook output, ids of the queued notices that output carries).

    The notices stay queued until `acknowledge` is called with their ids, after the output is written:
    a hook killed before that point repeats them rather than losing them.
    """
    raw = dict(payload) if isinstance(payload, dict) else {}
    if event:
        raw["hookEventName" if runtime == "antigravity" else "hook_event_name"] = event
    ev = R.parse(runtime, raw)
    if ev is None:
        return R.render(runtime, _event_name(runtime, raw), []), []
    session_id = re.sub(r"[^\w.-]", "_", str(ev.session))[:64]
    log = eval_logger(env, project_dir, session_id[:36], now)
    quiet = (R.render(runtime, ev.name, []), [])
    if is_capture_event(ev.name, ev.payload):
        if ev.name == "PostToolUse" and env.get(EVAL_ENV):
            receipt = capture_receipt(ev.payload)
            if receipt:
                queue_id, title = receipt
                log({"e": "queue_write", "queue_id": queue_id, "titles": [redact(title, 80)]})
        return quiet

    try:
        R.ensure_private_dir(state_dir)
    except OSError:
        return quiet
    path = Path(state_dir) / STATE_FILE
    limits = limits or load_limits(state_dir)
    skey = R.session_key(runtime, ev.session)
    name = R.project_name(project_dir)
    key = find_key(provider, env, project_dir)
    key_fp = key_fingerprint(key) if key else ""
    context = {"name": name, "provider": provider, "limits": limits, "runtime": runtime}

    with locked(path) as ok:
        if not ok:
            return quiet
        try:
            doc = load_state(path, now=now)
        except StateError:
            return quiet
        session = doc["sessions"].setdefault(skey, new_session(now))
        session["last_seen"] = now
        session["window"] = _fresh(session["window"], now)
        for each in doc["sessions"].values():
            _expire_outbox(each, now)
        repeat = _duplicate(session, ev, now)
        effective, compact, reservation, reason = ev.effective, None, None, None
        if repeat:
            _skip(doc, "duplicate")
        else:
            if ev.name == "PreInvocation":
                if ev.execution:
                    fresh = bool(ev.prompt_key) and ev.prompt_key not in session["prompt_keys"]
                else:
                    fresh = bool(ev.prompt_key) and (ev.prompt_key != session["last_prompt_key"]
                                                     or 0 <= ev.invocation < session["last_invocation"])
                if fresh:
                    session["prompt_keys"] = (session["prompt_keys"] + [ev.prompt_key])[-16:]
                session["last_prompt_key"], session["last_invocation"] = ev.prompt_key, ev.invocation
                effective = "UserPromptSubmit" if fresh else "PreInvocation"
            for why in (["workspace_ambiguous"] if ev.ambiguous else []) + ([ev.skip] if ev.skip else []):
                _skip(doc, why)
            compact = None if ev.ambiguous else normalize(effective, ev.payload)
            if compact is not None and compact["k"] == "ok" and ev.skip:
                compact["k"] = "ran"
            trigger = compact is not None and compact["k"] in ("fail", "prompt")
            if compact is not None and key:
                compact = _scrub(compact, key)
                compact["t"] = now
                session["window"] = push(session["window"], compact)
            if trigger and not key:
                reason = "no_key"
            elif trigger:
                reservation, reason = _reserve(doc, session, compact, provider, key_fp, limits, now)
        if reason:
            _skip(doc, reason)
            if reason != "ineligible":
                _notify(doc, session, reason, now, ep=_episode(doc, session, reason, provider, key_fp),
                        blockkey=_block_key(provider, key_fp), **context)
        window = [dict(e) for e in session["window"]]
        messages, ids = ([], []) if reservation or not ev.carrier else _flush(session, now, doc)
        if not _save(path, doc):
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
            score = transport(provider, key, build_body(PROVIDERS[provider][1], window, compact["k"]))
        except JevError as caught:
            exc = caught
        with locked(path) as ok:
            if ok:
                try:
                    doc = load_state(path, now=now)
                except StateError:
                    return quiet
                session = doc["sessions"].setdefault(skey, new_session(now))
                earned = _settle(doc, session, reservation, compact, provider=provider, key_fp=key_fp,
                                 runtime=runtime, name=name, score=score, exc=exc, now=now, limits=limits, log=log)
                messages, ids = _flush(session, now, doc) if ev.carrier else ([], [])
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
               transport=call_jev) -> tuple[str, float | None]:
    """One diagnostic call, counted in the rolling budget like any other and settled under the lock.

    Returns (outcome, next slot): "ok" (the request succeeded and its result was recorded), a JevError kind
    (recorded), "budget" when the 24h cap is used up, "busy" when the state lock cannot be taken, "state"
    when the state document cannot be trusted, or "unsaved" when a request was sent but its result could
    not be recorded (lock busy, reservation gone, or the write failed). A matching block does not stop the
    probe; a successful probe lifts it.
    """
    key_fp = key_fingerprint(key)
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
        transport(provider, key, build_body(PROVIDERS[provider][1], [{"k": "ok", "key": "probe"}], "fail"))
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


def status(provider: str | None, *, env: dict, project_dir: Path, state_dir: Path, now: float,
           probe: bool, transport=call_jev, user_settings: Path | None = None) -> tuple[int, str]:
    """(exit code, report) for this project's detector over the last 24h. Never prints a key.

    Registration is checked first: a key and a reachable provider say nothing about whether the
    hooks run. The key is looked up as the hooks see it, with the settings `env` blocks merged in.
    A probe is a real, counted call and runs before the state is read, so the report reflects it.
    """
    lines, problems = [], 0
    registered = registered_events(project_dir)
    if provider is None and len(registered) == 1:
        provider = next(iter(registered))
    if provider is None:
        if registered:
            lines.append(f"hooks: registered for {' and '.join(sorted(registered))} — name one: --status <provider>")
        else:
            lines.append("hooks: not registered in .claude/settings.json or settings.local.json — detection is off "
                         "(enable it with seed_lessons.py --jev-provider openrouter|typesafe)")
        return 1, "\n".join(lines)
    missing = [event for event, _ in EVENTS if event not in registered.get(provider, set())]
    if provider not in registered:
        lines.append(f"hooks: not registered for {provider} — detection through it is off")
        problems += 1
    elif missing:
        lines.append(f"hooks: {provider} is registered without {', '.join(missing)}")
        problems += 1
    else:
        lines.append(f"hooks: registered for {provider}")
    hook_env = {**settings_env(project_dir, user_settings), **{k: v for k, v in env.items() if v}}
    key = find_key(provider, hook_env, project_dir)
    key_fp = key_fingerprint(key) if key else ""
    if not key:
        lines.append(f"key: no {PROVIDERS[provider][2]} in the environment, Claude Code settings or .env")
        problems += 1
    else:
        lines.append(f"key: found for {provider}")
    state_path = Path(state_dir) / STATE_FILE
    limits = load_limits(state_dir)
    probe_line = None
    if probe and key:
        outcome, slot = probe_call(provider, key, state_path, limits=limits, now=now,
                                   name=R.project_name(project_dir), transport=transport)
        probe_line = {"ok": "probe: ok",
                      "budget": f"probe: not sent, all {limits['max_calls']} calls of the last 24h are used; "
                                f"next slot {_when(slot or now)}",
                      "busy": "probe: not sent, the state lock is held elsewhere",
                      "state": "probe: not sent, the state document cannot be trusted",
                      "unsaved": "probe: sent, but its result could not be recorded (lock busy or write failed); "
                                 "the call counts against the budget, rerun to confirm"}.get(outcome, f"probe: {outcome}")
        problems += outcome != "ok"
    problem = _directory_problem(Path(state_dir))
    try:
        if problem:
            raise StateError(problem)
        doc, found = read_state(state_path, now=now)
        if found == "legacy":
            lines.append("state: written by another version of the detector; the next hook run rebuilds it")
            problems += 1
    except StateError as exc:
        doc = new_state()
        lines.append(f"state: {exc}; detection spends nothing until it is checked or removed")
        problems += 1
    sessions = [s for s in doc["sessions"].values() if now - s["last_seen"] <= BUDGET_S]
    calls = [t for t in doc["call_ts"] if now - t < BUDGET_S]
    nudges = sum(len([t for t in s["nudge_ts"] if now - t < BUDGET_S]) for s in sessions)
    lines.append(f"last 24h: {len(sessions)} session(s), {len(calls)} call(s), {nudges} nudge(s)")
    if len(calls) >= limits["max_calls"]:
        lines.append(f"budget: all {limits['max_calls']} calls used; "
                     f"next slot {_when(next_slot(calls, limits['max_calls'], now))}")
        problems += 1
    if not sessions:
        lines.append("no detector hook has run here in the last 24h — use a new session, then rerun")
        problems += 1
    last = doc["last"]
    if last:
        lines.append(f"last call: {int(now) - last['t']}s ago, {last['outcome']}")
        if last["outcome"].startswith("error:"):
            problems += 1
    for block in doc["blocked"].values():
        if block["provider"] != provider or now >= block["retry_at"]:
            continue
        if block["key_fp"] == key_fp:
            lines.append(f"paused by a {block['kind']} error from {provider} since {_when(block['since'])}; "
                         f"retries at {_when(block['retry_at'])}")
            problems += 1
        else:
            lines.append(f"a {block['kind']} block is recorded for a different {provider} key; it does not apply here")
    if now < doc["paused_until"]:
        lines.append(f"paused after repeated failed calls until {_when(doc['paused_until'])}")
        problems += 1
    if probe_line:
        lines.append(probe_line)
    lines.append("runtimes: Claude Code and Antigravity score prompts and tool failures; Codex 0.172.0 passes "
                 "raw command output without an exit status, so there only prompts are scored")
    if doc["skips"]:
        lines.append("skipped: " + ", ".join(f"{k} {v}" for k, v in sorted(doc["skips"].items())))
    return (1 if problems else 0), "\n".join(lines)


def _status_cli(args: list[str]) -> int:
    unknown = next((a for a in args if a != "--probe" and a not in PROVIDERS), None)
    if unknown is not None:
        print(f"status: unknown argument {unknown}", file=sys.stderr)
        return 1
    try:
        provider = next((a for a in args if a in PROVIDERS), None)
        project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or ".").resolve()
        rc, text = status(provider, env=dict(os.environ), project_dir=project,
                          state_dir=default_state_dir(project), now=time.time(), probe="--probe" in args)
    except Exception as exc:  # type name only: str(exc) could carry a key
        print(f"status: internal error ({type(exc).__name__})", file=sys.stderr)
        return 1
    print(text)
    return rc


def _arguments(argv: list[str]) -> tuple[str, str]:
    runtime, provider = "claude", ""
    items = iter(argv)
    for item in items:
        if item == "--runtime":
            runtime = next(items, "")
        elif item in PROVIDERS:
            provider = item
    return runtime, provider


def _check() -> int:
    """Exit 0 and print `ok` only when this file and the runtime module beside it handle an ordinary
    event end to end: a scored failure must come out as a nudge, with an offline stand-in for Jev."""
    if R is None or getattr(R, "CONTRACT", 0) != RUNTIME_CONTRACT:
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
    """Entry point: `lesson_detect.py <provider> [--runtime claude|codex|antigravity]`, payload on stdin.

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
        if R is not None and provider and runtime in R.RUNTIMES and payload:
            project = Path(R.project_dir(runtime, payload, os.environ) or ".")
            state = default_state_dir(project)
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
