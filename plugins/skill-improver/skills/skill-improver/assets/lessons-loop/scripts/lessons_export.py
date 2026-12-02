"""Build and validate a shareable Lessons Loop snapshot."""

from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4

from lessons_archive import ArchiveError, EDGES, HOME_KINDS, _utc
from lessons_catch import SOURCES
from lessons_report import applied_versions, drain_time, work_events

EXPORT_SCHEMA_VERSION = 1
WORKFLOW_VERSIONS = {"1.5.0", "1.5.1", "1.6.0"}
RULE_ID = re.compile(r"r-[0-9a-f]{32}")
DRAIN_ID = re.compile(r"d-[0-9a-f]{32}")
INCIDENT_ID = re.compile(r"i-[0-9a-f]{32}")
NULLABLE_WEEK = (int, type(None))
EXPORT_SHAPE = {
    "export_schema_version": EXPORT_SCHEMA_VERSION,
    "cutover_drain_id": (DRAIN_ID, type(None)),
    "unresolved_migrated_rule_ids": [RULE_ID],
    "drains": [{
        "id": DRAIN_ID, "provenance": {"native", "migrated"}, "sequence": (int, type(None)),
        "week": int, "workflow_version": (WORKFLOW_VERSIONS, type(None)),
        "incidents": [{
            "id": INCIDENT_ID, "captured_week": NULLABLE_WEEK, "observed_week": NULLABLE_WEEK,
            "assessment": {"status": {"matched", "none_found", "unknown"}, "targets": [RULE_ID]},
        }],
        "decisions": [{
            "id": RULE_ID, "disposition": {"applied", "declined"}, "home_kinds": [set(HOME_KINDS) | {"unknown"}],
            "incident_ids": [INCIDENT_ID],
            "edges": [{"kind": set(EDGES), "target": RULE_ID, "incident_ids": [INCIDENT_ID],
                       "move_reason": ({"failure", "refactor"}, type(None))}],
        }],
    }],
}
CATCH_SHAPE = {
    "coverage": {"observed", "unknown"},
    "window": ({"first_week": int, "last_week": int}, type(None)),
    "cutoff_week": NULLABLE_WEEK,
    "outcomes": [{"rule_id": RULE_ID, "week": int, "source": set(SOURCES),
                  "blocked": int, "warned": int, "clear": int}],
}


def _matches(value, shape):
    if isinstance(shape, dict):
        return (isinstance(value, dict) and value.keys() == shape.keys() and
                all(_matches(value[key], field) for key, field in shape.items()))
    if isinstance(shape, list):
        return isinstance(value, list) and all(_matches(item, shape[0]) for item in value)
    if isinstance(shape, tuple):
        return any(_matches(value, option) for option in shape)
    if isinstance(shape, set):
        return isinstance(value, str) and value in shape
    if isinstance(shape, re.Pattern):
        return isinstance(value, str) and shape.fullmatch(value) is not None
    if isinstance(shape, type):
        return type(value) is shape
    return type(value) is type(shape) and value == shape


def _opaque(prefix):
    return prefix + "-" + uuid4().hex


def _home_kinds(decision):
    kinds = {home["kind"] or "unknown" for home in decision["homes"]}
    if not kinds and decision["disposition"] == "applied":
        kinds.add("unknown")
    return sorted(kinds)


def _snapshot(ledger, work):
    cutover = next((drain for drain in ledger.drains if drain["provenance"] == "native"), None)
    if cutover:
        anchor = drain_time(cutover).date()
    elif ledger.drains:
        anchor = min(drain_time(drain).date() for drain in ledger.drains)
    else:
        anchor = None

    def week(instant):
        return (instant.date() - anchor).days // 7

    def time_bucket(value):
        return None if value is None else week(_utc(value, "observation time"))

    drain_ids = {drain["drain_id"]: _opaque("d") for drain in ledger.drains}
    rule_ids = {decision["rule_key"]: _opaque("r") for drain in ledger.drains for decision in drain["decisions"]}
    incident_ids = {incident["queue_id"]: _opaque("i") for drain in ledger.drains for incident in drain["incidents"]}
    unresolved = {}
    drains = []
    native_sequence = 0
    for drain in ledger.drains:
        native = drain["provenance"] == "native"
        native_sequence += native
        incidents = []
        for incident in drain["incidents"]:
            assessment = incident["assessment"]
            incidents.append({
                "id": incident_ids[incident["queue_id"]],
                "captured_week": time_bucket(incident["captured_at"]),
                "observed_week": time_bucket(incident["observed_at"]),
                "assessment": {"status": assessment["status"],
                               "targets": [rule_ids[target] for target in assessment["targets"]]},
            })
        decisions = []
        for decision in drain["decisions"]:
            edges = []
            for edge in decision["edges"]:
                target = edge["target"]
                mapped = rule_ids.get(target)
                if mapped is None:
                    if drain["provenance"] != "migrated":
                        raise ArchiveError("export found an unresolved native edge")
                    if target not in unresolved:
                        unresolved[target] = _opaque("r")
                    mapped = unresolved[target]
                edges.append({"kind": edge["kind"], "target": mapped, "move_reason": edge.get("reason"),
                              "incident_ids": [incident_ids[key] for key in edge.get("queue_ids", [])]})
            decisions.append({
                "id": rule_ids[decision["rule_key"]], "disposition": decision["disposition"],
                "home_kinds": _home_kinds(decision), "incident_ids": [incident_ids[key] for key in decision["queue_ids"]],
                "edges": edges,
            })
        version = drain["workflow_version"]
        drains.append({
            "id": drain_ids[drain["drain_id"]], "provenance": drain["provenance"], "sequence": native_sequence if native else None,
            "week": week(drain_time(drain)), "workflow_version": version if version in WORKFLOW_VERSIONS else None,
            "decisions": decisions, "incidents": incidents,
        })
    payload = {
        "export_schema_version": EXPORT_SCHEMA_VERSION,
        "cutover_drain_id": drain_ids[cutover["drain_id"]] if cutover else None,
        "unresolved_migrated_rule_ids": list(unresolved.values()),
        "drains": drains,
    }
    if work is not None:
        counts = {}
        applied = applied_versions(ledger)
        for event in work:
            key = event["rule_key"]
            if key in applied:
                group = rule_ids[key], time_bucket(event["at"]), event["source"]
                counts.setdefault(group, Counter())[event["outcome"]] += 1
        outcomes = [
            {"rule_id": rule_id, "week": bucket, "source": source, "blocked": count["blocked"],
             "warned": count["warned"], "clear": count["clear"]}
            for (rule_id, bucket, source), count in sorted(counts.items())
        ]
        weeks = [time_bucket(event["at"]) for event in work] if anchor is not None else []
        payload["catches"] = {"coverage": "observed" if outcomes else "unknown", "outcomes": outcomes,
                              "cutoff_week": week(datetime.now(timezone.utc)) if anchor is not None else None,
                              "window": {"first_week": min(weeks), "last_week": max(weeks)} if weeks else None}
    return payload


def export(ledger, root, output, *, include_catches=False):
    work = None
    if include_catches:
        work, invalid = work_events(root)
        if invalid:
            raise ArchiveError(f"{invalid} catch segment(s) could not be read completely. "
                               "Repair them or export without --include-catches.")
    payload = _snapshot(ledger, work)
    shape = {**EXPORT_SHAPE, "catches": CATCH_SHAPE} if include_catches else EXPORT_SHAPE
    if not _matches(payload, shape):
        raise ArchiveError("export does not match the sharing schema")
    output = Path(output)
    fd, temporary = tempfile.mkstemp(prefix=".lessons-export-", dir=output.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, output)
    finally:
        Path(temporary).unlink(missing_ok=True)
