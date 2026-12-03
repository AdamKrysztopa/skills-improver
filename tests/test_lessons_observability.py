"""Contract tests for the shipped report and the local export."""

import hermetic  # noqa: F401
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_migrate_v12 import SKILL

SCRIPTS = SKILL / "assets/lessons-loop/scripts"
PRIVATE = {
    "rule": "CANARY_RULE_TEXT_01", "key": "CANARY_RULE_KEY_02", "title": "CANARY_QUEUE_TITLE_03",
    "body": "CANARY_QUEUE_BODY_04", "path": "CANARY_HOME_PATH_05", "model": "CANARY_MODEL_06",
    "model_source": "CANARY_MODEL_SOURCE_07", "workflow": "CANARY_WORKFLOW_08",
    "reason": "CANARY_REASON_09", "rationale": "CANARY_RATIONALE_10",
    "revision": "CANARY_REVISION_11", "queue_id": "CANARY_QUEUE_ID_12", "drain_id": "a1" * 32,
    "correction_id": "b2" * 32, "legacy_sha": "c3" * 32,
    "heading": "CANARY_LEGACY_HEADING_16", "edge_text": "CANARY_LEGACY_EDGE_TEXT_17",
    "legacy_rule": "CANARY_LEGACY_RULE_18", "legacy_path": "CANARY_LEGACY_PATH_19",
    "correction": "CANARY_CORRECTION_20", "corrected_rule": "CANARY_CORRECTED_RULE_21",
    "host": "CANARY_HOST_22", "session": "CANARY_SESSION_23", "event": "d4" * 16,
    "legacy_drain_id": "7e" * 32, "legacy_revision": "CANARY_LEGACY_REVISION_25",
}


def timestamp(value):
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


class ObservationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / PRIVATE["host"]
        self.root.mkdir()
        self.archive = self.root / "archive.jsonl"
        self.queue = self.root / "lessons.md"
        self.queue.write_text("## Open\n", encoding="utf-8")
        self.output = base / "out.json"
        self.state = base / "state"
        self.env = {**os.environ, "CLAUDE_PROJECT_DIR": str(self.root), "LESSONS_ARCHIVE": str(self.archive),
                    "LESSONS_QUEUE": str(self.queue), "XDG_STATE_HOME": str(self.state), "LESSONS_LOOP_VERIFY": "0",
                    "CLAUDE_SESSION_ID": PRIVATE["session"]}
        self.now = datetime.now(timezone.utc)
        self.publication = timestamp(self.now - timedelta(days=2))
        self.capture_time = timestamp(self.now - timedelta(days=3))
        self.observed_time = timestamp(self.now - timedelta(days=4))
        self.work_time = timestamp(self.now - timedelta(minutes=5))
        self.corrected_at = timestamp(self.now - timedelta(minutes=10))
        self.migrated_date = (self.now - timedelta(days=14)).date().isoformat()
        old = {"schema_version": 1, "type": "drain", "provenance": "migrated", "drain_id": PRIVATE["legacy_drain_id"],
               "drain_seq": None, "drained_at": None, "workflow_version": None, "model": None, "incidents": [],
               "source": {"date": self.migrated_date, "heading": f"## {self.migrated_date} {PRIVATE['heading']}",
                          "line": 4, "archive_sha256": PRIVATE["legacy_sha"]},
               "decisions": [{"id": "L1.1", "rule_key": "legacy-L1.1", "disposition": "applied",
                              "rule": PRIVATE["legacy_rule"], "reason": None,
                              "homes": [{"kind": "reference", "path": PRIVATE["legacy_path"]}],
                              "implementation_revision": PRIVATE["legacy_revision"], "queue_ids": [],
                              "edges": [], "legacy": {"line": 6, "edge_text": PRIVATE["edge_text"]}}]}
        native = {"schema_version": 1, "type": "drain", "provenance": "native", "drain_id": PRIVATE["drain_id"],
                  "drain_seq": 2, "drained_at": self.publication, "workflow_version": PRIVATE["workflow"],
                  "model": {"name": PRIVATE["model"], "source": PRIVATE["model_source"]},
                  "incidents": [{"queue_id": PRIVATE["queue_id"], "title": PRIVATE["title"],
                                 "body": PRIVATE["body"], "captured_at": self.capture_time,
                                 "observed_at": self.observed_time,
                                 "assessment": {"status": "matched", "targets": ["legacy-L1.1"]}}],
                  "decisions": [{"id": "L2.1", "rule_key": PRIVATE["key"], "disposition": "applied",
                                 "rule": PRIVATE["rule"], "reason": PRIVATE["reason"],
                                 "implementation_revision": PRIVATE["revision"], "queue_ids": [PRIVATE["queue_id"]],
                                 "homes": [{"kind": "test", "path": PRIVATE["path"]}, {"kind": "instruction", "path": "AGENTS.md"}],
                                 "edges": [{"kind": "moves", "target": "legacy-L1.1", "reason": "refactor",
                                            "rationale": PRIVATE["rationale"]},
                                           {"kind": "recurs", "target": "legacy-L1.1", "queue_ids": [PRIVATE["queue_id"]]}]}]}
        correction = {"schema_version": 1, "type": "correction", "correction_id": PRIVATE["correction_id"],
                      "target_drain_id": PRIVATE["drain_id"], "corrected_at": self.corrected_at,
                      "reason": PRIVATE["correction"], "changes": [
                          {"type": "decision", "target": PRIVATE["key"], "set": {"rule": PRIVATE["corrected_rule"]}}]}
        self.drains = [old, native, correction]
        self.write_archive(self.drains)

    def write_archive(self, records):
        ids = {}
        output = []
        for record in records:
            if record.get("provenance") == "native":
                candidate = {key: record[key] for key in ("schema_version", "model", "incidents")}
                candidate["decisions"] = [{k: v for k, v in d.items() if k != "id"} for d in record["decisions"]]
                canonical = json.dumps(candidate, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
                identifier = hashlib.sha256(canonical.encode()).hexdigest()
                ids[record["drain_id"]] = identifier
                record = {**record, "drain_id": identifier}
            elif record["type"] == "correction":
                record = {**record, "target_drain_id": ids.get(record["target_drain_id"], record["target_drain_id"])}
            output.append(record)
        self.archive.write_text("".join(json.dumps(record) + "\n" for record in output), encoding="utf-8")

    def command(self, *args, script="lessons_graph.py", code=0):
        proc = subprocess.run([sys.executable, str(SCRIPTS / script), *args], env=self.env, cwd=self.root,
                              capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        return proc.stdout or proc.stderr

    def append_events(self, *events):
        self.command("--enable", script="lessons_catch.py")
        key = hashlib.sha256(os.fsencode(self.root.resolve())).hexdigest()[:16]
        directory = self.state / "lessons-loop" / key / "catches"
        directory.mkdir(mode=0o700, exist_ok=True)
        for event in events:
            path = directory / (event["at"][:10] + ".jsonl")
            fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(event) + "\n")

    def event(self, outcome, *, at=None, mode="work", id_=PRIVATE["event"]):
        return {"schema_version": 1, "event_id": id_, "rule_key": PRIVATE["key"],
                "at": at or self.work_time, "outcome": outcome, "source": "test", "mode": mode}

    def test_report_labels_mixed_history_counts_and_unknown_capture_dates(self):
        self.queue.write_text('## Open\n\n### Adopted pending entry\n\nWithout a known date.\n', encoding="utf-8")
        before = self.queue.read_bytes()
        self.append_events(self.event("clear"), self.event("blocked", mode="verification", id_="e5" * 16),
                           self.event("warned", at=self.capture_time, id_="f6" * 16))
        report = self.command("report")
        self.assertIn("Migrated", report)
        self.assertIn("1 of 1 decisions recorded a recurrence", report)
        self.assertIn("1 move from prose to a hook, test, or CI check (1 retained prose)", report)
        self.assertIn("1 pending", report)
        self.assertIn("1 with unknown capture time", report)
        self.assertIn("0 catches in 1 eligible evaluation", report)
        self.assertIn("1 recorded capture", report)
        scoped = self.command("report", "--since", "2", "--format", "md")
        self.assertIn("## Check catches", scoped)
        self.assertIn("1 recorded capture", scoped)
        self.assertIn("1 drained entry", scoped)
        self.assertNotIn(f"Migrated {self.migrated_date}", scoped)
        self.assertEqual(self.queue.read_bytes(), before)

    def test_report_keeps_unknown_coverage_for_verification_only_and_migrated_history(self):
        self.append_events(self.event("blocked", mode="verification"))
        self.assertIn("Coverage unknown", self.command("report"))
        self.write_archive(self.drains[:1])
        report = self.command("report")
        self.assertIn("Native drain boundary unavailable", report)
        self.assertIn("historical capture and drain-entry totals unknown", report)
        self.assertIn("Coverage unknown", report)

    def test_old_carried_capture_does_not_expand_a_later_drain_window(self):
        native = self.drains[1]
        records = []
        for sequence, capture_day, drain_day in ((1, 2, 3), (2, 4, 5), (3, 1, 7)):
            key = f"incident-{sequence}"
            records.append({
                **native, "drain_seq": sequence, "drained_at": f"2026-03-0{drain_day}T00:00:00Z",
                "incidents": [{**native["incidents"][0], "queue_id": key,
                               "captured_at": f"2026-03-0{capture_day}T00:00:00Z", "observed_at": None,
                               "assessment": {"status": "none_found", "targets": []}}],
                "decisions": [{**native["decisions"][0], "id": f"L{sequence}.1",
                               "rule_key": f"guard-{sequence}", "edges": [], "queue_ids": [key]}],
            })
        self.write_archive(records)
        result = self.command("report", "--since", "3")
        self.assertIn("0 recorded captures", result)
        self.assertIn("1 drained entry", result)

    def test_export_excludes_private_canaries_and_verification_outcomes(self):
        self.append_events(self.event("clear"), self.event("blocked", mode="verification", id_="e5" * 16))
        self.command("export", "--output", str(self.output), "--include-catches")
        raw = self.output.read_text()
        canaries = [*PRIVATE.values(), self.publication, self.capture_time, self.observed_time, self.work_time,
                    self.corrected_at, self.migrated_date, "legacy-L1.1", "L1.1", "L2.1", "AGENTS.md", "e5" * 16]
        for canary in canaries:
            self.assertNotIn(canary, raw)
        data = json.loads(raw)
        self.assertEqual(data["export_schema_version"], 1)
        old, native = data["drains"]
        self.assertEqual(data["cutover_drain_id"], native["id"])
        self.assertEqual((old["provenance"], native["provenance"]), ("migrated", "native"))
        self.assertLess(old["week"], native["week"])
        old_rule, = old["decisions"]
        rule, = native["decisions"]
        self.assertEqual(rule["edges"][0]["target"], old_rule["id"])
        self.assertEqual(rule["home_kinds"], ["instruction", "test"])
        self.assertEqual(rule["incident_ids"], [native["incidents"][0]["id"]])
        row, = data["catches"]["outcomes"]
        self.assertEqual(row["rule_id"], rule["id"])
        self.assertEqual((row["clear"], row["blocked"], row["warned"]), (1, 0, 0))
        without = self.output.with_name("without.json")
        self.drains[1]["workflow_version"] = "1.5.0"
        self.write_archive(self.drains)
        self.command("export", "--output", str(without))
        second = json.loads(without.read_text())
        self.assertNotIn("catches", second)
        self.assertNotEqual(second["drains"][1]["id"], native["id"])
        self.assertEqual(second["drains"][1]["workflow_version"], "1.5.0")
        self.command("export", "--output", str(self.archive), code=2)
        self.assertEqual(len(self.archive.read_text().splitlines()), 3)


    def test_native_report_defaults_to_five_drains_and_date_is_inclusive(self):
        records = []
        for i in range(1, 8):
            base = self.drains[1]
            instant = timestamp(self.now - timedelta(days=8 - i))
            rule = {**base["decisions"][0], "id": f"L{i}.1", "rule_key": f"rule-{i}",
                    "queue_ids": [], "edges": []}
            records.append({**base, "drain_id": f"{i:064x}", "drain_seq": i, "drained_at": instant,
                            "incidents": [], "decisions": [rule]})
        self.write_archive(records)
        latest = self.command("report")
        self.assertIn("Latest five drains · 5 selected", latest)
        self.assertNotIn("Native drain 2 ·", latest)
        self.assertIn("Native drain 3 ·", latest)
        self.assertIn("Native drain 7 ·", latest)
        selected = self.command("report", "--since", records[-2]["drained_at"][:10])
        self.assertIn("2 selected", selected)
        self.assertIn("Native drain 6 ·", selected)
        self.assertIn("unknown native drain sequence", self.command("report", "--since", "100", code=2))

    def test_export_maps_an_unresolved_migrated_target_and_omits_raw_text(self):
        self.drains[0]["decisions"][0]["edges"].append({"kind": "refines", "target": "legacy-L98.9876"})
        self.write_archive(self.drains[:1])
        self.command("export", "--output", str(self.output), "--include-catches")
        raw = self.output.read_text()
        data = json.loads(raw)
        self.assertNotIn("L98.9876", raw)
        self.assertEqual(data["unresolved_migrated_rule_ids"], [data["drains"][0]["decisions"][0]["edges"][0]["target"]])
        self.assertIsNone(data["cutover_drain_id"])
        self.assertEqual(data["catches"]["coverage"], "unknown")
