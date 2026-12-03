"""A hermetic home for the whole suite. Every test module imports this first, so a module run alone is as isolated
as the full run: HOME and every directory the installer resolves from it point into one temporary tree that child
processes inherit and that is emptied before each test. Importing it records what is in the real home, so the
guard (test_zz_real_home_untouched) can prove nothing there was created, deleted or rewritten. Not a test module."""

from __future__ import annotations

import atexit
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import unittest

REAL_ENV = "SKILL_IMPROVER_TESTS_REAL_HOME"
LIMIT = 20000
ISOLATED = ("HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "CODEX_HOME",
            "CLAUDE_CONFIG_DIR")
WATCHED = (".agents/skills/lessons-loop", ".gemini/config/skills/lessons-loop", ".gemini/config/hooks.json",
           ".codex/hooks.json", ".local/state/lessons-loop", ".local/share/skill-improver")


def _pwd_home() -> str:
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):
        return ""


def _real_places(env) -> list:
    """(path, shallow) for every installer-written path in the real home: under the real HOME, the account's
    passwd home and any directory the real environment redirects. A shallow path is the state root, whose
    per-repository folders are other processes' live data, so only their presence is recorded."""
    homes = {h for h in (env.get("HOME"), _pwd_home()) if h and os.path.isabs(h)}
    places = {(Path(h) / rel, rel == ".local/state/lessons-loop") for h in homes for rel in WATCHED}
    for name, tail in (("CODEX_HOME", "hooks.json"), ("XDG_STATE_HOME", "lessons-loop"),
                       ("XDG_DATA_HOME", "skill-improver")):
        if os.path.isabs(env.get(name) or ""):
            places.add((Path(env[name]) / tail, name == "XDG_STATE_HOME"))
    return sorted(places)


def _entry(path: Path):
    info = path.lstat()
    digest = None
    if path.is_symlink():
        digest = os.readlink(path)
    elif path.is_file():
        sha = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                sha.update(block)
        digest = sha.hexdigest()
    return (info.st_ino, info.st_size, info.st_mtime_ns, digest)


def snapshot(places) -> dict:
    """path -> (inode, size, mtime_ns, sha256), None for a path that is absent."""
    found: dict = {}
    for base, shallow in places:
        stack = [(base, False)]
        while stack and len(found) < LIMIT:
            path, presence_only = stack.pop()
            try:
                info = path.lstat()
                if presence_only:
                    found[str(path)] = (info.st_ino,)
                    continue
                found[str(path)] = _entry(path)
                if path.is_dir() and not path.is_symlink():
                    stack.extend((child, shallow and path == base and child.is_dir()) for child in sorted(path.iterdir()))
            except OSError:
                found[str(path)] = None
    return found


def changes(before: dict, after: dict) -> list:
    return sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))


def _isolate():
    """-> (temporary root, real home, the real environment); the environment is None when already isolated."""
    if REAL_ENV in os.environ:
        return Path(os.environ["HOME"]).parent, Path(os.environ[REAL_ENV]), None
    real_env = dict(os.environ)
    root = Path(tempfile.mkdtemp(prefix="skill-improver-tests-")).resolve()
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    home = root / "home"
    os.environ[REAL_ENV] = real_env.get("HOME") or _pwd_home()
    os.environ.update({"HOME": str(home), "XDG_STATE_HOME": str(root / "state"),
                       "XDG_DATA_HOME": str(root / "data"), "XDG_CONFIG_HOME": str(root / "config"),
                       "XDG_CACHE_HOME": str(root / "cache"), "CODEX_HOME": str(home / ".codex")})
    os.environ.pop("CLAUDE_CONFIG_DIR", None)
    return root, Path(os.environ[REAL_ENV]), real_env


ROOT, REAL_HOME, _REAL_ENV = _isolate()
HOME = ROOT / "home"
REAL_PLACES = _real_places({**_REAL_ENV, "HOME": str(REAL_HOME)}) if _REAL_ENV is not None else []
BEFORE = snapshot(REAL_PLACES)


def reset() -> None:
    """A fresh, empty fake home; the real git identity is carried over so tests that commit still can."""
    for child in ROOT.iterdir():
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink()
    HOME.mkdir(parents=True)
    gitconfig = REAL_HOME / ".gitconfig"
    if gitconfig.is_file():
        shutil.copyfile(gitconfig, HOME / ".gitconfig")


if _REAL_ENV is not None:
    _run = unittest.TestCase.run

    def _run_in_clean_home(self, result=None):
        reset()
        return _run(self, result)

    unittest.TestCase.run = _run_in_clean_home
    reset()
