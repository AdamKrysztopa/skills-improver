#!/usr/bin/env python3
"""Inject live rules, queue titles and archive diagnostics on SessionStart."""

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


def enforced(home: str, root: Path) -> bool:
    """True only for a single safeguard that exists and is known to run without anyone remembering.

    A gate-shaped path is not evidence: a Claude Code hook must be registered in settings, a git
    hook executable, a pre-commit config installed. A test may never be run and a CI workflow may
    filter out the change, and a Makefile, justfile, nox or tox file runs only when someone invokes
    it, so their rules are restated. A rule wrongly hidden is lost; a rule wrongly injected only
    costs a line.
    """
    raw = home.strip().strip("`").strip()
    h = raw.lower()
    if not h or "," in h or any(c.isspace() for c in h) or h.endswith(_DOC_SUFFIXES):
        return False
    path = root / raw
    if not path.is_file():
        return False
    if h.startswith(".claude/hooks/"):
        return any(raw in command for command in _hook_commands(root))
    if h.startswith(".git/hooks/"):
        return os.access(path, os.X_OK)
    if h == ".pre-commit-config.yaml":
        return os.access(root / ".git" / "hooks" / "pre-commit", os.X_OK)
    return False


def project_root() -> Path:
    """Locate the project root by looking for the ledger, not by counting `..`."""
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        return Path(env)
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / ARCHIVE_REL).exists() or (parent / SCRIPTS_REL / "lessons_graph.py").exists():
            return parent
    return here.parent.parent.parent


def build_context() -> str:
    root = project_root()
    sys.path.insert(0, str(root / SCRIPTS_REL))
    import lessons_archive as archive

    checker = shlex.quote(f"{SCRIPTS_REL}/lessons_graph.py")
    repair = None
    queue_repair = None
    queue = Path(os.environ.get("LESSONS_QUEUE") or root / QUEUE_REL)
    findings = 0
    ledger_label = ARCHIVE_REL
    titles = []
    try:
        path, mode = archive.select_archive(root, root / ARCHIVE_REL)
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
            import lessons_graph as lg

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

    out.append(
        "Caught a mistake while working? Use the `lessons` skill to write it down now, "
        "at the moment it was caught — not at the end of the session."
    )
    return "\n".join(out)


def main() -> int:
    try:
        context = build_context()
    except Exception:
        return 0
    if not context.strip():
        return 0
    json.dump({
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context,
        }
    }, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
