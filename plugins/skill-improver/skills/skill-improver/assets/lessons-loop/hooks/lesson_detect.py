#!/usr/bin/env python3
"""Hook: Jev-assisted lesson detection (optional).

Watches a small, redacted window of recent events and asks Jev one question: does
this look like a lesson worth capturing? Jev only scores. On a high score the hook
tells Claude to run the `lessons` skill; Claude writes the entry, and the queue,
drain and archive take over unchanged.

Registered in .claude/settings.local.json by `seed_lessons.py --jev-provider`.
Hook mode fails open: every error path exits 0 and prints nothing a session could trip on.
`--status [provider] [--probe]` is the one exception: it is run by a person, reads the provider from
the project's registration, reports on stderr and exits 1 when anything is wrong, including its own failure.

Measurement is off unless SKILL_IMPROVER_JEV_EVAL names a file: then one JSON line per Jev call,
nudge and queue write is appended there, and nothing else about the hook's behaviour changes.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

PROVIDERS = {
    "openrouter": ("https://openrouter.ai/api/v1/systemone", "jev-1.13", "OPENROUTER_API_KEY"),
    "typesafe": ("https://api.typesafe.ai/v1/systemone", "jev-1.13.0", "TYPESAFE_API_KEY"),
}

WORTHY_MIN = 0.6
WINDOW = 8
COOLDOWN_S = 600
MAX_NUDGES = 3
MAX_CALLS = 30
TIMEOUT_S = 2.0
LOCK_TIMEOUT_S = 1.0
STALE_S = 10
STATE_TTL_S = 86400
PAUSE_S = 1800
STATE_VERSION = 2
EVAL_ENV = "SKILL_IMPROVER_JEV_EVAL"
EVENTS = (("PostToolUse", "Bash|Edit|Write|MultiEdit"), ("PostToolUseFailure", None), ("UserPromptSubmit", None))
PROJECT_SETTINGS = (".claude/settings.json", ".claude/settings.local.json")
USER_SETTINGS = Path.home() / ".claude" / "settings.json"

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
    return {
        "model": model,
        "state": {"trigger": trigger, "events": [ev for ev in window if not capture_invocation(ev.get("cmd"))]},
        "questions": {"worthy": {"type": "noul", "instructions": QUESTION}},
    }


def eligible(sig: str, state: dict, *, now: float) -> bool:
    """True when a nudge for this problem could still be emitted: not a repeat, not cooling, under the cap."""
    return sig not in state["fired"] and state["nudges"] < MAX_NUDGES and now >= state["cooldown_until"]


def mark_fired(state: dict, sig: str, *, now: float) -> None:
    """Record a nudge so it is not repeated and the cooldown starts."""
    state["fired"] = state["fired"] + [sig]
    state["nudges"] += 1
    state["cooldown_until"] = now + COOLDOWN_S


def nudge_text(trigger: str, n_events: int) -> str:
    """The text Claude sees: stated as project fact, because Claude Code documents that text framed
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

def find_key(provider: str, env: dict, project_dir: Path) -> str | None:
    """Find the provider's API key: the process environment first, then project `.env`.

    Args:
        provider: A key of PROVIDERS.
        env: The process environment.
        project_dir: The project root, where `.env` may live.

    Returns:
        The key, or None. Only the provider's own variable is ever read from `.env`.
    """
    name = PROVIDERS[provider][2]
    if env.get(name):
        return env[name]
    try:
        lines = (Path(project_dir) / ".env").read_text(encoding="utf-8", errors="replace").splitlines()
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


# --- per-session state --------------------------------------------------------

def new_state() -> dict:
    """An empty per-session state."""
    return {"v": STATE_VERSION, "window": [], "fired": [], "nudges": 0, "cooldown_until": 0,
            "calls": 0, "errs": 0, "paused_until": 0, "blocked": False, "last": None, "project": "",
            "pending": []}


def load_state(path: Path, *, now: float) -> dict:
    """Load session state, discarding event text saved before capture suppression."""
    try:
        if now - path.stat().st_mtime > STATE_TTL_S:
            return new_state()
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return new_state()
    if not isinstance(data, dict):
        return new_state()
    if data.get("v") == 1:
        return {**new_state(), **data, "v": STATE_VERSION, "window": []}
    if data.get("v") != STATE_VERSION:
        return new_state()
    return {**new_state(), **data}


def save_state(path: Path, state: dict) -> None:
    """Write state atomically with owner-only permissions. A lost update costs one nudge at most."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name("%s.%d.%d.tmp" % (path.name, os.getpid(), threading.get_ident()))
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(str(tmp), str(path))
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def locked(path: Path, *, timeout: float = LOCK_TIMEOUT_S):
    """Serialise one read-modify-write of `path` across parallel hooks. Yields False on timeout.

    Without fcntl (Windows), or where the filesystem refuses flock, this yields True unlocked, so
    parallel hooks can race and at worst lose an event.
    """
    if fcntl is None:
        yield True
        return
    lock = path.with_suffix(".lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        yield False
        return
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            yield False
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            if time.monotonic() >= deadline:
                yield False
                return
            time.sleep(0.01)
            continue
        except OSError:
            os.close(fd)
            yield True
            return
        if _is_current(fd, lock):
            break
        os.close(fd)  # the sweep reaped this inode between our open and our flock
    try:
        yield True
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _is_current(fd: int, lock: Path) -> bool:
    try:
        on_disk, held = os.stat(str(lock)), os.fstat(fd)
    except OSError:
        return False
    return (on_disk.st_dev, on_disk.st_ino) == (held.st_dev, held.st_ino)


def _reap_lock(lock: Path) -> None:
    """Unlink a lock only while holding it; a waiter on the old inode then sees it is not current."""
    fd = os.open(str(lock), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _is_current(fd, lock):
            lock.unlink()
    finally:
        os.close(fd)


def default_state_dir() -> Path:
    """Per-user temp directory: never in the repo, reaped by the OS."""
    return Path(tempfile.gettempdir()) / ("skill-improver-jev-%d" % getattr(os, "getuid", lambda: 0)())


def _sweep(state_dir: Path, now: float) -> None:
    for old in (*state_dir.glob("*.json"), *state_dir.glob("*.lock")):
        try:
            if now - old.stat().st_mtime <= STATE_TTL_S:
                continue
            if old.suffix != ".lock":
                old.unlink()
            elif fcntl is not None:
                _reap_lock(old)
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


# --- the hook -----------------------------------------------------------------

def _context(event: str, text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def _on_error(exc: JevError, event: str, provider: str, state: dict, now: float) -> dict | None:
    if exc.kind in ("credit", "auth"):
        already = state["blocked"]
        state["blocked"] = True
        if already:
            return None
        why = "has no credit left" if exc.kind == "credit" else "rejected the API key"
        return _context(event, (
            f"Jev-assisted lesson detection is paused: {provider} {why}. The lessons loop itself is "
            "unaffected. Tell the user; they can top up or replace the key, or turn the feature off by "
            "re-running /skill-improver:seed-lessons and choosing Off."))
    return None


def _scrub(ev: dict, key: str) -> dict:
    return json.loads(json.dumps(ev).replace(key, "[redacted]")) if len(key) >= 8 else ev


def _save(path: Path, state: dict) -> bool:
    try:
        save_state(path, state)
    except OSError:
        return False
    return True


def _reserve(ev: dict, state: dict, now: float) -> bool:
    """Under the lock: claim one call from the budget, or say no."""
    live = [t for t in state["pending"] if now - t < STALE_S]
    state["errs"] += len(state["pending"]) - len(live)  # a reservation never settled: its hook was killed
    state["pending"] = live
    if state["errs"] >= 3:
        state["paused_until"], state["errs"] = now + PAUSE_S, 0
    if state["blocked"] or now < state["paused_until"] or state["calls"] >= MAX_CALLS:
        return False
    if not eligible(signature(ev), state, now=now):
        return False
    state["calls"] += 1
    state["pending"].append(now)
    return True


def _settle(event: str, ev: dict, state: dict, provider: str, score: float | None,
            exc: JevError | None, now: float, log=_noop) -> dict | None:
    """Under the lock, on freshly re-read state: record the outcome and decide the nudge."""
    if now in state["pending"]:
        state["pending"].remove(now)
    if exc is not None:
        state["errs"] += 1
        state["last"] = {"t": int(now), "outcome": "error:" + exc.kind}
        log({"e": "call", "trigger": ev["k"], "outcome": "error:" + exc.kind})
        return _on_error(exc, event, provider, state, now)
    state["errs"] = 0
    outcome = "positive" if score >= WORTHY_MIN else "negative"
    state["last"] = {"t": int(now), "outcome": outcome}
    log({"e": "call", "trigger": ev["k"], "score": round(score, 3), "outcome": outcome})
    sig = signature(ev)
    if score < WORTHY_MIN or not eligible(sig, state, now=now):
        return None
    mark_fired(state, sig, now=now)
    log({"e": "nudge", "trigger": ev["k"], "events": len(state["window"])})
    return _context(event, nudge_text(ev["k"], len(state["window"])))


def run(event: str, payload: dict, provider: str, *, env: dict, project_dir: Path,
        state_dir: Path, now: float, transport=call_jev) -> dict | None:
    """Handle one hook event.

    Args:
        event: Hook event name.
        payload: The hook's stdin JSON.
        provider: A key of PROVIDERS.
        env: The process environment.
        project_dir: The project root.
        state_dir: Where per-session state lives.
        now: Current time in seconds.
        transport: Injected Jev call; defaults to call_jev.

    Returns:
        The hook's JSON output, or None when there is nothing to say. Without writable state
        the caps cannot be enforced, so the detector stays inactive rather than call unbounded.
    """
    session = re.sub(r"[^\w.-]", "_", str(payload.get("session_id") or "nosession"))[:64]
    if is_capture_event(event, payload):
        if event == "PostToolUse" and env.get(EVAL_ENV):
            receipt = capture_receipt(payload)
            if receipt:
                queue_id, title = receipt
                eval_logger(env, project_dir, session[:36], now)(
                    {"e": "queue_write", "queue_id": queue_id, "titles": [redact(title, 80)]}
                )
        return None

    key = find_key(provider, env, project_dir)
    ev = normalize(event, payload) if key else None
    if ev is None:
        return None
    ev = _scrub(ev, key)
    path = state_dir / (session + ".json")
    with locked(path) as ok:
        if not ok:
            return None
        state = load_state(path, now=now)
        state["project"] = state["project"] or str(Path(project_dir).resolve())
        state["window"] = push(state["window"], ev)
        call = ev["k"] in ("fail", "prompt") and _reserve(ev, state, now)
        if not _save(path, state):
            return None
        window = list(state["window"])
    corpus = env.get("SKILL_IMPROVER_JEV_CORPUS")
    if corpus and ev["k"] in ("fail", "prompt"):
        try:
            fd = os.open(str(Path(project_dir) / corpus), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"t": int(now), "g": capture_group(project_dir, session),
                                         "trigger": ev["k"], "window": window}) + "\n")
        except OSError:
            pass
    log = eval_logger(env, project_dir, session[:36], now)
    if ev["k"] == "edit" and os.path.basename(ev["key"]) == "lessons.md":
        log({"e": "queue_write", "titles": queue_titles(payload["tool_input"])})
    out = None
    if call:
        score, exc = None, None
        try:
            score = transport(provider, key, build_body(PROVIDERS[provider][1], window, ev["k"]))
        except JevError as caught:
            exc = caught
        with locked(path) as ok:
            if ok:
                state = load_state(path, now=now)
                out = _settle(event, ev, state, provider, score, exc, now, log)
                _save(path, state)
    _sweep(state_dir, now)
    return out


def capture_group(project_dir: Path, session: str) -> str:
    """An opaque id shared by every window one session captures, so a benchmark can keep them together."""
    return hashlib.sha256(f"{Path(project_dir).resolve()}\0{session}".encode("utf-8")).hexdigest()[:12]


def status(provider: str | None, *, env: dict, project_dir: Path, state_dir: Path, now: float,
           probe: bool, transport=call_jev, user_settings: Path | None = None) -> tuple[int, str]:
    """(exit code, report) for this project's detector over the last STATE_TTL_S. Never prints a key.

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
    sessions = []
    for path in state_dir.glob("*.json"):
        data = load_state(path, now=now)
        if data.get("project") == str(Path(project_dir).resolve()):
            sessions.append(data)
    calls = sum(s["calls"] for s in sessions)
    nudges = sum(s["nudges"] for s in sessions)
    lines.append(f"last 24h: {len(sessions)} session(s), {calls} call(s), {nudges} nudge(s)")
    if not sessions:
        lines.append("no detector hook has run here in the last 24h — use a new Claude Code session, then rerun")
        problems += 1
    lasts = sorted((s["last"] for s in sessions if s.get("last")), key=lambda r: r["t"])
    if lasts:
        lines.append(f"last call: {int(now) - lasts[-1]['t']}s ago, {lasts[-1]['outcome']}")
        if lasts[-1]["outcome"].startswith("error:"):
            problems += 1
    blocked = sum(1 for s in sessions if s["blocked"])
    if blocked:
        lines.append(f"{blocked} session(s) paused by a credit or auth error")
        problems += 1
    if probe and key:
        try:
            transport(provider, key, build_body(PROVIDERS[provider][1], [{"k": "ok", "key": "probe"}], "fail"))
            lines.append("probe: ok")
        except JevError as exc:
            lines.append(f"probe: {exc.kind}")
            problems += 1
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
                          state_dir=default_state_dir(), now=time.time(), probe="--probe" in args)
    except Exception as exc:  # type name only: str(exc) could carry a key
        print(f"status: internal error ({type(exc).__name__})", file=sys.stderr)
        return 1
    print(text)
    return rc


def main() -> int:
    """Entry point: `lesson_detect.py <provider>` with the hook payload on stdin. Always exits 0.

    `--status` is the exception and never fails open: see `_status_cli`.
    """
    if len(sys.argv) > 1 and sys.argv[1] == "--status":
        return _status_cli(sys.argv[2:])
    try:
        provider = sys.argv[1] if len(sys.argv) > 1 else ""
        if provider not in PROVIDERS:
            return 0
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        project = Path(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or ".")
        out = run(payload.get("hook_event_name"), payload, provider, env=dict(os.environ),
                  project_dir=project, state_dir=default_state_dir(), now=time.time())
    except Exception:  # fail open: a detector must never break the session it watches
        return 0
    if out:
        json.dump(out, sys.stdout)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
