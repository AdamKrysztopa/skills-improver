"""Structural counts and local reporting for Lessons Loop drains."""

from collections import Counter
from datetime import date, datetime, time, timezone
import re

from lessons_archive import ArchiveError, _utc, find_oscillations, live_rules

PROSE = {"skill", "instruction", "reference"}
CHECKS = {"hook", "test", "ci"}


def drain_counts(ledger, drain):
    prior = {}
    for previous in ledger.drains:
        if previous["drain_id"] == drain["drain_id"]:
            break
        prior.update({decision["rule_key"]: decision for decision in previous["decisions"]})

    move_targets = dict(prior)
    moved = {}
    recurring = 0
    applied = 0
    for decision in drain["decisions"]:
        applied += decision["disposition"] == "applied"
        destinations = {home["kind"] for home in decision["homes"]}
        recurring += any(edge["kind"] == "recurs" and edge["target"] in prior
                         and prior[edge["target"]]["disposition"] == "applied"
                         for edge in decision["edges"])
        for edge in decision["edges"]:
            source = move_targets.get(edge["target"])
            if edge["kind"] != "moves" or source is None or not destinations & CHECKS:
                continue
            origins = {home["kind"] for home in source["homes"]}
            if origins and origins <= PROSE:
                moved[decision["rule_key"], edge["target"]] = (
                    source["id"], decision["id"], tuple(sorted(destinations & CHECKS)), bool(destinations & PROSE)
                )
        move_targets[decision["rule_key"]] = decision

    decisions = len(drain["decisions"])
    return {
        "drained": len(drain["incidents"]) if drain["provenance"] == "native" else None,
        "decisions": decisions, "applied": applied, "declined": decisions - applied,
        "moves_to_checks": len(moved), "moves_with_prose": sum(move[3] for move in moved.values()),
        "move_details": list(moved.values()), "recurring": recurring,
    }


def publish_summary(ledger, drain, already_published, checker="lessons_graph.py"):
    counts = drain_counts(ledger, drain)
    repeat = " (already published)" if already_published else ""
    moved = counts["moves_to_checks"]
    mixed = counts["moves_with_prose"]
    companions = f" ({mixed} retain prose)" if mixed else ""
    return "\n".join((
        f"Drain {drain['drain_seq']}{repeat} · {counts['drained']} queue entries drained into {counts['decisions']} decisions",
        f"{counts['applied']} applied · {counts['declined']} declined",
        f"{moved} rules moved from prose to a hook, test, or CI check{companions}",
        f"{counts['recurring']} of {counts['decisions']} decisions recorded a recurrence",
        f"{len(live_rules(ledger.entries()))} live rules · run python3 {checker} report for details",
    ))


def _utc_day(day):
    return datetime.combine(day, time.min, timezone.utc)


def drain_time(drain):
    if drain["provenance"] == "native":
        return _utc(drain["drained_at"], "publication time")
    return _utc_day(date.fromisoformat(drain["source"]["date"]))


def _capture_start(drains, index):
    return drain_time(drains[index - 1]) if index else None


def _activity_window(drains, since):
    if since is None:
        selected = drains[-5:]
        return selected, _capture_start(drains, len(drains) - len(selected)), "Latest five drains"
    if re.fullmatch(r"[0-9]+", since):
        sequence = int(since)
        for index, drain in enumerate(drains):
            if drain["drain_seq"] == sequence:
                return drains[index:], _capture_start(drains, index), f"From drain {sequence}"
        raise ArchiveError(f"unknown native drain sequence {sequence}")
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", since):
        raise ArchiveError("--since expects a native drain sequence or YYYY-MM-DD")
    try:
        start = _utc_day(date.fromisoformat(since))
    except ValueError as exc:
        raise ArchiveError("--since expects a valid UTC date") from exc
    return [drain for drain in drains if drain_time(drain) >= start], start, f"From {since} UTC"


def _number(count, noun, plural=None):
    if count == 1:
        return f"{count} {noun}"
    return f"{count} {plural or noun + 's'}"


def _capture_lines(ledger, queue, start):
    archived = {incident["queue_id"]: incident for drain in ledger.drains for incident in drain["incidents"]}
    pending = [incident for incident in queue if incident.get("queue_id") not in archived]
    captures = {**{entry["queue_id"]: entry for entry in pending if "queue_id" in entry}, **archived}
    timed = sum(entry["captured_at"] is not None and
                (start is None or _utc(entry["captured_at"], "capture time") >= start)
                for entry in captures.values())
    unknown = sum(entry.get("captured_at") is None for entry in [*archived.values(), *pending])
    return [
        f"{_number(timed, 'recorded capture')} in the activity window",
        f"{len(pending)} pending now · {unknown} with unknown capture time across the ledger and queue",
    ]


def _home_counts(decisions):
    counts = Counter()
    for decision in decisions:
        kinds = {home["kind"] or "unknown" for home in decision["homes"]}
        if not kinds and decision["disposition"] == "applied":
            kinds = {"unknown"}
        counts.update(kinds)
    return ", ".join(f"{kind} {counts[kind]}" for kind in sorted(counts)) or "none"


def work_events(root):
    from lessons_catch import read_events

    events, invalid = read_events(root)
    return [event for event in events if event["mode"] == "work"], invalid


def applied_versions(ledger):
    return {decision["rule_key"]: decision for drain in ledger.drains
            for decision in drain["decisions"] if decision["disposition"] == "applied"}


def _catch_lines(ledger, live, root):
    from lessons_catch import SOURCES

    work, invalid = work_events(root)
    latest = next((drain for drain in reversed(ledger.drains) if drain["provenance"] == "native"), None)
    if latest:
        boundary = drain_time(latest)
        lines = [f"Since native drain {latest['drain_seq']} at {latest['drained_at']}"]
    else:
        boundary = None
        lines = ["Native drain boundary unavailable. Showing the retained observation range."]
    if work:
        times = [_utc(event["at"], "event time") for event in work]
        lines.append(f"Retained work observations from {min(times).isoformat()} to {max(times).isoformat()}")
    versions = applied_versions(ledger)
    counts = {}
    unmatched = 0
    for event in work:
        if boundary is not None and _utc(event["at"], "event time") < boundary:
            continue
        key = event["rule_key"]
        if key not in versions:
            unmatched += 1
            continue
        counts.setdefault(key, Counter())[event["outcome"]] += 1
    if not counts:
        lines.append("Coverage unknown · no attributable work observations in this window")
    for key in sorted(counts, key=lambda rule: versions[rule]["id"]):
        outcomes = counts[key]
        catches = outcomes["blocked"] + outcomes["warned"]
        lines.append(f"{versions[key]['id']} · {_number(catches, 'catch', 'catches')} in "
                     f"{_number(sum(outcomes.values()), 'eligible evaluation')} "
                     f"({outcomes['blocked']} blocked, {outcomes['warned']} warned, {outcomes['clear']} clear)")
    unknown = [version["id"] for key, version in versions.items()
               if version["id"] in live and key not in counts and
               any(home["kind"] in SOURCES for home in version["homes"])]
    if counts and unknown:
        lines.append("Coverage unknown for live check homes " + ", ".join(sorted(unknown)))
    if unmatched:
        lines.append(f"{_number(unmatched, 'evaluation')} outside the archive’s applied versions")
    if invalid:
        lines.append(f"{invalid} catch segment(s) could not be read completely")
    return lines


RUNTIME_ORDER = ("claude", "codex", "antigravity")


def _counts(counter):
    return ", ".join(f"{name} {count}" for name, count in sorted(counter.items()))


def _detection_lines(root, start):
    from lessons_archive import funnel_state

    found = funnel_state(root)
    if found is None:
        return ["Detection was never enabled for this checkout · nothing recorded"]
    runtime, state = found
    since = None if start is None else start.timestamp()
    everything = runtime.funnel_read(state, since=since)
    records = [r for r in everything if r["mode"] == "work"]
    ignored = len(everything) - len(records)
    note = f" · {ignored} verification record(s) left out" if ignored else ""
    if not records:
        return [f"No detection records in this period{note}"]
    days = sorted({runtime.funnel_day(r["t"]) for r in records})
    lines = [f"Period {days[0]} to {days[-1]} UTC · {_number(len(records), 'record')} · {_number(len(days), 'day')} "
             f"with activity{note}"]
    models = Counter((r.get("provider", "?"), r.get("model", "?"), r.get("threshold"), r.get("calibrated"))
                     for r in records if r["stage"] in ("called", "nudged"))
    for (provider, model, threshold, calibrated), count in sorted(models.items(), key=lambda i: (-i[1], str(i[0]))):
        score = "" if threshold is None else f" · threshold {threshold}"
        quality = "calibrated" if calibrated else "uncalibrated"
        lines.append(f"Scored with {provider} {model}{score} · {quality} · {_number(count, 'record')}")
    nudge_runtime = {r["nudge"]: r.get("runtime", "?") for r in records if r["stage"] == "nudged" and "nudge" in r}
    names = [n for n in RUNTIME_ORDER if any(r.get("runtime") == n for r in records)]
    names += sorted({r.get("runtime", "?") for r in records if r["stage"] != "captured"} - set(names))
    for name in names:
        mine = [r for r in records if r.get("runtime", "?") == name and r["stage"] != "captured"]
        delivered = sum(r["stage"] == "delivered" for r in mine)
        skipped = Counter(r.get("reason", "?") for r in mine if r["stage"] == "skipped")
        called = Counter(r.get("outcome", "?") for r in mine if r["stage"] == "called")
        nudged = sum(r["stage"] == "nudged" for r in mine)
        notices = Counter(r.get("kind", "?") for r in mine if r["stage"] == "notice")
        parts = [f"{delivered} delivered", f"{sum(skipped.values())} skipped" + (f" ({_counts(skipped)})" if skipped else ""),
                 f"{sum(called.values())} called" + (f" ({_counts(called)})" if called else ""),
                 f"{nudged} nudged of {sum(called.values())} called"]
        if notices:
            parts.append(f"notices {_counts(notices)}")
        lines.append(f"{name} · " + " · ".join(parts))
    captured = [r for r in records if r["stage"] == "captured"]
    linked = Counter(nudge_runtime.get(r["nudge"], "unknown") for r in captured if r.get("nudge"))
    unattributed = sum(not r.get("nudge") for r in captured)
    answered = len({r["nudge"] for r in captured if r.get("nudge") in nudge_runtime})
    detail = f" ({_counts(linked)})" if linked else ""
    lines.append(f"Captured {len(captured)} · linked to a nudge {sum(linked.values())}{detail} · "
                 f"unattributed {unattributed}")
    lines.append(f"{answered} of {len(nudge_runtime)} nudges answered by a linked capture")
    return lines


def _label(drain):
    if drain["provenance"] == "native":
        return f"Native drain {drain['drain_seq']} · {drain['drained_at'][:10]}"
    return f"Migrated {drain['source']['date']}"


def report(ledger, queue, root, *, since=None, format="text"):
    selected, start, label = _activity_window(ledger.drains, since)
    live = {entry.id for entry in live_rules(ledger.entries())}
    captures = _capture_lines(ledger, queue, start)
    homes = [
        f"Decisions by home · {_home_counts(d for drain in selected for d in drain['decisions'])}",
        f"{_number(len(live), 'live rule')} by home · "
        f"{_home_counts(d for drain in ledger.drains for d in drain['decisions'] if d['id'] in live)}",
    ]
    recurrence = []
    for drain in selected:
        summary = drain_counts(ledger, drain)
        label_row = _label(drain)
        activity = ("historical capture and drain-entry totals unknown" if summary["drained"] is None
                    else _number(summary["drained"], "drained entry", "drained entries"))
        captures.append(f"{label_row} · {activity} · {_number(summary['decisions'], 'decision')}")
        moves = _number(summary["moves_to_checks"], "move")
        mixed = f" ({summary['moves_with_prose']} retained prose)" if summary["moves_with_prose"] else ""
        homes.append(f"{label_row} · {moves} from prose to a hook, test, or CI check{mixed}")
        for source, target, kinds, retains in summary["move_details"]:
            companion = " · retains prose" if retains else ""
            homes.append(f"{source} → {target} · {', '.join(kinds)}{companion}")
        recurrence.append(f"{label_row} · {summary['recurring']} of {summary['decisions']} decisions recorded a recurrence")
    current = []
    for rule, incidents, migrated in ledger.recurrences():
        if incidents:
            action = "review the safeguard" if len(incidents) >= 2 else "watch"
            current.append(f"{rule.id} · {_number(len(incidents), 'recorded incident')} · {action}")
        if migrated:
            current.append(f"{rule.id} · {_number(len(migrated), 'migrated recurrence decision')}")
    for chain in find_oscillations(ledger.entries()):
        current.append("Oscillation · " + " reverses ".join(chain))
    recurrence.extend(current or ["No findings for live rule versions"])

    md = format == "md"
    title = "# Lessons Loop report" if md else "Lessons Loop report"
    prefix = "## " if md else ""
    indent = "- " if md else "  "
    header = f"{label} · {len(selected)} selected"
    if start is not None:
        header += f" · activity starts {start.isoformat()}"
    sections = (("Captured and drained", captures), ("Homes and moves", homes),
                ("Recurrence", recurrence), ("Check catches", _catch_lines(ledger, live, root)),
                ("Detection", _detection_lines(root, start)))
    parts = [title, "", header]
    for name, lines in sections:
        parts.extend(("", prefix + name))
        if md:
            parts.append("")
        parts.extend(indent + line for line in lines)
    return "\n".join(parts)
