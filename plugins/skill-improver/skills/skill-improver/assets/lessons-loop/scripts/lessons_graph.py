#!/usr/bin/env python3
"""Capture, publish, check, report on, or export the Lessons Loop archive."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import lessons_archive as archive
from lessons_archive import (
    DRAIN_RE, EDGES, EDGE_RE, EMPTY, FENCE_RE, ID_RE, QUEUE_TITLE_RE, Entry,
    _cells, _clean, _edges_of, find_oscillations,
)

# --- installer-templated paths (relative to the project root) ---------------
ARCHIVE_REL = "docs/LESSONS-ARCHIVE.md"
QUEUE_REL = "docs/lessons.md"
WORKFLOW_VERSION = "1.6.0"
# ---------------------------------------------------------------------------


def project_root() -> Path:
    """Locate the project root by looking for the ledger, not by counting `..`.

    The installer adapts to the host project's directory names, so a hardcoded
    depth would silently break on any project that keeps scripts in `bin/`.
    """
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    if env:
        return Path(env)
    here = Path(__file__).resolve()
    for parent in here.parents:
        if any((parent / rel).exists() for rel in (ARCHIVE_REL, QUEUE_REL, archive.FORMAT_REL)):
            return parent
    return here.parent.parent


def archive_path() -> Path:
    env = os.environ.get("LESSONS_ARCHIVE")
    return Path(env) if env else project_root() / ARCHIVE_REL


def queue_path() -> Path:
    env = os.environ.get("LESSONS_QUEUE")
    return Path(env) if env else project_root() / QUEUE_REL


def parse_archive(path: Path | None = None) -> list[Entry]:
    return archive.parse_legacy_archive(path or archive_path())


def parse_queue(path: Path | None = None) -> list[str]:
    return archive.parse_legacy_queue(path or queue_path())


# --- home classification ----------------------------------------------------

def home_rank(home: str) -> str:
    """Where on the ladder a rule landed. Used for the standing weakness list."""
    h = home.lower()
    if not h:
        return "none"
    if "hook" in h:
        return "hook"
    if any(k in h for k in ("test", "/ci", "ci/", ".github/workflows", "makefile",
                            "justfile", "noxfile", "tox.ini", "conftest")):
        return "gate"
    if "skill" in h or "/agents/" in h or "/commands/" in h:
        return "skill"
    if h.endswith(".md"):
        return "prose"
    return "code"


# --- findings ---------------------------------------------------------------

def find_recurrences(entries: list[Entry]) -> list[dict]:
    """Group `recurs` edges by the original rule they keep re-learning."""
    by_id = {e.id: e for e in entries}

    def root_of(entry_id: str) -> str:
        seen = {entry_id}
        cursor = by_id.get(entry_id)
        while cursor:
            up = _edges_of(cursor, "recurs")
            if not up or up[0] in seen:
                break
            entry_id = up[0]
            seen.add(entry_id)
            cursor = by_id.get(entry_id)
        return entry_id

    groups: dict[str, list[str]] = {}
    for entry in entries:
        for target in _edges_of(entry, "recurs"):
            groups.setdefault(root_of(target), []).append(entry.id)

    out = []
    for root, learners in sorted(groups.items()):
        original = by_id.get(root)
        moved = any("moves" in [k for k, t in e.edges if t == root] for e in entries)
        out.append({
            "root": root,
            "learners": sorted(set(learners)),
            "count": len(set(learners)),
            "rule": original.rule if original else "(unknown — id not in archive)",
            "home": original.home if original else "",
            "moved": moved,
        })
    return out


def find_dangling(entries: list[Entry]) -> list[tuple[str, str, str]]:
    ids = {e.id for e in entries}
    return [(e.id, kind, target)
            for e in entries for kind, target in e.edges if target not in ids]


def find_weak_homes(entries: list[Entry]) -> list[Entry]:
    """Applied rules living in prose — the next recurrence candidates."""
    return [e for e in archive.live_rules(entries) if home_rank(e.home) == "prose"]

# --- reporting --------------------------------------------------------------

def legacy_check(path, entries, *, list_entries=False):
    if list_entries:
        for e in entries:
            flag = "declined" if e.declined else home_rank(e.home)
            print(f"{e.id}\t{e.drain}\t{flag}\t{e.home or '—'}\t{e.rule}")
        print(f"({len(entries)} entries from {path})")
        return 0

    if not path.exists():
        print(f"lessons_graph: no archive at {path} — nothing to check.")
        return 0
    if not entries:
        print(f"lessons_graph: {path} holds no entries — clean.")
        return 0

    failed = False

    for chain in find_oscillations(entries):
        failed = True
        print("OSCILLATION  " + " reverses ".join(chain))
        print("  This is a stop, not an entry. You do not have a lesson; you have an")
        print("  unsettled decision wearing a lesson's clothes. Take the whole chain to")
        print("  whatever this project uses for deliberate decisions (a design doc, an ADR,")
        print("  a grilling session) and settle it — usually by naming the condition under")
        print("  which both sides are correct. A third rule continues the loop.")
        print()

    for rec in find_recurrences(entries):
        learners = ", ".join(rec["learners"])
        verdict = "MOVE IT" if rec["count"] >= 2 else "watch"
        if rec["count"] >= 2:
            failed = True
        print(f"RECURRENCE   {rec['root']} re-learned {rec['count']}x (by {learners}): {verdict}")
        print(f"  rule: {rec['rule']}")
        print(f"  home: {rec['home'] or '—'} ({home_rank(rec['home'])})")
        if rec["count"] >= 2:
            print("  A rule that was applied and did not bite is in the wrong artefact.")
            print("  The repair is `moves`, not a second rule saying the same thing louder.")
            if rec["moved"]:
                print("  (a `moves` edge already exists — it did not go far enough up the ladder)")
        print()

    dangling = find_dangling(entries)
    for src, kind, target in dangling:
        failed = True
        print(f"DANGLING     {src} — edge `{kind} {target}` names an id the archive does not hold")
    if dangling:
        print("  Fix the id or add the missing entry; an edge to nowhere breaks every chain")
        print("  that would have run through it, so oscillation goes undetected.")
        print()

    weak = find_weak_homes(entries)
    if weak:
        print(f"WEAK-HOME    {len(weak)} live rule(s) currently held in prose (informational):")
        for e in weak:
            print(f"  {e.id}  {e.home}  — {e.rule}")
        print("  Prose only binds if someone reads it at the moment of the mistake.")
        print("  These are the standing recurrence candidates.")
        print()

    if not failed:
        print(f"lessons_graph: {len(entries)} entries, no oscillation, no recurrence, "
              f"no dangling edges.")
    return 1 if failed else 0


def _git(directory, *args):
    try:
        proc = subprocess.run(["git", "-C", str(directory), *args], capture_output=True)
    except OSError as exc:
        raise archive.ArchiveError(f"Git is unavailable for the base check: {exc}") from exc
    if proc.returncode:
        reason = proc.stderr.decode(errors="replace").strip()
        raise archive.ArchiveError(f"Git base check failed: {reason or 'git exited unsuccessfully'}")
    return proc.stdout


def check_base(path, data, ref):
    absolute = path.absolute()
    root = Path(os.fsdecode(_git(absolute.parent, "rev-parse", "--show-toplevel").rstrip(b"\n")))
    rel = absolute.parent.resolve().joinpath(absolute.name).relative_to(root.resolve()).as_posix()
    commit = _git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    entry = _git(root, "--literal-pathspecs", "ls-tree", "-z", commit, "--", rel)
    if entry:
        metadata, _ = entry.split(b"\t", 1)
        mode, kind, object_id = metadata.split()
        if kind != b"blob" or mode == b"120000":
            raise archive.ArchiveError(f"{rel} is not a regular file in base {ref}")
        prefix = _git(root, "cat-file", "blob", object_id.decode())
    else:
        prefix = b""
    if (prefix and not prefix.endswith(b"\n")) or not data.startswith(prefix):
        raise archive.ArchiveError(f"archive differs from its committed prefix at {ref}")


def native_check(ledger, *, structure_only):
    for drain in ledger.drains:
        if drain["provenance"] == "native":
            for decision in drain["decisions"]:
                for home in decision["homes"]:
                    inferred = archive.path_home_kind(home["path"])
                    if inferred and inferred != home["kind"]:
                        print(f"HOME REVIEW  {decision['id']} declares {home['kind']} for {home['path']} "
                              f"(path suggests {inferred})")
    for message in ledger.diagnostics():
        print(f"MIGRATION    {message}")
    entries = ledger.entries()
    print(f"lessons_graph: {len(ledger.drains)} drain(s), {len(entries)} decision(s), valid structure.")
    if structure_only:
        return 0
    findings = find_oscillations(entries)
    for chain in findings:
        print("OSCILLATION  " + " reverses ".join(chain))
        print("  Pause routing and settle the decision before adding another rule.")
    failed = bool(findings)
    for entry, incidents, migrated in ledger.recurrences():
        if incidents:
            action = len(incidents) >= 2
            print(f"RECURRENCE   {entry.id}: {len(incidents)} recorded incident(s) — "
                  f"{'review the safeguard' if action else 'watch'}")
            failed |= action
        if migrated:
            print(f"MIGRATED RECURRENCE  {entry.id}: {len(migrated)} distinct decision(s)")
    return 1 if failed else 0


def frozen_ids(text):
    """The queue ids a drain was planned from: a `pending` snapshot, a JSON list, or ids split by whitespace or commas."""
    try:
        data = archive._json(text)
    except ValueError:
        data = re.split(r"[\s,]+", text.strip())
    if isinstance(data, dict):
        data = data.get("incidents")
    if not isinstance(data, list):
        raise archive.ArchiveError("expected a pending snapshot or a list of queue ids")
    ids = []
    for item in data:
        value = item.get("queue_id") if isinstance(item, dict) else item
        if not isinstance(value, str) or not archive.KEY_RE.fullmatch(value):
            if value == "" and not isinstance(item, dict):
                continue
            raise archive.ArchiveError(f"not a queue id: {value!r}")
        ids.append(value)
    if not ids:
        raise archive.ArchiveError("no queue ids to verify")
    return list(dict.fromkeys(ids))


def verify_drain(ledger, queue_text, ids):
    """(exit code, report lines): every frozen id is in the archive, none is still in the physical queue.

    Entries that arrived after the snapshot are counted as later pending, never as a failure.
    """
    drain_of = {}
    for drain in ledger.drains:
        for incident in drain["incidents"]:
            drain_of.setdefault(incident["queue_id"], drain["drain_seq"])
    _, entries = archive.parse_native_queue(queue_text)
    queued = {e.incident["queue_id"] for e in entries if "queue_id" in e.incident}
    frozen = set(ids)
    archived = [i for i in ids if i in drain_of]
    missing = [i for i in ids if i not in drain_of]
    leftover = [i for i in ids if i in queued]
    later = sum(1 for e in entries if e.incident.get("queue_id") not in frozen and e.incident.get("queue_id") not in drain_of)
    by_drain = Counter(drain_of[i] for i in archived)
    lines = [f"verify-drain: {len(ids)} frozen id(s)"]
    lines.append("archived: " + (f"{len(archived)} (" + ", ".join(f"drain {n} x{c}" for n, c in sorted(by_drain.items())) + ")"
                                 if archived else "0"))
    lines.append("not in the archive: " + (", ".join(missing) if missing else "none"))
    lines.append("still in the queue: " + (", ".join(leftover) if leftover else "none"))
    lines.append(f"later pending entries kept: {later}")
    failed = bool(missing or leftover)
    lines.append("verify-drain: FAILED, the drain is not closed" if failed else "verify-drain: OK, the drain is closed")
    return (1 if failed else 0), lines


def _cell(value):
    return str(value).replace("|", "&#124;").replace("\r", " ").replace("\n", " ") if value else "—"


def render(entries, ledger=None, rule=None):
    print("# Lessons — archive")
    if ledger is None:
        previous = None
        for e in entries:
            if e.drain != previous:
                _table(e.drain)
                previous = e.drain
            print(_row(e.id, e.rule, e.home, e.commit,
                       ", ".join(f"{kind} {target}" for kind, target in e.edges)))
        return
    by_id = {entry.id: entry for entry in entries}
    display = {d["rule_key"]: d["id"] for r in ledger.drains for d in r["decisions"]}
    for drain in reversed(ledger.drains):
        if drain["provenance"] == "migrated":
            heading = drain["source"]["heading"][2:].strip() + " (migrated)"
        else:
            heading = f"{drain['drained_at']} — drain {drain['drain_seq']} (native)"
        decisions = [d for d in drain["decisions"] if rule is None or d["id"] == rule]
        if not decisions:
            continue
        _table(heading, native=True)
        for decision in decisions:
            e = by_id[decision["id"]]
            homes = ", ".join(f"{h['path']} ({h['kind'] or 'unknown'})" for h in decision["homes"])
            edges = []
            for edge, (kind, target) in zip(decision["edges"], e.edges):
                detail = ""
                if "reason" in edge:
                    detail = f" ({edge['reason']}"
                    if "rationale" in edge:
                        detail += f", {edge['rationale']}"
                    detail += ")"
                edges.append(f"{kind} {target}{detail}")
            print(_row(e.id, decision["rule_key"], e.rule, homes, e.commit, ", ".join(edges)))
        queue_ids = {queue_id for decision in decisions for queue_id in decision["queue_ids"]}
        matched = [(i["queue_id"], display[t]) for i in drain["incidents"] if i["queue_id"] in queue_ids
                   for t in i["assessment"]["targets"]]
        if matched:
            print("\n**would_have_caught**")
            for incident, target in matched:
                print(f"- `{incident}` → `{target}`")
        if drain.get("related_queue_ids"):
            print("\nRelated pending entries — " + ", ".join(drain["related_queue_ids"]))
    corrections = [r for r in ledger.records if r["type"] == "correction"]
    if corrections:
        print("\n## Corrections\n")
        for record in corrections:
            print(f"- {record['corrected_at']} — {_cell(record['reason'])} "
                  f"(drain `{record['target_drain_id']}`)")


def _table(heading, *, native=False):
    print(f"\n## {_cell(heading)}\n")
    columns = ["id", "rule", "home", "commit", "edges"]
    if native:
        columns.insert(1, "rule key")
    print(_row(*columns))
    print(_row(*(["---"] * len(columns))))


def _row(*values):
    return "| " + " | ".join(map(_cell, values)) + " |"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "render", "capture", "pending", "publish", "report", "export", "correct", "verify-drain"), default="check", nargs="?")
    parser.add_argument("--entry", help="capture JSON file, or - for stdin")
    parser.add_argument("--drain", help="drain candidate JSON file")
    parser.add_argument("--op-id", help="capture: a replay of the same operation returns the same receipt")
    parser.add_argument("--nudge-id", help="capture: the id of the nudge this lesson answers")
    parser.add_argument("--snapshot", type=Path, help="verify-drain: the `pending` output the drain was planned from")
    parser.add_argument("--ids", type=Path, help="verify-drain: a file of queue ids")
    parser.add_argument("--record", type=Path, help="append a typed correction in native mode")
    parser.add_argument("--rule", help="render one native decision by display ID or stable key prefix")
    parser.add_argument("--list", action="store_true", help="list parsed decisions")
    parser.add_argument("--structure-only", action="store_true", help="check the archive without failing on findings")
    parser.add_argument("--base", help="require the native archive to preserve its bytes at this Git ref")
    parser.add_argument("--since", help="report from a native drain sequence or UTC date")
    parser.add_argument("--format", choices=("text", "md"), help="report presentation (default: text)")
    parser.add_argument("--output", type=Path, help="write the export to a new file")
    parser.add_argument("--include-catches", action="store_true", help="include aggregate work check outcomes in the export")
    args = parser.parse_args(argv)
    if args.command != "check" and (args.list or args.structure_only or args.base is not None):
        parser.error("check options require the check command")
    if args.rule is not None and args.command != "render":
        parser.error("--rule requires the render command")
    if args.list and (args.structure_only or args.base is not None):
        parser.error("--list cannot be combined with --structure-only or --base")
    if (args.entry is not None) != (args.command == "capture"):
        parser.error("capture requires --entry FILE")
    if (args.op_id is not None or args.nudge_id is not None) and args.command != "capture":
        parser.error("--op-id and --nudge-id require capture")
    if (args.snapshot is not None or args.ids is not None) != (args.command == "verify-drain") \
            or (args.snapshot is not None and args.ids is not None):
        parser.error("verify-drain requires exactly one of --snapshot FILE or --ids FILE")
    if (args.drain is not None) != (args.command == "publish"):
        parser.error("publish requires --drain FILE")
    if args.command != "report" and (args.since is not None or args.format is not None):
        parser.error("--since and --format require report")
    if (args.output is not None) != (args.command == "export"):
        parser.error("export requires --output FILE")
    if args.include_catches and args.command != "export":
        parser.error("--include-catches requires export")
    if (args.record is not None) != (args.command == "correct"):
        parser.error("correct requires --record FILE")
    locks = ExitStack()
    try:
        root = project_root()
        if args.command in ("capture", "pending", "publish", "correct", "verify-drain"):
            locks.enter_context(archive.project_lock(root, exclusive=False, wait=False))
        path, mode = archive.select_archive(root, root / ARCHIVE_REL, validate_format=args.command in ("report", "export"))
        if args.command == "correct":
            if mode != "native":
                raise archive.ArchiveError("correct requires a native archive")
            archive.append_correction(path, archive._json(args.record.read_text(encoding="utf-8")))
            return 0
        if args.command in ("report", "export"):
            if args.command == "report":
                from lessons_report import report

                if mode == "native":
                    ledger, text, problem = archive.native_snapshot(path, queue_path())
                    if problem:
                        raise problem
                    _, entries = archive.parse_native_queue(text)
                    pending = [entry.incident for entry in entries]
                else:
                    ledger, text = archive.migrate_table(path.read_bytes()), archive.read_queue(queue_path())
                    pending = archive.legacy_queue_incidents(text)
                print(report(ledger, pending, root, since=args.since, format=args.format or "text"))
            else:
                from lessons_export import export

                ledger = (archive.read_native(path) if mode == "native" else archive.migrate_table(path.read_bytes()))
                export(ledger, root, args.output, include_catches=args.include_catches)
            return 0
        if args.command == "verify-drain":
            if mode != "native":
                raise archive.ArchiveError("verify-drain requires a native archive")
            ids = frozen_ids((args.snapshot or args.ids).read_text(encoding="utf-8"))
            ledger, text, problem = archive.native_snapshot(path, queue_path())
            if problem:
                raise problem
            code, lines = verify_drain(ledger, text, ids)
            print("\n".join(lines))
            return code
        if args.command in ("capture", "pending", "publish"):
            if mode != "native":
                raise archive.ArchiveError("this command requires a native archive; see the installed legacy workflow")
            queue = queue_path()
            if queue.resolve() == path.resolve() or (queue.exists() and path.exists() and queue.samefile(path)):
                raise archive.ArchiveError("the queue and the archive must be separate files")
            if args.command == "capture":
                source = sys.stdin.read() if args.entry == "-" else Path(args.entry).read_text(encoding="utf-8")
                print(archive.capture(queue, archive._json(source), op_id=args.op_id, archive_path=path, root=root,
                                      nudge_id=args.nudge_id))
            elif args.command == "pending":
                sys.stdout.buffer.write(archive.encode_record(archive.pending(queue, path)))
            else:
                from lessons_report import publish_summary

                candidate = archive._json(Path(args.drain).read_text(encoding="utf-8"))
                ledger, drain, replay = archive.publish(queue, path, candidate, WORKFLOW_VERSION)
                script = Path(__file__).resolve()
                checkout = root.resolve()
                checker = script.relative_to(checkout).as_posix() if script.is_relative_to(checkout) else script.name
                print(publish_summary(ledger, drain, replay, shlex.quote(checker)))
            return 0
        if mode == "legacy":
            if args.base is not None or args.rule is not None:
                raise archive.ArchiveError("--base and --rule require a native JSONL archive")
            entries = parse_archive(path)
            if args.command == "render":
                render(entries)
                return 0
            return 0 if args.structure_only else legacy_check(path, entries, list_entries=args.list)

        ledger = archive.read_native(path)
        if args.command == "render":
            rule = ledger.resolve_rule(args.rule) if args.rule is not None else None
            render(ledger.entries(), ledger, rule)
            return 0
        if args.list:
            decisions = {d["id"]: d for drain in ledger.drains for d in drain["decisions"]}
            for entry in ledger.entries():
                kinds = {home["kind"] or "unknown" for home in decisions[entry.id]["homes"]}
                status = "declined" if entry.declined else ",".join(sorted(kinds)) or "unknown"
                print(f"{entry.id}\t{entry.drain}\t{status}\t{entry.home or '—'}\t{entry.rule}")
            print(f"({len(decisions)} entries from {path})")
            return 0
        if args.base is not None:
            check_base(path, ledger.data, args.base)
        else:
            print("lessons_graph: Git prefix unchecked. Use check --base REF to verify history.")
        return native_check(ledger, structure_only=args.structure_only)
    except (OSError, ValueError, RecursionError) as exc:
        print(f"lessons_graph: {exc}", file=sys.stderr)
        return 2
    finally:
        locks.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
