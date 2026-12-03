#!/usr/bin/env python3
"""Install the self-improving lessons loop into a host project.

Six artefacts — a queue, an archive, a SessionStart hook, a graph checker, and
two skills — adapted to the host project's directory conventions. Optionally a
seventh: lesson detection through a decision-model provider, for Claude Code, Codex
and Antigravity (see --detector-provider).

    python3 seed_lessons.py --dry-run            # print the plan and a per-runtime table, change nothing
    python3 seed_lessons.py --seed               # install a native archive and empty queue
    python3 seed_lessons.py --seed-from-session  # install with an empty queue, to be
                                                 # populated from the session transcript
    python3 seed_lessons.py --upgrade            # refresh the machinery and activate native mode when compatible
    python3 seed_lessons.py --seed --detector-provider openrouter   # + lesson detection (alias --jev-provider)
    python3 seed_lessons.py --list-models        # OpenRouter's decision models with prices
    python3 seed_lessons.py --uninstall-user-hooks   # remove the Codex/Antigravity registrations it added

Consent (provider, model, runtimes) is recorded outside the repository, in the XDG state directory. Claude
Code's hooks come from the plugin when it is active, else from .claude/settings.local.json. Codex and
Antigravity get one stable dispatcher registered in their user-wide hooks files; --no-user-hooks skips it. That
dispatcher, and the Claude plugin's, run only the shipped engine (copied to ~/.local/share/skill-improver/lib/<version>/):
a project supplies data, never code.

The queue and the archive are DATA. They are created when absent and never
overwritten, not even by --upgrade: a half-migrated loop that silently drops the
archive is the worst possible outcome of this feature.
"""

from __future__ import annotations

import argparse
import difflib
from collections import Counter
from contextlib import contextmanager, nullcontext
import hashlib
import shlex
import ast
from copy import copy, deepcopy
import functools
import importlib.util
import inspect
import io
import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tokenize
from pathlib import Path

ASSETS = Path(__file__).resolve().parent.parent / "assets" / "lessons-loop"

DOC_DIR_CANDIDATES = ("docs", "doc", "documentation")
SCRIPT_DIR_CANDIDATES = ("scripts", "bin", "tools")
TEST_DIR_CANDIDATES = ("tests", "test")
ARCHIVE_NAME = "LESSONS-ARCHIVE.md"
QUEUE_NAME = "lessons.md"
LEDGER_SEARCH_DEPTH = 3
REPORT_LINES = 20

DOCS_INDEX_CANDIDATES = (
    "docs/README.md", "docs/index.md", "docs/SUMMARY.md",
    "mkdocs.yml", "README.md",
)
CHECKPOINT_HINTS = (
    "definition of done", "before you commit", "before committing", "checklist",
    "pull request", "contributing", "when you are done", "acceptance",
)

JEV_PROVIDERS = ("openrouter", "typesafe", "openai", "gemini")
JEV_LABEL = {"openrouter": "OpenRouter", "typesafe": "TypeSafe (direct)", "openai": "OpenAI", "gemini": "Gemini"}
JEV_STATUS = {
    "credit": "key found, but the account has no credit — detection stays paused and warns once",
    "auth": "key found, but the provider rejected it — detection stays paused and warns once",
    "transient": "provider unreachable or erroring — detection will retry silently",
    "malformed": "unexpected response from the provider — detection will skip silently",
    "refusal": "the provider declined to answer the check — detection will skip silently",
}
JEV_NOT_SENT = {
    "budget": "not checked — this project has used its rolling 24h allowance of paid calls",
    "busy": "not checked — the detector state is locked by a running hook; try again",
    "state": "not checked — the detector state cannot be trusted; run the detector's --status",
    "unsaved": "checked, but the result could not be recorded; the call counts against the budget",
}
LOCAL_SETTINGS = ".claude/settings.local.json"
FORMAT_NAME = "lessons-loop.json"
USER_CLAUDE_DIR = None


def claude_dir() -> Path:
    """Claude Code's profile: `CLAUDE_CONFIG_DIR` when it names an absolute path, else ~/.claude."""
    value = os.environ.get("CLAUDE_CONFIG_DIR") or ""
    return Path(value) if os.path.isabs(value) else USER_CLAUDE_DIR or Path.home() / ".claude"

HOOK_COMMENT = (
    "Injects the applied lessons archive into every session. A process improvement "
    "you have to remember to apply is one that decays, so nothing in this loop "
    "depends on anyone opening a file."
)


# --- layout -----------------------------------------------------------------

class Layout:
    def __init__(self, root: Path, docs: str, scripts: str, hooks: str,
                 skills: str, tests: str):
        self.root = root
        self.docs = docs
        self.scripts = scripts
        self.hooks = hooks
        self.skills = skills
        self.tests = tests
        self.archive_name = ARCHIVE_NAME
        self.queue_name = QUEUE_NAME
        self.recovered = False
        self.located = False

    @property
    def archive(self) -> str:
        return f"{self.docs}/{self.archive_name}"

    @property
    def queue(self) -> str:
        return f"{self.docs}/{self.queue_name}"

    @property
    def checker(self) -> str:
        return f"{self.scripts}/lessons_graph.py"

    @property
    def reader(self) -> str:
        return f"{self.scripts}/lessons_archive.py"

    @property
    def hook(self) -> str:
        return f"{self.hooks}/session_start_lessons.py"

    @property
    def detector(self) -> str:
        return f"{self.hooks}/lesson_detect.py"

    @property
    def detector_runtime(self) -> str:
        return f"{self.hooks}/lessons_runtime.py"

    @property
    def detector_providers(self) -> str:
        return f"{self.hooks}/lesson_providers.py"


def manifest_paths(lay: Layout) -> dict:
    """The layout as the manifest records it: normalised project-relative paths, `.` for a directory that is the
    project root (`./LESSONS-ARCHIVE.md` is written `LESSONS-ARCHIVE.md`)."""
    return {"archive": posixpath.normpath(lay.archive), "queue": posixpath.normpath(lay.queue),
            "scripts": posixpath.normpath(lay.scripts)}


def dispatcher_contract(manifest: dict):
    """What the shipped dispatcher makes of `manifest`: ("ok", layout), ("old", None) or ("unknown", None)."""
    import importlib.util
    saved_path, saved_bytecode = list(sys.path), sys.dont_write_bytecode
    try:
        spec = importlib.util.spec_from_file_location("lessons_dispatch_contract", DISPATCH_SOURCE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.contract(manifest)
    finally:
        sys.path[:] = saved_path
        sys.dont_write_bytecode = saved_bytecode


def first_existing(root: Path, candidates, default: str) -> str:
    for c in candidates:
        if (root / c).is_dir():
            return c
    return default


class LayoutError(Exception):
    """The installed hook points somewhere the installer cannot reproduce."""


def contained(root: Path, rel: str, what: str) -> str:
    """`rel` as a normalised project-relative path; LayoutError if it lands outside `root`."""
    norm = posixpath.normpath(rel.replace("\\", "/"))
    target = (root / norm).resolve()
    if posixpath.isabs(norm) or not target.is_relative_to(root):
        raise LayoutError(
            f"{what} {rel!r} resolves to {target}, outside the project {root}. Nothing was written. "
            "Pass --docs-dir / --scripts-dir / --tests-dir with a directory inside the project.")
    return norm


def recover_layout(root: Path, args) -> dict:
    """Read an existing install's layout back from its own SessionStart hook.

    The hook carries the directories the installer chose. Re-detecting from the project's
    current directories instead would, once the project grows a `docs/` or `scripts/`, point
    the upgraded hook at an empty ledger and leave the real one orphaned.

    Returns:
        {} when no generated hook is installed; otherwise docs, scripts and (when found) tests.

    Raises:
        LayoutError: The hook's ledger paths are not ones this installer can write.
    """
    try:
        text = (root / ".claude/hooks/session_start_lessons.py").read_text(encoding="utf-8")
    except OSError:
        return {}
    consts = {n: re.search(rf'^{n} = "(.*)"$', text, re.M) for n in ("SCRIPTS_REL", "ARCHIVE_REL", "QUEUE_REL")}
    if not all(consts.values()):
        return {}
    scripts, archive, queue = (consts[n].group(1) for n in ("SCRIPTS_REL", "ARCHIVE_REL", "QUEUE_REL"))
    docs = posixpath.dirname(queue)
    archive_name, queue_name = posixpath.basename(archive), posixpath.basename(queue)
    if not args.docs_dir and (posixpath.dirname(archive) != docs or queue_name.lower() != QUEUE_NAME.lower()
                              or archive_name.lower() != ARCHIVE_NAME.lower()):
        raise LayoutError(
            f"the installed hook reads its queue from {queue} and its archive from {archive}, which "
            "this installer cannot reproduce. Nothing was written. Pass --docs-dir to say where "
            f"{QUEUE_NAME} and {ARCHIVE_NAME} live, or reconcile the hook by hand.")
    found = {"docs": docs or ".", "scripts": scripts, "archive_name": archive_name, "queue_name": queue_name}
    for candidate in (*(f"{t}/lessons_loop" for t in TEST_DIR_CANDIDATES), f"{scripts}/lessons_loop_tests"):
        if (root / candidate / "test_lessons_loop.py").is_file():
            found["tests"] = candidate
            break
    return found


def manifest_layout(root: Path) -> dict:
    """The scripts and tests directories an install recorded in its manifest, for a loop whose SessionStart hook
    is not there to read them from (moved aside to take the shipped version, or deleted)."""
    components = read_merge_metadata(root / ".claude" / FORMAT_NAME).get("components")
    found = {}
    for dest in components if isinstance(components, dict) else ():
        name = posixpath.basename(dest)
        if name == "lessons_graph.py":
            found["scripts"] = posixpath.dirname(dest) or "."
        elif name == "test_lessons_loop.py" and (root / dest).is_file():
            found["tests"] = posixpath.dirname(dest) or "."
    return found


def detect_layout(args) -> Layout:
    root = Path(args.root).resolve()
    known = recover_layout(root, args) if root.is_dir() else {}
    hints = manifest_layout(root) if root.is_dir() and not known else {}
    docs = args.docs_dir or known.get("docs") or first_existing(root, DOC_DIR_CANDIDATES, "docs")
    scripts = args.scripts_dir or known.get("scripts") or hints.get("scripts") or first_existing(root, SCRIPT_DIR_CANDIDATES, "scripts")
    if args.tests_dir:
        tests = f"{args.tests_dir}/lessons_loop"
    elif "tests" in known or "tests" in hints:
        tests = known.get("tests") or hints["tests"]
    else:
        tests_base = first_existing(root, TEST_DIR_CANDIDATES, "")
        tests = f"{tests_base}/lessons_loop" if tests_base else f"{scripts}/lessons_loop_tests"
    docs = contained(root, docs, "docs directory")
    scripts = contained(root, scripts, "scripts directory")
    tests = contained(root, tests, "tests directory")
    lay = Layout(root, docs, scripts, ".claude/hooks", ".claude/skills", tests)
    lay.recovered = bool(known)
    if root.is_dir() and not args.docs_dir and not known:
        locate_ledger(lay)
    if known and not args.docs_dir:
        lay.archive_name, lay.queue_name = known["archive_name"], known["queue_name"]
    else:
        lay.archive_name = on_disk_name(root / lay.docs, ARCHIVE_NAME) or ARCHIVE_NAME
        lay.queue_name = on_disk_name(root / lay.docs, QUEUE_NAME) or QUEUE_NAME
    return lay


def on_disk_name(directory: Path, name: str) -> str | None:
    """The entry in `directory` that is `name` up to case, spelled as the filesystem holds it.

    A case-insensitive filesystem answers `exists()` for either spelling, so only the listing can
    tell which one a second, differently-cased file would collide with on Linux.
    """
    try:
        names = os.listdir(directory)
    except OSError:
        return None
    if name in names:
        return name
    return next((n for n in sorted(names) if n.lower() == name.lower()), None)


def find_archives(root: Path) -> list[str]:
    """Every directory holding a lessons archive: the project root, and the doc trees below it."""
    hits = {"."} if on_disk_name(root, ARCHIVE_NAME) else set()
    for top in DOC_DIR_CANDIDATES:
        base = root / top
        if base.is_symlink() or not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            rel = Path(dirpath).relative_to(root).as_posix()
            dirnames[:] = [d for d in dirnames if not d.startswith(".")] if rel.count("/") < LEDGER_SEARCH_DEPTH else []
            if any(n.lower() == ARCHIVE_NAME.lower() for n in filenames):
                hits.add(rel)
    return sorted(hits)


def locate_ledger(lay: Layout) -> None:
    """Point `lay` at an existing loop's ledger, found by its archive.

    A queue alone does not locate the ledger: a stale one left in the default docs directory would
    otherwise put a new, empty archive beside it while the real one lives elsewhere.

    Raises:
        LayoutError: A loop is installed but its ledger is not in exactly one place; creating an
            empty one beside it would split the record.
    """
    root = lay.root
    present = [f["dest"] for f in planned_files(lay, False, with_jev=True)
               if f["kind"] == "code" and (root / f["dest"]).exists()]
    if not present:
        return
    found = find_archives(root)
    if len(found) == 1:
        lay.located = found[0] != lay.docs
        lay.docs = found[0]
        return
    if not found and on_disk_name(root / lay.docs, QUEUE_NAME):
        return
    where = (f"{len(found)} archives were found ({', '.join(d + '/' for d in found)})" if found
             else f"no {ARCHIVE_NAME} was found at the root or under {', '.join(d + '/' for d in DOC_DIR_CANDIDATES)}")
    raise LayoutError(
        f"an existing lessons loop is installed here ({present[0]}), but its ledger cannot be "
        f"located: {where}. Nothing was written, and a second ledger is never created. "
        f"Pass --docs-dir with the directory that holds {QUEUE_NAME} and the archive.")


# --- retargeting ------------------------------------------------------------

def retarget(text: str, lay: Layout, *, constants: dict | None = None) -> str:
    """Rewrite the asset's default paths to the host project's conventions."""
    for old, new in (
        ("docs/LESSONS-ARCHIVE.md", lay.archive),
        ("docs/LESSONS-ARCHIVE.jsonl", Path(lay.archive).with_suffix(".jsonl").as_posix()),
        ("docs/lessons.md", lay.queue),
        ("scripts/lessons_graph.py", lay.checker),
    ):
        if old != new:
            text = text.replace(old, new)
    text = re.sub(r"(?:\.claude/)?hooks/session_start_lessons\.py", lambda _m: lay.hook, text)
    return with_constants(text, constants)


def with_constants(text: str, constants: dict | None) -> str:
    """Set each installer-templated `NAME = "..."` line; the installer owns these lines, not the project."""
    for name, value in (constants or {}).items():
        text = re.sub(rf'^{name} = ".*"$', lambda _m, n=name, v=value: f'{n} = "{v}"', text, flags=re.M)
    return text


def planned_files(lay: Layout, empty_queue: bool, *, with_jev: bool = False) -> list[dict]:
    """Every file the loop installs, with its kind. `data` is never overwritten."""
    tests_root_up = os.path.relpath(lay.root, lay.root / lay.tests)
    files = [
        {"dest": lay.queue, "src": "docs/lessons.md", "kind": "data",
         "role": "the queue — empty is the healthy state",
         "transform": (lambda t: strip_example(t)) if empty_queue else None},
        {"dest": lay.archive, "src": "docs/LESSONS-ARCHIVE.md", "kind": "data",
         "role": "the graph — one dated section per drain, newest first"},
        {"dest": lay.checker, "src": "scripts/lessons_graph.py", "kind": "code", "part": "checker",
         "role": "the mechanical check — oscillation, recurrence, dangling edges",
         "legacy": ["legacy/scripts/lessons_graph.v1.4.2.py", "legacy/scripts/lessons_graph.v1.5.0.py",
                    "legacy/scripts/lessons_graph.v1.5.1.py"],
         "couples": f"{lay.tests}/test_lessons_loop.py",
         "constants": {"ARCHIVE_REL": lay.archive, "QUEUE_REL": lay.queue}},
        {"dest": lay.hook, "src": "hooks/session_start_lessons.py", "kind": "code", "part": "hook",
         "role": "the part that removes remembering",
         "legacy": ["legacy/hooks/session_start_lessons.v1.3.1.py",
                    "legacy/hooks/session_start_lessons.v1.4.0.py",
                    "legacy/hooks/session_start_lessons.v1.4.2.py",
                    "legacy/hooks/session_start_lessons.v1.5.1.py"],
         "couples": f"{lay.tests}/test_lessons_loop.py",
         "constants": {"SCRIPTS_REL": lay.scripts, "ARCHIVE_REL": lay.archive,
                       "QUEUE_REL": lay.queue}},
        {"dest": f"{lay.skills}/lessons/SKILL.md", "src": "skills/lessons/SKILL.md",
         "kind": "code", "part": "lessons", "role": "capture — writes one entry and stops",
         "legacy": ["legacy/skills/lessons/SKILL.v1.2.0.md", "legacy/skills/lessons/SKILL.v1.4.2.md",
                    "legacy/skills/lessons/SKILL.v1.5.1.md"]},
        {"dest": f"{lay.skills}/implement-ll/SKILL.md",
         "src": "skills/implement-ll/SKILL.md", "kind": "code", "part": "implement-ll",
         "role": "drain — group, route, apply, verify, archive",
         "legacy": ["legacy/skills/implement-ll/SKILL.v1.4.2.md", "legacy/skills/implement-ll/SKILL.v1.5.1.md"]},
        {"dest": f"{lay.tests}/test_lessons_loop.py", "src": "tests/test_lessons_loop.py",
         "kind": "code", "suite": True, "role": "proves the checker and hook actually fire",
         "legacy": ["legacy/tests/test_lessons_loop.v1.3.1.py",
                    "legacy/tests/test_lessons_loop.v1.4.0.py",
                    "legacy/tests/test_lessons_loop.v1.4.1.py",
                    "legacy/tests/test_lessons_loop.v1.4.2.py"],
         "constants": {"ROOT_UP": tests_root_up, "CHECKER_REL": lay.checker,
                       "HOOK_REL": lay.hook, "SKILLS_REL": lay.skills,
                       "TEMPLATE_ARCHIVE_REL": f"{lay.tests}/template-archive.md",
                       "TEMPLATE_QUEUE_REL": f"{lay.tests}/template-queue.md",
                       "ARCHIVE_IN_PROJECT": lay.archive, "QUEUE_IN_PROJECT": lay.queue,
                       "SCRIPTS_IN_PROJECT": lay.scripts, "PROJECT_OWNED": ""}},
        {"dest": f"{lay.tests}/fixture-broken.md", "src": "tests/fixture-broken.md",
         "kind": "code", "suite": True, "role": "seeded oscillation + 2x recurrence + typo edge"},
        {"dest": f"{lay.tests}/fixture-clean.md", "src": "tests/fixture-clean.md",
         "kind": "code", "suite": True, "role": "a healthy archive the checker must stay quiet about"},
        {"dest": f"{lay.tests}/template-archive.md", "src": "docs/LESSONS-ARCHIVE.md",
         "kind": "code", "suite": True, "role": "pristine archive — guards the fenced-example defence",
         "legacy": ["legacy/docs/LESSONS-ARCHIVE.v1.4.2.md"]},
        {"dest": f"{lay.tests}/template-queue.md", "src": "docs/lessons.md",
         "kind": "code", "suite": True, "role": "pristine queue",
         "legacy": ["legacy/docs/lessons.v1.4.2.md"]},
        {"dest": lay.reader, "src": "scripts/lessons_archive.py", "kind": "code", "part": "reader",
         "role": "shared archive reader and validator",
         "legacy": ["legacy/scripts/lessons_archive.v1.5.0.py", "legacy/scripts/lessons_archive.v1.5.1.py"]},
        {"dest": f"{lay.scripts}/lessons_report.py", "src": "scripts/lessons_report.py", "kind": "code",
         "part": "report", "role": "structural counts and local report",
         "legacy": ["legacy/scripts/lessons_report.v1.5.1.py"]},
        {"dest": f"{lay.scripts}/lessons_catch.py", "src": "scripts/lessons_catch.py", "kind": "code",
         "part": "catch", "role": "opt-in local check outcomes"},
        {"dest": f"{lay.scripts}/lessons_export.py", "src": "scripts/lessons_export.py", "kind": "code",
         "part": "export", "role": "local export with remapped identifiers",
         "legacy": ["legacy/scripts/lessons_export.v1.5.0.py", "legacy/scripts/lessons_export.v1.5.1.py"]},
    ]
    if with_jev:
        files.append({"dest": lay.detector_runtime, "src": "hooks/lessons_runtime.py", "kind": "code",
                      "role": "runtime adapters and state locations shared by the detector hooks"})
        files.append({"dest": lay.detector_providers, "src": "hooks/lesson_providers.py", "kind": "code",
                      "role": "decision-model providers: wire shapes, error mapping, key discovery"})
        files.append({"dest": lay.detector, "src": "hooks/lesson_detect.py", "kind": "code",
                      "role": "Jev-assisted detection — Jev scores, Claude still writes the lesson", "part": "detector",
                      "legacy": ["legacy/hooks/lesson_detect.v1.3.0.py",
                                 "legacy/hooks/lesson_detect.v1.3.1.py", "legacy/hooks/lesson_detect.v1.4.2.py",
                                 "legacy/hooks/lesson_detect.v1.5.1.py"]})
    return files


def strip_example(text: str) -> str:
    """Drop the worked example from the queue, leaving `## Open` genuinely empty."""
    head, sep, _ = text.partition("### Example —")
    if not sep:
        return text
    return head.rstrip() + "\n"


# --- journal ----------------------------------------------------------------

UNPLANNED = object()


def existing_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


class Journal:
    """Every file the installer touches goes through here, so a failed run can be undone exactly.

    A backup is only ever added, never overwritten: the first one holds the file as the user
    left it, and a later upgrade must not replace it with a machine-generated version.
    """

    def __init__(self):
        self._undo: list[tuple[Path, bytes | None, int, Path | None, bytes]] = []
        self._dirs: list[Path] = []
        self._archives = {}
        self._modes = {}
        self._atomic = set()

    def _backup_for(self, path: Path, prior: bytes) -> Path | None:
        n = 0
        while True:
            candidate = path.with_name(path.name + ".bak" + (f".{n}" if n else ""))
            if not os.path.lexists(candidate):
                return candidate
            if not candidate.is_symlink() and candidate.read_bytes() == prior:
                return None
            n += 1

    def _mkdirs(self, directory: Path) -> None:
        missing = []
        while not directory.exists():
            missing.append(directory)
            directory = directory.parent
        for d in reversed(missing):
            d.mkdir()
            self._dirs.append(d)

    def write(self, path: Path, text: str, *, backup: bool = True, mode: int | None = None,
              create_only: bool = False, expected=UNPLANNED, atomic: bool = False) -> None:
        """`atomic` publishes with one rename over the live file (never a moment without it): for files another
        tool reads while we run. The caller holds the lock that keeps other installers out."""
        prior = existing_bytes(path)
        if expected is not UNPLANNED and prior != expected:
            raise OSError(f"{path} changed after merge planning; re-run the upgrade")
        if create_only and prior is not None:
            raise FileExistsError(f"destination appeared after preflight: {path}")
        prior_mode = stat.S_IMODE(path.stat().st_mode) if prior is not None else 0o644
        self._mkdirs(path.parent)
        bak = self._backup_for(path, prior) if prior is not None and backup else None
        if bak:
            _create_new(bak, prior)
        written = text.encode("utf-8")
        try:
            _replace_with(path, written, mode if mode is not None else prior_mode,
                          create_only=create_only or prior is None, expected=prior, atomic=atomic)
        except BaseException:
            if bak:
                bak.unlink(missing_ok=True)
            raise
        if atomic:
            self._atomic.add(path)
        self._undo.append((path, prior, prior_mode, bak, written))

    def protect_archive(self, path, data, reader):
        self._archives[path] = data, reader

    def restrict_archive(self, path, mode):
        prior = stat.S_IMODE(path.stat().st_mode)
        if prior != mode:
            os.chmod(path, mode)
            self._modes[path] = prior

    def rollback(self) -> None:
        for path, prior, mode, bak, written in reversed(self._undo):
            if path in self._archives:
                data, reader = self._archives[path]
                try:
                    with reader.queue_lock(path):
                        if existing_bytes(path) == data and prior is None:
                            path.unlink(missing_ok=True)
                        else:
                            print(f"Preserved changed native archive during rollback: {path}. Review it before retrying.")
                except OSError as exc:
                    print(f"Preserved native archive during rollback: {path} ({exc}).")
                continue
            try:
                concurrent = existing_bytes(path) != written
            except OSError:
                concurrent = True
            if concurrent:
                print(f"Preserved concurrent edit during rollback: {path}.")
                continue
            try:
                if prior is None:
                    replace_checked(path, written)
                else:
                    _replace_with(path, prior, mode, expected=written, atomic=path in self._atomic)
            except OSError as exc:
                print(f"Could not restore {path} during rollback: {exc}")
                continue
            if bak:
                bak.unlink(missing_ok=True)
        for path, mode in self._modes.items():
            data, reader = self._archives[path]
            try:
                with reader.queue_lock(path):
                    if existing_bytes(path) == data:
                        os.chmod(path, mode)
                    else:
                        print(f"Preserved changed native archive during rollback: {path}. Review it before retrying.")
            except OSError as exc:
                print(f"Preserved native archive during rollback: {path} ({exc}).")
        for directory in reversed(self._dirs):
            try:
                directory.rmdir()
            except OSError:
                pass
        self._undo, self._dirs, self._modes, self._archives = [], [], {}, {}
        self._atomic = set()


def _create_new(path: Path, data: bytes) -> None:
    """Write a file that must not exist yet: O_EXCL refuses a planted file or symlink at `path`."""
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def replace_checked(path, expected, replacement=None):
    with tempfile.TemporaryDirectory(prefix=f".{path.name}.", dir=path.parent) as directory:
        original = Path(directory) / "original"
        # Inspect the file we actually displaced, after any edit finished at the old name.
        os.rename(path, original)
        try:
            if original.read_bytes() != expected:
                raise OSError(f"{path} changed before replacement; re-run the upgrade")
            if replacement is not None:
                replacement_bytes = Path(replacement).read_bytes()
                os.link(replacement, path)
                if original.read_bytes() != expected:
                    replace_checked(path, replacement_bytes)
                    raise OSError(f"{path} changed during replacement; re-run the upgrade")
        except BaseException:
            try:
                os.link(original, path, follow_symlinks=False)
            except OSError:
                recovery = Path(tempfile.mkdtemp(prefix=f".{path.name}.recovery-", dir=path.parent)) / path.name
                os.replace(original, recovery)
                print(f"Preserved the displaced file at {recovery}.")
            raise


def _replace_with(path: Path, data: bytes, mode: int, *, create_only: bool = False,
                  expected=UNPLANNED, atomic: bool = False) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            if not create_only and path.exists():
                prior, current = path.stat(), os.fstat(handle.fileno())
                if (prior.st_uid, prior.st_gid) != (current.st_uid, current.st_gid):
                    try:
                        os.fchown(handle.fileno(), prior.st_uid if prior.st_uid != current.st_uid else -1,
                                  prior.st_gid)
                    except PermissionError:
                        if prior.st_uid != current.st_uid:
                            raise
                        mode &= 0o700
            handle.write(data)
        os.chmod(tmp, mode)
        if create_only:
            os.link(tmp, path)
            Path(tmp).unlink()
        elif expected is not UNPLANNED and path.name != FORMAT_NAME and not atomic:
            replace_checked(path, expected, tmp)
            Path(tmp).unlink()
        else:
            if expected is not UNPLANNED and existing_bytes(path) != expected:
                raise OSError(f"{path} changed before replacement; re-run the upgrade")
            os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# --- settings.json ----------------------------------------------------------

def hook_command(lay: Layout) -> str:
    return f'python3 "$CLAUDE_PROJECT_DIR/{lay.hook}"'


def check_hooks_shape(settings: object) -> None:
    """Raise ValueError unless settings has the shape Claude Code documents for hooks."""
    if not isinstance(settings, dict):
        raise ValueError("top level is not a JSON object")
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError('"hooks" is not an object')
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise ValueError(f'"hooks.{event}" is not a list')
        for i, group in enumerate(groups):
            inner = group.get("hooks", []) if isinstance(group, dict) else None
            if not isinstance(inner, list) or not all(isinstance(h, dict) for h in inner):
                raise ValueError(f'"hooks.{event}[{i}]" is not a hook group')


def start_commands(settings):
    for group in settings.get("hooks", {}).get("SessionStart", ()):
        for hook in group.get("hooks", ()):
            if hook.get("type", "command") == "command" and isinstance(hook.get("command"), str):
                yield hook["command"]


def read_hook_settings(lay, rel):
    try:
        settings = json.loads((lay.root / rel).read_text(encoding="utf-8"))
        check_hooks_shape(settings)
        return settings
    except (OSError, ValueError):
        return {}


def python_hook(lay, command):
    try:
        words = shlex.split(command)
    except ValueError:
        return None
    if words and words[0] == "env":
        words.pop(0)
    assignments = {}
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*=.*", words[0]):
        name, _, value = words.pop(0).partition("=")
        assignments[name] = value
    python_index = 2 if len(words) >= 2 and Path(words[0]).name == "uv" and words[1] == "run" else 0
    if len(words) <= python_index or not re.fullmatch(r"python(?:[0-9.]+)?", Path(words[python_index]).name):
        return None
    index = python_index + 1
    while index < len(words) and words[index] in ("-I", "-B", "-E", "-s", "-S", "-u"):
        index += 1
    if index == len(words) or not words[index].endswith(".py"):
        return None
    if any(word in (";", "&", "&&", "|", "||", ">", ">>", "<") for word in words):
        return None
    path = words[index].replace("${CLAUDE_PROJECT_DIR}", str(lay.root)).replace("$CLAUDE_PROJECT_DIR", str(lay.root))
    script = (lay.root / path).resolve()
    words[index] = str(script)
    return script, words, assignments


def canonical_hook(lay, command):
    parsed = python_hook(lay, command)
    return parsed is not None and parsed[0] == (lay.root / lay.hook).resolve()


def project_lessons_hook(lay: Layout, *, probe: bool) -> str | None:
    names = (posixpath.basename(lay.archive).lower(), posixpath.basename(lay.queue).lower())
    candidates = []
    for rel in (".claude/settings.json", LOCAL_SETTINGS):
        for command in start_commands(read_hook_settings(lay, rel)):
            if canonical_hook(lay, command):
                continue
            parsed = python_hook(lay, command)
            if parsed is None:
                if not probe and any(name in command.lower() for name in names):
                    return f"{rel} SessionStart command"
                continue
            script = parsed[0]
            label = str(script.relative_to(lay.root)) if script.is_relative_to(lay.root) else str(script)
            if probe:
                if script.is_relative_to(lay.root):
                    candidates.append((label, command))
                continue
            try:
                body = script.read_text(encoding="utf-8", errors="replace").lower()
            except OSError:
                continue
            if script.name == Path(lay.hook).name or any(name in body for name in names):
                return label
    if candidates and (lay.root / lay.archive).is_file():
        with verification_copy(lay) as preview:
            for label, command in candidates:
                if injects_archive(preview, copied_command(lay, preview, command)):
                    return label
    return None


def hook_context(output):
    if not output.strip():
        return ""
    data = json.loads(output)
    if not isinstance(data, dict):
        raise ValueError(f"expected a SessionStart object, got {type(data).__name__}")
    specific = data.get("hookSpecificOutput")
    context = specific.get("additionalContext") if isinstance(specific, dict) else None
    if not isinstance(context, str):
        raise ValueError("additionalContext must be text")
    return context


def run_start_hook(lay, command):
    parsed = python_hook(lay, command)
    if parsed is None or not parsed[0].is_relative_to(lay.root):
        raise ValueError("cannot verify the registered SessionStart command")
    _, argv, assignments = parsed
    env = {**verification_env(lay), **settings_env(lay.root), **assignments,
           "CLAUDE_PROJECT_DIR": str(lay.root), "LESSONS_LOOP_VERIFY": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    if Path(argv[0]).name == "uv":
        env.update(UV_OFFLINE="1", UV_NO_SYNC="1", UV_CACHE_DIR=str(lay.root / ".uv-cache"))
    for key in ("LESSONS_ARCHIVE", "LESSONS_QUEUE"):
        if key in env:
            env[key] = env[key].replace("${CLAUDE_PROJECT_DIR}", str(lay.root)).replace("$CLAUDE_PROJECT_DIR", str(lay.root))
    return subprocess.run(argv, cwd=lay.root, capture_output=True, text=True, timeout=10,
                          input=json.dumps({"hook_event_name": "SessionStart", "source": "startup",
                                            "cwd": str(lay.root)}), env=env)


def injects_archive(lay: Layout, command: str) -> bool:
    try:
        archive = (lay.root / lay.archive).read_text(encoding="utf-8", errors="replace")
        proc = run_start_hook(lay, command)
        if proc.returncode != 0:
            return False
        context = hook_context(proc.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    if lay.archive.lower() in context.lower():
        return True
    held = set(re.findall(r"^\|\s*(L\d+\.\d+)\s*\|", archive, re.M))
    return bool(held & set(re.findall(r"\bL\d+\.\d+\b", context)))


def settings_action(lay: Layout, superseded_by: str | None = None) -> tuple[str, dict]:
    """Return (verdict, merged-settings) without writing anything."""
    path = lay.root / ".claude" / "settings.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        check_hooks_shape(settings)
    except (OSError, ValueError) as exc:
        return (f"UNPARSEABLE ({exc}) — register the hook by hand", {})

    starts = settings.setdefault("hooks", {}).setdefault("SessionStart", [])
    for source in (settings, read_hook_settings(lay, LOCAL_SETTINGS)):
        if any(canonical_hook(lay, command) for command in start_commands(source)):
            return ("already registered", settings)
    if superseded_by:
        return ("unchanged (project's own hook)", {})
    starts.append({
        "$comment": HOOK_COMMENT,
        "hooks": [{"type": "command", "command": hook_command(lay)}],
    })
    verb = "register SessionStart hook" if path.exists() else "create with SessionStart hook"
    return (verb, settings)


def registered(lay: Layout) -> bool:
    """True when .claude/settings.json actually registers this loop's SessionStart hook."""
    return any(canonical_hook(lay, command)
               for rel in (".claude/settings.json", LOCAL_SETTINGS)
               for command in start_commands(read_hook_settings(lay, rel)))


def write_settings(path: Path, merged: dict, journal: Journal, *, private: bool = False,
                   expected=UNPLANNED) -> None:
    """Write a settings file through the journal.

    Settings that hold an `env` block may hold credentials, and a `.bak` beside them is an
    untracked copy that is one `git add .` from a commit — so those are not backed up.
    """
    journal.write(path, json.dumps(merged, indent=2) + "\n", backup=not private and "env" not in merged,
                  mode=0o600 if private and not path.exists() else None, expected=expected)


# --- Jev-assisted lesson detection -------------------------------------------

@functools.lru_cache(maxsize=1)
def load_detector():
    """The installed hook's own module, so provider names, key lookup and the client live once."""
    spec = importlib.util.spec_from_file_location("lesson_detect", ASSETS / "hooks" / "lesson_detect.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def settings_env(root: Path) -> dict:
    """The `env` blocks Claude Code exports to hooks: user, project, then personal project settings."""
    return load_detector().settings_env(root, claude_dir() / "settings.json")


def find_jev_key(provider: str, root: Path, runtimes: dict | None = None) -> tuple[str | None, str]:
    """(key, where it was found), as the enabled runtimes will see it. `runtimes` is {name: on}; a key that only
    Claude Code's settings hold does not exist for a setup where Claude Code is off."""
    det = load_detector()
    name = det.PROVIDERS[provider][2]
    claude_on = runtimes is None or bool(runtimes.get("claude"))
    from_settings = settings_env(root) if claude_on else {}
    env = {**from_settings, **{k: v for k, v in os.environ.items() if v}}
    source = "environment" if os.environ.get(name) else (
        "Claude Code settings" if from_settings.get(name) else ".env")
    return det.find_key(provider, env, root), source


class ProbeNotSent(Exception):
    """The connectivity check was not made, or its result could not be recorded; `reason` says why."""

    def __init__(self, reason: str, slot: float | None = None):
        super().__init__(reason)
        self.reason, self.slot = reason, slot


def jev_probe(provider: str, key: str, root: Path) -> None:
    """One minimal call, reserved in the project's rolling budget exactly like `--status --probe`.

    Raises JevError when the provider answers with a failure, ProbeNotSent when the call is held back
    (budget used up, state locked or untrusted) or its result could not be recorded.
    """
    det = load_detector()
    state = det.R.state_dir(root)
    outcome, slot = det.probe_call(provider, key, state / det.STATE_FILE, limits=det.load_limits(state),
                                   now=time.time(), name=det.R.project_name(root), transport=det.call_jev)
    if outcome in ("budget", "busy", "state", "unsaved"):
        raise ProbeNotSent(outcome, slot)
    if outcome != "ok":
        raise det.JevError(outcome)


def jev_command(lay: Layout, provider: str) -> str:
    return f'python3 "$CLAUDE_PROJECT_DIR/{lay.detector}" {provider} || true'  # a missing script must never exit 2


def _ours(hook: dict) -> bool:
    return "lesson_detect.py" in str(hook.get("command", ""))


def jev_registration_blocker(lay, local_settings=None):
    events = {event for event, _ in load_detector().EVENTS}
    for rel in (claude_dir() / "settings.json", ".claude/settings.json", LOCAL_SETTINGS):
        settings = (local_settings if rel == LOCAL_SETTINGS and local_settings is not None
                    else read_hook_settings(lay, rel))
        for event, groups in settings.get("hooks", {}).items():
            for group in groups:
                for hook in group.get("hooks", ()):
                    command = hook.get("command")
                    named = _ours(hook)
                    if not isinstance(command, str):
                        if named:
                            return f"unverified Jev detector command in {rel}"
                        continue
                    command = re.sub(r"\s*\|\|\s*true\s*$", "", command)
                    parsed = python_hook(lay, command)
                    if not named and (event not in events or parsed is None or parsed[1][-1] not in JEV_PROVIDERS):
                        continue
                    if parsed is None:
                        return f"unverified Jev detector command in {rel}"
                    script = parsed[0]
                    if script != (lay.root / lay.detector).resolve():
                        label = script.relative_to(lay.root) if script.is_relative_to(lay.root) else script
                        return f"Jev detector {label} registered in {rel}"
    return None


def _strip_detector(hooks: dict) -> None:
    for event in list(hooks):
        kept = []
        for group in hooks[event]:
            if any(_ours(h) for h in group.get("hooks", [])):
                group["hooks"] = [h for h in group["hooks"] if not _ours(h)]
                if not group["hooks"]:
                    continue
            kept.append(group)
        hooks[event] = kept
        if not kept:
            del hooks[event]


def _is_registered(hooks: dict, command: str, events=None) -> bool:
    for event, matcher in (events or load_detector().EVENTS):
        found = any(g.get("matcher") == matcher and any(h.get("command") == command for h in g.get("hooks", []))
                    for g in hooks.get(event, []))
        if not found:
            return False
    return True


def jev_settings_action(lay: Layout, provider: str, include_reply: bool = False) -> tuple[str, dict]:
    """Return (verdict, merged-settings) for .claude/settings.local.json, writing nothing.

    Opt-in lives in this personal, git-ignored file so that no commit can enable external
    calls for a teammate. `off` removes only this detector's entries.
    """
    path = lay.root / LOCAL_SETTINGS
    try:
        settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        check_hooks_shape(settings)
        hooks = settings.setdefault("hooks", {})
    except (OSError, ValueError) as exc:
        return (f"UNPARSEABLE ({exc}) — register the Jev hooks by hand", {})

    if provider != "off" and is_tracked(lay.root, LOCAL_SETTINGS):
        return ("REFUSED (tracked by git — a registration here would be shared with teammates; "
                "untrack the file or register by hand)", {})
    command = jev_command(lay, provider)
    events = local_events(include_reply)
    stale_stop = not include_reply and any(_ours(h) for g in hooks.get("Stop", []) for h in g.get("hooks", []))
    if provider != "off" and _is_registered(hooks, command, events) and not stale_stop:
        return ("already registered", settings)
    had_any = any(_ours(h) for groups in hooks.values() for g in groups for h in g.get("hooks", []))
    _strip_detector(hooks)
    if provider == "off":
        if not hooks:
            del settings["hooks"]
        return ("remove Jev hooks" if had_any else "not registered", settings)
    for event, matcher in events:
        group = {"hooks": [{"type": "command", "command": command, "timeout": 5}]}
        if matcher:
            group = {"matcher": matcher, **group}
        hooks.setdefault(event, []).append(group)
    return (f"register Jev hooks ({provider})", settings)


def personal_local_settings(lay: Layout) -> tuple[bool, str]:
    """Whether `.claude/settings.local.json` is the owner's own: untracked, theirs, and writable by no one else.

    A file that arrived with the repository says what its author wants, not what the owner agreed to.
    """
    try:
        info = (lay.root / LOCAL_SETTINGS).stat()
    except OSError:
        return False, "missing"
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        return False, "not private to this user"
    if is_tracked(lay.root, LOCAL_SETTINGS):
        return False, "tracked by git"
    return True, ""


def jev_state(lay: Layout) -> tuple[str, str | None]:
    """What this project's personal settings say about Jev, read from the artefacts alone.

    Returns:
        ("enabled", provider), ("off", None) when the detector script is installed but nothing
        registers it, or ("absent", None) — a project seeded before Jev existed, or one that
        never chose it. The last two are not told apart and need not be: neither is acted on.
    """
    try:
        hooks = json.loads((lay.root / LOCAL_SETTINGS).read_text(encoding="utf-8")).get("hooks", {})
        for groups in hooks.values():
            for group in groups:
                for hook in group.get("hooks", []):
                    found = re.search(r"lesson_detect\.py\"?\s+(\w+)", str(hook.get("command", "")))
                    if _ours(hook) and found and found.group(1) in JEV_PROVIDERS:
                        return ("enabled", found.group(1))
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return ("off", None) if (lay.root / lay.detector).exists() else ("absent", None)


def detector_state(lay: Layout) -> tuple[str, str | None]:
    """("enabled", provider), ("off", None) or ("absent", None), from the project's config first and then
    from a pre-1.6 registration in settings.local.json."""
    provider = (read_config(lay.root) or {}).get("provider")
    if provider in JEV_PROVIDERS:
        return ("enabled", provider)
    if provider == "off":
        return ("off", None)
    return jev_state(lay)


def report_jev_state(lay: Layout) -> None:
    """The detector status of an existing loop when the run was not asked to change it."""
    state, provider = detector_state(lay)
    label = "JEV-ASSISTED LESSON DETECTION"
    if state == "enabled":
        print(f"\n{label}: enabled ({provider}) — unchanged by this run.")
        print(f"  Health (run from the project root): python3 {lay.detector} --status --probe")
        return
    lead = ("installed but not registered (off)" if state == "off"
            else "not enabled — projects seeded before v1.3 have no Jev registration; that is their normal state")
    print(f"\n{label}: {lead}. Nothing is sent anywhere, and this run did not change that.")
    print("  Enable it explicitly with --detector-provider (alias --jev-provider) "
          f"{'|'.join(JEV_PROVIDERS)}.")
    report_proposals(lay)


def _git(root: Path, *args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    except OSError:
        return None


def is_tracked(root: Path, rel: str) -> bool:
    proc = _git(root, "ls-files", "--error-unmatch", rel)
    return proc is not None and proc.returncode == 0


def ensure_local_exclude(root: Path, rel: str) -> None:
    """Keep `rel` out of commits via this clone's .git/info/exclude, unless git already ignores it.

    Claude Code only excludes settings.local.json when it writes the file itself; ours is written here.
    """
    proc = _git(root, "check-ignore", "-q", rel)
    if proc is None or proc.returncode != 1:
        return
    where = _git(root, "rev-parse", "--git-path", "info/exclude")
    if where is None or where.returncode != 0:
        return
    prefix = _git(root, "rev-parse", "--show-prefix")
    if prefix is None or prefix.returncode != 0:
        return
    exclude = root / where.stdout.strip()
    exclude.parent.mkdir(parents=True, exist_ok=True)
    with exclude.open("a", encoding="utf-8") as handle:
        handle.write("/" + prefix.stdout.rstrip("\n") + rel + "\n")


def dotenv_unignored(root: Path) -> bool:
    """True when a project `.env` exists inside a git repo that does not ignore it."""
    if not (root / ".env").is_file():
        return False
    try:
        proc = subprocess.run(["git", "check-ignore", "-q", ".env"], cwd=root, capture_output=True)
    except OSError:
        return False
    return proc.returncode == 1


def report_jev(lay: Layout, provider: str, verdict: str, *, dry_run: bool, mode: str = "local",
               runtimes: dict | None = None, probe: bool = False) -> None:
    """The Jev report, or a plain statement that it could not be enabled."""
    if verdict.startswith(("UNPARSEABLE", "REFUSED")):
        if mode == "plugin" and provider != "off":
            print(f"\n!! {LOCAL_SETTINGS} {verdict}. The plugin's hooks run detection for Claude Code regardless; any "
                  "detector you registered in that file by hand would run beside them, so remove it yourself.")
            jev_report(lay, provider, dry_run=dry_run, mode=mode, runtimes=runtimes, probe=probe)
            return
        if provider != "off":
            others = [n for n, on in (runtimes or {}).items() if on and n != "claude"]
            print("\nJev-assisted lesson detection is NOT enabled for Claude Code (see above)."
                  + (f" It is enabled for {', '.join(others)}." if others else
                     " It is enabled nowhere, and nothing was recorded.")
                  + " The base lessons loop is installed and unaffected.")
        return
    jev_report(lay, provider, dry_run=dry_run, mode=mode, runtimes=runtimes, probe=probe)


def jev_report(lay: Layout, provider: str, *, dry_run: bool, mode: str = "local", runtimes: dict | None = None,
               probe: bool = False) -> None:
    """Say plainly what is and is not active. A Jev problem never changes the exit code.

    Setup makes no paid call: the connectivity check runs only for `probe` (`--probe`), with a credential the
    enabled runtimes can see. `runtimes` is {name: on}; a key only Claude Code's settings hold is not a credential
    for Codex or Antigravity, and is ignored when Claude Code is off."""
    if provider == "off":
        print("\nJEV-ASSISTED LESSON DETECTION: off (its hooks are unregistered; nothing is sent anywhere).")
        return
    det = load_detector()
    name = det.PROVIDERS[provider][2]
    key, source = find_jev_key(provider, lay.root, runtimes)
    others = [n for n, on in (runtimes or {}).items() if on and n != "claude"]
    claude_only = bool(key) and source == "Claude Code settings" and bool(others)
    status = "skipped — no credential"
    if key and dry_run:
        status = "skipped (dry run)"
    elif key and not probe:
        status = ("not checked — setup makes no paid call; run it again with --probe, or the detector's "
                  f"`python3 {lay.detector} --status --probe`")
    elif key:
        try:
            jev_probe(provider, key, lay.root)
            status = "OK"
        except det.JevError as exc:
            status = JEV_STATUS.get(exc.kind, "unexpected response from the provider — detection will skip silently")
        except ProbeNotSent as exc:
            status = JEV_NOT_SENT[exc.reason]
            if exc.reason == "budget" and exc.slot:
                status += f"; next slot {time.strftime('%d %b %H:%M', time.localtime(exc.slot))}"
        except Exception as exc:  # type name only: str(exc) could carry the key
            status = f"not checked — the check failed unexpectedly ({type(exc).__name__})"
    rows = [
        ("Provider", JEV_LABEL[provider]),
        ("Credential", (f"found ({source})" + (f" — visible to Claude Code only; {', '.join(others)} cannot see it, "
                                                f"so set {name} in the environment or a git-ignored .env" if claude_only else ""))
         if key else
         f"missing — set {name} (shell profile, or a git-ignored .env in the project); "
         "detection stays inactive until it is found"),
        ("Connectivity", status),
        ("Registration", f"{LOCAL_SETTINGS} (personal, git-ignored by Claude Code)" if mode == "local" else
         "the skill-improver plugin's hooks; consent is in the project's detector config (outside the repository)"),
        ("Health", f"python3 {lay.detector} --status --probe (run from the project root)"),
    ]
    print("\nJEV-ASSISTED LESSON DETECTION (optional — Jev scores a compact window; Claude writes the lesson)")
    for label, value in rows:
        print(f"  {label:<13}: {value}")
    if key and source == ".env" and dotenv_unignored(lay.root):
        print("  !! .env holds the key and is not git-ignored — add it to .gitignore.")
    print("Base lessons loop installed successfully — nothing above affects it.")


# --- 1.6: consent, Claude Code plugin hooks, Codex and Antigravity ---------------

RUNTIME_NAMES = ("claude", "codex", "antigravity")
DISPATCH_SOURCE = ASSETS / "dispatch" / "lessons_dispatch.py"
ENGINE_SOURCES = {"lessons_runtime.py": ASSETS / "hooks" / "lessons_runtime.py",
                  "lesson_providers.py": ASSETS / "hooks" / "lesson_providers.py",
                  "lesson_detect.py": ASSETS / "hooks" / "lesson_detect.py",
                  "session_start_lessons.py": ASSETS / "hooks" / "session_start_lessons.py",
                  "lessons_archive.py": ASSETS / "scripts" / "lessons_archive.py",
                  "lessons_catch.py": ASSETS / "scripts" / "lessons_catch.py",
                  "lessons_graph.py": ASSETS / "scripts" / "lessons_graph.py"}
USER_SKILL_SOURCE = ASSETS / "user-skills" / "lessons-loop" / "SKILL.md"
USER_SKILL_NAME = "lessons-loop"
USER_SKILL_MARK = "<!-- installed by skill-improver: seed_lessons.py --user-skills -->"
OURS = "lessons_dispatch.py"
AGY_KEY = "skill-improver"
HOOK_TIMEOUT_S = 10
INSTALL_LOCK_WAIT_S = 60
CODEX_EVENTS = ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop")
AGY_EVENTS = ("SessionStart", "PreInvocation", "PostToolUse", "Stop")
CONFIG_VERSION = 1
DATA_CONTRACT = 1
BINARIES = {"claude": "claude", "codex": "codex", "antigravity": "agy"}
PROPOSED_MODELS = {
    "openrouter": "jev-1.13 (calibrated; other decision models: --list-models)",
    "typesafe": "jev-1.13.0 (calibrated)",
    "openai": "gpt-6-luna (threshold 0.6, not calibrated)",
    "gemini": "gemini-decision-1 (threshold 0.6, not calibrated)",
}


def engine_version() -> str:
    """The version of the engine this installer ships: the directory name it is installed under."""
    return load_detector().R.ENGINE_VERSION


class UserDirs:
    """Where Codex and Antigravity keep their user-wide hooks and skills, and where the dispatcher lives."""

    def __init__(self):
        home = Path.home()
        self.codex = Path(os.environ.get("CODEX_HOME") or home / ".codex")
        self.gemini = home / ".gemini" / "config"
        self.data = home / ".local" / "share" / "skill-improver"
        self.dispatcher = self.data / "lessons_dispatch.py"
        self.lib = self.data / "lib"
        self.engine = self.lib / engine_version()
        self.registry = self.data / "registered.json"
        self.commands = {name: f"python3 -I {shlex.quote(str(self.dispatcher))} {name}" for name in RUNTIME_NAMES[1:]}
        self.hooks = {"codex": self.codex / "hooks.json", "antigravity": self.gemini / "hooks.json"}
        self.skills = {"codex": home / ".agents" / "skills" / USER_SKILL_NAME / "SKILL.md",
                       "antigravity": self.gemini / "skills" / USER_SKILL_NAME / "SKILL.md"}
        self.anchors = {"claude": claude_dir(), "codex": self.codex, "antigravity": self.gemini}


def tool_available(runtime: str, dirs: UserDirs) -> bool:
    return bool(shutil.which(BINARIES[runtime])) or dirs.anchors[runtime].is_dir()


def ask_codex(cwd: Path) -> list:
    return load_detector()._codex_hooks_list(cwd)


def claude_plugin(root: Path | None = None) -> dict | None:
    """The plugin Claude Code runs in the project at `root`: installed for it (scope), enabled for it, and 1.6 or later."""
    return load_detector().claude_plugin(claude_dir(), root)


def parse_runtimes(text: str | None) -> set | None:
    if text is None:
        return None
    names = {part.strip() for part in text.split(",") if part.strip()}
    if names == {"all"}:
        return set(RUNTIME_NAMES)
    unknown = names - set(RUNTIME_NAMES)
    if unknown or not names:
        raise ValueError(f"--runtimes takes all or a list of {', '.join(RUNTIME_NAMES)}; got {text!r}")
    return names


def local_events(include_reply: bool) -> tuple:
    return (*load_detector().EVENTS, *((("Stop", None),) if include_reply else ()))


# consent ---------------------------------------------------------------------

def config_path(root: Path) -> Path:
    """Where `root`'s consent record lives; `root` is named outright because its markers may not exist yet."""
    return load_detector().R.state_dir(root, root=root) / "config.json"


def read_config(root: Path) -> dict | None:
    try:
        data = json.loads(config_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def resolve_runtimes(args, existing: dict | None, migrated: bool) -> dict:
    """{runtime: on}: what `--runtimes` names; else what the record already says; else (a migrated 1.5.1 consent,
    which only ever covered Claude Code) Claude alone; else every runtime."""
    chosen = parse_runtimes(args.runtimes)
    flags = (existing or {}).get("runtimes")
    flags = flags if isinstance(flags, dict) else {}
    if chosen is not None:
        return {name: name in chosen for name in RUNTIME_NAMES}
    if migrated:
        return {name: name == "claude" for name in RUNTIME_NAMES}
    return {name: flags.get(name) is not False for name in RUNTIME_NAMES}


def planned_config(args, effective: str | None, existing: dict | None, runtimes: dict) -> dict | None:
    """The config.json the project should end up with, or None when the existing one already is it.

    A project that has chosen no provider records nothing, unless the owner asked for the user-wide
    hooks: the dispatcher acts only on a project with a config, so that config (without a provider, which
    allows no detection) is the owner's consent to the session-start text in Codex and Antigravity.
    """
    det = load_detector()
    if effective is None and not args.user_hooks:
        return None
    cfg = dict(existing or {})
    previous = cfg.get("provider")
    cfg["v"] = CONFIG_VERSION
    if effective is not None:
        cfg["provider"] = effective
    if effective not in (None, "off"):
        if args.detector_model:
            cfg["model"] = args.detector_model
        elif previous != effective or not cfg.get("model"):
            cfg["model"] = det.P.REGISTRY[effective]["default_model"]
    if args.include_reply is not None:
        cfg["include_reply"] = args.include_reply
    cfg.setdefault("include_reply", False)
    cfg.setdefault("max_calls", det.MAX_CALLS)
    cfg.setdefault("max_nudges", det.MAX_NUDGES)
    cfg["runtimes"] = dict(runtimes)
    return cfg if cfg != existing else None


def with_identity(lay: Layout, cfg: dict) -> dict:
    """`cfg` plus the repository it consents for (git common dir and seeded root). Consent is the owner's own
    installer run; no code of the repository is part of it, because nothing from a repository is run."""
    return {**{k: v for k, v in cfg.items() if k != "code"}, "repo": load_detector().R.identity(lay.root)}


def write_config(journal: Journal, root: Path, cfg: dict, expected) -> Path:
    """Publish the consent record; `expected` is the record as planning read it, so a change since fails the run."""
    path = config_path(root)
    load_detector().R.ensure_private_dir(path.parent)
    journal.write(path, json.dumps(cfg, indent=2, sort_keys=True) + "\n", backup=False, mode=0o600,
                  expected=expected, atomic=True)
    return path


# user-wide hooks -------------------------------------------------------------

def read_hooks_file(path: Path):
    """(data, problem, raw): `data` is {} for an absent file; `problem` says why a file cannot be merged into."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}, None, None
    except OSError as exc:
        return None, f"cannot be read ({exc})", None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        return None, f"is not valid JSON ({exc})", raw
    if not isinstance(data, dict):
        return None, "does not hold a JSON object", raw
    return data, None, raw


def _handler(command: str) -> dict:
    return {"type": "command", "command": command, "timeout": HOOK_TIMEOUT_S}


def _owned(hook, command: str) -> bool:
    """A handler is ours only when it is exactly the command this installer writes."""
    return isinstance(hook, dict) and hook.get("command") == command


def _refuse_foreign(handlers, command: str, where: str, owns=_owned) -> None:
    for hook in handlers:
        if isinstance(hook, dict) and OURS in str(hook.get("command", "")) and not owns(hook, command):
            raise ValueError(f"{where} holds a hook that runs the dispatcher but is not the entry this installer "
                             f"writes ({hook.get('command')!r})")


def plan_codex_hooks(data: dict, command: str, *, install: bool):
    """(events changed, merged document, notes). Raises ValueError for a shape that is not merged into.

    Codex trusts a hook by file, event, group index and handler index, so foreign groups and handlers never
    move: ours are appended, and on removal a group that is not the last stays behind empty.
    """
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError('"hooks" is not an object')
    for event, groups in hooks.items():
        if not isinstance(groups, list) or not all(
                isinstance(g, dict) and isinstance(g.get("hooks", []), list) for g in groups):
            raise ValueError(f'"hooks.{event}" is not a list of hook groups')
        for group in groups:
            _refuse_foreign(group.get("hooks", []), command, f'"hooks.{event}"')
    merged = deepcopy(data)
    hooks, changed, notes = merged.get("hooks", {}), [], []
    if install:
        hooks = merged.setdefault("hooks", {})
        for event in CODEX_EVENTS:
            groups = hooks.setdefault(event, [])
            if any(_owned(h, command) for g in groups for h in g.get("hooks", [])):
                continue
            groups.append({"hooks": [_handler(command)]})
            changed.append(event)
        return changed, merged, notes
    for event in list(hooks):
        groups, emptied = hooks[event], set()
        for index, group in enumerate(groups):
            inner = group.get("hooks", [])
            ours = [i for i, h in enumerate(inner) if _owned(h, command)]
            if not ours:
                continue
            if any(not _owned(h, command) for h in inner[ours[0]:]):
                notes.append(f"hooks.{event}[{index}] runs another hook after ours; removing ours would change that "
                             "hook's Codex trust key, so the group is left as it is — remove our handler by hand")
                continue
            groups[index] = {**group, "hooks": [h for h in inner if not _owned(h, command)]}
            changed.append(event)
            if not groups[index]["hooks"]:
                emptied.add(index)
        while groups and len(groups) - 1 in emptied:
            groups.pop()
            emptied.discard(len(groups))
        if emptied:
            notes.append(f"hooks.{event}: an empty group stays where ours was, so Codex keeps the trust it gave the groups after it")
        if not groups:
            del hooks[event]
    return sorted(set(changed)), merged, notes


def _agy_bound(command: str, event: str) -> str:
    """The Antigravity registration for one event: the dispatcher command plus the event it is for. Antigravity
    before 1.5.4 sends no event name in its payloads, so the registration carries it."""
    return f"{command} {event}"


def _agy_owned(hook, command: str, event: str) -> bool:
    """Ours at this event: the bound command, or the unbound one an earlier build of 1.6 registered."""
    return _owned(hook, _agy_bound(command, event)) or _owned(hook, command)


def _agy_wanted(command: str) -> dict:
    wanted = {event: _handler(_agy_bound(command, event)) for event in AGY_EVENTS}
    wanted["PostToolUse"] = {"matcher": "*", "hooks": [wanted["PostToolUse"]]}
    return wanted


def _agy_handlers(items):
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("hooks"), list):
            yield from item["hooks"]
        else:
            yield item


def plan_agy_hooks(data: dict, command: str, *, install: bool):
    """(events changed, merged document, notes) for Antigravity's named set: our handlers are added to it or
    removed from it one by one, and anything else in the set stays. Each event's handler is bound to its event;
    an unbound handler of ours is rebound in place."""
    existing = data.get(AGY_KEY)
    if existing is not None and not isinstance(existing, dict):
        raise ValueError(f'"{AGY_KEY}" is not an object')
    entry = deepcopy(existing) if existing else {}
    for event in AGY_EVENTS:
        items = entry.get(event, [])
        if not isinstance(items, list):
            raise ValueError(f'"{AGY_KEY}.{event}" is not a list')
        _refuse_foreign(_agy_handlers(items), command, f'"{AGY_KEY}.{event}"',
                        owns=lambda h, c, _e=event: _agy_owned(h, c, _e))
    merged, changed = deepcopy(data), []
    if install:
        for event, wanted in _agy_wanted(command).items():
            items = entry.setdefault(event, [])
            bound = _agy_bound(command, event)
            if any(_owned(h, bound) for h in _agy_handlers(items)):
                continue
            unbound = [h for h in _agy_handlers(items) if _owned(h, command)]
            if unbound:
                for hook in unbound:
                    hook["command"] = bound
            else:
                items.append(wanted)
            changed.append(event)
        if changed:
            merged[AGY_KEY] = entry
        return [e for e in AGY_EVENTS if e in changed], merged, []
    for event in AGY_EVENTS:
        kept = []
        for item in entry.get(event) or []:
            if isinstance(item, dict) and isinstance(item.get("hooks"), list):
                inner = [h for h in item["hooks"] if not _agy_owned(h, command, event)]
                if len(inner) != len(item["hooks"]):
                    changed.append(event)
                if inner:
                    kept.append({**item, "hooks": inner})
            elif _agy_owned(item, command, event):
                changed.append(event)
            else:
                kept.append(item)
        if kept:
            entry[event] = kept
        else:
            entry.pop(event, None)
    if changed:
        if set(entry) <= {"enabled"}:
            merged.pop(AGY_KEY, None)
        else:
            merged[AGY_KEY] = entry
    return [e for e in AGY_EVENTS if e in changed], merged, []


def plan_hooks_file(runtime: str, path: Path, command: str, *, install: bool) -> dict:
    """What the user-wide step would do to one hooks file, as data: nothing is written."""
    row = {"path": path, "changed": [], "merged": None, "raw": None, "problem": None, "notes": []}
    data, problem, row["raw"] = read_hooks_file(path)
    if problem:
        row["problem"] = f"{path} {problem}"
        return row
    try:
        planner = plan_codex_hooks if runtime == "codex" else plan_agy_hooks
        changed, merged, row["notes"] = planner(data, command, install=install)
    except ValueError as exc:
        row["problem"] = f"{path}: {exc}"
        return row
    row["changed"], row["merged"] = changed, merged if changed else None
    return row


def write_hooks_file(journal: Journal, row: dict, *, install: bool) -> str | None:
    """Publish a planned hooks file in one rename (through a symlink, to its target); returns a report line."""
    path = row["path"]
    if row["merged"] is None:
        return None
    try:
        journal.write(Path(os.path.realpath(path)), json.dumps(row["merged"], indent=2, ensure_ascii=False) + "\n",
                      expected=row["raw"], atomic=True)
    except OSError as exc:
        return f"!! {path} could not be written ({exc})"
    return f"{path} ({'registered' if install else 'removed'}: {', '.join(row['changed'])})"


def registered_user_events(runtime: str, dirs: UserDirs) -> list:
    """Events at which the dispatcher is registered for `runtime`, or None when the file cannot be read."""
    data, problem, _ = read_hooks_file(dirs.hooks[runtime])
    if problem:
        return None
    command = dirs.commands[runtime]
    try:
        if runtime == "codex":
            found = {event for event, groups in data.get("hooks", {}).items()
                     for g in groups for h in g.get("hooks", []) if _owned(h, command)}
            return [e for e in CODEX_EVENTS if e in found]
        entry = data.get(AGY_KEY)
        return [e for e in AGY_EVENTS if isinstance(entry, dict)
                and any(_agy_owned(h, command, e) for h in _agy_handlers(entry.get(e) or []))]
    except (AttributeError, TypeError):
        return None


@contextmanager
def install_lock():
    """One installer at a time changes consent or the user-wide files, from planning to the end of a rollback;
    yields False when the lock cannot be had in INSTALL_LOCK_WAIT_S."""
    try:
        import fcntl
        base = load_detector().R.ensure_private_dir(load_detector().R.state_base())
        fd = os.open(str(base / ".install.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except (ImportError, OSError):
        yield False
        return
    try:
        deadline = time.monotonic() + INSTALL_LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.05)
        yield True
    finally:
        os.close(fd)


def read_registry(dirs: UserDirs) -> list:
    """[(runtime, hooks file)] this installer registered itself in, across profiles (several CODEX_HOMEs)."""
    try:
        files = json.loads(dirs.registry.read_text(encoding="utf-8")).get("files")
    except (OSError, ValueError, AttributeError):
        return []
    return [(f["runtime"], Path(f["path"])) for f in files if isinstance(f, dict) and f.get("runtime") in RUNTIME_NAMES[1:]
            and isinstance(f.get("path"), str)] if isinstance(files, list) else []


def dispatcher_text() -> str:
    return DISPATCH_SOURCE.read_text(encoding="utf-8")


def user_skill_text() -> str:
    return USER_SKILL_SOURCE.read_text(encoding="utf-8").replace("@@SEED_SCRIPT@@", str(Path(__file__).resolve()))


def skill_action(dirs: UserDirs, name: str, *, install: bool):
    """"create" | "refresh" | "current" | "keep" | "remove" | None for the entry skill of one runtime."""
    found = existing_bytes(dirs.skills[name])
    if install:
        return ("create" if found is None else "keep" if USER_SKILL_MARK.encode() not in found
                else "current" if found == user_skill_text().encode("utf-8") else "refresh")
    return "remove" if found is not None and USER_SKILL_MARK.encode() in found else None


def user_side_plan(dirs: UserDirs, runtimes: list, *, install: bool) -> dict:
    """What the user-wide step would do for each runtime in `runtimes`, as data: nothing is written.

    Each runtime maps to {hooks, skill}: `hooks` is `plan_hooks_file`'s row, `skill` is `skill_action`'s.
    """
    return {name: {"hooks": plan_hooks_file(name, dirs.hooks[name], dirs.commands[name], install=install),
                   "skill": skill_action(dirs, name, install=install)} for name in runtimes}


def engine_files(dirs: UserDirs) -> list:
    """[(path, text, mode)] of the engine copy Codex and Antigravity run: the dispatcher goes last, so it never
    points at a half-written engine."""
    files = [(dirs.engine / name, source.read_text(encoding="utf-8"), 0o644) for name, source in ENGINE_SOURCES.items()]
    return files + [(dirs.dispatcher, dispatcher_text(), 0o755)]


def record_registry(journal: Journal, dirs: UserDirs, registered: list) -> None:
    """Remember the hooks files this installer registered itself in, so that an uninstall finds them in any profile."""
    known = read_registry(dirs)
    merged = known + [item for item in registered if item not in known]
    if merged != known:
        journal.write(dirs.registry, json.dumps({"files": [{"runtime": r, "path": str(p)} for r, p in merged]},
                                                indent=2) + "\n", backup=False, mode=0o600,
                      expected=existing_bytes(dirs.registry))


def apply_user_side(journal: Journal, dirs: UserDirs, plan: dict, *, install: bool, hooks: bool = True,
                    skills: bool = True) -> list:
    """Write the planned user-wide changes; returns lines for the report. A file that cannot be written is
    reported and left as it was, because the base loop must not depend on a tool's private config.

    The profile record is written before any hooks file, so an interrupted install cannot leave a registration
    that an uninstall would not look for."""
    lines = []
    if install and hooks:
        for path, wanted, mode in engine_files(dirs):
            found = existing_bytes(path)
            if found == wanted.encode("utf-8"):
                continue
            try:
                journal.write(path, wanted, backup=False, mode=mode, expected=found, atomic=True)
                lines.append(f"{path} ({'created' if found is None else 'updated'})")
            except OSError as exc:
                lines.append(f"!! {path} could not be written ({exc}); Codex and Antigravity hooks stay off")
                return lines
        record_registry(journal, dirs, [(name, row["hooks"]["path"]) for name, row in plan.items()
                                        if not row["hooks"]["problem"]])
    for name, row in plan.items():
        if hooks:
            hooks_row = row["hooks"]
            if hooks_row["problem"]:
                lines.append(f"!! {hooks_row['problem']} — not touched; add the {name} entry by hand "
                             f"(`{dirs.commands[name]}`)")
            else:
                line = write_hooks_file(journal, hooks_row, install=install)
                if line:
                    lines.append(line)
                lines.extend(hooks_row["notes"])
        skill = dirs.skills[name]
        if skills and row["skill"] in ("create", "refresh"):
            try:
                journal.write(skill, user_skill_text(), backup=False, expected=existing_bytes(skill))
                lines.append(f"{skill} ({'created' if row['skill'] == 'create' else 'refreshed'})")
            except OSError as exc:
                lines.append(f"!! {skill} could not be written ({exc})")
        elif row["skill"] == "remove":
            try:
                skill.unlink()
                lines.append(f"{skill} (removed)")
                skill.parent.rmdir()
            except OSError:
                pass
    return lines


def prune_engines(dirs: UserDirs) -> None:
    """Remove the engine copies of other versions once the current one is in place and registered."""
    try:
        for old in dirs.lib.iterdir():
            if old != dirs.engine and old.is_dir() and not old.is_symlink():
                shutil.rmtree(old, ignore_errors=True)
    except OSError:
        pass


def verify_dispatcher(dirs: UserDirs) -> list:
    """Run the installed dispatcher on an empty payload for each runtime: it must exit 0 and, for
    Antigravity, print valid JSON. Returns why not, one line per cause."""
    causes = []
    try:
        proc = subprocess.run([sys.executable, "-I", "-B", str(dirs.engine / "lesson_detect.py"), "--check"],
                              capture_output=True, text=True, timeout=30, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        if proc.returncode or proc.stdout.strip() != "ok":
            raise ValueError(f"exit {proc.returncode}")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        causes.append(f"the installed engine {dirs.engine} failed its self-check ({exc})")
    for runtime in RUNTIME_NAMES[1:]:
        try:
            proc = subprocess.run([sys.executable, "-I", "-B", str(dirs.dispatcher), runtime], input=b"{}",
                                  capture_output=True, timeout=15, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
            if proc.returncode or (runtime == "antigravity" and not isinstance(json.loads(proc.stdout), dict)):
                raise ValueError(f"exit {proc.returncode}")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            causes.append(f"the installed dispatcher {dirs.dispatcher} failed its {runtime} check ({exc})")
    return causes


def verify_routes(lay: Layout, scripts: dict) -> list:
    """Ask each dispatcher a hook will run (`scripts`: runtime -> path) whether it would run this project's
    approved files; the registration it replaces is retired only when every answer is yes."""
    causes = []
    for runtime, script in scripts.items():
        try:
            proc = subprocess.run([sys.executable, "-I", "-B", str(script), "--check", runtime, str(lay.root)],
                                  capture_output=True, text=True, timeout=30,
                                  env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        except (OSError, subprocess.SubprocessError) as exc:
            causes.append(f"{runtime}: the dispatcher {script} could not be run ({exc})")
            continue
        if proc.returncode:
            causes.append(f"{runtime}: {proc.stdout.strip() or proc.stderr.strip() or 'the dispatcher refused this project'}")
    return causes


def uninstall_user_side(dirs: UserDirs, *, dry_run: bool = False) -> tuple:
    """Remove the dispatcher registrations (in this profile and in every profile it was registered in), the user
    skills, and last the dispatcher itself, which stays whenever a registration could not be removed.

    Returns (report lines, exit code). A hooks file that cannot be merged into is left as it is.
    """
    journal, lines = Journal(), []
    with install_lock() as locked:
        if not locked:
            return (["!! another install is editing the user-wide hooks; try again"], 1)
        targets = [(name, dirs.hooks[name]) for name in RUNTIME_NAMES[1:]]
        targets += [item for item in read_registry(dirs) if item not in targets]
        rows = [(name, plan_hooks_file(name, path, dirs.commands[name], install=False)) for name, path in targets]
        skills = {name: skill_action(dirs, name, install=False) for name in RUNTIME_NAMES[1:]}
        if dry_run:
            for _, row in rows:
                if row["problem"]:
                    lines.append(f"!! {row['problem']} — would be left as it is")
                elif row["changed"]:
                    lines.append(f"{row['path']}: would remove {', '.join(row['changed'])}")
                lines.extend(row["notes"])
            lines += [f"{dirs.skills[name]}: would remove" for name, action in skills.items() if action == "remove"]
            lines.append("the dispatcher and the engine copy would be removed last, and kept if any registration is left")
            return (lines, 0)
        try:
            for _, row in rows:
                if row["problem"]:
                    lines.append(f"!! {row['problem']} — not touched")
                    continue
                line = write_hooks_file(journal, row, install=False)
                lines += ([line] if line else []) + row["notes"]
            lines += apply_user_side(journal, dirs, {n: {"hooks": {"problem": None, "merged": None, "notes": [],
                                                                    "path": dirs.hooks[n], "changed": []},
                                                         "skill": a} for n, a in skills.items()},
                                     install=False, hooks=False, skills=True)
        except OSError as exc:
            journal.rollback()
            return ([f"could not finish: {exc}"], 1)
        still = []
        for _, path in targets:
            try:
                raw = existing_bytes(path)
            except OSError:
                still.append(f"{path} (unreadable)")
                continue
            if raw is not None and os.fsencode(str(dirs.dispatcher)) in raw:
                still.append(str(path))
        if still or any(line.startswith("!!") for line in lines):
            lines.append(f"!! the dispatcher stays at {dirs.dispatcher}: " + (", ".join(still) if still else
                         "a registration could not be removed") + " still names it. Fix that, then run this again.")
        else:
            try:
                for owned in (dirs.dispatcher, dirs.registry):
                    if existing_bytes(owned) is not None:
                        owned.unlink()
                        lines.append(f"{owned} (removed)")
                if dirs.lib.is_dir() and not dirs.lib.is_symlink():
                    shutil.rmtree(dirs.lib)
                    lines.append(f"{dirs.lib} (removed)")
            except OSError as exc:
                lines.append(f"!! could not remove {exc.filename or dirs.data}: {exc.strerror or exc}")
    shutil.rmtree(dirs.data / "__pycache__", ignore_errors=True)
    try:
        dirs.data.rmdir()
    except OSError:
        pass
    return (lines or ["nothing of ours is registered"], int(any(line.startswith("!!") for line in lines)))


# Claude Code -----------------------------------------------------------------

def claude_mode(args, plugin) -> str:
    """"plugin" when Claude Code runs the loop's hooks from the installed plugin, else "local"."""
    return "local" if args.claude_local_hooks or plugin is None else "plugin"


# reporting -------------------------------------------------------------------

def visible_keys(lay: Layout) -> dict:
    """{runtime: [key variable names visible there]}: presence only, never a value."""
    det = load_detector()
    claude_env = settings_env(lay.root)
    main = det.R.main_checkout(lay.root)
    places = [("worktree .env", lay.root)] + ([("main-checkout .env", main)] if main else [])
    rows = det.P.discover_keys(dict(os.environ), places, claude_env)
    return {name: [r["name"] for r in rows if r["visible"] and any(
        name == "claude" or not s["claude_code_only"] for s in r["sources"])] for name in RUNTIME_NAMES}


def duplicates_of(lay: Layout, dirs: UserDirs) -> list:
    return load_detector().find_duplicates(lay.root, codex_home=dirs.codex, gemini_dir=dirs.gemini,
                                           claude_dir=claude_dir())


def codex_trust_text(lay: Layout, dirs: UserDirs, registered: bool) -> str:
    if not registered:
        return "n/a (not registered)"
    asked = ask_codex if tool_available("codex", dirs) else None
    found = load_detector().codex_trust(lay.root, asked, dirs.codex / "config.toml")
    return found["status"]


def runtime_rows(lay: Layout, ctx: dict) -> list:
    """One row per runtime: availability, what is registered now and what this run would leave, trust, keys,
    duplicates and the owner's next step. `ctx` carries the decisions already made for this run."""
    dirs, keys, dup = ctx["dirs"], visible_keys(lay), duplicates_of(lay, ctx["dirs"])
    plugin, mode, effective = ctx["plugin"], ctx["mode"], ctx["effective"]
    rows = []
    for name in RUNTIME_NAMES:
        row = {"runtime": name, "available": tool_available(name, dirs), "keys": keys[name],
               "duplicates": [d for d in dup if d["runtime"] == name], "trust": None, "action": ""}
        if name == "claude":
            local = ctx["local_registered"]
            row["current"] = ("plugin hooks " + plugin["version"] if plugin else "no plugin hooks") + (
                f"; local registration ({local})" if local else "")
            if ctx.get("claude_blocked"):
                row["proposed"] = "not enabled: " + ctx["claude_blocked"]
            elif effective in JEV_PROVIDERS and not ctx["runtimes_on"].get("claude", True):
                row["proposed"] = "claude is switched off for this project" + (
                    "; local registration removed" if local else "")
            elif effective in (None,):
                row["proposed"] = "no change (no provider chosen)"
            elif effective == "off":
                row["proposed"] = "detection off in config; local registration removed" if local else "detection off in config"
            elif mode == "plugin":
                row["proposed"] = "plugin hooks run the loop" + ("; local registration removed" if local else "")
            else:
                row["proposed"] = f"local registration in {LOCAL_SETTINGS} ({effective})"
                if plugin is None:
                    row["action"] = ("install or enable the skill-improver plugin (1.6 or later) to use plugin hooks "
                                     "instead of per-project registrations")
        else:
            current = registered_user_events(name, dirs)
            row["current"] = ("unreadable hooks file" if current is None else
                              f"dispatcher at {', '.join(current)}" if current else "dispatcher not registered")
            if not ctx["user_hooks"]:
                row["proposed"] = "no change (--no-user-hooks)" if ctx["no_user_hooks"] else "no change"
            elif not row["available"]:
                row["proposed"] = "no change (tool not found)"
            elif not ctx["runtimes_on"].get(name, True):
                row["proposed"] = f"no change ({name} is switched off for this project)"
            else:
                row["proposed"] = "register the dispatcher" if not current or len(current) < len(
                    CODEX_EVENTS if name == "codex" else AGY_EVENTS) else "no change"
            if name == "codex":
                row["trust"] = codex_trust_text(lay, dirs, bool(current))
                if (current or row["proposed"].startswith("register")) and row["trust"] != "trusted":
                    row["action"] = "open /hooks in Codex and trust the lessons-loop hooks once"
        rows.append(row)
    return rows


def print_runtime_rows(rows: list, heading: str) -> None:
    print(f"\n{heading}")
    for row in rows:
        print(f"  {row['runtime']:<12} {'available' if row['available'] else 'not found'} · {row['current']} "
              f"-> {row['proposed']}")
        if row["trust"]:
            print(f"  {'':<12} trust: {row['trust']}")
        print(f"  {'':<12} keys visible here: {', '.join(row['keys']) or 'none'}")
        for item in row["duplicates"]:
            print(f"  {'':<12} duplicate: {item['what']} in {item['where']}")
            print(f"  {'':<12} remove: {item['step']}")
        if row["action"]:
            print(f"  {'':<12} owner: {row['action']}")
    print(f"  engine       Codex, Antigravity and the Claude plugin run the shipped engine v{engine_version()}; "
          "local edits to .claude/hooks apply to Claude Code only")


def report_proposals(lay: Layout) -> None:
    """The providers whose key is visible, with the model each would use. Nothing is chosen or written."""
    det = load_detector()
    keys = visible_keys(lay)
    seen = {name for names in keys.values() for name in names}
    print("\nDETECTOR PROVIDER — not chosen, so nothing is sent anywhere and this run changed nothing.")
    shown = [p for p in JEV_PROVIDERS if seen & set(det.P.REGISTRY[p]["env_vars"])]
    print("  keys visible (presence only): " + (", ".join(sorted(seen)) or "none"))
    for provider in shown or JEV_PROVIDERS:
        marker = "" if provider in shown else "   (no key visible)"
        print(f"  {provider:<11} model {PROPOSED_MODELS[provider]}{marker}")
    print("  Pick one with --detector-provider <provider> [--detector-model <id>] "
          "[--include-reply] [--runtimes claude,codex,antigravity]; --list-models shows OpenRouter's decision models.")


def fetch_catalog() -> list:
    import urllib.request
    det = load_detector()

    def opener(url):
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=8) as r:
            return r.read(1 << 22)
    return det.P.catalog(opener, limit=200)


def list_models() -> int:
    try:
        rows = fetch_catalog()
    except (OSError, ValueError) as exc:
        print(f"error: the OpenRouter catalog could not be read ({type(exc).__name__})", file=sys.stderr)
        return 1
    print("OpenRouter decision models (id, prompt price per million tokens):")
    for ident, price in rows:
        print(f"  {ident:<50} {'?' if price is None else f'${price * 1e6:.2f}'}")
    print("Use one with --detector-provider openrouter --detector-model <id>.")
    return 0


# --- wiring reconnaissance --------------------------------------------------

def wiring_candidates(lay: Layout) -> dict:
    root = lay.root
    out: dict[str, list[str]] = {"instructions": [], "docs_index": [],
                                 "checkpoints": [], "skills": []}
    for name in ("CLAUDE.md", "AGENTS.md", ".claude/CLAUDE.md", "CONTRIBUTING.md"):
        if (root / name).is_file():
            out["instructions"].append(name)
    for name in DOCS_INDEX_CANDIDATES:
        if (root / name).is_file():
            out["docs_index"].append(name)
    for name in out["instructions"]:
        try:
            body = (root / name).read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        hits = sorted({h for h in CHECKPOINT_HINTS if h in body})
        if hits:
            out["checkpoints"].append(f"{name}: mentions {', '.join(hits)}")
    skills_dir = root / lay.skills
    if skills_dir.is_dir():
        out["skills"] = sorted(p.name for p in skills_dir.iterdir() if p.is_dir())
    return out


# --- install ----------------------------------------------------------------

def render(lay: Layout, f: dict, src: str | None = None) -> str:
    text = (ASSETS / (src or f["src"])).read_text(encoding="utf-8")
    if f.get("transform"):
        text = f["transform"](text)
    return retarget(text, lay, constants=f.get("constants"))


def file_state(lay: Layout, f: dict) -> str:
    """What the installer would find at this destination.

    create | data | current | outdated (an earlier shipped version, safe to refresh) |
    customised (anything else: the project's own edit, which the drain makes on purpose).
    """
    dest = lay.root / f["dest"]
    if f.get("planned_bytes", b"") is None or not dest.exists():
        return "create"
    if f["kind"] == "data":
        return "data"
    try:
        found = f["planned_bytes"].decode("utf-8") if "planned_bytes" in f else dest.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "customised"
    rendered = render(lay, f)
    if f.get("part"):
        if content_hash(found) == content_hash(rendered):
            return "current"
        if any(content_hash(found) == content_hash(render(lay, f, old)) for old in f.get("legacy", ())):
            return "outdated"
        return "customised"
    if same_content(found, rendered, f["dest"]):
        return "current"
    pinned = with_constants(found, f.get("constants"))
    if pinned != found and same_content(pinned, rendered, f["dest"]):
        return "outdated"
    if any(same_content(pinned, render(lay, f, old), f["dest"]) for old in f.get("legacy", ())):
        return "outdated"
    return "customised"


def same_content(found: str, shipped: str, dest: str) -> bool:
    """Byte-equal, or for Python equal after formatting: a project formatter is not a project edit."""
    if found == shipped:
        return True
    if not dest.endswith(".py"):
        return False
    fingerprint = code_fingerprint(found)
    return fingerprint is not None and fingerprint == code_fingerprint(shipped)


def code_fingerprint(text: str) -> tuple[str, list[str]] | None:
    """The syntax tree and the comment text: what a formatter such as ruff or black leaves alone.

    Docstrings are compared after cleandoc, since formatters re-indent them and move closing quotes.
    """
    try:
        tree = ast.parse(text)
        comments = [tok.string.lstrip("#").strip()
                    for tok in tokenize.generate_tokens(io.StringIO(text).readline)
                    if tok.type == tokenize.COMMENT]
    except (SyntaxError, ValueError, tokenize.TokenError):
        return None
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                first.value.value = inspect.cleandoc(first.value.value).strip()
    return ast.dump(tree), comments


MERGE_DIR = ".claude/lessons-merge"
INSTALL_VERSION = "1.6.0"
CONFLICT_LABELS = ("<<<<<<< ours", "||||||| base", ">>>>>>> theirs")
GIT_CONFLICT_MARKER = re.compile(r"(?:<{7,}|>{7,}|\|{7,})(?: .*)?")


def content_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def exact_base(lay, file, manifest):
    installed = manifest.get(file["dest"])
    if not isinstance(installed, dict):
        return None
    expected = installed.get("sha256")
    for source in (file["src"], *file.get("legacy", ())):
        candidate = render(lay, file, source)
        if content_hash(candidate) == expected:
            return candidate
    return None


def conflict_block(ours, base, theirs):
    def line_end(text):
        return text + ("\n" if text and not text.endswith("\n") else "")
    opening, middle, closing = CONFLICT_LABELS
    return (opening + "\n" + line_end(ours) + middle + "\n" + line_end(base)
            + "=======\n" + line_end(theirs) + closing + "\n")


def merge_lines(base, ours, theirs):
    newline = "\r\n" if "\r\n" in ours else "\n"
    base, ours, theirs = (text.replace("\r\n", "\n") for text in (base, ours, theirs))
    original = base.splitlines(keepends=True)
    changes = []
    for side, text in enumerate((ours, theirs)):
        other = text.splitlines(keepends=True)
        for tag, start, end, first, last in difflib.SequenceMatcher(None, original, other, autojunk=False).get_opcodes():
            if tag != "equal":
                changes.append((start, end, side, other[first:last]))
    changes.sort(key=lambda edit: edit[:3])
    output = []
    cursor = index = 0
    conflicts = False
    while index < len(changes):
        start, end, _, _ = changes[index]
        group = [changes[index]]
        index += 1
        while index < len(changes) and changes[index][0] <= end:
            edit = changes[index]
            end = max(end, edit[1])
            group.append(edit)
            index += 1
        output.extend(original[cursor:start])
        sides = []
        for side in (0, 1):
            chunk = []
            offset = start
            for first, last, source, replacement in group:
                if side == source:
                    chunk.extend(original[offset:first])
                    chunk.extend(replacement)
                    offset = last
            sides.append("".join(chunk + original[offset:end]))
        old = "".join(original[start:end])
        local, incoming = sides
        if {edit[2] for edit in group} == {0, 1}:
            conflicts = True
            output.append(conflict_block(local, old, incoming))
        else:
            output.append(incoming if group[0][2] else local)
        cursor = end
    return "".join(output + original[cursor:]).replace("\n", newline), conflicts


def read_merge_metadata(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def marker_present(text):
    return any(GIT_CONFLICT_MARKER.fullmatch(line) for line in text.splitlines())


def merge_problem(lay, file, text):
    if marker_present(text):
        return "the proposed file still contains conflict markers"
    part = file.get("part")
    if file["dest"].endswith(".py"):
        try:
            compile(text, file["dest"], "exec")
            tree = ast.parse(text)
        except SyntaxError as exc:
            return f"merged Python does not compile ({exc.msg})"
        names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)}
        if part == "hook" and "build_context" not in names:
            return "the SessionStart hook bypasses the shared archive context"
        if part == "detector":
            exports = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
            if not {"is_capture_command", "capture_receipt"} <= exports:
                return "the detector lacks native capture suppression or receipts"
    commands = {"lessons": {"capture": "--entry"}, "implement-ll": {"pending": None, "publish": "--drain"}}
    required = commands.get(part, {})
    if not required:
        return None
    if "archive_format" not in text:
        return "the skill lacks the archive_format switch"
    found = set()
    for line in text.splitlines():
        match = re.search(r"""python3\s+("[^"]+"|'[^']+'|[^\s`]+)\s+(capture|pending|publish)\b(.*)""", line)
        if not match or match[2] not in required:
            continue
        script, command, rest = match.groups()
        path, = shlex.split(script)
        if (lay.root / path).resolve() != (lay.root / lay.checker).resolve():
            return f"invalid {command} command: {script} is not the installed checker"
        arguments = shlex.split(rest.split("`", 1)[0].split(">", 1)[0])
        flag = required[command]
        if flag and len(arguments) == 1 and arguments[0].startswith(flag + "="):
            arguments = arguments[0].split("=", 1)
        if (flag is None and arguments) or (flag is not None and
                (len(arguments) != 2 or arguments[0] != flag or arguments[1].startswith("-") and arguments[1] != "-")):
            return f"invalid {command} command: {command}{rest}"
        found.add(command)
    missing = required.keys() - found
    if missing:
        return "the skill lacks a runnable " + ", ".join(sorted(missing)) + " command"
    return None


def stage_merge(lay, file, ours, proposed, reason):
    inputs = {"project": content_hash(ours), "incoming": content_hash(render(lay, file)),
              "base": file.get("base_sha256")}
    root = lay.root
    stage = root / MERGE_DIR / file["part"]
    for index in range(1000):
        candidate = stage if not index else stage / f"revision-{index}"
        contained(root, candidate.relative_to(root).as_posix(), "merge staging directory")
        if not os.path.lexists(candidate):
            break
        contained(root, (candidate / "inputs.json").relative_to(root).as_posix(), "merge staging inputs")
        if candidate.is_dir() and read_merge_metadata(candidate / "inputs.json").get("inputs") == inputs:
            break
    else:
        raise LayoutError(f"no unused staging directory for {file['dest']}")
    for name in ("ours", "proposed", "resolved", "inputs.json"):
        contained(root, (candidate / name).relative_to(root).as_posix(), "merge staging file")
    file.update(merge_stage=candidate, merge_inputs=inputs, merge_note=reason,
                ours=ours, proposed=proposed)


def saved_resolutions(lay, file):
    root = lay.root / MERGE_DIR / file["part"]
    contained(lay.root, root.relative_to(lay.root).as_posix(), "merge staging directory")
    saved = {}
    for stage in (root, *sorted(root.glob("revision-*"))):
        resolved = stage / "resolved"
        receipt = stage / "applied.json"
        for path in (resolved, receipt):
            contained(lay.root, path.relative_to(lay.root).as_posix(), "merge resolution")
        content = existing_bytes(resolved)
        if content is not None:
            digest = hashlib.sha256(content).hexdigest()
            if read_merge_metadata(receipt).get("sha256") != digest:
                saved[resolved] = digest
    return saved


def plan_merge(lay, file, manifest, resolve):
    rel = file["dest"]
    try:
        ours = file.get("planned_bytes")
        if ours is None:
            raise OSError("the live file could not be read")
        ours = ours.decode("utf-8")
        theirs = render(lay, file)
        base = exact_base(lay, file, manifest)
        file["base_sha256"] = content_hash(base) if base is not None else None
        stage_merge(lay, file, ours, theirs, "unknown base (no exact shipped content hash)")
        stage = file["merge_stage"]
        saved = file.get("saved_resolutions", {})
        resolved_path = stage / "resolved"
        if resolved_path in saved:
            data = resolved_path.read_bytes()
            if hashlib.sha256(data).hexdigest() != saved[resolved_path]:
                raise OSError("the saved resolution changed during planning")
            resolved = data.decode("utf-8")
            problem = merge_problem(lay, file, resolved)
            if not problem:
                file["reviewed"] = True
                return set_merged(file, resolved, ours, theirs)
            file["merge_note"] = problem
            return "conflict"
        if saved:
            old = next(iter(saved)).relative_to(lay.root)
            file["merge_note"] = f"inputs changed for the saved resolution at {old}; review it again"
            return "conflict"
        if stage.is_dir():
            saved = read_merge_metadata(stage / "inputs.json")
            file["merge_note"] = saved.get("reason", file["merge_note"])
            return "conflict"
        if base is not None:
            text, conflict = merge_lines(base, ours, theirs)
            problem = merge_problem(lay, file, text) if not conflict else "overlapping or adjacent edits"
            if not problem:
                return "merged-current" if text == ours else set_merged(file, text, ours, theirs)
            file.update(proposed=text, merge_note=problem)
        return "conflict"
    except (OSError, ValueError, LayoutError) as exc:
        file["merge_note"] = f"merge needs review ({exc})"
        return "blocked"


def set_merged(file, text, ours, theirs):
    file.update(merged_text=text, merge_inputs={"project": content_hash(ours), "incoming": content_hash(theirs)})
    return "merged"


def install_manifest(lay, files, states, prior):
    result = dict(prior)
    for file in files:
        dest = file["dest"]
        if file.get("kind") == "code" and states[dest] in ("create", "outdated", "current", "merged", "merged-current"):
            result[dest] = {"sha256": content_hash(render(lay, file)), "version": INSTALL_VERSION}
    return result


def plan_states(lay: Layout, files: list[dict], superseded_by: str | None,
                *, manifest=None, merge=False, resolve=False) -> dict[str, str]:
    for file in files:
        try:
            file["planned_bytes"] = (lay.root / file["dest"]).read_bytes()
        except FileNotFoundError:
            file["planned_bytes"] = None
        except OSError:
            pass
    states = {f["dest"]: file_state(lay, f) for f in files if not f.get("suite")}
    if superseded_by:
        states[lay.hook] = "superseded"
    if merge:
        for f in files:
            if not f.get("part"):
                continue
            if resolve:
                try:
                    f["saved_resolutions"] = saved_resolutions(lay, f)
                except (OSError, LayoutError) as exc:
                    f["merge_note"] = f"cannot read the saved resolution ({exc})"
                    states[f["dest"]] = "blocked"
                    continue
            if states.get(f["dest"]) == "customised" or f.get("saved_resolutions"):
                states[f["dest"]] = plan_merge(lay, f, manifest or {}, resolve)
    if states[lay.reader] in ("customised", "conflict", "blocked"):
        for path in (lay.checker, lay.hook):
            if states[path] not in ("customised", "superseded", "conflict", "blocked"):
                states[path] = "dependency-held"

    owned = sorted(f["part"] for f in files if f.get("part")
                   and states[f["dest"]] in ("customised", "superseded", "conflict", "dependency-held"))
    needed = not {"checker", "hook"} <= set(owned)
    for f in files:
        if f.get("suite"):
            if "PROJECT_OWNED" in f.get("constants", {}):
                f["constants"]["PROJECT_OWNED"] = " ".join(owned)
            states[f["dest"]] = file_state(lay, f) if needed else "not needed"
    if resolve and any(f.get("reviewed") for f in files):
        return states
    return hold_coupled(files, states)


def hold_coupled(files: list[dict], states: dict[str, str]) -> dict[str, str]:
    """Keep earlier shipped assets when a project-owned suite may copy them in isolation."""
    held = dict(states)
    for f in files:
        partner = f.get("couples")
        if states[f["dest"]] in ("outdated", "merged", "merged-current") and partner and states.get(partner) == "customised":
            held[f["dest"]] = "held"
    return held


def install(lay: Layout, files: list[dict], upgrade: bool, journal: Journal,
            states: dict[str, str]) -> list[str]:
    """Write what is missing, and with --upgrade what is stale. Rendering finishes before the first write."""
    todo = [(f, f["merged_text"] if states[f["dest"]] == "merged" else render(lay, f))
            for f in files if states[f["dest"]] == "create" or
            (upgrade and states[f["dest"]] in ("outdated", "merged"))]
    written = []
    for f, text in todo:
        dest = lay.root / f["dest"]
        existed = dest.exists()
        journal.write(dest, text, mode=0o755 if not existed and f["src"].endswith(".py") else None,
                      create_only=not existed, expected=f.get("planned_bytes"))
        written.append(f["dest"] + (" (previous version kept as .bak)" if existed else ""))
    return written


def write_stages(lay, files):
    journal = Journal()
    try:
        for file in files:
            stage = file["merge_stage"]
            if stage.exists():
                continue
            journal.write(stage / "ours", file["ours"], mode=0o600, create_only=True)
            journal.write(stage / "proposed", file["proposed"], mode=0o600, create_only=True)
            journal.write(stage / "inputs.json",
                          json.dumps({"inputs": file["merge_inputs"], "reason": file["merge_note"]}) + "\n",
                          mode=0o600, create_only=True)
    except OSError:
        journal.rollback()
        raise
    ensure_local_exclude(lay.root, MERGE_DIR)


def print_stage(lay, file):
    stage = file["merge_stage"].relative_to(lay.root)
    test = shlex.quote(f"{lay.tests}/test_lessons_loop.py")
    print(f"  {file['dest']}: {file['merge_note']}.")
    print(f"  Reconcile {stage}/ours and {stage}/proposed. Save the reviewed file as {stage}/resolved.")
    print(f"  Run --upgrade --resolve-merge. It checks compatibility with python3 {test}.")
    print(f"  To take the shipped version as it is, move {file['dest']} aside and re-run --upgrade; "
          "your copy stays in the staging directory.")


def print_capped(text: str, rerun: str) -> None:
    lines = text.rstrip().splitlines()
    print("\n".join(lines[:REPORT_LINES]))
    if len(lines) > REPORT_LINES:
        print(f"… {len(lines) - REPORT_LINES} more line(s); for all of them run: {rerun}")


def verification_env(lay):
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(lay.root),
           "PYTHONDONTWRITEBYTECODE": "1", "LESSONS_LOOP_VERIFY": "1"}
    for key in ("LESSONS_ARCHIVE", "LESSONS_QUEUE"):
        env.pop(key, None)
    return env


def verify(lay: Layout, states: dict[str, str], *, superseded_by: str | None,
           ledger_created: bool, native=False, suite_verified=False, probe_hooks=False) -> list[str]:
    """Run the machinery and show what it prints. A hook is code, not a claim.

    Returns:
        Why the machinery failed, one line per cause; empty when it passed.
    """
    root = lay.root
    env = verification_env(lay)
    causes = []

    if states[lay.checker] in ("customised", "conflict", "dependency-held"):
        print(f"\n--- the checker, against the seeded-defect fixture: skipped — {lay.checker} is this "
              "project's own version, and the fixture tests the shipped one ---")
    else:
        print("\n--- the checker, against the seeded-defect fixture "
              "(must exit 1 and print a chain) ---")
        proc = subprocess.run(
            [sys.executable, str(root / lay.checker)],
            env={**env, "LESSONS_ARCHIVE": str(root / lay.tests / "fixture-broken.md")},
            capture_output=True, text=True)
        print_capped(proc.stdout or proc.stderr, f"python3 {lay.checker}")
        print(f"[exit {proc.returncode}]")
        if proc.returncode != 1:
            print("!! the checker did not fire on a deliberately broken archive")
            causes.append(f"{lay.checker} exited {proc.returncode} on the seeded-defect fixture, not 1")

    print("\n--- the checker, against this project's real archive ---")
    proc = subprocess.run([sys.executable, str(root / lay.checker)], cwd=root,
                          env=env, capture_output=True, text=True)
    print_capped(proc.stdout or proc.stderr, f"python3 {lay.checker}")
    print(f"[exit {proc.returncode}]" + (" — findings in this project's archive are the next drain's work, "
                                         "not an install failure" if proc.returncode == 1 else ""))

    if (native or states[lay.checker] not in ("customised", "conflict", "dependency-held")) and proc.returncode not in (0, 1):
        causes.append(f"{lay.checker} exited {proc.returncode} on the active {'native ' if native else ''}archive")

    if superseded_by:
        print(f"\n--- the SessionStart hook: {superseded_by} is this project's own and already injects "
              "the ledger; not run here ---")
    elif probe_hooks:
        print("\n--- the SessionStart hook, triggered (this is what lands in every session) ---")
        commands = [command for rel in (".claude/settings.json", LOCAL_SETTINGS)
                    for command in start_commands(read_hook_settings(lay, rel)) if canonical_hook(lay, command)]
        if not commands and native:
            causes.append("the installed hook is not registered for SessionStart")
        for command in commands or ([] if native else [hook_command(lay)]):
            try:
                proc = run_start_hook(lay, command)
                if proc.returncode:
                    causes.append(f"{lay.hook} exited {proc.returncode}; a SessionStart hook must always exit 0")
                    continue
                context = hook_context(proc.stdout)
                print(context or "(no SessionStart context)")
                if native and not ledger_created:
                    reader = load_archive_reader()
                    ledger = reader.read_native(reader.native_path(root / lay.archive))
                    live = reader.live_rules(ledger.entries())
                    missing = [entry.id for entry in live if not re.search(rf"\b{re.escape(entry.id)}\b", context)]
                    if missing:
                        causes.append(f"registered SessionStart omitted native rules: {', '.join(missing)}")
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                causes.append(f"registered SessionStart command returned invalid context: {exc}")

    if not suite_verified:
        causes.extend(verify_suite(lay, states))
    return causes


def verify_suite(lay, states):
    root, env = lay.root, verification_env(lay)
    suite = f"{lay.tests}/test_lessons_loop.py"
    causes = []
    if states[suite] == "not needed":
        print("\n--- the loop's own test suite: not installed — the checker and the SessionStart hook "
              "it tests are both this project's own ---")
        return causes
    print("\n--- the loop's own test suite ---")
    proc = subprocess.run([sys.executable, str(root / suite)],
                          env=env, capture_output=True, text=True)
    tail = proc.stdout.rstrip().splitlines()
    print("\n".join(tail[-3:]) if tail else proc.stderr.rstrip())
    if proc.returncode != 0:
        failed = [line.strip()[len("FAIL"):].strip().split("  ")[0]
                  for line in tail if line.strip().startswith("FAIL ")]
        print("\n".join(f"  FAIL {name}" for name in failed))
        if failed:
            causes.append(f"{suite} failed {len(failed)} check(s): {'; '.join(failed)}")
        else:
            crash = (proc.stderr.strip().splitlines() or [f"exit {proc.returncode}"])[-1]
            causes.append(f"{suite} crashed before reporting: {crash}")
    return causes


def load_archive_reader():
    spec = importlib.util.spec_from_file_location("lessons_archive", ASSETS / "scripts" / "lessons_archive.py")
    module = importlib.util.module_from_spec(spec)
    exec(compile(Path(spec.origin).read_bytes(), spec.origin, "exec"), module.__dict__)
    return module


def ledger_override(lay):
    names = ("LESSONS_ARCHIVE", "LESSONS_QUEUE")
    for rel in (".claude/settings.json", LOCAL_SETTINGS):
        try:
            settings = json.loads((lay.root / rel).read_text(encoding="utf-8"))
            check_hooks_shape(settings)
        except (OSError, ValueError):
            continue
        env = settings.get("env")
        for name in names:
            if isinstance(env, dict) and name in env:
                return f"{rel} env.{name}"
            for command in start_commands(settings):
                if canonical_hook(lay, command) and name in command:
                    return f"{rel} SessionStart command ({name})"
    return None


def verify_queue_layout(text, reader):
    _, entries = reader.parse_native_queue(text)
    visible = Counter(entry.incident["title"] for entry in entries)
    missing = Counter(reader.legacy_queue_titles(text)) - visible
    example = "Example — a documented check that was prose, not code"
    if missing[example] == 1 and "<!-- Delete the example entry above once you have written a real one. -->" in text:
        del missing[example]
    if missing:
        raise reader.ArchiveError("native queue would hide existing pending titles; reconcile the open sections")


def migration_preflight(lay, files, states, blocker, reader):
    source = lay.root / lay.archive
    baseline = reader.native_path(source)
    if blocker:
        print(f"Native migration held in legacy mode by {blocker}.")
        return None
    consumers = [f["dest"] for f in files if f.get("part")
                 and states[f["dest"]] in ("customised", "held", "superseded", "conflict", "blocked", "dependency-held")]
    if consumers:
        print("Native migration held in legacy mode by " + ", ".join(consumers) + ".")
        return None
    try:
        contained(lay.root, str(baseline.relative_to(lay.root)), "native archive")
        files_by_dest = {f["dest"]: f for f in files}
        original = (render(lay, files_by_dest[lay.archive]).encode("utf-8")
                    if states[lay.archive] == "create" else source.read_bytes())
        queue = (render(lay, files_by_dest[lay.queue]) if states[lay.queue] == "create"
                 else reader.read_queue(lay.root / lay.queue))
        verify_queue_layout(queue, reader)
        ledger = reader.migrate_table(original)
        diagnostics = list(ledger.diagnostics())
        for message in diagnostics[:REPORT_LINES]:
            print(f"  MIGRATION    {message}")
        if len(diagnostics) > REPORT_LINES:
            print(f"  … {len(diagnostics) - REPORT_LINES} more migration diagnostic(s)")
        create = not os.path.lexists(baseline)
        if not create and (baseline.is_symlink() or baseline.read_bytes() != ledger.data):
            if not baseline.is_symlink():
                try:
                    prior = reader.read_native(baseline)
                    if any(drain["provenance"] == "native" for drain in prior.drains):
                        print(f"Native migration held in legacy mode. {baseline.relative_to(lay.root)} "
                              "contains published drains. Reconcile the archive and queue before retrying.")
                        return None
                except reader.ArchiveError:
                    pass
            print(f"Native migration held in legacy mode. {baseline.relative_to(lay.root)} "
                  "differs from the baseline for the current Markdown archive. "
                  "Review and move the staged file aside before retrying.")
            return None
    except (LayoutError, OSError, ValueError, RecursionError) as exc:
        print(f"Native migration held in legacy mode. {exc}")
        return None
    print(f"Native cutover ready with {len(ledger.drains)} migrated drain(s) and "
          f"{len(ledger.entries())} decision(s) at {baseline.relative_to(lay.root)}.")
    return baseline, ledger.data, original, create


def verify_baseline(lay):
    proc = subprocess.run(
        [sys.executable, str(lay.root / lay.checker), "check", "--structure-only"],
        cwd=lay.root, env=verification_env(lay), capture_output=True, text=True,
    )
    if proc.returncode:
        details = (proc.stderr or proc.stdout).strip()
        return [f"python3 {lay.checker} check --structure-only failed (exit {proc.returncode}): {details}"]
    return []


def verify_detector(lay):
    script = """
import runpy
import sys
m = runpy.run_path(sys.argv[1])
receipt = 'LESSONS_CAPTURE_V1 q-' + '0' * 32 + ' "Probe"'
for command in ('python3 lessons_graph.py --entry - capture', 'python3 -m lessons_graph capture --entry -'):
    payload = {'tool_name': 'Bash', 'tool_input': {'command': command}, 'tool_response': receipt, 'error': 'probe failed'}
    assert m['is_capture_command'](payload)
    assert m['capture_receipt'](payload) == ('q-' + '0' * 32, 'Probe')
    assert m['normalize']('PostToolUse', payload) is None
    assert m['normalize']('PostToolUseFailure', payload) is None
"""
    proc = subprocess.run([sys.executable, "-I", "-c", script, str(lay.root / lay.detector)],
                          cwd=lay.root, env=verification_env(lay), capture_output=True, text=True, timeout=10)
    if proc.returncode:
        detail = (proc.stderr.strip().splitlines() or [f"exit {proc.returncode}"])[-1]
        return [f"offline native capture check for {lay.detector} failed: {detail}"]
    if "lessons_runtime" in (lay.root / lay.detector).read_text(encoding="utf-8", errors="replace"):
        paired = subprocess.run([sys.executable, "-I", str(lay.root / lay.detector), "--check"], cwd=lay.root,
                                env=verification_env(lay), capture_output=True, text=True, timeout=10)
        if paired.returncode or paired.stdout.strip() != "ok":
            return [f"{lay.detector} cannot load its runtime module {lay.detector_runtime} "
                    f"or provider module {lay.detector_providers}"]
    return []


def copied_command(lay, preview, command):
    return command.replace(str(lay.root) + "/", str(preview.root) + "/")


@contextmanager
def verification_copy(lay, excluded=()):
    settings_paths = (".claude/settings.json", LOCAL_SETTINGS)
    excluded = set(excluded) | set(settings_paths) | {MERGE_DIR}
    for path in excluded:
        if any((lay.root / parent).is_symlink() for parent in Path(path).parents):
            raise OSError(f"cannot isolate a linked directory for compatibility checks: {path}")

    git = lay.root / ".git"
    git_pointer = git.is_symlink() or git.is_file()
    if git_pointer:
        excluded.add(".git")

    def ignore(parent, names):
        path = Path(parent)
        relative = path.relative_to(lay.root)
        ignored = {name for name in names if name == "__pycache__" or (relative / name).as_posix() in excluded}
        for name in set(names) - ignored:
            try:
                mode = (path / name).lstat().st_mode
            except FileNotFoundError:
                ignored.add(name)
                continue
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                ignored.add(name)
        return ignored

    with tempfile.TemporaryDirectory(prefix="lessons-verify-") as directory:
        preview = copy(lay)
        preview.root = Path(directory).resolve() / "project"
        shutil.copytree(lay.root, preview.root, symlinks=True, ignore=ignore)
        if git_pointer:
            # Preserve the worktree marker without pointing Git at the live worktree's index.
            (preview.root / ".git").touch()
        for rel in settings_paths:
            settings = read_hook_settings(lay, rel)
            if not settings:
                continue
            for group in settings.get("hooks", {}).get("SessionStart", ()):
                for hook in group.get("hooks", ()):
                    if isinstance(hook.get("command"), str):
                        hook["command"] = copied_command(lay, preview, hook["command"])
            dest = preview.root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(settings), encoding="utf-8")
        yield preview


def verify_cutover(lay, files, states, staging, reader, *, probe_hooks):
    baseline, data, _, _ = staging
    relative_baseline = baseline.relative_to(lay.root)
    excluded = {file["dest"] for file in files} | {reader.FORMAT_REL, relative_baseline.as_posix()}
    with verification_copy(lay, excluded) as preview:
        for file in files:
            path = lay.root / file["dest"]
            if not path.is_file():
                continue
            dest = preview.root / file["dest"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(path.read_bytes())
        (preview.root / reader.FORMAT_REL).write_text('{"archive_format": "native"}\n', encoding="utf-8")
        (preview.root / relative_baseline).write_bytes(data)
        causes = verify_baseline(preview)
        if not causes:
            causes = verify(preview, states, superseded_by=None, ledger_created=False, native=True,
                            suite_verified=True, probe_hooks=probe_hooks)
        if not causes and (preview.root / lay.detector).is_file():
            causes = verify_detector(preview)
        if not causes:
            suite = next(file for file in files if file["src"] == "tests/test_lessons_loop.py")
            if states[suite["dest"]] == "customised":
                causes = verify_suite(preview, states)
                (preview.root / suite["dest"]).write_text(render(preview, suite), encoding="utf-8")
            if not causes:
                causes = verify_suite(preview, states)
        return causes


# --- main -------------------------------------------------------------------

def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--seed", action="store_true",
                      help="install a native archive and an empty queue")
    mode.add_argument("--seed-from-session", action="store_true",
                      help="install with an empty queue, to be populated from the transcript")
    mode.add_argument("--upgrade", action="store_true",
                      help="refresh generated assets and activate JSONL for compatible installations")
    p.add_argument("--detector-provider", "--jev-provider", dest="detector_provider", choices=("off", *JEV_PROVIDERS),
                   help="enable lesson detection through this decision-model provider, or `off` to "
                        "stop sending at once in every runtime; omitted = leave as is (a fresh install is off)")
    p.add_argument("--detector-model", help="the provider's model id (default: the provider's own default)")
    p.add_argument("--include-reply", action=argparse.BooleanOptionalAction, default=None,
                   help="send a 240-character, code-free excerpt of each assistant reply as context (default: off)")
    p.add_argument("--probe", action="store_true",
                   help="after enabling a provider, make one paid connectivity call with a credential the enabled "
                        "runtimes can see (default: setup makes no network call)")
    p.add_argument("--runtimes", help="where this project runs detection: all, or a list of claude,codex,antigravity")
    p.add_argument("--claude-local-hooks", action="store_true",
                   help="register the Claude Code hooks in .claude/settings.local.json even when the plugin's hooks "
                        "are active (standalone clones without the plugin get this automatically)")
    p.add_argument("--no-user-hooks", action="store_true",
                   help="leave ~/.codex/hooks.json and ~/.gemini/config/hooks.json alone")
    p.add_argument("--user-hooks", action="store_true",
                   help="register the Codex and Antigravity dispatcher even when no provider is enabled in this run")
    p.add_argument("--user-skills", action=argparse.BooleanOptionalAction, default=None,
                   help="install the lessons-loop skill for Codex and Antigravity (default: for each of them that is installed)")
    p.add_argument("--uninstall-user-hooks", action="store_true",
                   help="remove the dispatcher registrations, the user skills and the dispatcher file; nothing else")
    p.add_argument("--list-models", action="store_true",
                   help="print OpenRouter's decision models with their prices (reads its public catalog)")
    p.add_argument("--resolve-merge", action="store_true", help="use reviewed staged merge resolutions")
    p.add_argument("--dry-run", action="store_true",
                   help="print what would be created and where it would wire in")
    p.add_argument("--root", default=".", help="the host project (default: cwd)")
    p.add_argument("--docs-dir", help="override the detected docs directory")
    p.add_argument("--scripts-dir", help="override the detected scripts directory")
    p.add_argument("--tests-dir", help="override the detected tests directory")
    args = p.parse_args(argv)

    if args.list_models:
        return list_models()
    if args.uninstall_user_hooks:
        lines, code = uninstall_user_side(UserDirs(), dry_run=args.dry_run)
        print("\n".join(lines))
        return code
    if args.resolve_merge and not args.upgrade:
        p.error("--resolve-merge requires --upgrade")
    if args.no_user_hooks and args.user_hooks:
        p.error("--no-user-hooks and --user-hooks contradict each other")
    try:
        parse_runtimes(args.runtimes)
    except ValueError as exc:
        p.error(str(exc))
    if not (args.seed or args.seed_from_session or args.upgrade or args.dry_run):
        p.error("pick one of --seed, --seed-from-session, --upgrade, or --dry-run")

    reader = load_archive_reader()
    changes_consent = not args.dry_run and (args.upgrade or args.detector_provider is not None or args.user_hooks
                                            or args.user_skills is not False)
    try:
        with reader.project_lock(Path(args.root).resolve(), exclusive=not args.dry_run), \
                (install_lock() if changes_consent else nullcontext(True)) as locked:
            if not locked:
                print("error: another install is changing the consent record or the user-wide hooks; try again",
                      file=sys.stderr)
                return 1
            return install_project(args, reader)
    except (OSError, reader.ArchiveError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def revoke(lay: Layout, new_cfg: dict | None, existing_raw, verdict: str, merged: dict) -> int:
    """Stop all sending now, before and whatever else this run does: `off` goes into the consent record, and a
    pre-1.6 detector registered in the personal settings (which ignores that record) is unregistered. A run that
    stages merge conflicts or refuses a file has still done this."""
    try:
        if new_cfg is not None:
            path = write_config(Journal(), lay.root, new_cfg, existing_raw)
            print(f"{path} (detector config: provider off)")
    except OSError as exc:
        print(f"error: could not record `off` ({exc}); nothing was changed", file=sys.stderr)
        return 1
    if verdict.startswith(("UNPARSEABLE", "REFUSED")):
        print(f"!! {LOCAL_SETTINGS} {verdict}: a detector registered there keeps running until you remove it.")
    elif verdict not in ("already registered", "not registered"):
        journal = Journal()
        try:
            write_settings(lay.root / LOCAL_SETTINGS, merged, journal, private=True,
                           expected=existing_bytes(lay.root / LOCAL_SETTINGS))
            print(f"{LOCAL_SETTINGS} ({verdict})")
        except OSError as exc:
            journal.rollback()
            print(f"!! {LOCAL_SETTINGS} could not be rewritten ({exc}): a detector registered there keeps running "
                  "until you remove it.")
    dirs = UserDirs()
    left = [row for row in load_detector().find_duplicates(lay.root, codex_home=dirs.codex, gemini_dir=dirs.gemini,
                                                           claude_dir=claude_dir()) if "lesson_detect.py" in row["what"]]
    if not left:
        print("DETECTION OFF — nothing is sent from any runtime from now on.")
        return 0
    print("DETECTION OFF in the loop's config, but NOT everywhere: the route(s) below belong to a detector from before "
          "1.6, which never reads that config, and they KEEP SENDING until you remove them.")
    for row in left:
        print(f"!! STILL SENDING — still registered: {row['what']} in {row['where']}. Remove it: {row['step']}")
    return 0


def install_project(args, reader):
    try:
        lay = detect_layout(args)
    except LayoutError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not lay.root.is_dir():
        print(f"error: {lay.root} is not a directory", file=sys.stderr)
        return 1

    explicit = args.detector_provider
    try:
        existing_raw = existing_bytes(config_path(lay.root))
    except OSError as exc:
        print(f"error: the detector config cannot be read ({exc})", file=sys.stderr)
        return 1
    existing_cfg = read_config(lay.root)
    cfg_provider = (existing_cfg or {}).get("provider")
    legacy_state, legacy_provider = jev_state(lay)
    legacy_note = ""
    if legacy_state == "enabled":
        personal, why = personal_local_settings(lay)
        if not personal:
            legacy_note = (f"{LOCAL_SETTINGS} registers the detector but is {why}, so it is not read as your consent: "
                           "nothing is migrated from it. Choose a provider with --detector-provider.")
            legacy_state, legacy_provider = "off", None
    refreshing = args.upgrade or args.dry_run
    from_legacy = bool(not explicit and refreshing and cfg_provider not in (*JEV_PROVIDERS, "off")
                       and legacy_state == "enabled")
    effective = explicit or (cfg_provider if refreshing and cfg_provider in (*JEV_PROVIDERS, "off") else None) or (
        legacy_provider if from_legacy else None)
    if not explicit and effective and jev_registration_blocker(lay):
        effective = None
        from_legacy = False
    dirs, plugin = UserDirs(), claude_plugin(lay.root)
    mode = claude_mode(args, plugin)
    include_reply = args.include_reply if args.include_reply is not None else bool((existing_cfg or {}).get("include_reply"))
    runtimes_on = resolve_runtimes(args, existing_cfg, from_legacy)
    claude_local = mode == "local" and runtimes_on["claude"]
    local_provider = (effective if claude_local else "off") if effective in JEV_PROVIDERS else effective
    jev_verdict, jev_merged = jev_settings_action(lay, local_provider, include_reply) if local_provider else ("", {})
    local_blocked = effective in JEV_PROVIDERS and claude_local and jev_verdict.startswith(("UNPARSEABLE", "REFUSED"))
    if local_blocked:
        runtimes_on["claude"] = False
    if effective in JEV_PROVIDERS and not any(runtimes_on.values()):
        effective = None
    new_cfg = planned_config(args, effective, existing_cfg, runtimes_on)
    pending_jev_settings = (jev_merged if local_provider and not jev_verdict.startswith(("UNPARSEABLE", "REFUSED"))
                            else None)
    jev_blocker = jev_registration_blocker(lay, pending_jev_settings)
    wants_jev = effective in JEV_PROVIDERS or ((args.upgrade or args.dry_run) and (lay.root / lay.detector).exists())
    automatic = effective in JEV_PROVIDERS
    do_user_hooks = not args.no_user_hooks and (args.user_hooks or automatic) and not args.dry_run
    do_user_skills = (args.user_skills if args.user_skills is not None else True) and not args.dry_run
    user_targets = [n for n in RUNTIME_NAMES[1:] if tool_available(n, dirs) and runtimes_on[n]]
    skill_targets = [n for n in RUNTIME_NAMES[1:] if tool_available(n, dirs)]
    ctx = {"dirs": dirs, "plugin": plugin, "mode": mode, "effective": effective, "runtimes_on": runtimes_on,
           "local_registered": jev_state(lay)[1] or "", "user_hooks": not args.no_user_hooks and (args.user_hooks or automatic),
           "no_user_hooks": args.no_user_hooks, "claude_blocked": jev_verdict if local_blocked else ""}
    if explicit == "off" and not args.dry_run:
        if revoke(lay, new_cfg, existing_raw, jev_verdict, jev_merged) != 0:
            return 1
        existing_raw, existing_cfg, new_cfg = existing_bytes(config_path(lay.root)), read_config(lay.root), None
        jev_verdict, jev_merged = jev_settings_action(lay, "off", include_reply)
        jev_blocker = jev_registration_blocker(lay, jev_merged if not jev_verdict.startswith(("UNPARSEABLE", "REFUSED")) else None)
    files = planned_files(lay, empty_queue=True, with_jev=wants_jev)
    try:
        for f in files:
            contained(lay.root, f["dest"], "destination")
    except LayoutError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    present = [f for f in files if (lay.root / f["dest"]).exists()]
    installed_already = any(f["kind"] == "code" for f in present)

    format_path = lay.root / reader.FORMAT_REL
    try:
        expected = {path: existing_bytes(lay.root / path)
                    for path in (reader.FORMAT_REL, ".claude/settings.json", LOCAL_SETTINGS)}
    except OSError as exc:
        print(f"Cannot read the installed settings: {exc}")
        return 1
    config = read_merge_metadata(format_path)
    manifest = config.get("components")
    manifest = manifest if isinstance(manifest, dict) else {}
    alternate = (project_lessons_hook(lay, probe=not args.dry_run)
                 if args.upgrade or args.dry_run else None)
    superseded_by = alternate if not args.dry_run and not registered(lay) else None
    states = plan_states(lay, files, superseded_by, merge=args.upgrade or args.dry_run,
                         resolve=args.resolve_merge, manifest=manifest)
    conflicts = [f for f in files if states[f["dest"]] == "conflict"]
    blocked = [f for f in files if states[f["dest"]] == "blocked"]
    outdated = [d for d, st in states.items() if st == "outdated"]
    customised = [d for d, st in states.items() if st == "customised"]
    held = {f["dest"]: f["couples"] for f in files if states[f["dest"]] == "held"}
    print(f"project root : {lay.root}")
    print(f"layout       : docs={lay.docs}/  scripts={lay.scripts}/  "
          f"hooks={lay.hooks}/  skills={lay.skills}/  tests={lay.tests}/"
          + ("   (read from the installed hook)" if lay.recovered else "")
          + (f"   (ledger found in {lay.docs}/)" if lay.located else ""))
    if installed_already:
        print(f"\nEXISTING LOOP DETECTED — {len(outdated)} generated file(s) are an older shipped version, "
              f"{len(customised) + len(conflicts) + len(blocked)} carry your own edits.")
        print("  The queue and the archive are data and are never touched; this is an upgrade, not a seed.")
    print()

    # --- the plan -----------------------------------------------------------
    print("PLAN")
    for f in files:
        state = states[f["dest"]]
        if state == "create":
            verdict = "create"
        elif state == "data":
            verdict = "PRESERVE (data — never overwritten)"
        elif state == "current":
            verdict = "up to date"
        elif state == "customised":
            verdict = "KEEP (edited in this project)"
        elif state == "merged":
            verdict = "merge cleanly (.bak kept)"
        elif state == "merged-current":
            verdict = "verified merge up to date"
        elif state == "conflict":
            verdict = "stage merge conflict"
        elif state == "blocked":
            verdict = "HOLD (merge staging unavailable)"
        elif state == "dependency-held":
            verdict = "HOLD (project owns archive helper)"
        elif state == "held":
            verdict = "HELD (its partner carries your edits)"
        elif state == "superseded":
            verdict = "SKIP (project has its own hook)"
        elif state == "not needed":
            verdict = "SKIP (nothing of ours to test)"
        elif args.upgrade:
            verdict = "upgrade (.bak kept)"
        else:
            verdict = "older version — needs --upgrade"
        print(f"  {verdict:34} {f['dest']}")
        print(f"  {'':34} └─ " + (f"{superseded_by} already injects the ledger; no second hook is added"
                                       if state == "superseded" and not args.dry_run else f["role"]))
        if state in ("customised", "blocked") and f.get("merge_note"):
            print(f"  {f['dest']}: {f['merge_note']}.")
        if state == "conflict":
            print_stage(lay, f)
    verdict, merged = settings_action(lay, superseded_by)
    print(f"  {verdict:34} {lay.hooks.rsplit('/', 1)[0]}/settings.json")
    print(f"  {'':34} └─ " + (f"SessionStart mentions the lessons ledger in {superseded_by}" if superseded_by and args.dry_run
                               else f"SessionStart already runs {superseded_by}" if superseded_by
                               else hook_command(lay)))
    also = alternate if not args.dry_run and verdict == "already registered" else None
    if args.dry_run and alternate:
        print(f"  {alternate} mentions the lessons ledger. Upgrade will check whether it injects rules "
              "before choosing the archive format.")
    elif also:
        print(f"  !! {also} also injects the ledger at SessionStart, beside {lay.hook} — unregister one of them")
    staging = None
    archive_format = "legacy"
    try:
        contained(lay.root, reader.FORMAT_REL, "archive format settings")
        archive_format = reader.archive_format(lay.root)
        print(f"Active archive format: {archive_format}.")
        record_format = not os.path.lexists(format_path)
        if archive_format == "legacy" and (args.upgrade or args.dry_run or not installed_already):
            blocker = jev_blocker or ledger_override(lay) or superseded_by or also
            if verdict.startswith("UNPARSEABLE"):
                blocker = ".claude/settings.json"
            staging = migration_preflight(lay, files, states, blocker, reader)
    except (LayoutError, reader.ArchiveError) as exc:
        print(f"Archive format settings need repair. {exc}")
        record_format = False
    if local_provider:
        print(f"  {jev_verdict:34} {LOCAL_SETTINGS}")
        print(f"  {'':34} └─ " + (jev_command(lay, local_provider) if local_provider != "off" else
                                 "no detector hooks registered here" + (
                                     "; the plugin's hooks run it" if mode == "plugin" and effective != "off" else "")))
    if legacy_note:
        print(f"  note: {legacy_note}")
    if from_legacy and effective:
        print(f"  migrating   : your consent in {LOCAL_SETTINGS} (provider {effective}) moves to the detector config "
              "(outside the repository), for Claude Code only; --runtimes claude,codex,antigravity extends it.")
    if effective or new_cfg is not None:
        print(f"  {('update' if existing_cfg else 'create') if new_cfg is not None else 'already set':34} "
              "detector config (outside the repository)")
        shown = new_cfg or existing_cfg or {}
        print(f"  {'':34} └─ " + (f"provider {effective}" if effective else "no provider: nothing is sent")
              + (f", model {shown['model']}" if shown.get("model") and effective else "")
              + ", runs in " + (", ".join(n for n in RUNTIME_NAMES if runtimes_on[n]) or "no runtime")
              + (", replies sent" if shown.get("include_reply") else ""))
    elif args.detector_model or args.include_reply is not None or args.runtimes:
        print("  note: --detector-model, --include-reply and --runtimes apply once a provider is chosen "
              "(--detector-provider); nothing was recorded.")

    # --- upgrade gate -------------------------------------------------------
    if installed_already and not args.upgrade and not args.dry_run:
        print("\nSTOP — an installation is already here.")
        for f in present:
            print(f"  found: {f['dest']}")
        print("\nNothing was written. Re-run with --upgrade to refresh the machinery")
        print("(hook, checker, skills, tests — each backed up to .bak first).")
        print("The queue and the archive are preserved either way: a half-migrated")
        print("loop that silently drops the archive is the worst outcome here.")
        if not explicit:
            report_jev_state(lay)
        return 2

    if args.dry_run:
        if explicit:
            report_jev(lay, explicit, jev_verdict, dry_run=True, mode=mode, runtimes=runtimes_on, probe=args.probe)
        elif installed_already:
            report_jev_state(lay)
        else:
            report_proposals(lay)
        print_runtime_rows(runtime_rows(lay, ctx), "RUNTIMES (current -> proposed)")
        report_customised(customised, held)
        report_wiring(lay)
        print("\n--dry-run: nothing was written.")
        if installed_already:
            print("Upgrade: --upgrade [--detector-provider " + "|".join(("off", *JEV_PROVIDERS)) + "]")
        return 0

    if conflicts or blocked:
        try:
            write_stages(lay, conflicts)
        except OSError as exc:
            print(f"Could not stage merge files: {exc}")
            return 1
        print("Review the staged files before the upgrade writes any live files.")
        return int(bool(blocked))

    if jev_blocker:
        print(f"Upgrade held by {jev_blocker}. Register the installed detector or disable its hooks before retrying.")
        return int(archive_format == "native")

    # --- write --------------------------------------------------------------
    journal = Journal()
    checking = False
    causes = []
    user_lines = []
    try:
        written = install(lay, files, upgrade=args.upgrade, journal=journal, states=states)
        print("\nWROTE")
        for path in written:
            print(f"  {path}")
        if not written:
            print("  (nothing — every file was already current or preserved)")
        wrote_settings(lay, merged, verdict, local_provider, jev_merged if local_provider else None,
                       jev_verdict if local_provider else "", journal, expected)
        base_cfg = new_cfg if new_cfg is not None else existing_cfg
        if base_cfg is not None:
            recorded = with_identity(lay, base_cfg)
            if recorded != existing_cfg:
                print(f"  {write_config(journal, lay.root, recorded, existing_raw)} (detector config)")
        if do_user_hooks:
            user_lines += apply_user_side(journal, dirs, user_side_plan(dirs, user_targets, install=True),
                                          install=True, hooks=True, skills=False)
        if do_user_skills and skill_targets:
            user_lines += apply_user_side(journal, dirs, user_side_plan(dirs, skill_targets, install=True),
                                          install=True, hooks=False, skills=True)
        for line in user_lines:
            print(f"  {line}")
        checking = True
        if staging:
            checked = {path: existing_bytes(lay.root / path) for path in
                       [f["dest"] for f in files if f["kind"] == "code"] + [".claude/settings.json", LOCAL_SETTINGS]}
            causes = verify_cutover(lay, files, states, staging, reader, probe_hooks=args.upgrade)
            for path, content in checked.items():
                if existing_bytes(lay.root / path) != content:
                    causes.append(f"{path} changed during native compatibility checks")
        else:
            ledger_created = all(states[f["dest"]] == "create" for f in files if f["kind"] == "data")
            native = archive_format == "native"
            with verification_copy(lay) as preview:
                causes = verify(preview, states, superseded_by=superseded_by, native=native,
                                ledger_created=ledger_created, probe_hooks=args.upgrade)
                if not causes and wants_jev:
                    causes = verify_detector(preview)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
        causes = [f"write or verification failed: {exc}"]

    failed_compatibility = bool(causes) and checking
    if not causes and do_user_hooks and dirs.dispatcher.is_file():
        causes = verify_dispatcher(dirs)
    if not causes and (new_cfg is not None or existing_cfg is not None):
        scripts = {name: dirs.dispatcher for name in user_targets if do_user_hooks}
        if mode == "plugin" and plugin and effective in JEV_PROVIDERS and runtimes_on["claude"]:
            scripts["claude"] = Path(plugin["path"]) / "skills" / "skill-improver" / "assets" / "lessons-loop" / \
                "dispatch" / "lessons_dispatch.py"
        causes = verify_routes(lay, scripts)
    if not causes and do_user_hooks:
        prune_engines(dirs)
    if not causes:
        try:
            for file in files:
                if file.get("reviewed"):
                    resolved = file["merge_stage"] / "resolved"
                    digest = file["saved_resolutions"][resolved]
                    installed = (lay.root / file["dest"]).read_bytes()
                    if hashlib.sha256(installed).hexdigest() != digest:
                        raise OSError(f"{file['dest']} changed before recording the applied resolution")
                    receipt = resolved.with_name("applied.json")
                    journal.write(receipt, json.dumps({"sha256": digest}) + "\n", backup=False, mode=0o600)
            next_mode = "native" if staging else archive_format
            updated = {**config, "archive_format": next_mode,
                       "components": install_manifest(lay, files, states, manifest),
                       "contract": DATA_CONTRACT,
                       "layout": manifest_paths(lay)}
            if dispatcher_contract(updated)[0] != "ok":
                raise ValueError(f"the manifest this install would write is not one the dispatcher reads "
                                 f"(contract {updated['contract']}, layout {updated['layout']})")
            if staging:
                baseline, data, original, create = staging
                verify_queue_layout(reader.read_queue(lay.root / lay.queue), reader)
                if (lay.root / lay.archive).read_bytes() != original:
                    raise OSError("the Markdown archive changed after migration preflight")
                if not create and baseline.read_bytes() != data:
                    raise OSError("the native archive changed after migration preflight")
                queue = (lay.root / lay.queue).stat()
                source = (lay.root / lay.archive).stat()
                ownership = baseline.stat() if not create else None
                owner = ownership.st_uid if ownership else os.geteuid()
                group = ownership.st_gid if ownership else os.getegid()
                restrict = reader.shared_archive_mode(source.st_mode, owner, group, queue)
                if create:
                    restrict &= 0o600
                journal.protect_archive(baseline, data, reader)
                if create:
                    journal.write(baseline, data.decode("utf-8"), mode=restrict, create_only=True)
                else:
                    with reader.queue_lock(baseline):
                        if baseline.read_bytes() != data:
                            raise OSError("the native archive changed before cutover")
                        mode = stat.S_IMODE(baseline.stat().st_mode)
                        journal.restrict_archive(baseline, restrict & mode)
            if (record_format or config.get("archive_format") == archive_format) and updated != config:
                journal.write(format_path, json.dumps(updated, indent=2, sort_keys=True) + "\n",
                              backup=not record_format, create_only=record_format,
                              expected=expected[reader.FORMAT_REL])
                if staging and (lay.root / lay.archive).read_bytes() != original:
                    raise OSError("the Markdown archive changed during cutover; retained the legacy installation")
                if staging:
                    verify_queue_layout(reader.read_queue(lay.root / lay.queue), reader)
        except (OSError, ValueError, RecursionError) as exc:
            causes = [f"cutover failed: {exc}"]
    if causes:
        journal.rollback()
        print("\n!! the upgrade failed its checks and live changes were rolled back.")
        print("Cause:")
        for cause in causes:
            print(f"  - {cause}")
        failed_merges = []
        if failed_compatibility:
            try:
                for file in files:
                    if states[file["dest"]] not in ("merged", "merged-current"):
                        continue
                    ours = file["planned_bytes"].decode("utf-8")
                    stage_merge(lay, file, ours, file.get("merged_text", ours),
                                "compatibility failed: " + causes[0])
                    failed_merges.append(file)
                if failed_merges:
                    write_stages(lay, failed_merges)
                    for file in failed_merges:
                        print_stage(lay, file)
            except (OSError, LayoutError) as exc:
                print(f"Could not stage failed merges: {exc}")
        return 1
    if staging:
        print(f"Wrote {reader.FORMAT_REL}. Active archive format: native.")
    if states[lay.checker] in ("create", "outdated", "current", "merged", "merged-current") and (staging or archive_format == "native"):
        print(f"Report: python3 {shlex.quote(lay.checker)} report")
    local_paths = []
    if staging or archive_format == "native":
        local_paths.extend(reader.lock_path(path) for path in
                           (lay.root / lay.queue, reader.native_path(lay.root / lay.archive)))
    if (lay.root / MERGE_DIR).is_dir():
        local_paths.append(lay.root / MERGE_DIR)
    for path in local_paths:
        if path.is_relative_to(lay.root):
            rel = path.relative_to(lay.root).as_posix()
            try:
                ensure_local_exclude(lay.root, rel)
            except OSError as exc:
                print(f"Could not exclude local state {rel} ({exc}).")
    if explicit:
        report_jev(lay, explicit, jev_verdict, dry_run=False, mode=mode, runtimes=runtimes_on, probe=args.probe)
    elif installed_already:
        report_jev_state(lay)
    else:
        report_proposals(lay)
    if effective or installed_already:
        print_runtime_rows(runtime_rows(lay, {**ctx, "local_registered": jev_state(lay)[1] or ""}), "RUNTIMES")
    report_customised(customised, held)
    report_wiring(lay)

    if args.seed_from_session:
        capture_handoff = (f'Run python3 "{lay.checker}" capture --entry FILE.json for each entry, '
                           'using the installed lessons skill.' if staging else 'Use the legacy capture steps in the installed lessons skill.')
        print(f"""
NEXT — populate the queue from this session
  The loop is installed but carrying no evidence, which is what makes a first
  drain theoretical rather than worth running. Re-read this session's transcript
  and write one queue entry per mistake that was actually caught in it:
  a check that turned out to be prose, a claim from intuition falsified by a
  measurement, a recommendation that contradicted settled text, a defect found
  by running the software rather than by its tests.
  Each entry needs `What happened` (with path:line and how it was caught),
  `Generalises to` (one sentence, as a rule — this is the filter), and
  `Candidate home` (a suggestion, not a decision). Do not implement any of them:
  routing happens at the drain, where they can be grouped.
  {capture_handoff}""")

    if not registered(lay) and not superseded_by:
        print(f"""
INSTALLED, NOT WIRED — Claude Code will not run the loop until .claude/settings.json registers:
  {hook_command(lay)}
under hooks.SessionStart. Add it by hand, then re-run --upgrade to confirm.""")
        return 3
    print("\nDone.")
    return 0


def wrote_settings(lay: Layout, merged: dict, verdict: str, provider: str | None,
                   jev_merged: dict | None, jev_verdict: str, journal: Journal, expected) -> None:
    if merged and verdict != "already registered" and not verdict.startswith("UNPARSEABLE"):
        write_settings(lay.root / ".claude" / "settings.json", merged, journal, expected=expected[".claude/settings.json"])
        print(f"  .claude/settings.json ({verdict})")
    elif verdict.startswith("UNPARSEABLE"):
        print(f"  !! .claude/settings.json {verdict}")
    if not provider:
        return
    if jev_verdict.startswith(("UNPARSEABLE", "REFUSED")):
        print(f"  !! {LOCAL_SETTINGS} {jev_verdict}")
    elif jev_verdict not in ("already registered", "not registered"):
        if provider != "off":
            ensure_local_exclude(lay.root, LOCAL_SETTINGS)
        write_settings(lay.root / LOCAL_SETTINGS, jev_merged, journal, private=True, expected=expected[LOCAL_SETTINGS])
        print(f"  {LOCAL_SETTINGS} ({jev_verdict})")


def report_customised(paths: list[str], held: dict[str, str]) -> None:
    if not paths:
        return
    print("\nKEPT AS YOU LEFT THEM — these generated files differ from every version this plugin has shipped,")
    print("so they are your edits (a drain amends them on purpose) and were not overwritten:")
    for path in paths:
        print(f"  {path}")
    print("To take the plugin's version of one, move it aside and re-run --upgrade.")
    for dest, partner in held.items():
        print(f"{dest} held at its previous version because {partner} carries your edits — "
              f"move {partner} aside and re-run --upgrade to take both")


def report_wiring(lay: Layout) -> None:
    c = wiring_candidates(lay)
    print("""
WIRE IT IN — the two skills must be called from checkpoints that already fire.
Leaving them as things to remember is the exact failure this design exists to
prevent. Found in this project:""")
    print(f"  instructions files : {', '.join(c['instructions']) or 'NONE — create one line in a CLAUDE.md contribution section'}")
    print(f"  docs index         : {', '.join(c['docs_index']) or 'none found — register the two documents wherever docs are listed'}")
    print(f"  checkpoint text    : {'; '.join(c['checkpoints']) or 'no definition-of-done wording found — create exactly one'}")
    print(f"  existing skills    : {', '.join(c['skills']) or 'none'}")
    print("""  → Add `lessons` to the project's definition of done, and `implement-ll`
    to its "decision is settled" moment. Amend an existing checkpoint; do not
    invent a second ceremony beside one that already exists.""")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
