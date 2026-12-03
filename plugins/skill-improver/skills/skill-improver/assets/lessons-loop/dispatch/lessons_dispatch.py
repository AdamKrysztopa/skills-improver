#!/usr/bin/env python3
"""One stable hook entry point for Codex, Antigravity and the Claude Code plugin.

    python3 -I lessons_dispatch.py claude|codex|antigravity [Event]     (hook payload JSON on stdin)

`Event` is the event the registration is for. Antigravity before 1.5.4 sends no `hookEventName`, so the
registration says it; a payload that names its event wins.

The command line registered with each tool never changes; this file may. It finds the project the
payload belongs to, and unless that project has the Lessons Loop installed it prints nothing and exits,
without starting git or reading anything else.

Nothing here runs code from a repository. The engine (detector, providers, runtime, session start, and the
scripts that read the ledger) is the installer-owned copy in `lib/<version>/` beside this file, or, when this
file runs from the plugin, the plugin's own shipped copies. A project supplies data only: its manifest
(`.claude/lessons-loop.json`: data contract and layout), its queue and its archive. Consent, config and state
live in the owner's XDG state directory, keyed by repository identity. Local edits to a project's
`.claude/hooks` apply to the project's own Claude Code registrations and to nothing started from here.

A project whose loop is from before 1.6, or whose manifest this engine does not understand, gets one
notice per session asking for an upgrade. Always exits 0; Antigravity always gets valid JSON.
"""

import os
import sys

# Registered as `python3 -I`, nothing below can be shadowed from the working directory; this keeps an
# older registration without -I from importing from the checkout it runs in.
sys.path[:] = [p for p in sys.path if p and os.path.isabs(p) and os.path.realpath(p) != os.path.realpath(os.getcwd())]

import hashlib
import json
import re
import stat
import time

sys.dont_write_bytecode = True

ENGINE_VERSION = "1.6.0"
SUPPORTED_CONTRACTS = (1,)
RUNTIMES = ("claude", "codex", "antigravity")
DETECT_EVENTS = ("UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "Stop", "PreInvocation")
START_EVENTS = ("SessionStart", "SubagentStart")
ALL_EVENTS = DETECT_EVENTS + START_EVENTS
EVENT_KEY = {"claude": "hook_event_name", "codex": "hook_event_name", "antigravity": "hookEventName"}
NOTICE_EVENTS = {"claude": ("SessionStart", "SubagentStart", "UserPromptSubmit"),
                 "codex": ("SessionStart", "UserPromptSubmit"),
                 "antigravity": ("SessionStart", "PreInvocation")}
MANIFEST = ".claude/lessons-loop.json"
MARKERS = (".claude/hooks/lessons_runtime.py", ".claude/hooks/lesson_detect.py",
           ".claude/hooks/session_start_lessons.py", MANIFEST)
HOOKS_REL = ".claude/hooks"
DETECT_MARKER = ("lesson_detect.py",)
START_MARKERS = ("session_start_lessons.py", "lessons_for_agents.py", "project-lessons.py")
SERVES = {"project-lessons.py": "lessons_for_agents.py"}
HOOK_TIMEOUT_S = 6
NOTICE_KEEP_S = 7 * 86400
NOTICE_LOCK_S = 0.5
MAX_PAYLOAD = 1 << 20
MAX_MANIFEST = 256 * 1024
MAX_TOML = 1 << 20
OWN_SET = "skill-improver"
NOTICE_STATE = "skew-notice.json"
CODEX_KEYS = {"hookSpecificOutput", "systemMessage", "decision", "reason", "continue", "stopReason", "suppressOutput"}
AGY_KEYS = {"injectSteps", "decision"}


def _has_marker(directory):
    return any(os.path.exists(os.path.join(directory, m)) for m in MARKERS)


def _read_line(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read(4096).strip()
    except (OSError, ValueError):
        return None


def _main_top(top):
    """The primary checkout of the repository a linked worktree at `top` belongs to, or None.

    A `.git` file is believed only when the directory it names points back at this checkout.
    """
    dot = os.path.join(top, ".git")
    if not os.path.isfile(dot):
        return None
    text = _read_line(dot)
    if not text or not text.startswith("gitdir:"):
        return None
    gitdir = os.path.realpath(os.path.join(top, text[7:].strip()))
    back = _read_line(os.path.join(gitdir, "gitdir"))
    commondir = _read_line(os.path.join(gitdir, "commondir"))
    if not back or not commondir or os.path.realpath(os.path.join(gitdir, back)) != os.path.realpath(dot):
        return None
    common = os.path.realpath(os.path.join(gitdir, commondir))
    return os.path.dirname(common) if os.path.basename(common) == ".git" else None


def locate(start):
    """(seeded root, [checkouts that may hold the loop's data]) for `start`, or None.

    A linked worktree lacks the loop's untracked files, so the same relative path in the primary
    checkout counts too and comes after the worktree's own.
    """
    here = os.path.realpath(start)
    chain, top = [], None
    current = here
    while True:
        chain.append(current)
        if os.path.exists(os.path.join(current, ".git")):
            top = current
            break
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    main = _main_top(top) if top else None
    for candidate in chain:
        sources = [candidate]
        if main:
            sources.append(os.path.normpath(os.path.join(main, os.path.relpath(candidate, top))))
        bases = [s for s in sources if _has_marker(s)]
        if bases:
            return candidate, bases
    return None


def _within(path, base):
    path, base = os.path.realpath(path), os.path.realpath(base).rstrip("/")
    return path == base or path.startswith(base + "/")


def target(runtime, payload, env):
    """(directory the payload belongs to, ambiguous), picked the way the detector picks it."""
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
    if runtime == "claude":
        return (env.get("CLAUDE_PROJECT_DIR") or cwd), False
    if runtime == "codex":
        return cwd, False
    listed = payload.get("workspacePaths")
    spaces = [p for p in (listed if isinstance(listed, list) else ()) if isinstance(p, str) and p]
    if cwd:
        if not spaces or any(_within(cwd, p) for p in spaces):
            return cwd, False
        return (spaces[0], False) if len(spaces) == 1 else (cwd, True)
    if spaces:
        return spaces[0], len(spaces) > 1
    return "", False


def event_name(runtime, payload):
    name = payload.get(EVENT_KEY.get(runtime, "hook_event_name"))
    return name if isinstance(name, str) else ""


def quiet(runtime, event):
    """What a hook that has nothing to say must print: Antigravity needs valid JSON, the others nothing."""
    if runtime != "antigravity":
        return None
    return b'{"decision":""}\n' if event == "Stop" else b"{}\n"


# --- the engine: code the installer or the plugin ships, never the project's ------------------------------

def engine_dirs():
    """The directories the shipped engine lives in, or [] when this dispatcher has none beside it.

    Installed by the installer: one flat directory `lib/<version>/` next to this file. Run from the plugin:
    the `hooks/` and `scripts/` directories of the plugin's own assets.
    """
    here = os.path.dirname(os.path.realpath(__file__))
    flat = os.path.join(here, "lib", ENGINE_VERSION)
    if os.path.isfile(os.path.join(flat, "lesson_detect.py")):
        return [flat]
    hooks, scripts = os.path.normpath(os.path.join(here, "..", "hooks")), os.path.normpath(os.path.join(here, "..", "scripts"))
    if os.path.isfile(os.path.join(hooks, "lesson_detect.py")):
        return [hooks, scripts]
    return []


def _engine_file(engine, name):
    for directory in engine:
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            return path
    return None


def _engine_trusted(engine):
    """Whether every engine directory belongs to this user and cannot be written by everyone."""
    for directory in engine:
        try:
            info = os.stat(directory)
        except OSError:
            return False
        if info.st_uid != os.getuid() or info.st_mode & 0o002:
            return False
    return bool(engine)


def _runtime_module(engine):
    """The engine's state-location module, or None when it is not there."""
    import importlib.util
    path = _engine_file(engine, "lessons_runtime.py")
    if path is None:
        return None
    spec = importlib.util.spec_from_file_location("lessons_runtime", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- consent ------------------------------------------------------------------------------------------------

def _config(runtime_module, project, env):
    """The project's config.json, or None unless it is a private regular file of this user."""
    path = os.path.join(str(runtime_module.state_dir(project, env)), "config.json")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return None
        with os.fdopen(fd, encoding="utf-8") as handle:
            fd = -1
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    return data if isinstance(data, dict) else None


def _enabled(config, runtime):
    flags = config.get("runtimes") if isinstance(config, dict) else None
    return not (isinstance(flags, dict) and flags.get(runtime) is False)


def _detecting(config, runtime):
    provider = config.get("provider") if isinstance(config, dict) else None
    return isinstance(provider, str) and provider not in ("", "off") and _enabled(config, runtime)


# --- the project's data contract ----------------------------------------------------------------------------

def _json_file(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            data = json.load(handle)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _manifest(base):
    """The manifest of one checkout, or None when it has no readable one."""
    try:
        fd = os.open(os.path.join(base, MANIFEST), os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MANIFEST:
            return None
        data = json.loads(os.read(fd, MAX_MANIFEST + 1).decode("utf-8", "replace"))
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        os.close(fd)
    return data if isinstance(data, dict) else None


def _relative(value, root_ok=False):
    """A project-relative path with no `.`, `..` or empty part; `root_ok` also allows the project root itself (`.`)."""
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value or "\0" in value:
        return None
    if value == "." and root_ok:
        return value
    return value if not any(p in ("", ".", "..") for p in value.split("/")) else None


def contract(manifest):
    """("ok", layout) when this engine reads the project's data, ("old", None) for a loop from before 1.6,
    ("unknown", None) for data written to a contract or format this engine does not know."""
    if not isinstance(manifest, dict) or "contract" not in manifest:
        return "old", None
    number = manifest["contract"]
    layout = manifest.get("layout")
    if (isinstance(number, bool) or number not in SUPPORTED_CONTRACTS or manifest.get("archive_format") not in ("legacy", "native")
            or not isinstance(layout, dict)):
        return "unknown", None
    found = {key: _relative(layout.get(key), root_ok=key == "scripts") for key in ("archive", "queue", "scripts")}
    return ("ok", found) if all(found.values()) else ("unknown", None)


def project_contract(bases):
    """The contract of the first checkout whose manifest this engine reads or knows it cannot read.

    A tracked pre-1.6 manifest in a linked worktree says "old" about the worktree's own files only: the primary
    checkout, upgraded since, may hold the 1.6 manifest, so an old one hands over to the next checkout.
    """
    state, layout = "old", None
    for base in bases:
        manifest = _manifest(base)
        if manifest is None:
            continue
        found = contract(manifest)
        if found[0] != "old":
            return found
        state, layout = found
    return state, layout


# --- routes that already serve an event ---------------------------------------------------------------------

def _hook_entries(data):
    """(event, matcher, command, group index, handler index, group, handler) for a Claude or Codex hooks document."""
    hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for g, group in enumerate(groups):
            inner = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(inner, list):
                continue
            matcher = group.get("matcher") if isinstance(group.get("matcher"), str) else ""
            for h, hook in enumerate(inner):
                if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                    yield event, matcher, hook["command"], g, h, group, hook


def _agy_entries(data):
    """(event, matcher, command) for every handler of an enabled Antigravity set other than ours."""
    top = data.get("hooks") if isinstance(data.get("hooks"), dict) else data
    for name, spec in top.items():
        if name == OWN_SET or not isinstance(spec, dict) or spec.get("enabled") is False:
            continue
        for event, items in spec.items():
            for item in items if isinstance(items, list) else ():
                grouped = isinstance(item, dict) and isinstance(item.get("hooks"), list)
                matcher = item.get("matcher") if grouped and isinstance(item.get("matcher"), str) else ""
                for hook in item["hooks"] if grouped else [item]:
                    if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                        yield event, matcher, hook["command"]


def _subject(runtime, event, payload):
    """What a matcher is tried against at this event, or None where the host ignores matchers."""
    if event in ("PostToolUse", "PostToolUseFailure"):
        if runtime == "antigravity":
            call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
            return call.get("name") if isinstance(call.get("name"), str) else ""
        return payload.get("tool_name") if isinstance(payload.get("tool_name"), str) else ""
    if runtime != "antigravity" and event in ("SessionStart", "SubagentStart"):
        key = "source" if event == "SessionStart" else "agent_type"
        return payload.get(key) if isinstance(payload.get(key), str) else ""
    return None


def _covers(matcher, runtime, event, payload):
    """Whether a registration's matcher lets it run at this event."""
    if matcher in ("", "*"):
        return True
    subject = _subject(runtime, event, payload)
    if subject is None:
        return True
    try:
        return bool(subject) and re.fullmatch(matcher, subject) is not None
    except re.error:
        return False


def _snake(event):
    return re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()


MATCHER_EVENTS = ("PreToolUse", "PermissionRequest", "PostToolUse", "SessionStart", "SessionEnd", "SubagentStart",
                  "SubagentStop", "PreCompact", "PostCompact")
CONTEXT_LIMIT_EVENTS = ("PreToolUse", "PostToolUse", "SessionStart", "UserPromptSubmit", "SubagentStart")
DEFAULT_CONTEXT_LIMIT = 2500


def _codex_hash(event, group, hook):
    """The hash Codex 0.172 computes for a command handler's current declaration (`currentHash` in its
    `hooks/list`): SHA-256 of the sorted-key JSON of the event and the handler as Codex normalizes them, or None
    for a declaration this does not model (the entry is then not taken to be trusted).

    Checked against Codex itself: a hooks.json entry's `currentHash` equals this for a SessionStart entry with a
    matcher and a status message and for a UserPromptSubmit entry with a timeout."""
    if sys.platform == "win32" or hook.get("type") != "command":
        return None
    timeout = hook.get("timeout", 600)
    runs_async = hook.get("async", False)
    status = hook.get("statusMessage")
    limit = hook.get("additionalContextLimit")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 0 or not isinstance(runs_async, bool) \
            or not (status is None or isinstance(status, str)):
        return None
    handler = {"type": "command", "command": hook["command"], "timeout": max(timeout, 1), "async": runs_async}
    if status is not None:
        handler["statusMessage"] = status
    if event in CONTEXT_LIMIT_EVENTS and limit is not None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            return None
        if limit != DEFAULT_CONTEXT_LIMIT:
            handler["additionalContextLimit"] = limit
    identity = {"event_name": _snake(event), "hooks": [handler]}
    matcher = group.get("matcher")
    if event in MATCHER_EVENTS and matcher is not None:
        if not isinstance(matcher, str):
            return None
        identity["matcher"] = matcher
    text = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _codex_trusted(config_toml, path, event, group, handler, current):
    """Whether Codex runs this entry as it is declared now: its config.toml holds a
    `[hooks.state."<file>:<event>:<group>:<handler>"]` record whose `trusted_hash` is the entry's current hash,
    and the record does not switch the entry off.

    Codex 0.172.0 writes the file's real path, the event in snake case and the two indices. An entry edited after
    it was trusted has another hash and Codex skips it as modified, so it serves nothing; an entry whose current
    hash is unknown (`current` is None) is not taken to be trusted either."""
    if not current:
        return False
    try:
        with open(config_toml, encoding="utf-8", errors="replace") as handle:
            text = handle.read(MAX_TOML)
    except OSError:
        return False
    suffix = f":{_snake(event)}:{group}:{handler}"
    wanted = re.compile(r"trusted_hash\s*=\s*(?:\"([^\"]*)\"|'([^']*)')")
    for file in {path, os.path.realpath(path)}:
        key = file + suffix
        start = text.find(key)
        while start >= 0:
            if text[start + len(key):start + len(key) + 1] not in ('"', "'"):
                start = text.find(key, start + 1)
                continue
            begin = text.rfind("\n", 0, start) + 1
            end = text.find("\n", start)
            end = len(text) if end < 0 else end
            if text[begin:end].lstrip().startswith("["):
                nxt = re.search(r"\n\s*\[", text[end:])
                block = text[end:end + nxt.start()] if nxt else text[end:]
            else:
                block = text[begin:end]
            found = wanted.search(block)
            if found and (found.group(1) or found.group(2)) == current \
                    and not re.search(r"(?:^|[\s,{])enabled\s*=\s*false\b", block, re.M):
                return True
            start = text.find(key, start + 1)
    return False


def active_route(runtime, event, payload, root, bases, env, markers):
    """True when a registration that is active for this runtime already runs `markers` at this event.

    Counted: the project's own Claude settings whose matcher covers the event; Codex entries (the project's, and
    the owner's user-wide file for a script this project has) that Codex has trusted; enabled Antigravity sets and
    the project's own file. A disabled set, an untrusted Codex entry or a matcher that excludes the event serves
    nothing, so it does not hold the dispatcher back.
    """
    home = env.get("HOME") or os.path.expanduser("~")

    def has(marker):
        return any(os.path.exists(os.path.join(b, HOOKS_REL, SERVES.get(marker, marker))) for b in bases)

    shared = [m for m in markers if has(m)]

    def runs(command, wanted):
        return "lessons_dispatch.py" not in command and any(m in command for m in wanted)

    if runtime == "claude":
        for name in ("settings.json", "settings.local.json"):
            data = _json_file(os.path.join(root, ".claude", name))
            for ev, matcher, command, *_ in (_hook_entries(data) if data else ()):
                if ev == event and runs(command, markers) and _covers(matcher, runtime, event, payload):
                    return True
        return False
    if runtime == "codex":
        codex_home = env.get("CODEX_HOME") or os.path.join(home, ".codex")
        toml = os.path.join(codex_home, "config.toml")
        for path, wanted in ((os.path.join(root, ".codex", "hooks.json"), markers),
                             (os.path.join(codex_home, "hooks.json"), shared)):
            data = _json_file(path) if wanted else None
            for ev, matcher, command, g, h, group, hook in (_hook_entries(data) if data else ()):
                if ev == event and runs(command, wanted) and _covers(matcher, runtime, event, payload) \
                        and _codex_trusted(toml, path, ev, g, h, _codex_hash(ev, group, hook)):
                    return True
        return False
    for path, wanted in ((os.path.join(root, ".agents", "hooks.json"), markers),
                         (os.path.join(home, ".gemini", "config", "hooks.json"), shared)):
        data = _json_file(path) if wanted else None
        for ev, matcher, command in (_agy_entries(data) if data else ()):
            if ev == event and runs(command, wanted) and _covers(matcher, runtime, event, payload):
                return True
    return False


# --- notices ------------------------------------------------------------------------------------------------

def _state_base(env):
    base = env.get("XDG_STATE_HOME") or ""
    if not os.path.isabs(base):
        base = os.path.join(env.get("HOME") or os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "lessons-loop")


def _first_notice(kind, runtime, root, session, now, env):
    """True once per (project, session, kind) while the condition lasts; the state is a private file under a lock."""
    try:
        import fcntl
        directory = _state_base(env)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return False
        fd = os.open(os.path.join(directory, NOTICE_STATE), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except (ImportError, OSError):
        return False
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return False
        deadline = time.monotonic() + NOTICE_LOCK_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.01)
        with os.fdopen(os.dup(fd), "r+", encoding="utf-8") as handle:
            try:
                data = json.load(handle)
                data = data if isinstance(data, dict) else {}
            except (OSError, ValueError):
                data = {}
            key = hashlib.sha256(os.fsencode(root)).hexdigest()[:16]
            who = hashlib.sha256(f"{kind}\0{runtime}\0{session}".encode("utf-8")).hexdigest()[:16]
            told = data.get(key) if isinstance(data.get(key), dict) else {}
            if who in told:
                return False
            told[who] = now
            data[key] = {k: t for k, t in told.items() if isinstance(t, (int, float)) and now - t < NOTICE_KEEP_S}
            data = {k: v for k, v in data.items() if v}
            handle.seek(0)
            handle.truncate()
            json.dump(data, handle)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _notice_output(runtime, event, text):
    if runtime == "antigravity":
        step = {"systemMessage": text, "metadata": {"user_markdown": text}}
        return {"injectSteps": [{"systemMessage": step}]}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}, "systemMessage": text}


def _upgrade_hint():
    return ("/skill-improver:seed-lessons --upgrade in Claude Code, or ask the lessons-loop skill to upgrade it "
            "in Codex or Antigravity")


def _skew_text(state, runtime, root):
    name = os.path.basename(root) or root
    if state == "old":
        return (f"The Lessons Loop in {name} is from before 1.6. Codex, Antigravity and the Claude Code plugin run "
                f"the shipped 1.6 engine, which does not read it, so this {runtime} session is not covered. "
                f"Upgrade the loop in this project: {_upgrade_hint()}.")
    return (f"The Lessons Loop in {name} was written in a data format the shipped engine (v{ENGINE_VERSION}) does "
            f"not know, so this {runtime} session is not covered. Update skill-improver, then upgrade the loop in "
            f"this project: {_upgrade_hint()}.")


def _skew_notice(state, runtime, event, root, payload, now, env):
    if event not in NOTICE_EVENTS[runtime]:
        return None
    session = payload.get("conversationId" if runtime == "antigravity" else "session_id") or "nosession"
    if not _first_notice(state, runtime, root, session, now, env):
        return None
    return (json.dumps(_notice_output(runtime, event, _skew_text(state, runtime, root))) + "\n").encode("utf-8")


# --- running the engine -------------------------------------------------------------------------------------

def _valid_output(runtime, event, data):
    """Whether a hook's stdout is one JSON object of the shape this runtime accepts for this event."""
    if not isinstance(data, dict):
        return False
    if runtime == "antigravity":
        if not set(data) <= AGY_KEYS:
            return False
        if "injectSteps" in data and not (isinstance(data["injectSteps"], list) and all(isinstance(s, dict) for s in data["injectSteps"])):
            return False
        return not ("decision" in data and not isinstance(data["decision"], str))
    if not set(data) <= CODEX_KEYS:
        return False
    specific = data.get("hookSpecificOutput")
    if specific is not None and not (isinstance(specific, dict) and specific.get("hookEventName") == event):
        return False
    return not ("systemMessage" in data and not isinstance(data["systemMessage"], str))


def _run(script, args, raw, env):
    import subprocess
    try:
        proc = subprocess.run([sys.executable, "-I", "-B", script, *args], input=raw, capture_output=True,
                              timeout=HOOK_TIMEOUT_S, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 and proc.stdout.strip() else None


def dispatch(runtime, raw, env=None, now=None, engine=None, bound=""):
    """The bytes to print for this hook payload, or None for no output. Never raises.

    `engine` names the engine directories outright (tests); by default they are the ones beside this file.
    `bound` is the event name the registration itself carries, used when the payload names none.
    """
    env = os.environ if env is None else env
    try:
        return _dispatch(runtime, raw, env, time.time() if now is None else now,
                         engine_dirs() if engine is None else list(engine), bound)
    except Exception:
        try:
            payload = json.loads(raw)
            return quiet(runtime, event_name(runtime, payload) or bound_event(bound))
        except Exception:
            return quiet(runtime, bound_event(bound))


def bound_event(bound):
    return bound if bound in ALL_EVENTS else ""


def _dispatch(runtime, raw, env, now, engine, bound=""):
    if runtime not in RUNTIMES:
        return None
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        return quiet(runtime, bound_event(bound))
    event = event_name(runtime, payload)
    if not event and bound_event(bound):
        event = bound
        payload[EVENT_KEY[runtime]] = event
        raw = json.dumps(payload).encode("utf-8")
    kind = "detect" if event in DETECT_EVENTS else "start" if event in START_EVENTS else None
    if kind is None:
        return quiet(runtime, event)
    start, ambiguous = target(runtime, payload, env)
    found = locate(start) if start and not (ambiguous and kind == "start") else None
    if found is None:
        return quiet(runtime, event)
    root, bases = found
    state, layout = project_contract(bases)
    module = _runtime_module(engine) if _engine_trusted(engine) else None
    config = _config(module, root, env) if module else None
    if state != "ok":
        if config is not None and not _enabled(config, runtime):
            return quiet(runtime, event)
        return _skew_notice(state, runtime, event, root, payload, now, env) or quiet(runtime, event)
    if config is None:
        return quiet(runtime, event)
    if kind == "detect" and not _detecting(config, runtime) or kind == "start" and not _enabled(config, runtime):
        return quiet(runtime, event)
    if config.get("repo") != module.identity(root):
        return quiet(runtime, event)
    markers = DETECT_MARKER if kind == "detect" else START_MARKERS
    if active_route(runtime, event, payload, root, bases, env, markers):
        return quiet(runtime, event)
    script = _engine_file(engine, "lesson_detect.py" if kind == "detect" else "session_start_lessons.py")
    if script is None:
        return quiet(runtime, event)
    args = ["--runtime", "subagent" if event == "SubagentStart" else runtime]
    if kind == "start":
        args += ["--root", root, *[a for d in engine for a in ("--lib", d)],
                 "--layout=" + json.dumps(layout, sort_keys=True)]
    child = {k: v for k, v in env.items() if not k.startswith("PYTHON")}
    if runtime != "claude":
        child.pop("CLAUDE_PROJECT_DIR", None)
    out = _run(script, args, raw, child)
    try:
        data = json.loads(out) if out is not None else None
    except ValueError:
        data = None
    if not _valid_output(runtime, event, data):
        return quiet(runtime, event)
    return (json.dumps(data) + "\n").encode("utf-8")


def check(runtime, start, env=None, engine=None):
    """Why this dispatcher would not run the engine for the project at `start`, one line each ([] = it would)."""
    env = os.environ if env is None else env
    engine = engine_dirs() if engine is None else list(engine)
    found = locate(start)
    if found is None:
        return ["no Lessons Loop is installed here"]
    root, _ = found
    if not engine or not _engine_trusted(engine) or _engine_file(engine, "lesson_detect.py") is None \
            or _engine_file(engine, "session_start_lessons.py") is None:
        return [f"the shipped engine v{ENGINE_VERSION} is missing or not owned by this user"]
    module = _runtime_module(engine)
    if module is None:
        return ["the engine's state module is missing"]
    config = _config(module, root, env)
    if config is None:
        return ["no private consent record for this project"]
    if config.get("repo") != module.identity(root):
        return ["the consent record names another repository"]
    return []


def main(argv):
    if len(argv) > 3 and argv[1] == "--check":
        problems = check(argv[2], argv[3]) if argv[2] in RUNTIMES else [f"unknown runtime {argv[2]}"]
        print("; ".join(problems) if problems else "ok")
        return 1 if problems else 0
    runtime = argv[1] if len(argv) > 1 else ""
    try:
        raw = sys.stdin.buffer.read(MAX_PAYLOAD)
    except (OSError, ValueError):
        raw = b""
    out = dispatch(runtime, raw, bound=argv[2] if len(argv) > 2 else "")
    if out:
        sys.stdout.buffer.write(out)
        sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
