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
import os
import re
import sys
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
    """Find the provider's API key: the process environment, then `.env` here, then the main checkout's.

    Args:
        provider: A key of PROVIDERS.
        env: The process environment.
        project_dir: The project root, where `.env` may live.

    Returns:
        The key, or None. Only the provider's own variable is ever read from `.env`. A linked
        worktree falls back to the main checkout's `.env`, which git does not copy into it.
    """
    name = PROVIDERS[provider][2]
    if env.get(name):
        return env[name]
    places = [Path(project_dir)]
    try:
        main = R.main_checkout(project_dir) if R else None
    except OSError:
        main = None
    if main is not None and main not in places:
        places.append(main)
    for place in places:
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
        with (opener or _OPENER.open)(request, timeout=timeout) as response:
            raw = response.read()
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

def new_state() -> dict:
    """An empty project state: the rolling budget, the block and episode records, and every session."""
    return {"v": STATE_VERSION, "call_ts": [], "pending": [], "errs": 0, "paused_until": 0,
            "blocked": None, "last": None, "episodes": {}, "skips": {}, "sessions": {}}


def new_session(now: float = 0) -> dict:
    """An empty per-conversation record inside the project state."""
    return {"window": [], "fired": {}, "nudge_ts": [], "cooldown_until": 0, "outbox": [], "told": {},
            "seen": {}, "last_prompt_key": "", "last_invocation": 0, "last_seen": now}


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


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
    data["window"] = [e for e in data["window"] if isinstance(e, dict)]
    data["nudge_ts"] = [t for t in data["nudge_ts"] if _number(t)]
    data["fired"] = {k: v for k, v in data["fired"].items() if _number(v)}
    data["outbox"] = [m for m in data["outbox"] if isinstance(m, dict) and isinstance(m.get("text"), str)]
    data["told"] = {k: v for k, v in data["told"].items() if isinstance(v, dict)}
    data["seen"] = {k: v for k, v in data["seen"].items() if _number(v)}
    return data


def load_state(path: Path, *, now: float) -> dict:
    """Load the project state; anything unreadable, foreign or of another version starts fresh."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return new_state()
    if not isinstance(data, dict) or data.get("v") != STATE_VERSION:
        return new_state()
    state = _coerce(data, new_state())
    state["call_ts"] = [t for t in state["call_ts"] if _number(t)]
    state["pending"] = [p for p in state["pending"] if isinstance(p, dict) and _number(p.get("t"))
                        and isinstance(p.get("id"), str)]
    state["episodes"] = {k: v for k, v in state["episodes"].items() if isinstance(v, dict)}
    state["skips"] = {k: v for k, v in state["skips"].items() if isinstance(v, int)}
    sessions = (_clean_session(v, now) for v in state["sessions"].values())
    state["sessions"] = {k: s for k, s in zip(state["sessions"], sessions)
                         if now - s["last_seen"] <= SESSION_TTL_S}
    return state


def save_state(path: Path, state: dict) -> None:
    """Write state atomically with owner-only permissions."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name("%s.%d.%d.tmp" % (path.name, os.getpid(), threading.get_ident()))
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(str(tmp), str(path))
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def load_limits(state_dir: Path) -> dict:
    """The call and nudge caps: the project's config.json when it sets them, else the defaults."""
    limits = {"max_calls": MAX_CALLS, "max_nudges": MAX_NUDGES}
    try:
        fd = os.open(str(Path(state_dir) / CONFIG_FILE), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8") as handle:
            config = json.load(handle)
    except (OSError, ValueError):
        return limits
    for name in limits:
        value = config.get(name) if isinstance(config, dict) else None
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            limits[name] = value
    return limits


@contextlib.contextmanager
def locked(path: Path, *, timeout: float = LOCK_TIMEOUT_S):
    """Serialise one read-modify-write of `path` across parallel hooks. Yields False when it cannot.

    A lock that cannot be taken (timeout, a filesystem without flock, no fcntl) yields False:
    the caller must not spend, because an unserialised budget could be overspent.
    """
    if fcntl is None:
        yield False
        return
    lock = path.with_suffix(".lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(str(lock), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError:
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


def _keep_capturing() -> str:
    return f"Keep capturing lessons yourself: {CAPTURE_COMMAND}."


def _notice(kind: str, name: str, *, provider: str, limits: dict, doc: dict, session: dict, runtime: str) -> str:
    if kind == "budget_calls":
        slot = min(doc["call_ts"]) + BUDGET_S if doc["call_ts"] else 0
        return (f"Lesson detection paused for {name}: all {limits['max_calls']} calls of the last 24h used. "
                f"Next slot {_when(slot)}. {_keep_capturing()}")
    if kind == "budget_nudges":
        slot = min(session["nudge_ts"]) + BUDGET_S if session["nudge_ts"] else 0
        return (f"Lesson detection for this session is used up: {limits['max_nudges']} nudges in the last 24h. "
                f"Next slot {_when(slot)}. {_keep_capturing()}")
    if kind == "paused":
        return (f"Lesson detection paused for {name} after repeated failed calls to {provider}. "
                f"It tries again at {_when(doc['paused_until'])}. {_keep_capturing()}")
    if kind in ("blocked_auth", "blocked_credit"):
        why = "has no credit left" if kind == "blocked_credit" else "rejected the API key"
        return (f"Jev-assisted lesson detection is paused: {provider} {why}. The lessons loop itself is "
                "unaffected. Tell the user; they can top up or replace the key, or turn the feature off by "
                f"re-running /skill-improver:seed-lessons and choosing Off. {_keep_capturing()}")
    if kind == "no_key":
        var = PROVIDERS[provider][2]
        return (f"Lesson detection is on for {name} but no {var} is visible to this {runtime} session, "
                f"so nothing is scored. {_keep_capturing()}")
    return (f"Lesson detection for {name}: {kind}. {_keep_capturing()}")


_ROLLING = ("budget_calls", "budget_nudges")


def _episode(doc: dict, kind: str, now: float) -> str:
    return doc["episodes"].setdefault(kind, {"id": str(int(now)), "since": now})["id"]


def _queue(session: dict, kind: str, text: str, now: float, *, user: bool) -> None:
    session["outbox"].append({"id": uuid.uuid4().hex, "kind": kind, "text": text, "t": now, "user": user})


def _notify(doc: dict, session: dict, kind: str, now: float, **context) -> None:
    """Queue one notice for this session, unless it already has one for this episode."""
    runtime = context["runtime"]
    if kind == "no_key":
        episode = _episode(doc, f"no_key:{runtime}", now)
    elif kind == "paused":
        episode = str(int(doc["paused_until"]))
    elif kind in ("blocked_auth", "blocked_credit"):
        episode = str(int((doc["blocked"] or {}).get("since", now)))
    else:
        episode = ""
    told = session["told"].get(kind)
    if told and told.get("ep") == episode and not (kind in _ROLLING and now - told.get("t", 0) >= NOTICE_DEBOUNCE_S):
        return
    session["told"][kind] = {"ep": episode, "t": now}
    _queue(session, kind, _notice(kind, session=session, doc=doc, **context), now, user=True)


def _resume(doc: dict, episode_key: str, name: str, now: float) -> None:
    """Close an episode that had no stated end, telling only the sessions that were told of it."""
    episode = doc["episodes"].pop(episode_key, None)
    if not episode:
        return
    told_key = episode_key.split(":")[0]
    for other in doc["sessions"].values():
        if other["told"].get(told_key, {}).get("ep") == episode["id"]:
            del other["told"][told_key]
            _queue(other, "resume", f"Lesson detection resumed for {name}.", now, user=True)


def _flush(session: dict, now: float) -> list[dict]:
    """The outbox as messages for this event, dropping what is too old to still be true."""
    keep = [m for m in session["outbox"] if now - m.get("t", 0) < OUTBOX_TTL_S]
    session["outbox"] = []
    return [{"text": m["text"], "user": bool(m.get("user"))} for m in keep]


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


def _reserve(doc: dict, session: dict, ev: dict, provider: str, key_fp: str, limits: dict,
             now: float) -> tuple[str | None, str | None]:
    """Under the lock: claim one call from the budget, or say why not. Returns (reservation id, reason)."""
    live = [p for p in doc["pending"] if now - p["t"] < STALE_S]
    doc["errs"] += len(doc["pending"]) - len(live)  # a reservation never settled: its hook was killed
    doc["pending"] = live
    if doc["errs"] >= 3:
        doc["paused_until"], doc["errs"] = now + PAUSE_S, 0
    doc["call_ts"] = [t for t in doc["call_ts"] if now - t < BUDGET_S]
    if len([t for t in session["nudge_ts"] if now - t < BUDGET_S]) >= limits["max_nudges"]:
        return None, "budget_nudges"
    if not eligible(signature(ev), session, now=now, max_nudges=limits["max_nudges"]):
        return None, "ineligible"
    block = doc["blocked"]
    if block and (block["provider"] != provider or block["key_fp"] != key_fp):
        doc["blocked"] = block = None
    if block and now < block["retry_at"]:
        return None, "blocked_" + block["kind"]
    if now < doc["paused_until"]:
        return None, "paused"
    if len(doc["call_ts"]) >= limits["max_calls"]:
        return None, "budget_calls"
    reservation = uuid.uuid4().hex
    doc["pending"].append({"id": reservation, "t": now})
    doc["call_ts"].append(now)
    return reservation, None


def _block(doc: dict, kind: str, provider: str, key_fp: str, now: float) -> None:
    previous = doc["blocked"]
    same = bool(previous) and (previous["kind"], previous["provider"], previous["key_fp"]) == (kind, provider, key_fp)
    since = previous["since"] if same else now
    doc["blocked"] = {"kind": kind, "since": since, "provider": provider, "key_fp": key_fp,
                      "retry_at": now + BLOCK_S}
    other = "blocked_credit" if kind == "auth" else "blocked_auth"
    doc["episodes"].pop(other, None)
    doc["episodes"].setdefault("blocked_" + kind, {"id": str(int(since)), "since": since})


def _settle(doc: dict, session: dict, reservation: str, ev: dict, trigger_event: str, *, provider: str,
            key_fp: str, runtime: str, name: str, score: float | None, exc: JevError | None, now: float,
            limits: dict, log=_noop) -> list[dict]:
    """Under the lock, on freshly re-read state: record the outcome and return the messages it earns."""
    doc["pending"] = [p for p in doc["pending"] if p["id"] != reservation]
    context = {"name": name, "provider": provider, "limits": limits, "runtime": runtime}
    if exc is not None:
        outcome = "error:" + exc.kind
        doc["last"] = {"t": int(now), "outcome": outcome}
        log({"e": "call", "trigger": ev["k"], "outcome": outcome})
        if exc.kind in ("credit", "auth"):
            _block(doc, exc.kind, provider, key_fp, now)
            _notify(doc, session, "blocked_" + exc.kind, now, **context)
        else:
            doc["errs"] += 1
        return []
    doc["errs"] = 0
    outcome = "positive" if score >= WORTHY_MIN else "negative"
    doc["last"] = {"t": int(now), "outcome": outcome}
    log({"e": "call", "trigger": ev["k"], "score": round(score, 3), "outcome": outcome})
    doc["blocked"] = None
    for episode in ("blocked_auth", "blocked_credit", f"no_key:{runtime}"):
        _resume(doc, episode, name, now)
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
    seen[identity] = now
    if len(seen) > 128:
        for stale in sorted(seen, key=seen.get)[:len(seen) - 128]:
            del seen[stale]
    return again


def _event_name(runtime: str, payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    name = payload.get("hookEventName" if runtime == "antigravity" else "hook_event_name")
    return name if isinstance(name, str) else ""


def run(event: str | None, payload: dict, provider: str, *, env: dict, project_dir: Path,
        state_dir: Path, now: float, transport=call_jev, runtime: str = "claude",
        limits: dict | None = None) -> dict | None:
    """Handle one hook event.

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

    Returns:
        The hook's JSON output, or None when there is nothing to say (Antigravity always gets a
        valid object). Without a state document that can be locked and written, the caps cannot be
        enforced, so the detector stays inactive rather than call unbounded.
    """
    raw = dict(payload) if isinstance(payload, dict) else {}
    if event:
        raw["hookEventName" if runtime == "antigravity" else "hook_event_name"] = event
    ev = R.parse(runtime, raw)
    if ev is None:
        return R.render(runtime, _event_name(runtime, raw), [])
    session_id = re.sub(r"[^\w.-]", "_", str(ev.session))[:64]
    log = eval_logger(env, project_dir, session_id[:36], now)
    if is_capture_event(ev.name, ev.payload):
        if ev.name == "PostToolUse" and env.get(EVAL_ENV):
            receipt = capture_receipt(ev.payload)
            if receipt:
                queue_id, title = receipt
                log({"e": "queue_write", "queue_id": queue_id, "titles": [redact(title, 80)]})
        return R.render(runtime, ev.name, [])

    quiet = R.render(runtime, ev.name, [])
    try:
        R.ensure_private_dir(state_dir)
    except OSError:
        return quiet
    path = Path(state_dir) / STATE_FILE
    limits = limits or load_limits(state_dir)
    skey = R.session_key(runtime, ev.session, ev.agent)
    name = R.project_name(project_dir)
    key = find_key(provider, env, project_dir)
    key_fp = key_fingerprint(key) if key else ""
    context = {"name": name, "provider": provider, "limits": limits, "runtime": runtime}

    with locked(path) as ok:
        if not ok:
            return quiet
        doc = load_state(path, now=now)
        session = doc["sessions"].setdefault(skey, new_session(now))
        session["last_seen"] = now
        if _duplicate(session, ev, now):
            _skip(doc, "duplicate")
            _save(path, doc)
            return quiet
        effective = ev.effective
        if ev.name == "PreInvocation":
            fresh = bool(ev.prompt_key) and (ev.prompt_key != session["last_prompt_key"]
                                             or 0 < ev.invocation < session["last_invocation"])
            session["last_prompt_key"], session["last_invocation"] = ev.prompt_key, ev.invocation
            effective = "UserPromptSubmit" if fresh else "PreInvocation"
        if ev.ambiguous:
            _skip(doc, "workspace_ambiguous")
        if ev.unparsed:
            _skip(doc, "unparsed_failure")
        compact = None if ev.ambiguous else normalize(effective, ev.payload)
        trigger = compact is not None and compact["k"] in ("fail", "prompt")
        reservation, reason = None, None
        if compact is not None and key:
            compact = _scrub(compact, key)
            compact["t"] = now
            session["window"] = push(_fresh(session["window"], now), compact)
        if trigger and not key:
            reason = "no_key"
        elif trigger:
            reservation, reason = _reserve(doc, session, compact, provider, key_fp, limits, now)
        if reason:
            _skip(doc, reason)
            if reason != "ineligible":
                _notify(doc, session, reason, now, **context)
        window = [dict(e) for e in session["window"]]
        messages = [] if reservation or not ev.carrier else _flush(session, now)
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
                doc = load_state(path, now=now)
                session = doc["sessions"].setdefault(skey, new_session(now))
                made = _settle(doc, session, reservation, compact, effective, provider=provider, key_fp=key_fp,
                               runtime=runtime, name=name, score=score, exc=exc, now=now, limits=limits, log=log)
                for message in made:
                    if ev.carrier:
                        messages.append(message)
                    else:
                        _queue(session, "nudge", message["text"], now, user=False)
                if ev.carrier:
                    messages += _flush(session, now)
                _save(path, doc)
    _sweep(state_dir, now)
    return R.render(runtime, ev.name, messages) if messages or runtime == "antigravity" else None


def capture_group(project_dir: Path, session: str) -> str:
    """An opaque id shared by every window one session captures, so a benchmark can keep them together."""
    return hashlib.sha256(f"{Path(project_dir).resolve()}\0{session}".encode("utf-8")).hexdigest()[:12]


def _active_block(doc: dict, now: float) -> dict | None:
    block = doc["blocked"]
    return block if block and now < block["retry_at"] else None


def status(provider: str | None, *, env: dict, project_dir: Path, state_dir: Path, now: float,
           probe: bool, transport=call_jev, user_settings: Path | None = None) -> tuple[int, str]:
    """(exit code, report) for this project's detector over the last 24h. Never prints a key.

    Registration is checked first: a key and a reachable provider say nothing about whether the
    hooks run. The key is looked up as the hooks see it, with the settings `env` blocks merged in.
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
    if not key:
        lines.append(f"key: no {PROVIDERS[provider][2]} in the environment, Claude Code settings or .env")
        problems += 1
    else:
        lines.append(f"key: found for {provider}")
    state_path = Path(state_dir) / STATE_FILE
    doc = load_state(state_path, now=now)
    with contextlib.suppress(OSError, ValueError, AttributeError):
        if json.loads(state_path.read_text(encoding="utf-8")).get("v") != STATE_VERSION:
            lines.append("state: written by another version of the detector; the next hook run rebuilds it")
            problems += 1
    limits = load_limits(state_dir)
    sessions = [s for s in doc["sessions"].values() if now - s["last_seen"] <= BUDGET_S]
    calls = [t for t in doc["call_ts"] if now - t < BUDGET_S]
    nudges = sum(len([t for t in s["nudge_ts"] if now - t < BUDGET_S]) for s in sessions)
    lines.append(f"last 24h: {len(sessions)} session(s), {len(calls)} call(s), {nudges} nudge(s)")
    if len(calls) >= limits["max_calls"]:
        lines.append(f"budget: all {limits['max_calls']} calls used; next slot {_when(min(calls) + BUDGET_S)}")
        problems += 1
    if not sessions:
        lines.append("no detector hook has run here in the last 24h — use a new session, then rerun")
        problems += 1
    last = doc["last"]
    if last:
        lines.append(f"last call: {int(now) - last['t']}s ago, {last['outcome']}")
        if last["outcome"].startswith("error:"):
            problems += 1
    block = _active_block(doc, now)
    if block:
        lines.append(f"paused by a {block['kind']} error from {block['provider']} since {_when(block['since'])}; "
                     f"retries at {_when(block['retry_at'])}")
        problems += 1
    if now < doc["paused_until"]:
        lines.append(f"paused after repeated failed calls until {_when(doc['paused_until'])}")
        problems += 1
    if doc["skips"]:
        lines.append("skipped: " + ", ".join(f"{k} {v}" for k, v in sorted(doc["skips"].items())))
    if probe and key:
        try:
            transport(provider, key, build_body(PROVIDERS[provider][1], [{"k": "ok", "key": "probe"}], "fail"))
            lines.append("probe: ok")
            _clear_block_after_probe(state_path, provider, key_fingerprint(key), now)
        except JevError as exc:
            lines.append(f"probe: {exc.kind}")
            problems += 1
    return (1 if problems else 0), "\n".join(lines)


def _clear_block_after_probe(path: Path, provider: str, key_fp: str, now: float) -> None:
    with contextlib.suppress(OSError):
        with locked(path) as ok:
            if not ok:
                return
            doc = load_state(path, now=now)
            block = doc["blocked"]
            if block and block["provider"] == provider and block["key_fp"] == key_fp:
                doc["blocked"] = None
                _save(path, doc)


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


def main() -> int:
    """Entry point: `lesson_detect.py <provider> [--runtime claude|codex|antigravity]`, payload on stdin.

    Always exits 0. `--status` is the exception and never fails open: see `_status_cli`.
    """
    if len(sys.argv) > 1 and sys.argv[1] == "--status":
        return _status_cli(sys.argv[2:])
    runtime, provider = _arguments(sys.argv[1:])
    payload: dict = {}
    out = None
    try:
        loaded = json.load(sys.stdin)
        payload = loaded if isinstance(loaded, dict) else {}
        if R is not None and provider and runtime in R.RUNTIMES and payload:
            project = Path(R.project_dir(runtime, payload, os.environ) or ".")
            out = run(None, payload, provider, env=dict(os.environ), project_dir=project,
                      state_dir=default_state_dir(project), now=time.time(), runtime=runtime)
    except Exception:  # fail open: a detector must never break the session it watches
        out = None
    if out is None and runtime == "antigravity":
        out = {"decision": ""} if payload.get("hookEventName") == "Stop" else {}
    if out is not None:
        json.dump(out, sys.stdout)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
