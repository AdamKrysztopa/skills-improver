#!/usr/bin/env python3
"""Lessons Loop runtime core: where state lives and how each agent runtime talks to the hooks.

`parse` turns a Claude Code, Codex or Antigravity hook payload into one `Event` whose `payload` is
shaped like a Claude Code payload, so the detector scores all three the same way. `render` turns
messages back into the one output shape each runtime accepts. Standard library only; every
function fails soft, because a hook must never break the session it watches.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path

CONTRACT = 4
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
        return hashlib.sha256(b"dir\0" + os.fsencode(root)).hexdigest()[:16]
    top, common = layout
    root = Path(root).resolve() if root else _seeded_root(here, top, _main_top(common))
    relative = root.relative_to(top).as_posix() if root else "."
    return hashlib.sha256(os.fsencode(common) + b"\0" + relative.encode("utf-8")).hexdigest()[:16]


def linked_worktree(project_dir):
    """True when `project_dir` sits in a linked git worktree (its `.git` is a file), not the primary checkout."""
    layout = git_layout(project_dir)
    return bool(layout) and (layout[0] / ".git").is_file()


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


# --- detection funnel ---------------------------------------------------------

FUNNEL_DIR = "funnel"
FUNNEL_DAYS = 90
FUNNEL_LINE_MAX = 512
FUNNEL_STAGES = ("delivered", "skipped", "called", "nudged", "notice", "captured")
FUNNEL_MODES = ("work", "verification")
VERIFY_ENV = "LESSONS_LOOP_VERIFY"
NUDGE_ID = re.compile(r"n-[0-9a-f]{12}")
_FUNNEL_WORD = re.compile(r"[\w.:/@+-]{1,80}")
_FUNNEL_SEGMENT = re.compile(r"(\d{4}-\d{2}-\d{2})\.jsonl")
_FUNNEL_TEXT = ("runtime", "event", "reason", "trigger", "outcome", "provider", "model", "kind", "nudge",
                "queue_id", "attribution")
_FUNNEL_OPTIONAL = ("model", "provider", "threshold", "calibrated", "event", "trigger", "reason", "outcome",
                    "kind", "nudge", "attribution")


def funnel_mode(env=None):
    """`verification` for a deliberate failure or fixture run (LESSONS_LOOP_VERIFY=1), else `work`."""
    env = os.environ if env is None else env
    return "verification" if env.get(VERIFY_ENV) == "1" else "work"


def funnel_day(now):
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def funnel_line(record, now, mode):
    """One content-free JSON line (bytes, under FUNNEL_LINE_MAX), or None when the record is not valid.

    Only fixed fields survive and every text field is a short word from a narrow alphabet, so no prompt,
    command, error text, key or lesson can reach the file. Optional fields are dropped before the line
    would pass the size limit.
    """
    if not isinstance(record, dict) or record.get("stage") not in FUNNEL_STAGES or mode not in FUNNEL_MODES:
        return None
    line = {"v": 1, "t": int(now), "mode": mode, "stage": record["stage"]}
    for name in _FUNNEL_TEXT:
        value = record.get(name)
        if value is None or value == "":
            continue
        if not isinstance(value, str) or not _FUNNEL_WORD.fullmatch(value):
            if name in ("nudge", "attribution", "reason", "kind"):
                continue
            return None
        line[name] = value
    if "nudge" in line and not NUDGE_ID.fullmatch(line["nudge"]):
        del line["nudge"]
    threshold = record.get("threshold")
    if isinstance(threshold, (int, float)) and not isinstance(threshold, bool) and 0 <= threshold <= 1:
        line["threshold"] = round(float(threshold), 3)
    if isinstance(record.get("calibrated"), bool):
        line["calibrated"] = record["calibrated"]
    for name in _FUNNEL_OPTIONAL:
        data = json.dumps(line, separators=(",", ":"), sort_keys=True).encode("ascii", "replace") + b"\n"
        if len(data) < FUNNEL_LINE_MAX:
            return data
        line.pop(name, None)
    data = json.dumps(line, separators=(",", ":"), sort_keys=True).encode("ascii", "replace") + b"\n"
    return data if len(data) < FUNNEL_LINE_MAX else None


def _private_file(info):
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def _prune_funnel(directory, today):
    cutoff = today - FUNNEL_DAYS * 86400
    for path in directory.iterdir():
        match = _FUNNEL_SEGMENT.fullmatch(path.name)
        if not match:
            continue
        try:
            when = calendar.timegm(time.strptime(match[1], "%Y-%m-%d"))
            if when < cutoff and _private_file(path.lstat()):
                path.unlink()
        except (OSError, ValueError, OverflowError):
            pass


def funnel_append(state, records, *, now, env=None):
    """Append content-free records to today's funnel file under `state`. True when every line was written.

    Fails open: a hook that cannot write its funnel still does its work. The write is one O_APPEND call
    per file, so concurrent hooks interleave whole lines.
    """
    try:
        env = os.environ if env is None else env
        mode = funnel_mode(env)
        lines = [funnel_line(record, now, mode) for record in records]
        if not lines or None in lines:
            return False
        directory = Path(state) / FUNNEL_DIR
        ensure_private_dir(state)
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            return False
        if info.st_mode & 0o077:
            directory.chmod(0o700)
        path = directory / (funnel_day(now) + ".jsonl")
        flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd, fresh = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600), True
        except FileExistsError:
            fd, fresh = os.open(path, flags), False
        try:
            if not _private_file(os.fstat(fd)):
                return False
            data = b"".join(lines)
            written = os.write(fd, data)
        finally:
            os.close(fd)
        if fresh:
            _prune_funnel(directory, now)
        return written == len(data)
    except Exception:
        return False


def funnel_read(state, *, since=None, until=None):
    """The valid work-or-verification records in the retained segments, oldest first, as dicts.

    `since` and `until` are epoch seconds. A segment or line that does not parse or is not private to this
    user is skipped, never raised.
    """
    directory = Path(state) / FUNNEL_DIR
    out = []
    try:
        names = sorted(p for p in directory.iterdir() if _FUNNEL_SEGMENT.fullmatch(p.name))
    except OSError:
        return out
    for path in names:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        with os.fdopen(fd, "rb") as handle:
            try:
                if not _private_file(os.fstat(handle.fileno())):
                    continue
                lines = handle.readlines()
            except OSError:
                continue
        for raw in lines:
            if len(raw) >= FUNNEL_LINE_MAX or not raw.endswith(b"\n"):
                continue
            try:
                item = json.loads(raw)
            except ValueError:
                continue
            if (not isinstance(item, dict) or item.get("v") != 1 or item.get("stage") not in FUNNEL_STAGES
                    or item.get("mode") not in FUNNEL_MODES or not isinstance(item.get("t"), int)):
                continue
            if (since is not None and item["t"] < since) or (until is not None and item["t"] >= until):
                continue
            out.append(item)
    return out


def detection_enabled(state):
    """True once detection has ever been switched on for the loop that owns `state`: a provider in its
    config, a detector state document, or a funnel already written. Reads files only, never creates any."""
    state = Path(state)
    if (state / "jev-state.json").is_file() or (state / FUNNEL_DIR).is_dir():
        return True
    try:
        fd = os.open(state / "config.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not _private_file(os.fstat(handle.fileno())):
                return False
            config = json.loads(handle.read(65537))
    except (OSError, ValueError):
        return False
    return isinstance(config, dict) and isinstance(config.get("provider"), str) and bool(config["provider"])


# --- events -------------------------------------------------------------------

class Event:
    """One hook invocation, reduced to what the detector needs.

    `name` is the runtime's own event name; `payload` is Claude-shaped. `failed` marks a tool call
    that failed; `error` is its text in Claude's "Exit code N" style.
    """

    def __init__(self, runtime, name, session, payload, *, project_dir="", agent="", tool_use_id="",
                 failed=False, prompt_key="", invocation=-1, ambiguous=False, skip="", execution="", parent=""):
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
        self.parent = parent

    @property
    def subagent(self):
        """True for a session some lead started: a Claude or Codex agent id, or an Antigravity parent conversation."""
        return bool(self.agent or self.parent)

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
    event = Event("antigravity", name, session, base, project_dir=cwd, ambiguous=ambiguous,
                  parent=_text(payload.get("parentConversationId")))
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
