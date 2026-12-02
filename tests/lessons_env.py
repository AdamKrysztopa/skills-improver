"""Isolation for tests that run the installer: no real HOME, XDG directory, Codex or Antigravity config is touched,
and the installer sees exactly the tools a test names as installed. Not a test module."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest import mock


def isolate(case, installer, *, tools=(), home: Path | None = None):
    """Point HOME, XDG_STATE_HOME, XDG_DATA_HOME and CODEX_HOME at a temporary tree for the life of `case`.

    `installer` is the loaded seed_lessons module. `tools` lists which of claude, codex and antigravity
    count as installed. Asking Codex for its hook trust fails with an OSError, which the installer reports as unverified.
    Returns the paths as a namespace.
    """
    if home is None:
        holder = tempfile.TemporaryDirectory()
        case.addCleanup(holder.cleanup)
        home = Path(holder.name) / "home"
    base = home.parent
    paths = SimpleNamespace(home=home, codex=home / ".codex", gemini=home / ".gemini" / "config",
                            claude=home / ".claude", state=base / "state", data=base / "data")
    home.mkdir(parents=True, exist_ok=True)
    env = {"HOME": str(home), "XDG_STATE_HOME": str(paths.state), "XDG_DATA_HOME": str(paths.data),
           "CODEX_HOME": str(paths.codex)}
    patch = mock.patch.dict(os.environ, env)
    patch.start()
    case.addCleanup(patch.stop)
    for name, value in (("USER_CLAUDE_DIR", paths.claude),
                        ("tool_available", lambda runtime, dirs, _tools=frozenset(tools): runtime in _tools),
                        ("ask_codex", mock.Mock(side_effect=OSError("Codex is not available in tests")))):
        started = mock.patch.object(installer, name, value)
        started.start()
        case.addCleanup(started.stop)
    return paths


def code_record(root: Path) -> dict:
    """What an owner approving the loop installed at `root` approves: the digests the installer records."""
    import hashlib

    def digests(rels):
        return {rel: hashlib.sha256((root / rel).read_bytes()).hexdigest() for rel in rels if (root / rel).is_file()}

    detect = digests([".claude/hooks/lesson_detect.py", ".claude/hooks/lessons_runtime.py",
                      ".claude/hooks/lesson_providers.py"])
    start = digests([".claude/hooks/session_start_lessons.py", "scripts/lessons_archive.py",
                     "scripts/lessons_catch.py", "scripts/lessons_graph.py"])
    found = {}
    if ".claude/hooks/lesson_detect.py" in detect:
        found["detect"] = detect
    if ".claude/hooks/session_start_lessons.py" in start:
        found["start"] = start
    return found


def write_consent(runtime_module, root: Path, env: dict, **config) -> Path:
    """Write the private config the installer would for `root`, approving the files installed there now."""
    import json
    state = runtime_module.ensure_private_dir(runtime_module.state_dir(root, env))
    record = {"repo": runtime_module.identity(root), "code": code_record(root), **config}
    path = state / "config.json"
    path.write_text(json.dumps(record))
    path.chmod(0o600)
    return path
