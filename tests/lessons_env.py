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
