#!/usr/bin/env python3
"""Lessons Loop runtime core: where state lives and how each agent runtime talks to the hooks.

`parse` turns a Claude Code, Codex or Antigravity hook payload into one `Event` whose `payload` is
shaped like a Claude Code payload, so the detector scores all three the same way. `render` turns
messages back into the one output shape each runtime accepts. Standard library only; every
function fails soft, because a hook must never break the session it watches.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path

CONTRACT = 3
ENGINE_VERSION = "1.6.0"
DATA_CONTRACT = 1
ENGINE_FILES = ("lessons_dispatch.py", "lessons_runtime.py", "lesson_providers.py", "lesson_detect.py",
                "session_start_lessons.py", "lessons_archive.py", "lessons_catch.py", "lessons_graph.py")
RUNTIMES = ("claude", "codex", "antigravity")
STATE_NAME = "lessons-loop"
LOOP_MARKERS = (".claude/hooks/lesson_detect.py", ".claude/lessons-loop.json",
                ".claude/hooks/lessons_runtime.py", ".claude/hooks/session_start_lessons.py")

_CARRIERS = {
    "claude": ("UserPromptSubmit", "PostToolUse", "PostToolUseFailure"),
    "codex": ("UserPromptSubmit", "PostToolUse"),
    "antigravity": ("PreInvocation", "SessionStart"),
}


# --- where state lives --------------------------------------------------------

def _points_back(gitdir, top):
    """True when the linked-worktree record in `gitdir` names `top`'s `.git` file as its own."""
    try:
        recorded = (gitdir / "gitdir").read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return (gitdir / recorded).resolve() == (top / ".git").resolve()


def _owns_worktree(gitdir, top):
    """True when the git directory `gitdir` of a submodule names `top` as its working tree."""
    try:
        config = (gitdir / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    value = _git_config_value(config, "core", "worktree")
    return bool(value) and (gitdir / value).resolve() == top.resolve()


def git_layout(start):
    """(worktree top, common git dir) for the checkout holding `start`, or None outside git.

    A linked worktree has a `.git` file pointing at `<common>/worktrees/<name>`, whose `commondir`
    file names the shared directory; a submodule has no `commondir` and is its own repository. A `.git`
    file is believed only when the directory it names points back at this checkout, so a crafted file
    cannot borrow another repository's identity.
    """
    here = Path(start).resolve()
    for top in (here, *here.parents):
        dot = top / ".git"
        if dot.is_dir():
            return top, dot.resolve()
        if dot.is_file():
            try:
                match = re.match(r"gitdir:\s*(.+)", dot.read_text(encoding="utf-8").strip())
                if not match:
                    return None
                gitdir = (top / match[1].strip()).resolve()
                if not (gitdir / "commondir").is_file():
                    return (top, gitdir) if _owns_worktree(gitdir, top) else None
                if not _points_back(gitdir, top):
                    return None
                common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve()
            except OSError:
                return None
            return top, common
    return None


def identity(project_dir):
    """What names this loop for the owner's record: {"common": git common dir ("" outside git), "root": seeded
    root relative to the checkout top (the absolute root outside git)}."""
    here = Path(project_dir).resolve()
    layout = git_layout(here)
    if layout is None:
        return {"common": "", "root": str(_seeded_root(here, Path(here.anchor)) or here)}
    top, common = layout
    root = _seeded_root(here, top, _main_top(common))
    return {"common": str(common), "root": root.relative_to(top).as_posix() if root else "."}


def _has_marker(directory):
    return any((directory / marker).exists() for marker in LOOP_MARKERS)


def _main_top(common):
    """The primary checkout of the repository whose git directory is `common`, or None when unknown.

    Most repositories keep it beside `.git`; a submodule's git directory sits under the parent's
    `.git/modules` and names its working tree in `core.worktree`.
    """
    if common.name == ".git":
        return common.parent
    try:
        config = (common / "config").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    value = _git_config_value(config, "core", "worktree")
    if not value:
        return None
    primary = (common / value).resolve()
    return primary if primary.is_dir() else None


_ESCAPES = {"n": "\n", "t": "\t", "b": "\b", "\\": "\\", '"': '"'}


def _git_config_value(text, section, name):
    """The last value of `section.name` in git-config text: quotes, escapes and comments as git reads them."""
    current, found = "", None
    for line in text.splitlines():
        head = re.match(r"\s*\[([^\]\s\"]+)(?:\s+\"[^\"]*\")?\]\s*(.*)$", line)
        if head:
            subsection = '"' in line.split("]")[0]
            current, line = head[1].lower() + ("." if subsection else ""), head[2]
        key = re.match(rf"\s*{re.escape(name)}\s*(?:=\s*(.*))?$", line, re.I)
        if current != section or not key:
            continue
        raw, value, quoted, i = key[1] or "", "", False, 0
        while i < len(raw):
            c = raw[i]
            if c == "\\" and i + 1 < len(raw):
                value += _ESCAPES.get(raw[i + 1], raw[i + 1])
                i += 2
                continue
            if c == '"':
                quoted = not quoted
            elif not quoted and c in "#;":
                break
            else:
                value += c
            i += 1
        found = value.strip()
    return found


def _seeded_root(start, top, main_top=None):
    """Nearest ancestor of `start` (up to `top`) holding the loop; a linked worktree may lack the
    untracked marker files, so the same relative path in the main checkout counts too."""
    here = Path(start).resolve()
    for candidate in (here, *here.parents):
        if _has_marker(candidate):
            return candidate
        if main_top is not None and top in (candidate, *candidate.parents) \
                and _has_marker(main_top / candidate.relative_to(top)):
            return candidate
        if candidate == top:
            break
    return None


def seeded_root(project_dir):
    """This checkout's own root for the loop `project_dir` belongs to, or None when it cannot be told."""
    here = Path(project_dir).resolve()
    layout = git_layout(here)
    if layout is None:
        return _seeded_root(here, Path(here.anchor))
    return _seeded_root(here, layout[0], _main_top(layout[1]))


def repo_key(project_dir, root=None):
    """16 hex chars naming one loop: shared by linked worktrees, distinct per seeded sub-root.

    `root` names the seeded root outright, for an installer that is about to create the loop's markers there.
    """
    here = Path(project_dir).resolve()
    layout = git_layout(here)
    if layout is None:
        root = (Path(root).resolve() if root else None) or _seeded_root(here, Path(here.anchor)) or here
        return hashlib.sha256(os.fsencode(root)).hexdigest()[:16]
    top, common = layout
    root = Path(root).resolve() if root else _seeded_root(here, top, _main_top(common))
    relative = root.relative_to(top).as_posix() if root else "."
    return hashlib.sha256(os.fsencode(common) + b"\0" + relative.encode("utf-8")).hexdigest()[:16]


def main_checkout(project_dir):
    """The seeded root of the main checkout, where untracked files live that a worktree lacks."""
    here = Path(project_dir).resolve()
    layout = git_layout(here)
    primary = _main_top(layout[1]) if layout else None
    if primary is None:
        return None
    top = layout[0]
    root = _seeded_root(here, top, primary) or top
    return primary / root.relative_to(top)


def state_base(env=None):
    """`$XDG_STATE_HOME/lessons-loop` (not created)."""
    env = os.environ if env is None else env
    base = env.get("XDG_STATE_HOME") or ""
    base = Path(base) if os.path.isabs(base) else Path.home() / ".local" / "state"
    return base / STATE_NAME


def state_dir(project_dir, env=None, root=None):
    """`$XDG_STATE_HOME/lessons-loop/<repo_key>` (not created)."""
    return state_base(env) / repo_key(project_dir, root)


def ensure_private_dir(path):
    """Create `path` (and its `lessons-loop` parent) 0700, refusing anything not ours or a symlink."""
    path = Path(path)
    targets = [path.parent, path] if path.parent.name == STATE_NAME else [path]
    for target in targets:
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = target.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise OSError("state directory must be a directory owned by this user")
        if info.st_mode & 0o077:
            target.chmod(0o700)
    return path


# --- events -------------------------------------------------------------------

class Event:
    """One hook invocation, reduced to what the detector needs.

    `name` is the runtime's own event name; `payload` is Claude-shaped. `failed` marks a tool call
    that failed; `error` is its text in Claude's "Exit code N" style.
    """

    def __init__(self, runtime, name, session, payload, *, project_dir="", agent="", tool_use_id="",
                 failed=False, prompt_key="", invocation=-1, ambiguous=False, skip="", execution=""):
        self.runtime = runtime
        self.name = name
        self.session = session or "nosession"
        self.payload = payload
        self.project_dir = project_dir
        self.agent = agent
        self.tool_use_id = tool_use_id
        self.failed = failed
        self.prompt_key = prompt_key
        self.invocation = invocation
        self.ambiguous = ambiguous
        self.skip = skip
        self.execution = execution

    @property
    def effective(self):
        """The Claude event name the detector should treat this as."""
        return "PostToolUseFailure" if self.failed else self.name

    @property
    def carrier(self):
        return self.name in _CARRIERS.get(self.runtime, ())


def session_key(runtime, session):
    """Opaque key for one conversation inside the shared state document; subagents share their lead's caps."""
    return f"{runtime}:{hashlib.sha256(str(session).encode('utf-8')).hexdigest()[:16]}"


def event_identity(event):
    """Stable identity for deduplicating one invocation delivered twice by double registration."""
    if event.tool_use_id:
        return f"{event.runtime}:{event.session}:tool:{event.tool_use_id}", 600
    if event.name == "PreInvocation":
        return f"{event.runtime}:{event.session}:pre:{event.prompt_key}:{event.invocation}", 2
    blob = json.dumps(event.payload, sort_keys=True, default=str)
    digest = hashlib.sha256(f"{event.runtime}\0{event.session}\0{event.name}\0{blob}".encode("utf-8"))
    return "h:" + digest.hexdigest()[:20], 2


def project_dir(runtime, payload, env):
    """The project directory a hook should act on, or "" when the payload does not say."""
    if not isinstance(payload, dict):
        return ""
    if runtime == "claude":
        return str(env.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or "")
    if runtime == "codex":
        return str(payload.get("cwd") or "")
    return _agy_project(payload)[0]


def _within(path, base):
    path, base = os.path.realpath(path), os.path.realpath(base).rstrip("/")
    return path == base or path.startswith(base + "/")


def _agy_project(payload):
    """(project directory, ambiguous). `cwd` is where the agent works, so it picks the seeded root; the
    workspace list only vouches for it, or stands in when `cwd` is missing."""
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
    listed = payload.get("workspacePaths")
    spaces = [p for p in (listed if isinstance(listed, list) else ()) if isinstance(p, str) and p]
    if cwd:
        if not spaces or any(_within(cwd, p) for p in spaces):
            return cwd, False
        return (spaces[0], False) if len(spaces) == 1 else (cwd, True)
    if spaces:
        return spaces[0], len(spaces) > 1
    return "", False


def parse(runtime, payload):
    """Reduce a hook payload to an Event, or None for an event the loop ignores."""
    if not isinstance(payload, dict):
        return None
    try:
        if runtime == "claude":
            return _parse_claude(payload)
        if runtime == "codex":
            return _parse_codex(payload)
        if runtime == "antigravity":
            return _parse_antigravity(payload)
    except (TypeError, ValueError, AttributeError, KeyError):
        return None
    return None


def _text(value):
    return value if isinstance(value, str) else ""


def _parse_claude(payload):
    name = payload.get("hook_event_name")
    if name not in ("UserPromptSubmit", "PostToolUse", "PostToolUseFailure", "Stop", "SessionStart"):
        return None
    if name == "Stop":
        payload = {**payload, "reply": payload.get("last_assistant_message"),
                   "continuation": payload.get("stop_hook_active") is True}
    return Event("claude", name, _text(payload.get("session_id")), payload,
                 project_dir=_text(payload.get("cwd")), agent=_text(payload.get("agent_id")),
                 tool_use_id=_text(payload.get("tool_use_id")), failed=name == "PostToolUseFailure")


_SHELL_TOOLS = {"bash", "shell", "exec_command", "local_shell", "shell_command", "container.exec",
                "unified_exec", "exec", "run_command", "shell_exec"}
_EDIT_TOOLS = {"apply_patch", "applypatch", "edit", "write", "multiedit", "edit_file", "write_file",
               "file_change", "code_action", "replace_file_content", "multi_replace_file_content",
               "write_to_file"}
_PATCH_FILE = re.compile(r"(?m)^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$")
_PATCH_PATH_KEYS = ("file_path", "path", "Path", "TargetFile", "AbsolutePath", "FilePath", "target_file")


def _command_of(args):
    command = args.get("command", args.get("cmd", args.get("CommandLine")))
    if isinstance(command, list):
        command = [str(part) for part in command]
        return command[2] if len(command) >= 3 and command[1] in ("-lc", "-c") else " ".join(command)
    return command if isinstance(command, str) else ""


def _edit_path(args):
    for key in _PATCH_PATH_KEYS:
        if isinstance(args.get(key), str) and args[key]:
            return args[key]
    patch = args.get("command") or args.get("input") or args.get("patch")
    found = _PATCH_FILE.findall(patch) if isinstance(patch, str) else []
    return found[0] if found else ""


def _output_text(response):
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        for key in ("output", "aggregated_output", "text", "content"):
            if isinstance(response.get(key), str):
                return response[key]
        parts = [response[key] for key in ("stdout", "stderr") if isinstance(response.get(key), str)]
        return "\n".join(parts)
    return ""


def codex_outcome(response):
    """("fail", error text) | ("ok", "") | (None, "") for a Codex `tool_response`.

    Codex 0.172.0 hands PostToolUse the raw output string of a shell command, with no exit status
    (core/src/tools/context.rs, `post_tool_use_response`), and never dispatches PostToolUse for a
    failed patch. A string therefore says nothing about success and is never guessed at; only a
    structured result that carries an exit code or an error flag counts.
    """
    if not isinstance(response, dict):
        return None, ""
    if response.get("is_error") is True or response.get("isError") is True:
        return "fail", "Tool error\n" + _output_text(response).strip()
    for key in ("exit_code", "exitCode"):
        code = response.get(key)
        if isinstance(code, int) and not isinstance(code, bool):
            if code == 0:
                return "ok", ""
            body = _output_text(response).strip()
            return "fail", f"Exit code {code}" + (f"\n{body}" if body else "")
    return None, ""


def _parse_codex(payload):
    name = payload.get("hook_event_name")
    if name not in ("UserPromptSubmit", "PostToolUse", "Stop", "SessionStart"):
        return None
    base = {"session_id": _text(payload.get("session_id")), "cwd": _text(payload.get("cwd"))}
    event = Event("codex", name, base["session_id"], base, project_dir=base["cwd"],
                  agent=_text(payload.get("agent_id")), tool_use_id=_text(payload.get("tool_use_id")))
    if name == "UserPromptSubmit":
        event.payload = {**base, "prompt": payload.get("prompt")}
        return event
    if name == "Stop":
        event.payload = {**base, "reply": payload.get("last_assistant_message"),
                         "continuation": payload.get("stop_hook_active") is True}
        return event
    if name != "PostToolUse":
        return event
    tool = _text(payload.get("tool_name"))
    raw_input = payload.get("tool_input")
    args = raw_input if isinstance(raw_input, dict) else {"command": raw_input} if isinstance(raw_input, str) else {}
    response = payload.get("tool_response")
    lowered = tool.lower()
    verdict, error = codex_outcome(response)
    if lowered in _SHELL_TOOLS:
        shaped = {"tool_name": "Bash", "tool_input": {"command": _command_of(args)}}
        if verdict is None:
            event.skip = "codex_no_exit_status"
    elif lowered in _EDIT_TOOLS:
        shaped = {"tool_name": "Edit", "tool_input": {"file_path": _edit_path(args)}}
    else:
        shaped = {"tool_name": tool, "tool_input": args}
    event.failed = verdict == "fail"
    event.payload = {**base, **shaped, "tool_response": response}
    if event.failed:
        event.payload["error"] = error
    return event


_EXIT_STATUS = re.compile(r"exit status (\d+)")


def _agy_error(error):
    match = _EXIT_STATUS.fullmatch(error.strip())
    return f"Exit code {match[1]}" if match else error


def _parse_antigravity(payload):
    name = payload.get("hookEventName")
    cwd, ambiguous = _agy_project(payload)
    session = _text(payload.get("conversationId"))
    base = {"session_id": session, "cwd": cwd}
    event = Event("antigravity", name, session, base, project_dir=cwd, ambiguous=ambiguous)
    if name == "PreInvocation":
        prompt = _text(payload.get("lastUserInput"))
        event.payload = {**base, "prompt": prompt}
        event.execution = _text(payload.get("executionId"))
        event.prompt_key = hashlib.sha256((event.execution + "\0" + prompt).encode("utf-8")).hexdigest()[:16]
        number = payload.get("invocationNum")
        event.invocation = number if isinstance(number, int) and not isinstance(number, bool) else -1
        return event
    if name == "PostToolUse":
        call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        args = call.get("args") if isinstance(call.get("args"), dict) else {}
        tool = _text(call.get("name"))
        lowered = tool.lower()
        if lowered in _SHELL_TOOLS:
            shaped = {"tool_name": "Bash", "tool_input": {"command": _command_of(args)}}
        elif lowered in _EDIT_TOOLS:
            shaped = {"tool_name": "Edit", "tool_input": {"file_path": _edit_path(args)}}
        else:
            shaped = {"tool_name": tool, "tool_input": args}
        error = _text(payload.get("error"))
        event.payload = {**base, **shaped}
        event.tool_use_id = _text(call.get("id"))
        if error.strip():
            event.failed = True
            event.payload["error"] = _agy_error(error)
        return event
    if name == "Stop":
        event.payload = {**base, "reply": payload.get("finalModelOutput"),
                         "continuation": payload.get("continuationActive") is True}
        return event
    if name == "SessionStart":
        return event
    return None


# --- output -------------------------------------------------------------------

def render(runtime, event_name, messages):
    """The hook's stdout object for these messages, or None when the runtime wants nothing.

    Each message is `{"text": str, "user": bool}`; `user` marks a notice a person should see, not
    only the model. Antigravity always gets valid JSON, because a hook that prints nothing there
    can stall the turn.
    """
    messages = [m for m in messages if isinstance(m, dict) and m.get("text")]
    if runtime == "antigravity":
        if event_name in ("PreInvocation", "SessionStart") and messages:
            steps = []
            for message in messages:
                step = {"systemMessage": message["text"]}
                if message.get("user"):
                    step["metadata"] = {"user_markdown": message["text"]}
                steps.append({"systemMessage": step})
            return {"injectSteps": steps}
        return {"decision": ""} if event_name == "Stop" else {}
    if not messages or event_name not in _CARRIERS.get(runtime, ()):
        return None
    out = {"hookSpecificOutput": {"hookEventName": event_name,
                                  "additionalContext": "\n\n".join(m["text"] for m in messages)}}
    shown = [m["text"] for m in messages if m.get("user")]
    if shown:
        out["systemMessage"] = "\n\n".join(shown)
    return out


def project_name(project_dir):
    """Short name of the seeded root holding `project_dir`, for messages."""
    layout = git_layout(project_dir)
    root = seeded_root(project_dir) or (layout[0] if layout else Path(project_dir).resolve())
    return root.name or str(root)
