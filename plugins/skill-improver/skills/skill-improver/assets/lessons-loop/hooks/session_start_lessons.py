#!/usr/bin/env python3
"""Inject live rules, queue titles and archive diagnostics on SessionStart.

`--runtime claude|subagent|codex|antigravity` picks the output shape and the closing text. Outside
Claude Code the `.claude/hooks/` gate does not run, so rules homed there are restated.

Run by the installer-owned dispatcher the file is given `--lib DIR` (once per directory of the shipped
engine) and the project's layout (`--archive-rel`, `--queue-rel`, `--scripts-rel`): the project then supplies
data only, and no script of the project is imported.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

# --- installer-templated paths (relative to the project root) ---------------
SCRIPTS_REL = "scripts"
ARCHIVE_REL = "docs/LESSONS-ARCHIVE.md"
QUEUE_REL = "docs/lessons.md"
# ---------------------------------------------------------------------------

MAX_QUEUE_TITLES = 12
RUNTIMES = ("claude", "subagent", "codex", "antigravity")
SKILL_REL = ".claude/skills/lessons/SKILL.md"
RUNTIME = "claude"
ROOT = ""
LIB: list[str] = []
REFUSED = False

_DOC_SUFFIXES = (".md", ".rst", ".txt", ".adoc")
_SETTINGS = (".claude/settings.json", ".claude/settings.local.json")


def _hook_commands(root: Path) -> list[str]:
    commands = []
    for rel in _SETTINGS:
        try:
            hooks = json.loads((root / rel).read_text(encoding="utf-8")).get("hooks", {})
            commands += [str(h.get("command", "")) for groups in hooks.values()
                         for g in groups for h in g.get("hooks", [])]
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return commands


def enforced(home: str, root: Path, runtime: str | None = None) -> bool:
    """True only for a single safeguard that exists and is known to run without anyone remembering.

    A gate-shaped path is not evidence: a Claude Code hook must be registered in settings, a git
    hook executable, a pre-commit config installed. A test may never be run and a CI workflow may
    filter out the change, and a Makefile, justfile, nox or tox file runs only when someone invokes
    it, so their rules are restated. A rule wrongly hidden is lost; a rule wrongly injected only
    costs a line.
    """
    runtime = RUNTIME if runtime is None else runtime
    raw = home.strip().strip("`").strip()
    h = raw.lower()
    if not h or "," in h or any(c.isspace() for c in h) or h.endswith(_DOC_SUFFIXES):
        return False
    path = root / raw
    if not path.is_file():
        return False
    if h.startswith(".claude/hooks/"):
        return runtime in ("claude", "subagent") and any(raw in command for command in _hook_commands(root))
    if h.startswith(".git/hooks/"):
        return os.access(path, os.X_OK)
    if h == ".pre-commit-config.yaml":
        return os.access(root / ".git" / "hooks" / "pre-commit", os.X_OK)
    return False


def project_root() -> Path:
    """The project root: the one the dispatcher named, else (Claude only) the host's, else wherever the ledger is."""
    if ROOT:
        return Path(ROOT)
    env = os.environ.get("CLAUDE_PROJECT_DIR") if RUNTIME in ("claude", "subagent") else None
    if env:
        return Path(env)
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / ARCHIVE_REL).exists() or (parent / SCRIPTS_REL / "lessons_graph.py").exists():
            return parent
    return here.parent.parent.parent


def primary_counterpart(root: Path):
    """The same directory in the primary checkout when `root` is in a linked worktree, else None."""
    here = root.resolve()
    for top in (here, *here.parents):
        dot = top / ".git"
        if dot.is_dir():
            return None
        if not dot.is_file():
            continue
        try:
            text = dot.read_text(encoding="utf-8").strip()
            gitdir = (top / text[len("gitdir:"):].strip()).resolve() if text.startswith("gitdir:") else None
            common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve() if gitdir else None
            back = (gitdir / (gitdir / "gitdir").read_text(encoding="utf-8").strip()).resolve() if gitdir else None
        except OSError:
            return None
        if common is None or common.name != ".git" or back != dot.resolve():
            return None
        found = common.parent / here.relative_to(top)
        return found if found.is_dir() else None
    return None


def ledger_root(root: Path) -> Path:
    """Where the ledger is read from: a linked worktree lacks the untracked `.claude/lessons-loop.json`
    that says the archive is native, so without it the primary checkout's copy is the one to read."""
    if (root / ".claude" / "lessons-loop.json").exists():
        return root
    main = primary_counterpart(root)
    return main if main is not None and (main / ".claude" / "lessons-loop.json").exists() else root


def build_context() -> str:
    runtime = RUNTIME
    if REFUSED:
        raise ValueError("the project's layout leaves the project")
    root = project_root()
    ledger = ledger_root(root)
    if LIB:
        sys.path[:0] = LIB
    else:
        scripts = root / SCRIPTS_REL if (root / SCRIPTS_REL / "lessons_archive.py").exists() else ledger / SCRIPTS_REL
        sys.path.insert(0, str(scripts))
    import lessons_archive as archive

    checker = shlex.quote(f"{SCRIPTS_REL}/lessons_graph.py")
    repair = None
    queue_repair = None
    queue = Path(os.environ.get("LESSONS_QUEUE") or ledger / QUEUE_REL)
    findings = 0
    ledger_label = ARCHIVE_REL
    titles = []
    try:
        path, mode = archive.select_archive(ledger, ledger / ARCHIVE_REL)
        if mode == "native":
            ledger_label = str(archive.native_path(Path(ARCHIVE_REL)))
            ledger, queue_text, problem = archive.native_snapshot(path, queue)
            entries = ledger.entries()
            findings = len(archive.find_oscillations(entries)) + sum(
                len(incidents) >= 2 for _, incidents, _ in ledger.recurrences()
            )
            try:
                if problem:
                    raise problem
                _, pending = archive.parse_native_queue(queue_text)
                consumed = archive.consumed_queue_ids(ledger)
                titles = [entry.incident["title"] for entry in pending if entry.incident.get("queue_id") not in consumed]
            except (ValueError, RecursionError):
                queue_repair = f"Lessons queue needs repair. Run `python3 {checker} pending` for details."
        else:
            if ROOT or RUNTIME not in ("claude", "subagent"):
                os.environ["CLAUDE_PROJECT_DIR"] = str(ledger)
            import lessons_graph as lg

            if LIB:
                lg.ARCHIVE_REL, lg.QUEUE_REL = ARCHIVE_REL, QUEUE_REL
            entries = lg.parse_archive()
            titles = lg.parse_queue()
            try:
                findings = (len(lg.find_oscillations(entries))
                            + sum(r["count"] >= 2 for r in lg.find_recurrences(entries))
                            + len(lg.find_dangling(entries)))
            except Exception:
                pass
    except archive.ArchiveError:
        entries = []
        try:
            titles = archive.parse_legacy_queue(queue)
        except (ValueError, RecursionError):
            pass
        repair = f"Lessons archive needs repair. Run `python3 {checker} check` for details."
    live = archive.live_rules(entries)

    gated = {e.id for e in live if enforced(e.home, root)}
    advisory = [e for e in live if e.id not in gated]
    mechanical = [e for e in live if e.id in gated]

    logging_enabled = False
    if not repair:
        try:
            from lessons_catch import enabled

            logging_enabled = enabled(root)
        except Exception:
            pass

    if not live and not titles and not repair and not queue_repair and not logging_enabled:
        return ""

    out: list[str] = ["## Lessons this project has already learned", ""]

    if logging_enabled:
        out.extend((f"Catch logging enabled · {len(live)} live rules · run `python3 {checker} report`", ""))
    if repair:
        out.extend((repair, ""))
    if queue_repair:
        out.extend((queue_repair, ""))
    if advisory:
        out.append(
            f"These are applied rules from `{ledger_label}`. They are doctrine here — "
            f"follow them without being asked."
        )
        out.append("")
        for e in advisory:
            home = f"  [{e.home}]" if e.home else ""
            out.append(f"- **{e.id}** {e.rule}{home}")
        out.append("")
    if mechanical:
        out.append(
            f"{len(mechanical)}{' more' if advisory else ''} applied rule(s) are enforced by a "
            f"registered hook, so they are not restated here:{', '.join(e.id for e in mechanical)}. If one of those checks fires, "
            f"its row in `{ledger_label}` says why it exists."
        )
        out.append("")

    if titles:
        # Titles plus a count, never the full entries: pasting six full queue
        # entries into every session start is how a context block stops being read.
        shown = titles[:MAX_QUEUE_TITLES]
        more = len(titles) - len(shown)
        out.append(
            f"**Queue: {len(titles)} lesson(s) waiting to be drained** "
            f"(`{QUEUE_REL}`) — not yet rules:"
        )
        for t in shown:
            out.append(f"- {t}")
        if more:
            out.append(f"- …and {more} more")
        out.append("")
        out.append(
            "Run the `implement-ll` skill at the next checkpoint. Nothing is carried "
            "across two drains."
        )
        out.append("")

    if findings:
        out.append(
            f"⚠ `{SCRIPTS_REL}/lessons_graph.py` reports {findings} finding(s) — run it "
            f"before adding another rule."
        )
        out.append("")

    if runtime in ("codex", "antigravity", "subagent"):
        out.extend(handoff_text(checker, runtime))
    if runtime in ("claude", "subagent"):
        out.append(
            "Caught a mistake while working? Use the `lessons` skill to write it down now, "
            "at the moment it was caught — not at the end of the session."
        )
    return "\n".join(out).rstrip()


def handoff_text(checker: str, runtime: str) -> list[str]:
    lines = []
    if runtime != "subagent":
        lines.append(
            "Capture a confirmed lesson as part of ordinary work, without waiting to be asked: "
            f"write the entry with `python3 {checker} capture --entry FILE.json` (its format is in "
            f"`{SKILL_REL}`) and keep the receipt it prints."
        )
        lines.append("")
    lines.append(
        "Working as a subagent or in a separate worktree? End your handoff with a `Lessons` section: for each "
        "lesson the evidence, the rule in one sentence, a candidate home and a fresh op-id, or `Lessons: none`. "
        "The lead checks them, merges duplicates, and captures each distinct one once, in the integration "
        f"checkout, with `capture --entry FILE.json --op-id <op-id>`; the contract is in `{SKILL_REL}`."
    )
    lines.append("")
    return lines


FLAGS = ("--runtime", "--root", "--lib", "--layout", "--scripts-rel", "--archive-rel", "--queue-rel")


def parse_args(argv: list[str]) -> dict[str, list[str]]:
    """{flag: values}. Every flag takes exactly one value and consumes it whatever it looks like, so a value that
    spells another flag (a layout path called `--lib`) is data and never an option."""
    found: dict[str, list[str]] = {}
    i = 0
    while i < len(argv):
        name, equals, value = argv[i].partition("=")
        if name in FLAGS:
            if not equals:
                i += 1
                value = argv[i] if i < len(argv) else ""
            found.setdefault(name, []).append(value)
        i += 1
    return found


def runtime_arg(args: dict[str, list[str]]) -> str:
    found = (args.get("--runtime") or [""])[0]
    return found if found in RUNTIMES else "claude"


def checked_path(name: str, value: object, root_ok: bool = False) -> str:
    """A project-relative path the dispatcher read from the project's manifest; anything else is refused.
    `root_ok` allows `.`, the project root itself (a scripts directory kept there)."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a relative path inside the project")
    if root_ok and value == ".":
        return value
    parts = value.split("/")
    if value.startswith("/") or "\\" in value or "\0" in value or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"{name} must be a relative path inside the project")
    return value


def configure(args: dict[str, list[str]]) -> bool:
    """Take the engine directories and the project's layout from the dispatcher's arguments; False when an engine
    directory is not absolute or a layout path would leave the project.

    The engine directories are the only entries that ever reach sys.path, and they must be absolute."""
    global LIB, SCRIPTS_REL, ARCHIVE_REL, QUEUE_REL
    LIB = list(args.get("--lib", ()))
    if not LIB:
        return True
    if not all(os.path.isabs(d) for d in LIB):
        LIB = []
        return False
    try:
        layout = {}
        if args.get("--layout"):
            layout = json.loads(args["--layout"][0])
            if not isinstance(layout, dict):
                raise ValueError("layout must be an object")
        for key, flag, default in (("scripts", "--scripts-rel", SCRIPTS_REL), ("archive", "--archive-rel", ARCHIVE_REL),
                                   ("queue", "--queue-rel", QUEUE_REL)):
            value = layout.get(key, (args.get(flag) or [default])[0])
            checked = checked_path(flag, value, root_ok=key == "scripts")
            if key == "scripts":
                SCRIPTS_REL = checked
            elif key == "archive":
                ARCHIVE_REL = checked
            else:
                QUEUE_REL = checked
    except ValueError:
        return False
    return True


def main() -> int:
    global RUNTIME, ROOT, REFUSED
    args = parse_args(sys.argv[1:])
    runtime = RUNTIME = runtime_arg(args)
    ROOT = (args.get("--root") or [""])[0]
    REFUSED = not configure(args)
    try:
        context = build_context()
    except Exception:
        context = ""
    if runtime == "antigravity":
        out = {"injectSteps": [{"systemMessage": {"systemMessage": context}}]} if context.strip() else {}
    elif not context.strip():
        return 0
    else:
        event = "SubagentStart" if runtime == "subagent" else "SessionStart"
        out = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}
    json.dump(out, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
