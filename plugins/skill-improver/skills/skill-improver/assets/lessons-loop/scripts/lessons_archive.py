"""Read Lessons Loop archives and validate the native JSONL format."""

from __future__ import annotations

import copy
from contextlib import contextmanager
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from typing import NamedTuple
from uuid import uuid4

EDGES = ("refines", "supersedes", "moves", "recurs", "reverses", "caused-by")

ID_RE = re.compile(r"^L\d+\.\d+$")
DRAIN_RE = re.compile(r"^##\s+(\d{4}-\d{2}-\d{2})")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
EDGE_RE = re.compile(r"\b(" + "|".join(EDGES) + r")\s+(L\d+\.\d+)\b")
QUEUE_TITLE_RE = re.compile(r"^###\s+(.+?)\s*$")
EMPTY = {"", "-", "—", "–", "n/a", "none"}



class Entry:
    __slots__ = ("id", "rule", "home", "commit", "edges", "drain", "declined")

    def __init__(self, id_, rule, home, commit, edges, drain):
        self.id = id_
        self.rule = rule
        self.home = home
        self.commit = commit
        self.edges = edges
        self.drain = drain
        self.declined = rule.lower().startswith("declined:")

    def __repr__(self):  # pragma: no cover - debugging aid
        return f"<Entry {self.id} {self.rule[:40]!r}>"


def _cells(line: str) -> list[str]:
    inner = line.strip()
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|"):
        inner = inner[:-1]
    return [c.strip() for c in inner.split("|")]


def _clean(cell: str) -> str:
    cell = cell.strip().strip("`").strip()
    return "" if cell.lower() in EMPTY else cell


def parse_legacy_archive(path: Path) -> list[Entry]:
    """Parse archive rows. Returns [] for a missing or unreadable file.

    Two defences against reading the archive's own documentation as data:
    fenced code blocks are skipped entirely, and a row only counts when it sits
    under a dated `## YYYY-MM-DD` drain heading and its first cell is an id.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []

    return _parse_legacy_text(text)


def _parse_legacy_text(text: str) -> list[Entry]:
    entries: list[Entry] = []
    in_fence = False
    fence_marker = ""
    drain = ""

    for line in text.splitlines():
        fence = FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            if not in_fence:
                in_fence, fence_marker = True, marker
            elif marker == fence_marker:
                in_fence, fence_marker = False, ""
            continue
        if in_fence:
            continue

        heading = DRAIN_RE.match(line)
        if heading:
            drain = heading.group(1)
            continue
        if line.startswith("## "):
            drain = ""
            continue
        if not drain or not line.lstrip().startswith("|"):
            continue

        cells = _cells(line)
        if len(cells) < 5 or not ID_RE.match(_clean(cells[0])):
            continue

        edges = EDGE_RE.findall(cells[4])
        entries.append(
            Entry(_clean(cells[0]), cells[1].strip(), _clean(cells[2]),
                  _clean(cells[3]), edges, drain)
        )
    return entries


def parse_legacy_queue(path: Path) -> list[str]:
    """Return open queue entry titles. [] for a missing or unreadable file."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []

    return legacy_queue_titles(text)


def _legacy_queue_headings(lines):
    in_fence = False
    fence_marker = ""
    in_open = False
    for index, line in enumerate(lines):
        fence = FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            if not in_fence:
                in_fence, fence_marker = True, marker
            elif marker == fence_marker:
                in_fence, fence_marker = False, ""
            continue
        if in_fence:
            continue
        if line.startswith("## "):
            in_open = line.strip().lower().startswith("## open")
            continue
        if not in_open:
            continue
        title = QUEUE_TITLE_RE.match(line)
        if title:
            yield index, title.group(1).strip()


def legacy_queue_titles(text):
    return [title for _, title in _legacy_queue_headings(text.splitlines())]


def legacy_queue_incidents(text):
    lines = text.splitlines()
    return [{"title": title, **_queue_metadata(lines[index + 1] if index + 1 < len(lines) else "")}
            for index, title in _legacy_queue_headings(lines)]


FORMAT_REL = ".claude/lessons-loop.json"
SCHEMA_VERSION = 1
RETIREMENTS = {"moves", "supersedes", "reverses"}
HOME_KINDS = ("hook", "test", "ci", "code", "skill", "instruction", "reference")
KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
SHA_RE = re.compile(r"[0-9a-f]{64}")
UTC_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)")
DRAIN_FIELDS = (
    "schema_version", "type", "provenance", "drain_id", "drain_seq", "drained_at",
    "workflow_version", "model", "incidents", "decisions",
)
DECISION_FIELDS = (
    "id", "rule_key", "disposition", "rule", "reason", "homes", "implementation_revision",
    "queue_ids", "edges",
)


class ArchiveError(ValueError):
    pass


def live_rules(entries):
    retired = {target for e in entries for kind, target in e.edges if kind in RETIREMENTS}
    return [e for e in entries if not e.declined and e.id not in retired]


def _edges_of(entry: Entry, kind: str) -> list[str]:
    return [t for k, t in entry.edges if k == kind]


def find_oscillations(entries: list[Entry]) -> list[list[str]]:
    """A `reverses` edge pointing at an entry that itself carries `reverses`."""
    by_id = {e.id: e for e in entries}
    chains = []
    for entry in entries:
        for target in _edges_of(entry, "reverses"):
            mid = by_id.get(target)
            if not mid:
                continue
            for tail in _edges_of(mid, "reverses"):
                chain = [entry.id, mid.id, tail]
                seen = set(chain)
                cursor = by_id.get(tail)
                while cursor:
                    nxt = _edges_of(cursor, "reverses")
                    if not nxt or nxt[0] in seen:
                        break
                    chain.append(nxt[0])
                    seen.add(nxt[0])
                    cursor = by_id.get(nxt[0])
                chains.append(chain)
    return chains


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ArchiveError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def _invalid_constant(value):
    raise ArchiveError(f"invalid JSON constant {value}")


def _json(text):
    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)


def archive_format(root: Path, *, native_archive=None) -> str:
    path = root / FORMAT_REL
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        if os.path.lexists(path):
            raise ArchiveError(f"cannot read {FORMAT_REL}: {exc}") from exc
        if native_archive is not None and os.path.lexists(native_archive):
            raise ArchiveError(f"{FORMAT_REL} is missing for the existing native archive {native_archive}") from exc
        return "legacy"
    except (OSError, UnicodeError) as exc:
        raise ArchiveError(f"cannot read {FORMAT_REL}: {exc}") from exc
    try:
        config = _json(text)
        if isinstance(config, dict) and config.get("archive_format") in ("legacy", "native"):
            return config["archive_format"]
    except (ValueError, RecursionError) as exc:
        raise ArchiveError(f"invalid {FORMAT_REL}: {exc}") from exc
    raise ArchiveError(f"{FORMAT_REL} must declare archive_format as legacy or native")


def native_path(legacy: Path) -> Path:
    return legacy.with_suffix(".jsonl")


def select_archive(root: Path, legacy: Path, *, validate_format=False) -> tuple[Path, str]:
    override = os.environ.get("LESSONS_ARCHIVE")
    if validate_format or not override:
        mode = archive_format(root, native_archive=native_path(legacy) if validate_format else None)
    if override:
        path = Path(override)
        return path, "native" if path.suffix.lower() == ".jsonl" else "legacy"
    return (native_path(legacy) if mode == "native" else legacy), mode


def _fields(obj, required, optional=()):
    if not isinstance(obj, dict):
        raise ArchiveError("expected an object")
    missing = set(required) - obj.keys()
    extra = obj.keys() - set(required) - set(optional)
    if missing or extra:
        raise ArchiveError(f"missing fields {sorted(missing)}, unexpected fields {sorted(extra)}")


def _list(value, name):
    if not isinstance(value, list):
        raise ArchiveError(f"{name} must be a list")
    return value


def _text(value, name, *, nullable=False, pattern=None):
    if nullable and value is None:
        return value
    if not isinstance(value, str) or not value.strip() or (pattern and not pattern.fullmatch(value)):
        raise ArchiveError(f"invalid {name}")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise ArchiveError(f"invalid Unicode in {name}") from exc
    return value


def _ids(value, name):
    items = [_text(item, name, pattern=KEY_RE) for item in _list(value, name)]
    if len(set(items)) != len(items):
        raise ArchiveError(f"duplicate {name}")
    return set(items)


def _positive(value, name):
    if type(value) is not int or value < 1:
        raise ArchiveError(f"{name} must be a positive integer")


def _utc(value, name):
    _text(value, name, pattern=UTC_RE)
    normalized = re.sub(r"\.([0-9]+)", lambda match: "." + match[1].ljust(6, "0"), value)
    try:
        return datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ArchiveError(f"invalid {name}") from exc


def _date(value):
    _text(value, "source date", pattern=re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}"))
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ArchiveError("invalid source date") from exc


def _model(model):
    if model is not None:
        _fields(model, ("name", "source"))
        _text(model["name"], "model name")
        _text(model["source"], "model source")


def _headers(record):
    if (not isinstance(record, dict) or type(record.get("schema_version")) is not int
            or record["schema_version"] != SCHEMA_VERSION):
        raise ArchiveError("expected a record with schema_version 1")


def _incident_times(captured_at, observed_at, published=None):
    if captured_at is None:
        if observed_at is not None:
            raise ArchiveError("an adopted entry with unknown capture time must have unknown observation time")
        return
    captured = _utc(captured_at, "captured_at")
    if published is not None and captured > published:
        raise ArchiveError("captured_at is after publication")
    if observed_at is not None and _utc(observed_at, "observed_at") > captured:
        raise ArchiveError("observed_at is after captured_at")


def _incident(incident, published):
    _fields(incident, ("queue_id", "captured_at", "observed_at", "title", "assessment"), ("body",))
    key = _text(incident["queue_id"], "queue_id", pattern=KEY_RE)
    _text(incident["title"], "incident title")
    if "body" in incident:
        _text(incident["body"], "incident body")
    _incident_times(incident["captured_at"], incident["observed_at"], published)
    assessment = incident["assessment"]
    _fields(assessment, ("status", "targets"))
    targets = _ids(assessment["targets"], "assessment target")
    status = assessment["status"]
    if status not in ("matched", "none_found", "unknown") or bool(targets) != (status == "matched"):
        raise ArchiveError(f"invalid assessment for {key}")
    return key, targets


def _homes(decision, migrated):
    homes = _list(decision["homes"], "homes")
    paths = set()
    for home in homes:
        _fields(home, ("kind", "path"))
        if home["kind"] not in HOME_KINDS and not (migrated and home["kind"] is None):
            raise ArchiveError("invalid home kind")
        path = _text(home["path"], "home path")
        if path in paths:
            raise ArchiveError(f"duplicate home path {path!r}")
        paths.add(path)
    if decision["disposition"] == "declined":
        if homes or decision["rule"] is not None:
            raise ArchiveError("a decline has a reason and no rule or homes")
        _text(decision["reason"], "decline reason")
    elif decision["disposition"] == "applied":
        _text(decision["rule"], "rule")
        _text(decision["reason"], "decision reason", nullable=True)
        if not homes and not migrated:
            raise ArchiveError("an applied native rule needs a home")
    else:
        raise ArchiveError("invalid disposition")


def _legacy_edge_pairs(raw):
    return list(dict.fromkeys(EDGE_RE.findall(raw)))


def _check_edges(decision, prior, sequence, assessments, migrated, *, corrected=False):
    key = decision["rule_key"]
    consumed = set(decision["queue_ids"])
    seen = set()
    assessed = {(queue_id, target) for queue_id in consumed for target in assessments[queue_id]}
    recurring = set()
    failures = set()
    for edge in _list(decision["edges"], "edges"):
        _fields(edge, ("kind", "target"), ("reason", "rationale", "queue_ids") if not migrated else ())
        kind = edge["kind"]
        target = _text(edge["target"], "edge target", pattern=KEY_RE)
        if kind not in EDGES:
            raise ArchiveError(f"invalid edge kind {kind!r}")
        if (kind, target) in seen:
            raise ArchiveError(f"{key} has a duplicate {kind} edge to {target}")
        seen.add((kind, target))
        if (not migrated or corrected) and decision["disposition"] == "declined" and kind in RETIREMENTS:
            raise ArchiveError("a declined decision cannot retire a rule")
        if migrated and (not target.startswith("legacy-") or not ID_RE.fullmatch(target[7:])):
            raise ArchiveError("a migrated edge must use a legacy rule key")
        if migrated and not corrected:
            continue
        if target == key or target not in prior:
            raise ArchiveError(f"{key} has a self, forward, or unresolved {kind} target {target}")
        if migrated:
            continue
        if kind == "moves":
            if edge.get("reason") == "failure":
                _fields(edge, ("kind", "target", "reason"))
                failures.add(target)
            elif edge.get("reason") == "refactor":
                _fields(edge, ("kind", "target", "reason", "rationale"))
                _text(edge["rationale"], "refactor rationale")
            else:
                raise ArchiveError(f"{key} moves {target} without a valid reason")
        elif kind == "recurs":
            _fields(edge, ("kind", "target", "queue_ids"))
            evidence = _ids(edge["queue_ids"], "recurrence queue_id")
            previous_seq, applied = prior[target]
            if not applied or previous_seq == sequence:
                raise ArchiveError(f"{key} recurs must target an applied rule from an earlier drain")
            if not evidence or not evidence <= consumed:
                raise ArchiveError(f"{key} recurs to {target} needs evidence from its consumed incidents")
            recurring.update((queue_id, target) for queue_id in evidence)
        else:
            _fields(edge, ("kind", "target"))
    if failures - {target for _, target in recurring}:
        raise ArchiveError(f"{key} has a failure move without same-target recurrence evidence")
    if assessed != recurring:
        raise ArchiveError(f"{key} assessment and recurrence pairs differ")


class _Validation:
    def __init__(self, corrected_edges=()):
        self.corrected_edges = set(corrected_edges)
        self.decisions = {}
        self.display_ids = set()
        self.queue_ids = set()
        self.next_seq = 1
        self.last_publication = None
        self.last_source_line = None
        self.source_hash = None
        self.last_source_date = None

    def _migrated(self, drain):
        source = drain["source"]
        _fields(source, ("date", "heading", "line", "archive_sha256"))
        _date(source["date"])
        if self.last_source_date is not None and source["date"] < self.last_source_date:
            raise ArchiveError("migrated drain source dates are out of order")
        self.last_source_date = source["date"]
        _text(source["heading"], "source heading")
        heading = DRAIN_RE.match(source["heading"])
        if not heading or heading.group(1) != source["date"]:
            raise ArchiveError("source heading has a different date")
        line = source["line"]
        _positive(line, "source line")
        digest = _text(source["archive_sha256"], "source hash", pattern=SHA_RE)
        if (self.last_publication is not None or (self.last_source_line is not None and
                (line >= self.last_source_line or digest != self.source_hash))):
            raise ArchiveError("migrated drains must precede native drains in reverse source section order")
        self.last_source_line, self.source_hash = line, digest
        if any(drain[field] is not None for field in ("drain_seq", "drained_at", "workflow_version", "model")):
            raise ArchiveError("a migrated drain cannot claim native publication metadata")
        if drain["incidents"] != []:
            raise ArchiveError("a migrated drain cannot claim captured incidents")

    def drain(self, drain):
        migrated = drain.get("provenance") == "migrated"
        _fields(drain, DRAIN_FIELDS + ("source",) if migrated else DRAIN_FIELDS,
                () if migrated else ("related_queue_ids",))
        if drain["provenance"] not in ("native", "migrated"):
            raise ArchiveError("invalid drain provenance")
        sequence = drain["drain_seq"]
        assessments = {}
        previous_heading = self.last_source_line
        if migrated:
            self._migrated(drain)
        else:
            if type(sequence) is not int or sequence != self.next_seq:
                collision = "sequence collision: " if type(sequence) is int and sequence < self.next_seq else ""
                raise ArchiveError(f"{collision}expected drain_seq {self.next_seq}, got {sequence!r}")
            self.next_seq += 1
            published = _utc(drain["drained_at"], "drained_at")
            if self.last_publication is not None and published < self.last_publication:
                raise ArchiveError("drained_at moved backwards")
            self.last_publication = published
            _text(drain["workflow_version"], "workflow_version")
            _model(drain["model"])
            for incident in _list(drain["incidents"], "incidents"):
                key, targets = _incident(incident, published)
                if key in self.queue_ids or key in assessments:
                    raise ArchiveError(f"repeated consumption of {key}")
                assessments[key] = targets
            related = _ids(drain.get("related_queue_ids", []), "related queue_id")
            if related & (self.queue_ids | assessments.keys()):
                raise ArchiveError("a related queued entry must still be pending at publication")

        decisions = _list(drain["decisions"], "decisions")
        if not decisions:
            raise ArchiveError("a drain needs at least one decision")
        consumed = set()
        for ordinal, decision in enumerate(decisions, 1):
            self._decision(decision, ordinal, sequence, assessments, consumed, migrated, drain)
        if migrated and previous_heading is not None and decisions[-1]["legacy"]["line"] >= previous_heading:
            raise ArchiveError("migrated source sections overlap")
        if consumed != assessments.keys():
            raise ArchiveError("each incident must be consumed by one decision in its drain")
        self.queue_ids.update(consumed)

    def _decision(self, decision, ordinal, sequence, assessments, consumed, migrated, drain):
        _fields(decision, DECISION_FIELDS + ("legacy",) if migrated else DECISION_FIELDS)
        display = _text(decision["id"], "display id", pattern=ID_RE)
        key = _text(decision["rule_key"], "rule_key", pattern=KEY_RE)
        if display in self.display_ids or key in self.decisions:
            raise ArchiveError(f"duplicate decision ID or rule key {display} ({key})")
        if migrated:
            legacy = decision["legacy"]
            _fields(legacy, ("line", "edge_text"), ("home_text", "homes_corrected"))
            if "home_text" in legacy and not isinstance(legacy["home_text"], str):
                raise ArchiveError(f"invalid source row for {display}")
            _positive(legacy["line"], "legacy row line")
            previous_line = (drain["decisions"][ordinal - 2]["legacy"]["line"] if ordinal > 1
                             else drain["source"]["line"])
            if (legacy["line"] <= previous_line or key != f"legacy-{display}"
                    or not isinstance(legacy["edge_text"], str)):
                raise ArchiveError(f"invalid source row for {display}")
            self.next_seq = max(self.next_seq, int(display[1:].split(".")[0]) + 1)
        elif display != f"L{sequence}.{ordinal}" or key.startswith("legacy-") or ID_RE.fullmatch(key):
            raise ArchiveError(f"invalid native display ID or rule key for decision {ordinal}")
        _homes(decision, migrated)
        _text(decision["implementation_revision"], "implementation_revision", nullable=True)
        assigned = _ids(decision["queue_ids"], "consumed queue_id")
        if assigned & consumed or not assigned <= assessments.keys():
            raise ArchiveError(f"{display} repeats or names an unknown consumed queue_id")
        _check_edges(decision, self.decisions, sequence, assessments, migrated,
                     corrected=key in self.corrected_edges)
        consumed.update(assigned)
        self.display_ids.add(display)
        self.decisions[key] = sequence, decision["disposition"] == "applied"


def _correct(drain, correction):
    entities = {
        "decision": ("decisions", "rule_key", ("rule", "reason", "homes", "implementation_revision", "edges")),
        "incident": ("incidents", "queue_id", ("observed_at", "assessment", "title", "body")),
    }
    changes = _list(correction["changes"], "changes")
    if not changes:
        raise ArchiveError("a correction needs at least one change")
    seen = set()
    for change in changes:
        _fields(change, ("type", "target", "set"))
        kind = change["type"]
        target = _text(change["target"], "correction target", pattern=KEY_RE)
        if not isinstance(kind, str) or kind not in ("drain", *entities):
            raise ArchiveError("invalid correction change type")
        if (kind, target) in seen:
            raise ArchiveError(f"duplicate correction change for {target}")
        seen.add((kind, target))
        if kind == "drain":
            entity = drain if target == drain["drain_id"] else None
            allowed = ("model",)
        else:
            collection, identity, allowed = entities[kind]
            entity = next((item for item in drain[collection] if item[identity] == target), None)
        if entity is None:
            raise ArchiveError(f"unknown {kind} correction target {target}")
        fields = change["set"]
        _fields(fields, (), allowed)
        if not fields:
            raise ArchiveError(f"empty correction for {target}")
        entity.update(fields)
        if "homes" in fields and isinstance(entity.get("legacy"), dict):
            entity["legacy"].pop("home_text", None)
            entity["legacy"]["homes_corrected"] = True


class NativeArchive:
    def __init__(self, data, records, drains, next_drain_seq):
        self.data = data
        self.records = records
        self.drains = drains
        self.next_drain_seq = next_drain_seq

    def entries(self):
        ids = {d["rule_key"]: d["id"] for r in self.drains for d in r["decisions"]}
        entries = []
        for drain in reversed(self.drains):
            timestamp = drain["source"]["date"] if drain["provenance"] == "migrated" else drain["drained_at"]
            for d in drain["decisions"]:
                edges = [(e["kind"], ids.get(e["target"], e["target"])) for e in d["edges"]]
                rule = d["rule"] or f"declined: {d['reason']}"
                home = d.get("legacy", {}).get("home_text")
                if home is None:
                    home = ", ".join(h["path"] for h in d["homes"])
                entry = Entry(d["id"], rule, home,
                              d["implementation_revision"] or "", edges, timestamp)
                entry.declined = d["disposition"] == "declined"
                entries.append(entry)
        return entries

    def resolve_rule(self, query):
        _text(query, "rule ID or prefix", pattern=KEY_RE)
        decisions = [d for drain in self.drains for d in drain["decisions"]]
        for decision in decisions:
            if query in (decision["id"], decision["rule_key"]):
                return decision["id"]
        matches = [d["id"] for d in decisions if d["rule_key"].startswith(query) or d["id"].startswith(query)]
        if len(matches) != 1:
            raise ArchiveError(f"{'ambiguous' if matches else 'unknown'} rule ID or prefix {query!r}")
        return matches[0]

    def recurrences(self):
        entries = self.entries()
        live = {entry.id: entry for entry in live_rules(entries)}
        prior = {}
        groups = {}
        for drain in self.drains:
            for decision in drain["decisions"]:
                for edge in decision["edges"]:
                    target = prior.get(edge["target"])
                    if (edge["kind"] != "recurs" or target is None or
                            target["id"] not in live or target["disposition"] != "applied"):
                        continue
                    group = groups.setdefault(target["id"], (set(), set()))
                    if drain["provenance"] == "migrated":
                        group[1].add(decision["id"])
                    else:
                        group[0].update(edge["queue_ids"])
            prior.update((decision["rule_key"], decision) for decision in drain["decisions"])
        return [(live[key], incidents, migrated) for key, (incidents, migrated) in sorted(groups.items())]

    def diagnostics(self):
        prior = set()
        for drain in self.drains:
            if drain["provenance"] != "migrated":
                continue
            for decision in drain["decisions"]:
                raw = decision["legacy"]["edge_text"]
                original = EDGE_RE.findall(raw)
                rest = EDGE_RE.sub("", raw).strip(" ,;`")
                if rest.lower() not in EMPTY:
                    yield f"{decision['id']} has unparsed legacy edge text {raw!r}"
                if len(original) != len(set(original)):
                    yield f"{decision['id']} has duplicate legacy edges"
                for edge in decision["edges"]:
                    if edge["target"] not in prior:
                        label = edge["target"].removeprefix("legacy-")
                        yield f"{decision['id']} has a non-backward or unresolved legacy {edge['kind']} edge to {label}"
                prior.add(decision["rule_key"])


def validate_native(data: bytes) -> NativeArchive:
    if data and not data.endswith(b"\n"):
        raise ArchiveError("JSONL must end with a newline")
    records, drains = [], {}
    record_ids = set()
    validation = _Validation()
    corrected_edges = set()
    last_correction = None
    for lineno, line in enumerate(data.split(b"\n")[:-1], 1):
        try:
            record = _json(line.decode("utf-8"))
            _headers(record)
            if record.get("type") == "drain":
                key = _text(record.get("drain_id"), "drain_id", pattern=SHA_RE)
                if key in record_ids:
                    raise ArchiveError(f"duplicate record ID {key}")
                validation.drain(record)
                if record["provenance"] == "native" and key != native_drain_id(record):
                    raise ArchiveError("drain ID does not match the published candidate")
                drains[key] = record
            elif record.get("type") == "correction":
                _fields(record, ("schema_version", "type", "correction_id", "target_drain_id",
                                 "corrected_at", "reason", "changes"))
                key = _text(record["correction_id"], "correction_id", pattern=SHA_RE)
                if key in record_ids:
                    raise ArchiveError(f"duplicate record ID {key}")
                corrected_at = _utc(record["corrected_at"], "corrected_at")
                _text(record["reason"], "correction reason")
                target = _text(record["target_drain_id"], "target_drain_id", pattern=SHA_RE)
                if target not in drains:
                    raise ArchiveError("a correction must target an earlier drain")
                corrected = copy.deepcopy(drains[target])
                boundary = (_utc(corrected["drained_at"], "drained_at") if corrected["provenance"] == "native"
                            else datetime.fromisoformat(corrected["source"]["date"] + "T00:00:00+00:00"))
                if corrected_at < boundary or (last_correction is not None and corrected_at < last_correction):
                    raise ArchiveError("correction timestamp precedes its target or a preceding correction")
                last_correction = corrected_at
                _correct(corrected, record)
                corrected_edges.update(change["target"] for change in record["changes"]
                                       if change["type"] == "decision" and "edges" in change["set"])
                drains[target] = corrected
                validation = _Validation(corrected_edges)
                for drain in drains.values():
                    validation.drain(drain)
            else:
                raise ArchiveError("unknown record type")
        except (ValueError, RecursionError) as exc:
            raise ArchiveError(f"line {lineno}: {exc}") from exc
        record_ids.add(key)
        records.append(record)
    for drain in drains.values():
        if drain["provenance"] == "migrated":
            for decision in drain["decisions"]:
                _derive_migrated_kinds(decision)
    return NativeArchive(data, records, list(drains.values()), validation.next_seq)


def _derive_migrated_kinds(decision):
    """1.5.0 migrations stored one home with kind None for every compound v1.4 cell; read its kinds now."""
    if (len(decision["homes"]) != 1 or decision["homes"][0]["kind"] is not None
            or decision["legacy"].get("homes_corrected")):
        return
    text = decision["homes"][0]["path"]
    # _clean() stripped an unknown number of outer backticks; read every restoration, keep the richest.
    homes = max((legacy_homes(raw) for raw in (text, f"`{text}`", f"`{text}", f"{text}`")), key=len)
    if homes:
        decision["homes"] = homes
        decision["legacy"] = {**decision["legacy"], "home_text": text}


def read_native(path: Path) -> NativeArchive:
    try:
        return validate_native(path.read_bytes())
    except (OSError, ArchiveError) as exc:
        raise ArchiveError(f"{path}: {exc}") from exc


def encode_record(record) -> bytes:
    return (json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            + "\n").encode("utf-8")


LEGACY_HEADER = ["id", "rule", "home", "commit", "edges"]
TABLE_SEPARATOR = re.compile(r":?-{3,}:?")
LIST_MARK = r"(?:[-*+]|\d+[.)])"
ROW_MARKER = re.compile(rf"^\s*(?:\|\s*L\d|(?:{LIST_MARK}|#{{1,6}})\s+(?:\*\*|`)?L\d+(?:\.\d+|[-–]\d+)(?:[:|]|`|\*\*|\s+[—–]))")
FORMAT_SECTIONS = {"Row format", "Edge vocabulary", "The oscillation rule", "Native JSONL archive (schema 1)"}
LEGACY_BULLET = re.compile(rf"^\s*{LIST_MARK}\s+")
DRAIN_NUMBER = re.compile(r"\bdrain\s+(\d+)\b", re.I)
NUMBERED_NOTE = re.compile(rf"^\s*{LIST_MARK}\s+(L\d+\.\d+):")


def _legacy_rows(text):
    sections = []
    numbered_notes = []
    fence = None
    section = None
    state = "outside"
    format_section = False
    for lineno, line in enumerate(text.splitlines(), 1):
        fenced = FENCE_RE.match(line)
        if fenced:
            marker = fenced.group(1)
            if fence is None:
                fence = marker
            elif marker == fence:
                fence = None
            continue
        if fence is not None:
            continue
        heading = DRAIN_RE.match(line)
        if heading:
            if sections and heading.group(1) > sections[-1]["date"]:
                raise ArchiveError(f"line {lineno}: shipped table drains must be newest first")
            if sections and heading.group(1) == sections[-1]["date"]:
                prior = DRAIN_NUMBER.search(sections[-1]["heading"])
                number = DRAIN_NUMBER.search(line)
                if not prior or not number or int(prior[1]) <= int(number[1]):
                    raise ArchiveError(f"line {lineno}: same-day drains need descending drain numbers")
            format_section = False
            section = {"date": heading.group(1), "line": lineno, "heading": line, "rows": []}
            sections.append(section)
            state = "before"
            continue
        if line.startswith("## "):
            section = None
            state = "outside"
            title = line[3:].strip()
            format_section = title in FORMAT_SECTIONS
            if not format_section and title != "Applied":
                raise ArchiveError(f"line {lineno}: unrecognized section outside the shipped table format")
        if section is None and not format_section and LEGACY_BULLET.match(line):
            raise ArchiveError(f"line {lineno}: unaccounted lesson outside the shipped table format")
        if line.lstrip().startswith("|"):
            cells = _cells(line)
            if state == "before" and [c.lower() for c in cells] == LEGACY_HEADER:
                state = "separator"
                continue
            if state == "separator" and len(cells) == 5 and all(TABLE_SEPARATOR.fullmatch(c) for c in cells):
                state = "rows"
                continue
            if state == "rows" and len(cells) == 5 and ID_RE.fullmatch(_clean(cells[0])):
                section["rows"].append((lineno, cells))
                continue
        if state in ("separator", "rows") and line.strip():
            state = "after"
        marked = ROW_MARKER.match(line)
        note = NUMBERED_NOTE.match(line) if marked and section is not None and section["rows"] else None
        if note:
            numbered_notes.append((lineno, note[1]))
            continue
        if marked or (section is not None and line.lstrip().startswith("|")):
            raise ArchiveError(f"line {lineno}: unaccounted row outside the shipped table format")
        if not line.strip() and state == "rows":
            state = "after"
    if fence is not None:
        raise ArchiveError("unclosed fenced block in the legacy archive")
    if not sections and text.strip() and not re.search(r"(?m)^_No drains yet\._\s*$", text):
        raise ArchiveError("no shipped table drains or empty archive marker found")
    for section in sections:
        if not section["rows"]:
            raise ArchiveError(f"line {section['line']}: dated section has no rows in the shipped table format")
    known = {_clean(cells[0]) for section in sections for _, cells in section["rows"]}
    for lineno, key in numbered_notes:
        if key not in known:
            raise ArchiveError(f"line {lineno}: unimported lesson {key} outside the shipped table format")
    return sections


def path_home_kind(path):
    if any(c.isspace() for c in path) or "," in path:
        return None
    if path.startswith((".claude/hooks/", ".git/hooks/")):
        return "hook"
    if path.startswith(".github/workflows/"):
        return "ci"
    if path.startswith(("tests/", "test/")) and path.endswith(".py"):
        return "test"
    if Path(path).name in ("AGENTS.md", "CLAUDE.md"):
        return "instruction"
    if Path(path).name == "SKILL.md":
        return "skill"
    if path.startswith(("docs/", "doc/", "documentation/")) and path.endswith(".md"):
        return "reference"
    return None


LEGACY_TOKEN = re.compile(r"`([^`]+)`")
LEGACY_BARE = re.compile(r"(?<![\w/.:-])((?:~/|\.?[\w-]+/)(?:[\w.-]+/)*[\w.-]+\.[A-Za-z0-9]+|[\w-]+\.(?:py|sh|md|toml)|Makefile|justfile)(?![\w/])")
CODE_SUFFIXES = (".py", ".sh", ".ts", ".tsx", ".js", ".mjs", ".rs", ".go", ".rb", ".toml", ".json", ".yml", ".yaml")


def _token_kind(token):
    name = Path(token).name
    low = token.lower()
    if low.startswith("~/"):
        low = low[2:]
    if "://" in token:
        return None
    if (low.startswith((".claude/hooks/", ".git/hooks/", ".githooks/")) or "/hooks/" in low
            or name in (".pre-commit-config.yaml", "lefthook.yml")):
        return "hook"
    if low.startswith(".github/workflows/") or name in ("Makefile", "justfile", "noxfile.py", "tox.ini"):
        return "ci"
    if (low.startswith(("tests/", "test/")) or "/tests/" in low or name.startswith("test_")
            or name.endswith(("_test.py", "_tests.py", ".test.ts", ".test.js", ".spec.ts")) or name == "conftest.py"):
        return "test"
    if name == "SKILL.md" or (low.startswith((".claude/skills/", ".claude/agents/", ".claude/commands/"))
                              and low.endswith(".md")):
        return "skill"
    if name in ("AGENTS.md", "CLAUDE.md"):
        return "instruction"
    if low.endswith(CODE_SUFFIXES) or "/scripts/" in low or low.startswith(("scripts/", "bin/")):
        return "code"
    if low.endswith(".md"):
        return "reference"
    return None


def legacy_homes(raw_cell):
    """Homes of a migrated v1.4 row: one per artefact its home cell names, each with its own kind.

    v1.4 cells often name several artefacts (`scripts/x.py` (`fn`) + a SKILL.md); keeping each one
    preserves pure-versus-mixed placement. Backticked spans are read from the raw cell, before the
    outer backticks are stripped. "make gate" counts as the CI gate. Returns [] when nothing is recognised.
    """
    homes, seen = [], set()

    def add(path, kind):
        if path not in seen:
            seen.add(path)
            homes.append({"kind": kind, "path": path})

    spans = [m.group(1).strip() for m in LEGACY_TOKEN.finditer(raw_cell)]
    outside = LEGACY_TOKEN.sub(" ", raw_cell)
    for span in spans:
        first = span.split()[0] if span.split() else ""
        kind = _token_kind(first)
        if kind:
            add(first, kind)
        elif re.fullmatch(r"make (?:gate|check|test|ci|lint|verify)", span.strip()):
            add(span.strip(), "ci")
    if not spans and raw_cell.strip() and not any(c.isspace() for c in raw_cell.strip()):
        kind = _token_kind(raw_cell.strip())
        if kind:
            add(raw_cell.strip(), kind)
    for match in LEGACY_BARE.finditer(outside):
        kind = _token_kind(match.group(1))
        if kind:
            add(match.group(1), kind)
    for target in re.findall(r"\bmake (gate|check|test|ci|lint|verify)\b", outside):
        add(f"make {target}", "ci")
    return homes


def migrate_table(data: bytes) -> NativeArchive:
    try:
        text = data.decode("utf-8")
    except UnicodeError as exc:
        raise ArchiveError("legacy archive is not UTF-8") from exc
    digest = hashlib.sha256(data).hexdigest()
    records = []
    for section in reversed(_legacy_rows(text)):
        rows = section.pop("rows")
        decisions = []
        for line, (id_cell, rule, raw_home, commit, edges) in rows:
            display = _clean(id_cell)
            home = _clean(raw_home)
            declined = rule.lower().startswith("declined:")
            homes, legacy = [], {"line": line, "edge_text": edges}
            if home and not declined:
                homes = legacy_homes(raw_home)
                if len(homes) == 1 and homes[0]["path"] == home:
                    pass
                elif homes:
                    legacy["home_text"] = home
                else:
                    homes = [{"kind": path_home_kind(home), "path": home}]
            decisions.append({
                "id": display, "rule_key": f"legacy-{display}", "disposition": "declined" if declined else "applied",
                "rule": None if declined else rule, "reason": rule.partition(":")[2].strip() if declined else None,
                "homes": homes,
                "implementation_revision": _clean(commit) or None, "queue_ids": [],
                "edges": [{"kind": kind, "target": f"legacy-{target}"} for kind, target in _legacy_edge_pairs(edges)],
                "legacy": legacy,
            })
        drain_id = hashlib.sha256(f"legacy:{digest}:{section['line']}".encode("ascii")).hexdigest()
        records.append({
            "schema_version": SCHEMA_VERSION, "type": "drain", "provenance": "migrated",
            "drain_id": drain_id, "drain_seq": None, "drained_at": None, "workflow_version": None,
            "model": None, "incidents": [], "decisions": decisions,
            "source": {**section, "archive_sha256": digest},
        })
    ledger = validate_native(b"".join(map(encode_record, records)))
    original = [(e.id, e.rule, e.home) for e in live_rules(_parse_legacy_text(text))]
    staged = [(e.id, e.rule, e.home) for e in live_rules(ledger.entries())]
    if staged != original:
        raise ArchiveError("shipped table import changed the live-rule projection")
    return ledger


CAPTURE_RECEIPT = "LESSONS_CAPTURE_V1"
QUEUE_ID_FIELDS = ("queue_id", "captured_at", "observed_at")
QUEUE_COMMENT = "<!-- lessons-loop: "
OPEN_HEADING = re.compile(r"^##\s+Open\s*$", re.I)
SECTION_HEADING = re.compile(r"^#{1,2}\s")
QUEUE_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


class QueueEntry(NamedTuple):
    start: int
    end: int
    after_title: int
    incident: dict
    digest: str


def _queue_structure(text):
    section_end = None
    headings = []
    fence = None
    offset = 0
    in_open = False
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        end = offset + len(line)
        marker = QUEUE_FENCE.match(content)
        if marker:
            code, suffix = marker.groups()
            if fence is None:
                fence = code
            elif code.startswith(fence) and not suffix.strip():
                fence = None
        elif fence is None:
            if OPEN_HEADING.fullmatch(content):
                if section_end is not None or in_open:
                    raise ArchiveError("the queue has more than one ## Open section")
                in_open = True
            elif in_open and SECTION_HEADING.match(content):
                section_end = offset
                in_open = False
            elif in_open:
                title = QUEUE_TITLE_RE.fullmatch(content)
                if title:
                    headings.append((offset, end, title[1].strip()))
        offset = end
    if in_open and fence is not None:
        raise ArchiveError("an unclosed code fence in the open queue")
    if section_end is None and not in_open:
        raise ArchiveError("the queue needs an ## Open section")
    return len(text) if in_open else section_end, headings


def _queue_metadata(line):
    if not line.startswith(QUEUE_COMMENT):
        return {}
    line = line.rstrip()
    if not line.endswith(" -->"):
        raise ArchiveError("malformed queue metadata comment")
    metadata = _json(line[len(QUEUE_COMMENT):-4])
    _fields(metadata, QUEUE_ID_FIELDS)
    _text(metadata["queue_id"], "queue_id", pattern=KEY_RE)
    _incident_times(metadata["captured_at"], metadata["observed_at"])
    return metadata


def parse_native_queue(text):
    end, headings = _queue_structure(text)
    entries = []
    known = set()
    for i, (start, after_title, title) in enumerate(headings):
        stop = headings[i + 1][0] if i + 1 < len(headings) else end
        raw_body = text[after_title:stop]
        first, _, remainder = raw_body.partition("\n")
        incident = {"title": title}
        metadata = _queue_metadata(first)
        if metadata:
            key = metadata["queue_id"]
            if key in known:
                raise ArchiveError(f"duplicate queue ID {key}")
            known.add(key)
            incident.update(metadata)
            raw_body = remainder
        if ("queue_id" not in incident and title == "Example — a documented check that was prose, not code"
                and raw_body.rstrip().endswith("<!-- Delete the example entry above once you have written a real one. -->")):
            continue
        body = raw_body.strip("\r\n")
        if body.strip():
            incident["body"] = body
        digest = sha256(text[start:stop].rstrip("\r\n").encode("utf-8"))
        entries.append(QueueEntry(start, stop, after_title, incident, digest))
    return end, entries


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def read_queue(path):
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return "# Lessons — queue\n\n## Open\n"
    except (OSError, UnicodeError) as exc:
        raise ArchiveError(f"{path}: {exc}") from exc


def lock_path(path):
    path = path.resolve()
    return path.with_name(f".{path.name}.lock")


@contextmanager
def project_lock(root, *, exclusive, wait=True):
    import fcntl

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(fd, flags if wait else flags | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ArchiveError("Lessons Loop installation in progress; retry after it finishes") from exc
        yield
    finally:
        os.close(fd)


@contextmanager
def queue_lock(path):
    try:
        import fcntl
    except ImportError as exc:
        raise ArchiveError("native queue writes require file locking") from exc
    fd = os.open(lock_path(path), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def shared_archive_mode(mode, owner, group, queue):
    if owner != queue.st_uid and not queue.st_mode & stat.S_IROTH:
        raise ArchiveError("cannot publish a private queue to an archive with a different owner")
    mask = 0o666 if group == queue.st_gid else 0o600
    return stat.S_IMODE(mode) & stat.S_IMODE(queue.st_mode) & mask


def preserve_ownership(fd, owner, group, mode):
    temp = os.fstat(fd)
    if (temp.st_uid, temp.st_gid) == (owner, group):
        return mode
    try:
        os.fchown(fd, owner if temp.st_uid != owner else -1, group)
    except PermissionError:
        if temp.st_uid != owner:
            raise
        return mode & 0o700
    return mode


def replace_bytes(path, data, *, maximum_mode=0o777):
    path = path.resolve()
    original = path.stat() if path.exists() else None
    mode = (stat.S_IMODE(original.st_mode) if original else 0o600) & maximum_mode
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            if original:
                mode = preserve_ownership(handle.fileno(), original.st_uid, original.st_gid, mode)
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temp).unlink(missing_ok=True)


def _newline(text):
    return "\r\n" if "\r\n" in text else "\n"


def _metadata_line(metadata, newline):
    return QUEUE_COMMENT + encode_record(metadata).decode("utf-8").rstrip("\n") + " -->" + newline


OP_ID_RE = re.compile(r"[\x21-\x7e]{1,200}")
HOOKS_REL = ".claude/hooks"


def op_queue_id(op_id):
    """The queue id a capture with this operation id always gets: the same id, however often it is replayed."""
    if not isinstance(op_id, str) or not OP_ID_RE.fullmatch(op_id):
        raise ArchiveError("op-id must be 1 to 200 printable characters without spaces")
    return "q-" + hashlib.sha256(("lessons-op-v1:" + op_id).encode("utf-8")).hexdigest()[:32]


def _same_entry(incident, title, body):
    return (incident.get("title") == title
            and incident.get("body", "").replace("\r\n", "\n") == body.replace("\r\n", "\n"))


def _receipt(queue_id, title):
    return f"{CAPTURE_RECEIPT} {queue_id} {json.dumps(title, ensure_ascii=False)}"


def _archived_incident(archive_path, queue_id):
    if archive_path is None or not Path(archive_path).is_file():
        return None
    for drain in read_native(Path(archive_path)).drains:
        for incident in drain["incidents"]:
            if incident["queue_id"] == queue_id:
                return incident
    return None


def _pending_entries(archive_path, entries):
    consumed = set()
    if archive_path is not None and Path(archive_path).is_file():
        consumed = consumed_queue_ids(read_native(Path(archive_path)))
    return [e for e in entries if e.incident.get("queue_id") not in consumed]


def _runtime(root):
    """The detector's runtime module, which knows where this checkout's state lives, or None when not installed."""
    import importlib.util

    for base in (Path(root) / HOOKS_REL if root else None, Path(__file__).resolve().parent.parent / "hooks"):
        path = base / "lessons_runtime.py" if base else None
        if path is not None and path.is_file():
            try:
                spec = importlib.util.spec_from_file_location("lessons_runtime_funnel", path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return module
            except Exception:
                return None
    return None


def funnel_state(root):
    """(runtime module, this checkout's state directory) when detection was ever enabled here, else None."""
    runtime = _runtime(root)
    if runtime is None or not hasattr(runtime, "funnel_append"):
        return None
    try:
        state = runtime.state_dir(root)
        return (runtime, state) if runtime.detection_enabled(state) else None
    except Exception:
        return None


def _funnel_captured(root, queue_id, nudge_id):
    """Record that a lesson reached the queue. Never raises; writes nothing when detection was never enabled."""
    try:
        found = funnel_state(root)
        if found is None:
            return
        runtime, state = found
        nudge = nudge_id if isinstance(nudge_id, str) and runtime.NUDGE_ID.fullmatch(nudge_id) else ""
        runtime.funnel_append(state, [{"stage": "captured", "queue_id": queue_id, "nudge": nudge,
                                       "attribution": "linked" if nudge else "unattributed"}], now=time.time())
    except Exception:
        return


def capture(queue, payload, *, op_id=None, archive_path=None, root=None, nudge_id=None):
    """Add one entry to the queue and return its receipt.

    With `op_id` the queue id is derived from it, so a replay returns the same receipt, also after the entry
    was drained into the archive; the same id with other content is an error. Without it, an entry whose
    title and body equal a still-pending entry returns that entry's receipt instead of adding a copy;
    archived entries are never matched, so a recurrence after a drain is recorded again.
    """
    _fields(payload, ("title", "body"), ("observed_at",))
    title = _text(payload["title"], "title").strip()
    if len(title) > 160 or len(title.splitlines()) != 1:
        raise ArchiveError("capture title must be one line of at most 160 characters")
    body = _text(payload["body"], "body").strip("\r\n")
    observed = payload.get("observed_at")
    fixed = op_queue_id(op_id) if op_id is not None else None
    with queue_lock(queue):
        text = read_queue(queue)
        end, entries = parse_native_queue(text)
        if fixed is not None:
            for entry in entries:
                if entry.incident.get("queue_id") == fixed:
                    if not _same_entry(entry.incident, title, body):
                        raise ArchiveError(f"op-id {op_id} was already used for a different capture")
                    return _receipt(fixed, entry.incident["title"])
            archived = _archived_incident(archive_path, fixed)
            if archived is not None:
                if not _same_entry(archived, title, body):
                    raise ArchiveError(f"op-id {op_id} was already used for a different capture")
                return _receipt(fixed, archived["title"])
        else:
            for entry in _pending_entries(archive_path, entries):
                if "queue_id" in entry.incident and _same_entry(entry.incident, title, body):
                    return _receipt(entry.incident["queue_id"], entry.incident["title"])
        newline = _newline(text)
        captured_at = utc_now()
        _incident_times(captured_at, observed)
        metadata = {"queue_id": fixed or "q-" + uuid4().hex, "captured_at": captured_at, "observed_at": observed}
        body = body.replace("\r\n", "\n").replace("\n", newline)
        block = (
            f"### {title}{newline}" + _metadata_line(metadata, newline) + newline
            + body + newline * 2
        )
        _, entries = parse_native_queue("## Open\n" + block)
        if len(entries) != 1 or entries[0].incident.get("body") != body:
            raise ArchiveError("capture body must stay within one queue entry")
        prefix = text[:end]
        if not prefix.endswith(("\r", "\n")):
            prefix += newline
        if not prefix.endswith(newline * 2):
            prefix += newline
        replace_bytes(queue, (prefix + block + text[end:]).encode("utf-8"))
    _funnel_captured(root, metadata["queue_id"], nudge_id)
    return _receipt(metadata["queue_id"], title)


def consumed_queue_ids(ledger):
    return {i["queue_id"] for drain in ledger.drains for i in drain["incidents"]}


def native_snapshot(path, queue):
    for _ in range(4):
        ledger = read_native(path)
        try:
            text, problem = read_queue(queue), None
        except ArchiveError as exc:
            text, problem = "", exc
        try:
            current = path.read_bytes()
        except OSError as exc:
            raise ArchiveError(f"{path}: {exc}") from exc
        if current == ledger.data:
            return ledger, text, problem
    raise ArchiveError("archive changed during the queue read; retry")


def published_candidate(record):
    identity = {field: record[field] for field in ("schema_version", "model", "incidents")}
    identity["decisions"] = [{k: v for k, v in decision.items() if k != "id"}
                             for decision in record["decisions"]]
    if "related_queue_ids" in record:
        identity["related_queue_ids"] = record["related_queue_ids"]
    return identity


def native_drain_id(record):
    return sha256(encode_record(published_candidate(record)))


def append_correction(path, record):
    if not isinstance(record, dict) or record.get("type") != "correction":
        raise ArchiveError("correct requires a typed correction record")
    with queue_lock(path):
        data = read_native(path).data + encode_record(record)
        validate_native(data)
        replace_bytes(path, data)


def pending_titles(queue, ledger):
    consumed = consumed_queue_ids(ledger)
    _, entries = parse_native_queue(read_queue(queue))
    return [e.incident["title"] for e in entries if e.incident.get("queue_id") not in consumed]


def pending(queue, archive_path):
    with queue_lock(queue):
        ledger = read_native(archive_path)
        text = read_queue(queue)
        _, entries = parse_native_queue(text)
        updated = text
        newline = _newline(text)
        for entry in reversed(entries):
            if "queue_id" in entry.incident:
                continue
            metadata = {"queue_id": "q-" + uuid4().hex, "captured_at": None, "observed_at": None}
            start = entry.after_title
            separator = "" if text[:start].endswith(("\r", "\n")) else newline
            updated = updated[:start] + separator + _metadata_line(metadata, newline) + updated[start:]
        if updated != text:
            _, entries = parse_native_queue(updated)
            replace_bytes(queue, updated.encode("utf-8"))
        consumed = consumed_queue_ids(ledger)
        entries = [e for e in entries if e.incident["queue_id"] not in consumed]
        return {
            "schema_version": SCHEMA_VERSION,
            "preconditions": {
                "drain_seq": ledger.next_drain_seq, "archive_sha256": sha256(ledger.data),
                "queue_digests": {e.incident["queue_id"]: e.digest for e in entries},
            },
            "incidents": [e.incident for e in entries],
        }


def _cleanup_queue(queue, text, entries, consumed):
    updated = text
    for entry in reversed(entries):
        if entry.incident.get("queue_id") in consumed:
            updated = updated[:entry.start] + updated[entry.end:]
    if updated != text:
        replace_bytes(queue, updated.encode("utf-8"))


def _check_preconditions(preconditions, ledger, incidents, by_id):
    _fields(preconditions, ("drain_seq", "archive_sha256", "queue_digests"))
    sequence = preconditions["drain_seq"]
    _positive(sequence, "precondition drain_seq")
    if sequence != ledger.next_drain_seq:
        raise ArchiveError(f"sequence collision: expected drain {sequence}, next is {ledger.next_drain_seq}; "
                           "refresh with pending and replay against the current prefix")
    if preconditions["archive_sha256"] != sha256(ledger.data):
        raise ArchiveError("archive prefix changed; refresh with pending and replay")
    digests = preconditions["queue_digests"]
    if not isinstance(digests, dict):
        raise ArchiveError("queue_digests must be an object")
    for incident in incidents:
        if not isinstance(incident, dict):
            raise ArchiveError("each incident must be an object")
        key = _text(incident.get("queue_id"), "queue_id", pattern=KEY_RE)
        selected = by_id.get(key)
        facts = {k: v for k, v in incident.items() if k != "assessment"}
        if selected is None or selected.digest != digests.get(key) or selected.incident != facts:
            raise ArchiveError(f"queue entry {key} changed or is no longer pending; refresh with pending")


def publish(queue, archive_path, candidate, workflow_version):
    _headers(candidate)
    _fields(candidate, ("schema_version", "model", "preconditions", "incidents", "decisions"),
            ("related_queue_ids",))
    identity = {k: v for k, v in candidate.items() if k != "preconditions"}
    drain_id = sha256(encode_record(identity))
    with queue_lock(archive_path), queue_lock(queue):
        ledger = read_native(archive_path)
        text = read_queue(queue)
        _, entries = parse_native_queue(text)
        existing = next((r for r in ledger.records if r.get("drain_id") == drain_id), None)
        if existing is not None:
            archived = {incident["queue_id"]: {k: v for k, v in incident.items() if k != "assessment"}
                        for incident in existing["incidents"]}
            changed = {entry.incident["queue_id"] for entry in entries
                       if entry.incident.get("queue_id") in archived
                       and entry.incident != archived[entry.incident["queue_id"]]}
            _cleanup_queue(queue, text, entries, archived.keys() - changed)
            if changed:
                raise ArchiveError(f"drain {existing['drain_seq']} was published; queue entries changed afterward "
                                   f"and need review: {', '.join(sorted(changed))}")
            projected = next(drain for drain in ledger.drains if drain["drain_id"] == drain_id)
            return ledger, projected, True

        consumed = consumed_queue_ids(ledger)
        by_id = {e.incident["queue_id"]: e for e in entries
                 if "queue_id" in e.incident and e.incident["queue_id"] not in consumed}
        incidents = _list(identity["incidents"], "incidents")
        if not incidents:
            raise ArchiveError("a publication needs at least one captured or adopted entry")
        _check_preconditions(candidate["preconditions"], ledger, incidents, by_id)
        related = _ids(identity.get("related_queue_ids", []), "related queue_id")
        if not related <= by_id.keys():
            raise ArchiveError("related entries must still be pending")
        sequence = ledger.next_drain_seq
        decisions = []
        for ordinal, decision in enumerate(_list(identity["decisions"], "decisions"), 1):
            _fields(decision, tuple(field for field in DECISION_FIELDS if field != "id"))
            decisions.append({**decision, "id": f"L{sequence}.{ordinal}"})
        record = {
            **identity, "decisions": decisions, "type": "drain", "provenance": "native",
            "drain_id": drain_id, "drain_seq": sequence, "drained_at": utc_now(), "workflow_version": workflow_version,
        }
        published = validate_native(ledger.data + encode_record(record))
        previous = {tuple(chain) for chain in find_oscillations(ledger.entries())}
        new_chains = [chain for chain in find_oscillations(published.entries()) if tuple(chain) not in previous]
        if new_chains:
            raise ArchiveError("publication would introduce an oscillation: " + " reverses ".join(new_chains[0]))
        existing = archive_path.stat()
        mode = shared_archive_mode(existing.st_mode, existing.st_uid, existing.st_gid, queue.stat())
        replace_bytes(archive_path, published.data, maximum_mode=mode)
        _cleanup_queue(queue, text, entries, {i["queue_id"] for i in incidents})
        return published, record, False
