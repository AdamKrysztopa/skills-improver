#!/usr/bin/env python3
"""One stable hook entry point for Codex, Antigravity and the Claude Code plugin.

    python3 -I lessons_dispatch.py claude|codex|antigravity     (hook payload JSON on stdin)

The command line registered with each tool never changes; this file may. It finds the project
the payload belongs to, and unless that project has the Lessons Loop installed it prints nothing
and exits, without starting git or reading anything else. For a project with the loop it runs the
project's own installed hook: `lesson_detect.py --runtime X` for detection events and
`session_start_lessons.py --runtime X` for session starts. A project that still has the detector
from before 1.6 gets one notice per session asking for an upgrade. Always exits 0; Antigravity
always gets valid JSON.

Consent binds to code. The installer, run by the owner, records outside the repository the loop's
identity and the sha256 of every hook file it installed. Nothing from a repository runs unless its
config exists, names this repository, and the files about to run still hash to what the owner
approved; the first checkout (the worktree, then the primary checkout) whose files match is the one
that runs. Where the config lives is worked out by the `lessons_runtime.py` beside this file or in
the plugin, never by the repository's copy, so a cloned repository cannot start itself.
"""

import os
import sys

# Registered as `python3 -I`, nothing below can be shadowed from the working directory; this keeps an
# older registration without -I from importing from the checkout it runs in.
sys.path[:] = [p for p in sys.path if p and os.path.isabs(p) and os.path.realpath(p) != os.path.realpath(os.getcwd())]

import hashlib
import json
import stat
import time

sys.dont_write_bytecode = True

RUNTIMES = ("claude", "codex", "antigravity")
DETECT_EVENTS = ("UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "Stop", "PreInvocation")
START_EVENTS = ("SessionStart", "SubagentStart")
CARRIERS = {"claude": ("UserPromptSubmit",), "codex": ("UserPromptSubmit",), "antigravity": ("PreInvocation",)}
MARKERS = (".claude/hooks/lessons_runtime.py", ".claude/hooks/lesson_detect.py",
           ".claude/hooks/session_start_lessons.py", ".claude/lessons-loop.json")
HOOKS_REL = ".claude/hooks"
DETECT_MARKER = ("lesson_detect.py",)
START_MARKERS = ("session_start_lessons.py", "lessons_for_agents.py")
HOOK_TIMEOUT_S = 6
NOTICE_KEEP_S = 7 * 86400
NOTICE_LOCK_S = 0.5
MAX_PAYLOAD = 1 << 20
MAX_HOOK_FILE = 4 << 20
OWN_SET = "skill-improver"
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
    """(seeded root, [checkouts that may hold the loop's files]) for `start`, or None.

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
    name = payload.get("hookEventName" if runtime == "antigravity" else "hook_event_name")
    return name if isinstance(name, str) else ""


def quiet(runtime, event):
    """What a hook that has nothing to say must print: Antigravity needs valid JSON, the others nothing."""
    if runtime != "antigravity":
        return None
    return b'{"decision":""}\n' if event == "Stop" else b"{}\n"


def _trusted_runtime():
    """The state-location module that ships with this dispatcher, or None when it is not there."""
    import importlib.util
    here = os.path.dirname(os.path.realpath(__file__))
    for path in (os.path.join(here, "lessons_runtime.py"), os.path.join(here, "..", "hooks", "lessons_runtime.py")):
        if os.path.isfile(path):
            spec = importlib.util.spec_from_file_location("lessons_runtime", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    return None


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


def _sha256(path):
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_HOOK_FILE + 1)
    except OSError:
        return None
    return None if len(data) > MAX_HOOK_FILE else hashlib.sha256(data).hexdigest()


def approved_base(config, group, script, bases):
    """The first checkout in `bases` whose files all hash to what the owner approved for `group`, or None.

    `group` is "detect" or "start"; the approved set must name `script` itself.
    """
    approved = (config.get("code") or {}).get(group) if isinstance(config.get("code"), dict) else None
    if not isinstance(approved, dict) or f"{HOOKS_REL}/{script}" not in approved:
        return None
    for base in bases:
        if all(isinstance(rel, str) and isinstance(digest, str) and not os.path.isabs(rel) and ".." not in rel.split("/")
               and _sha256(os.path.join(base, rel)) == digest for rel, digest in approved.items()):
            return base
    return None


def _takes_runtime(path):
    """Whether the installed SessionStart hook understands --runtime (1.6 and later)."""
    try:
        with open(path, "rb") as handle:
            return b"--runtime" in handle.read()
    except OSError:
        return False


def _json_file(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            data = json.load(handle)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _commands(data):
    """[(owner, event, command)] for every command in a Claude, Codex or Antigravity hooks document.

    `owner` is the name of an Antigravity set, else "".
    """
    found = []

    def walk(owner, event, node):
        if isinstance(node, dict):
            if isinstance(node.get("command"), str):
                found.append((owner, event, node["command"]))
            for child in node.values():
                if isinstance(child, (dict, list)):
                    walk(owner, event, child)
        elif isinstance(node, list):
            for child in node:
                walk(owner, event, child)

    top = data.get("hooks") if isinstance(data.get("hooks"), dict) else data
    for key, child in top.items():
        if isinstance(child, dict):
            for event, groups in child.items():
                walk(key, event, groups)
        else:
            walk("", key, child)
    return found


def _registered(path, event, markers):
    data = _json_file(path)
    if data is None:
        return False
    return any(ev == event and owner != OWN_SET and "lessons_dispatch.py" not in command
               and any(m in command for m in markers) for owner, ev, command in _commands(data))


def _local_route(root, event, markers):
    """True when this checkout's own Claude settings run `markers` at `event`: that route works without the plugin."""
    return any(_registered(os.path.join(root, ".claude", name), event, markers)
               for name in ("settings.json", "settings.local.json"))


def _legacy_owner(runtime, root, bases, event, env, markers):
    """True when a hook of the project, or an Antigravity or Codex set the owner wrote earlier, already runs
    `markers` at this event for a script this project has; the dispatcher then leaves the event to it."""
    home = env.get("HOME") or os.path.expanduser("~")

    def own(marker):
        return any(os.path.exists(os.path.join(b, HOOKS_REL, marker)) for b in bases)

    if runtime == "codex":
        project = [os.path.join(root, ".codex", "hooks.json")]
        shared = [os.path.join(env.get("CODEX_HOME") or os.path.join(home, ".codex"), "hooks.json")]
    else:
        project = [os.path.join(root, ".agents", "hooks.json")]
        shared = [os.path.join(home, ".gemini", "config", "hooks.json")]
    if any(_registered(path, event, markers) for path in project):
        return True
    present = [m for m in markers if own(m)]
    return bool(present) and any(_registered(path, event, present) for path in shared)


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
        fd = os.open(os.path.join(directory, "old-detector.json"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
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


def _enables_old_detector(bases):
    """True when a base's personal Claude settings (untracked, ours) register the detector of before 1.6."""
    for base in bases:
        path = os.path.join(base, ".claude", "settings.local.json")
        try:
            info = os.stat(path)
        except OSError:
            continue
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            continue
        data = _json_file(path)
        if data is not None and any(any(m in command for m in DETECT_MARKER) for _, _, command in _commands(data)):
            return True
    return False


def _notice(kind, runtime, event, root, payload, now, env, text):
    if event not in CARRIERS[runtime]:
        return None
    session = payload.get("conversationId" if runtime == "antigravity" else "session_id") or "nosession"
    if not _first_notice(kind, runtime, root, session, now, env):
        return None
    return (json.dumps(_notice_output(runtime, event, text)) + "\n").encode("utf-8")


def _old_detector_notice(runtime, event, root, bases, payload, now, env):
    if not _enables_old_detector(bases):
        return None
    name = os.path.basename(root) or root
    return _notice("old", runtime, event, root, payload, now, env,
                   f"Lesson detection in {name} still runs the detector from before 1.6, so this {runtime} session "
                   "is not covered and the 1.6 budget and notices are off. Upgrade the loop in this project: "
                   f"{_upgrade_hint()}.")


def _changed_notice(runtime, event, root, payload, now, env):
    name = os.path.basename(root) or root
    return _notice("changed", runtime, event, root, payload, now, env,
                   f"The Lessons Loop hook files in {name} are not the ones you approved, so this {runtime} session "
                   "did not run them. Review what changed, then approve it: "
                   f"{_upgrade_hint()}.")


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


def dispatch(runtime, raw, env=None, now=None):
    """The bytes to print for this hook payload, or None for no output. Never raises."""
    env = os.environ if env is None else env
    try:
        return _dispatch(runtime, raw, env, time.time() if now is None else now)
    except Exception:
        try:
            payload = json.loads(raw)
            return quiet(runtime, event_name(runtime, payload))
        except Exception:
            return quiet(runtime, "")


def _dispatch(runtime, raw, env, now):
    if runtime not in RUNTIMES:
        return None
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        return quiet(runtime, "")
    event = event_name(runtime, payload)
    kind = "detect" if event in DETECT_EVENTS else "start" if event in START_EVENTS else None
    if kind is None:
        return quiet(runtime, event)
    start, ambiguous = target(runtime, payload, env)
    found = locate(start) if start and not (ambiguous and kind == "start") else None
    if found is None:
        return quiet(runtime, event)
    root, bases = found
    module = _trusted_runtime()
    config = _config(module, root, env) if module else None
    if config is None:
        pre_16 = kind == "detect" and any(
            os.path.exists(os.path.join(b, HOOKS_REL, "lesson_detect.py"))
            and not os.path.exists(os.path.join(b, HOOKS_REL, "lessons_runtime.py")) for b in bases)
        return (_old_detector_notice(runtime, event, root, bases, payload, now, env) if pre_16 else None) \
            or quiet(runtime, event)
    if kind == "detect" and not _detecting(config, runtime) or kind == "start" and not _enabled(config, runtime):
        return quiet(runtime, event)
    markers = DETECT_MARKER if kind == "detect" else START_MARKERS
    if runtime == "claude" and _local_route(root, event, markers):
        return quiet(runtime, event)
    if runtime != "claude" and _legacy_owner(runtime, root, bases, event, env, markers):
        return quiet(runtime, event)
    if config.get("repo") != module.identity(root):
        return quiet(runtime, event)
    script = "lesson_detect.py" if kind == "detect" else "session_start_lessons.py"
    base = approved_base(config, kind, script, bases)
    if base is None:
        return _changed_notice(runtime, event, root, payload, now, env) or quiet(runtime, event)
    path = os.path.join(base, HOOKS_REL, script)
    args = ["--runtime", "subagent" if event == "SubagentStart" else runtime]
    if kind == "start":
        if not _takes_runtime(path):
            return quiet(runtime, event)
        args += ["--root", root, "--code-root", base]
    child = {k: v for k, v in env.items() if not k.startswith("PYTHON")}
    if runtime != "claude":
        child.pop("CLAUDE_PROJECT_DIR", None)
    out = _run(path, args, raw, child)
    try:
        data = json.loads(out) if out is not None else None
    except ValueError:
        data = None
    if not _valid_output(runtime, event, data):
        return quiet(runtime, event)
    return (json.dumps(data) + "\n").encode("utf-8")


def check(runtime, start, env=None):
    """Why this dispatcher would not run the approved hook files of the project at `start`, one line each ([] = it would)."""
    env = os.environ if env is None else env
    found = locate(start)
    if found is None:
        return ["no Lessons Loop is installed here"]
    root, bases = found
    module = _trusted_runtime()
    if module is None:
        return ["the dispatcher's own state module is missing"]
    config = _config(module, root, env)
    if config is None:
        return ["no private consent record for this project"]
    if config.get("repo") != module.identity(root):
        return ["the consent record names another repository"]
    if not _enabled(config, runtime):
        return []
    problems = []
    for group, script in (("detect", "lesson_detect.py"), ("start", "session_start_lessons.py")):
        wanted = group == "start" or _detecting(config, runtime)
        if wanted and isinstance(config.get("code"), dict) and group in config["code"] \
                and approved_base(config, group, script, bases) is None:
            problems.append(f"{script} is not the file the owner approved")
    return problems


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
    out = dispatch(runtime, raw)
    if out:
        sys.stdout.buffer.write(out)
        sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
