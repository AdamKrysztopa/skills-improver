"""Isolation for tests that run the installer: no real HOME, XDG directory, Codex or Antigravity config is touched,
and the installer sees exactly the tools a test names as installed. Not a test module."""

from __future__ import annotations

import hermetic  # noqa: F401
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
    os.environ.pop("CLAUDE_CONFIG_DIR", None)
    for name, value in (("USER_CLAUDE_DIR", paths.claude),
                        ("tool_available", lambda runtime, dirs, _tools=frozenset(tools): runtime in _tools),
                        ("ask_codex", mock.Mock(side_effect=OSError("Codex is not available in tests")))):
        started = mock.patch.object(installer, name, value)
        started.start()
        case.addCleanup(started.stop)
    return paths


ASSETS = Path(__file__).resolve().parent.parent / "plugins" / "skill-improver" / "skills" / "skill-improver" / "assets" / "lessons-loop"
ENGINE_SOURCES = {"lessons_runtime.py": "hooks", "lesson_providers.py": "hooks", "lesson_detect.py": "hooks",
                  "session_start_lessons.py": "hooks", "lessons_archive.py": "scripts", "lessons_catch.py": "scripts",
                  "lessons_graph.py": "scripts"}


def engine_copy(target: Path, **stubs) -> Path:
    """A flat engine directory like the installer's `lib/<version>/`: the shipped files, except where a stub
    (name without `.py` -> source text) takes a file's place. Returns `target`."""
    target.mkdir(parents=True, exist_ok=True)
    for name, group in ENGINE_SOURCES.items():
        text = stubs.get(name[:-3])
        (target / name).write_text(text if text is not None else (ASSETS / group / name).read_text(encoding="utf-8"),
                                   encoding="utf-8")
    return target


def write_manifest(root: Path, *, contract=1, archive="docs/LESSONS-ARCHIVE.md", queue="docs/lessons.md",
                   scripts="scripts", archive_format="native", **extra) -> Path:
    """The data the installer records for the engine to read: contract and layout (`contract=None` leaves them
    out, as a loop from before 1.6 does)."""
    import json
    path = root / ".claude" / "lessons-loop.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {"archive_format": archive_format, "components": {}, **extra}
    if contract is not None:
        document["contract"] = contract
        document["layout"] = {"archive": archive, "queue": queue, "scripts": scripts}
    path.write_text(json.dumps(document))
    return path


def write_consent(runtime_module, root: Path, env: dict, **config) -> Path:
    """Write the private config the installer would for `root`."""
    import json
    state = runtime_module.ensure_private_dir(runtime_module.state_dir(root, env))
    record = {"repo": runtime_module.identity(root), **config}
    path = state / "config.json"
    path.write_text(json.dumps(record))
    path.chmod(0o600)
    return path
