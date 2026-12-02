#!/usr/bin/env python3
"""One stable hook entry point for Codex, Antigravity and the Claude Code plugin.

    python3 lessons_dispatch.py claude|codex|antigravity     (hook payload JSON on stdin)

The command line registered with each tool never changes; this file may. It finds the project
the payload belongs to, and unless that project has the Lessons Loop installed it prints nothing
and exits, without starting git or reading anything else. For a project with the loop it runs the
project's own installed hook: `lesson_detect.py --runtime X` for detection events and
`session_start_lessons.py --runtime X` for session starts. A project that still has the detector
from before 1.6 gets one notice per session asking for an upgrade. Always exits 0; Antigravity
always gets valid JSON.

Nothing from a repository runs unless the owner gave that repository a detector config outside it
(the installer writes it). The repository's own files only say where the loop is; where its config
lives is worked out by the `lessons_runtime.py` beside this file or in the plugin, never by the
repository's copy, so a cloned repository cannot start itself.
"""

import hashlib
import json
import os
import stat
import sys
import time

RUNTIMES = ("claude", "codex", "antigravity")
DETECT_EVENTS = ("UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "Stop", "PreInvocation")
START_EVENTS = ("SessionStart", "SubagentStart")
CARRIERS = {"claude": ("UserPromptSubmit",), "codex": ("UserPromptSubmit",), "antigravity": ("PreInvocation",)}
MARKERS = (".claude/hooks/lessons_runtime.py", ".claude/hooks/lesson_detect.py",
           ".claude/hooks/session_start_lessons.py", ".claude/lessons-loop.json")
HOOK_TIMEOUT_S = 6
NOTICE_KEEP_S = 7 * 86400
MAX_PAYLOAD = 1 << 20


def _has_marker(directory):
    return any(os.path.exists(os.path.join(directory, m)) for m in MARKERS)


def _main_top(top):
    """The primary checkout of the repository a linked worktree at `top` belongs to, or None."""
    dot = os.path.join(top, ".git")
    if not os.path.isfile(dot):
        return None
    try:
        with open(dot, encoding="utf-8") as handle:
            text = handle.read().strip()
        if not text.startswith("gitdir:"):
            return None
        gitdir = os.path.realpath(os.path.join(top, text[7:].strip()))
        with open(os.path.join(gitdir, "commondir"), encoding="utf-8") as handle:
            common = os.path.realpath(os.path.join(gitdir, handle.read().strip()))
    except OSError:
        return None
    return os.path.dirname(common) if os.path.basename(common) == ".git" else None


def locate(start):
    """(seeded root, directory of the loop's installed hooks) for `start`, or None.

    A linked worktree lacks the loop's untracked files, so the same relative path in the primary
    checkout counts too, and supplies the hooks when the worktree's own branch predates them.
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
            sources.append(os.path.join(main, os.path.relpath(candidate, top)))
        for source in sources:
            if _has_marker(source):
                own = os.path.join(candidate, ".claude", "hooks")
                theirs = os.path.join(source, ".claude", "hooks")
                return candidate, own if os.path.exists(os.path.join(own, "lessons_runtime.py")) else theirs
    return None


def candidates(runtime, payload, env):
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
    if runtime == "claude":
        return [p for p in (env.get("CLAUDE_PROJECT_DIR"), cwd) if p]
    if runtime == "codex":
        return [cwd] if cwd else []
    listed = payload.get("workspacePaths")
    spaces = [p for p in (listed if isinstance(listed, list) else ()) if isinstance(p, str) and p]
    return ([cwd] if cwd else []) + spaces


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


def _takes_runtime(path):
    """Whether the installed SessionStart hook understands --runtime (1.6 and later)."""
    try:
        with open(path, "rb") as handle:
            return b"--runtime" in handle.read()
    except OSError:
        return False


def _registers_session_start(root):
    for name in ("settings.json", "settings.local.json"):
        try:
            with open(os.path.join(root, ".claude", name), encoding="utf-8", errors="replace") as handle:
                if "session_start_lessons.py" in handle.read():
                    return True
        except OSError:
            continue
    return False


def _enables_old_detector(root):
    for name in ("settings.local.json", "settings.json"):
        try:
            with open(os.path.join(root, ".claude", name), encoding="utf-8", errors="replace") as handle:
                if "lesson_detect.py" in handle.read():
                    return True
        except OSError:
            continue
    return False


def _state_base(env):
    base = env.get("XDG_STATE_HOME") or ""
    if not os.path.isabs(base):
        base = os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "lessons-loop")


def _first_notice(runtime, root, session, now, env):
    """True once per (project, session) while the old detector stays installed."""
    directory = _state_base(env)
    path = os.path.join(directory, "old-detector.json")
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        data = {}
    key = hashlib.sha256(os.fsencode(root)).hexdigest()[:16]
    who = hashlib.sha256(f"{runtime}\0{session}".encode("utf-8")).hexdigest()[:16]
    told = data.get(key) if isinstance(data.get(key), dict) else {}
    if who in told:
        return False
    told[who] = now
    data[key] = {k: t for k, t in told.items() if isinstance(t, (int, float)) and now - t < NOTICE_KEEP_S}
    data = {k: v for k, v in data.items() if v}
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, path)
    except OSError:
        return False
    return True


def _old_detector_output(runtime, event, root, text):
    if runtime == "antigravity":
        step = {"systemMessage": text, "metadata": {"user_markdown": text}}
        return {"injectSteps": [{"systemMessage": step}]}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}, "systemMessage": text}


def _old_detector_notice(runtime, event, root, payload, now, env):
    if event not in CARRIERS[runtime] or not _enables_old_detector(root):
        return None
    session = payload.get("conversationId" if runtime == "antigravity" else "session_id") or "nosession"
    if not _first_notice(runtime, root, session, now, env):
        return None
    name = os.path.basename(root) or root
    text = (f"Lesson detection in {name} still runs the detector from before 1.6, so this {runtime} session is not "
            "covered and the 1.6 budget and notices are off. Upgrade the loop in this project: "
            "/skill-improver:seed-lessons --upgrade in Claude Code, or ask the lessons-loop skill to upgrade it "
            "in Codex or Antigravity.")
    return (json.dumps(_old_detector_output(runtime, event, root, text)) + "\n").encode("utf-8")


def _run(script, args, raw, env):
    import subprocess
    try:
        proc = subprocess.run([sys.executable, "-I", script, *args], input=raw, capture_output=True,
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
    found = None
    for start in candidates(runtime, payload, env):
        found = locate(start)
        if found:
            break
    if found is None:
        return quiet(runtime, event)
    root, hooks = found
    if kind == "detect" and not os.path.isfile(os.path.join(hooks, "lessons_runtime.py")) \
            and os.path.isfile(os.path.join(hooks, "lesson_detect.py")):
        return _old_detector_notice(runtime, event, root, payload, now, env) or quiet(runtime, event)
    module = _trusted_runtime()
    config = _config(module, root, env) if module else None
    if config is None:
        return quiet(runtime, event)
    if kind == "detect":
        script, args = "lesson_detect.py", ["--runtime", runtime]
        if not _detecting(config, runtime):
            return quiet(runtime, event)
    else:
        if runtime == "claude" and event == "SessionStart" and _registers_session_start(root):
            return None
        script = "session_start_lessons.py"
        args = ["--runtime", "subagent" if event == "SubagentStart" else runtime]
        if not _enabled(config, runtime):
            return quiet(runtime, event)
    path = os.path.join(hooks, script)
    if not os.path.isfile(path) or (kind == "start" and not _takes_runtime(path)):
        return quiet(runtime, event)
    out = _run(path, args, raw, env)
    return out if out is not None else quiet(runtime, event)


def main(argv):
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
