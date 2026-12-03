"""Exercise the native queue and publisher through the shipped commands."""

import hermetic  # noqa: F401
import hashlib
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from test_migrate_v12 import SKILL

ASSETS = SKILL / "assets/lessons-loop"
GRAPH = ASSETS / "scripts/lessons_graph.py"


class PublishTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.archive = self.root / "archive.jsonl"
        self.queue = self.root / "lessons.md"
        self.batch = self.root / "candidate.json"
        self.archive.touch()
        self.queue.write_bytes(b"# Queue\r\n\r\n## Open\r\n\r\n## Notes\r\nKeep this.\r\n")
        self.env = {**os.environ, "CLAUDE_PROJECT_DIR": str(self.root),
                    "LESSONS_ARCHIVE": str(self.archive), "LESSONS_QUEUE": str(self.queue)}

    def command(self, *args, data=None, code=0):
        proc = subprocess.run([sys.executable, str(GRAPH), *args], env=self.env, cwd=self.root,
                              input=data, capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        return proc.stdout or proc.stderr

    def capture(self, title="Cache key", body="- What happened: a stale cache.", observed_at=None):
        return self.command("capture", "--entry", "-", data=json.dumps({
            "title": title, "body": body, "observed_at": observed_at,
        }))

    def pending(self):
        return json.loads(self.command("pending"))

    def candidate(self, key="cache-rule", snapshot=None, take=None):
        snapshot = snapshot or self.pending()
        incidents = snapshot["incidents"] if take is None else snapshot["incidents"][:take]
        return {
            "schema_version": 1, "model": None, "preconditions": snapshot["preconditions"],
            "incidents": [{**i, "assessment": {"status": "none_found", "targets": []}} for i in incidents],
            "decisions": [{"rule_key": key, "disposition": "applied", "rule": "Include the mtime.",
                           "reason": None, "homes": [{"kind": "instruction", "path": "CLAUDE.md"}],
                           "implementation_revision": None, "edges": [],
                           "queue_ids": [i["queue_id"] for i in incidents]}],
        }

    def publish(self, candidate, code=0):
        self.batch.write_text(json.dumps(candidate), encoding="utf-8")
        return self.command("publish", "--drain", str(self.batch), code=code)

    def test_real_capture_to_native_drain_and_repeat(self):
        receipt = self.capture(observed_at="2025-01-02T03:04:05Z")
        candidate = self.candidate()
        incident, = candidate["incidents"]
        self.assertIn(incident["queue_id"], receipt)
        self.assertEqual(incident["observed_at"], "2025-01-02T03:04:05Z")
        self.assertIsNotNone(incident["captured_at"])
        self.assertEqual(incident["body"], "- What happened: a stale cache.")
        self.capture("Arrived after snapshot")
        summary = self.publish(candidate)
        self.assertEqual(len(summary.splitlines()), 5)
        self.assertIn("1 queue entries drained into 1 decisions", summary)
        stored = self.archive.read_bytes()
        record = json.loads(stored)
        identity = {k: v for k, v in candidate.items() if k != "preconditions"}
        canonical = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        self.assertEqual(record["drain_id"], hashlib.sha256(canonical.encode()).hexdigest())
        self.assertEqual(record["decisions"][0]["id"], "L1.1")
        self.assertEqual(record["incidents"][0], incident)
        self.assertEqual([i["title"] for i in self.pending()["incidents"]], ["Arrived after snapshot"])
        self.assertTrue(self.queue.read_bytes().endswith(b"## Notes\r\nKeep this.\r\n"))
        before_queue = self.queue.read_bytes()
        self.assertIn("already published", self.publish(candidate))
        self.assertEqual(self.archive.read_bytes(), stored)
        self.assertEqual(self.queue.read_bytes(), before_queue)

    def test_stale_content_and_sequence_require_a_new_snapshot(self):
        self.capture()
        stale = self.candidate()
        self.queue.write_bytes(self.queue.read_bytes().replace(b"stale cache", b"stale response"))
        before = self.queue.read_bytes()
        self.assertIn("changed", self.publish(stale, code=2))
        self.assertEqual((self.archive.read_bytes(), self.queue.read_bytes()), (b"", before))

        self.capture("Another issue")
        start = self.pending()
        first = self.candidate(snapshot=start, take=1)
        second = self.candidate("other-rule", snapshot={**start, "incidents": start["incidents"][1:]})
        self.publish(first)
        self.assertIn("sequence collision", self.publish(second, code=2))
        prefix = self.archive.read_bytes()
        second["preconditions"] = self.pending()["preconditions"]
        self.publish(second)
        self.assertTrue(self.archive.read_bytes().startswith(prefix))
        self.assertEqual(json.loads(self.archive.read_bytes()[len(prefix):])["decisions"][0]["id"], "L2.1")


    def _wait_for(self, marker, process):
        deadline = time.monotonic() + 10
        while not (self.root / marker).exists():
            self.assertIsNone(process.poll())
            self.assertLess(time.monotonic(), deadline, marker)
            time.sleep(0.01)

    def _stop(self, process):
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)

    def _correction(self, rule_key, **fields):
        first = json.loads(self.archive.read_text().splitlines()[0])
        return {"type": "correction", "schema_version": 1, "correction_id": "c" * 64,
                "target_drain_id": first["drain_id"], "corrected_at": first["drained_at"],
                "reason": "clarify", "changes": [{"type": "decision", "target": rule_key, "set": fields}]}

    def _correct(self, record, code=0):
        file = self.root / "correction.json"
        file.write_text(json.dumps(record), encoding="utf-8")
        return self.command("correct", "--record", str(file), code=code)

    def _paused_publication(self, candidate):
        self.batch.write_text(json.dumps(candidate), encoding="utf-8")
        wrapper = """
import sys
import time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import lessons_graph

cleanup = lessons_graph.archive._cleanup_queue

def pause_after_append(*args):
    Path("archive-published").touch()
    while not Path("finish-cleanup").exists():
        time.sleep(0.01)
    cleanup(*args)

lessons_graph.archive._cleanup_queue = pause_after_append
sys.exit(lessons_graph.main(["publish", "--drain", sys.argv[2]]))
"""
        process = subprocess.Popen([sys.executable, "-c", wrapper, str(GRAPH.parent), str(self.batch)],
                                   env=self.env, cwd=self.root, stdout=subprocess.DEVNULL)
        self.addCleanup(self._stop, process)
        self._wait_for("archive-published", process)
        return process

    def test_interrupted_publication_recovers_by_queue_id(self):
        self.capture("Selected title")
        candidate = self.candidate()
        process = self._paused_publication(candidate)
        self.assertIn(b"Selected title", self.queue.read_bytes())
        committed = self.archive.read_bytes()
        self._stop(process)
        self.capture("Captured during recovery")
        self.queue.write_bytes(self.queue.read_bytes().replace(b"Selected title", b"Selected title with a typo fixed"))
        self.assertEqual([i["title"] for i in self.pending()["incidents"]], ["Captured during recovery"])
        self.assertIn("changed afterward", self.publish(candidate, code=2))
        self.assertEqual(self.archive.read_bytes(), committed)
        self.assertIn(b"Selected title with a typo fixed", self.queue.read_bytes())
        self.assertIn(b"Captured during recovery", self.queue.read_bytes())

    def test_capture_waits_for_publication_cleanup(self):
        import fcntl

        self.capture("Selected title")
        process = self._paused_publication(self.candidate())
        lock = self.queue.with_name(f".{self.queue.name}.lock")
        with lock.open("rb") as handle:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        wrapper = """
import fcntl
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import lessons_graph

flock = fcntl.flock

def attempt(*args):
    Path("capture-lock-attempt").touch()
    return flock(*args)

fcntl.flock = attempt
sys.exit(lessons_graph.main(["capture", "--entry", sys.argv[2]]))
"""
        entry = self.root / "entry.json"
        entry.write_text('{"title":"Parallel issue","body":"A new capture."}', encoding="utf-8")
        capture = subprocess.Popen([sys.executable, "-c", wrapper, str(GRAPH.parent), str(entry)],
                                   env=self.env, cwd=self.root, stdout=subprocess.DEVNULL)
        self.addCleanup(self._stop, capture)
        self._wait_for("capture-lock-attempt", capture)
        self.assertIsNone(capture.poll())
        (self.root / "finish-cleanup").touch()
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertEqual(capture.wait(timeout=10), 0)
        self.assertEqual([i["title"] for i in self.pending()["incidents"]], ["Parallel issue"])

    def test_parallel_capture_preserves_all_entries_and_mints_unique_ids(self):
        titles = [f"Concurrent issue {i}" for i in range(10)]
        with ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(self.capture, titles))
        incidents = self.pending()["incidents"]
        self.assertCountEqual([entry["title"] for entry in incidents], titles)
        self.assertEqual(len({entry["queue_id"] for entry in incidents}), len(titles))

    def test_old_queue_entries_are_adopted_once_with_unknown_times(self):
        self.queue.write_bytes(b"# Queue\r\n## Open\r\n### Existing\r\n\r\n- old body\r\n")
        first = self.pending()
        self.assertEqual(first, self.pending())
        incident, = first["incidents"]
        self.assertEqual(incident["body"], "- old body")
        self.assertIsNone(incident["captured_at"])
        self.assertIsNone(incident["observed_at"])
        self.publish(self.candidate(snapshot=first))
        self.assertEqual(self.pending()["incidents"], [])

    def test_failure_move_and_assessment_validation_use_the_same_incident_pairs(self):
        self.capture("Original")
        self.publish(self.candidate())
        self.capture("Observed again")
        candidate = self.candidate("repair-rule")
        incident, = candidate["incidents"]
        decision, = candidate["decisions"]
        decision["homes"].append({"kind": "test", "path": "tests/test_cache.py"})
        decision["edges"] = [{"kind": "moves", "target": "cache-rule", "reason": "failure"}]
        prefix, queue = self.archive.read_bytes(), self.queue.read_bytes()
        self.assertIn("same-target recurrence", self.publish(candidate, code=2))
        decision["edges"].append({"kind": "recurs", "target": "cache-rule", "queue_ids": [incident["queue_id"]]})
        self.assertIn("assessment and recurrence", self.publish(candidate, code=2))
        self.assertEqual((self.archive.read_bytes(), self.queue.read_bytes()), (prefix, queue))
        incident["assessment"] = {"status": "matched", "targets": ["cache-rule"]}
        summary = self.publish(candidate).splitlines()
        self.assertIn("1 rules moved", summary[2])
        self.assertIn("1 retain prose", summary[2])
        self.assertIn("1 of 1 decisions recorded a recurrence", summary[3])
        self.assertIn("1 live rules · run python3 lessons_graph.py report", summary[4])
        last = json.loads(self.archive.read_bytes().splitlines()[-1])
        correction = {"type": "correction", "schema_version": 1, "correction_id": "d" * 64,
                      "target_drain_id": last["drain_id"], "corrected_at": last["drained_at"],
                      "reason": "correct placements", "changes": [
                          {"type": "decision", "target": "repair-rule",
                           "set": {"homes": [{"kind": "instruction", "path": "CLAUDE.md"}]}}]}
        self._correct(correction)
        retry = self.publish(candidate)
        self.assertIn("already published", retry)
        self.assertIn("0 rules moved", retry)


    def test_changed_prefix_at_the_same_sequence_is_rejected(self):
        self.capture("First")
        self.publish(self.candidate())
        self.capture("Second")
        candidate = self.candidate("second")
        original = json.loads(self.archive.read_bytes())
        correction = {"type": "correction", "schema_version": 1, "correction_id": "c" * 64,
                      "target_drain_id": original["drain_id"], "corrected_at": original["drained_at"],
                      "reason": "clarify", "changes": [{"type": "decision", "target": "cache-rule",
                                                       "set": {"rule": "Include the inode."}}]}
        file = self.root / "correction.json"
        file.write_text(json.dumps(correction), encoding="utf-8")
        self.command("correct", "--record", str(file))
        before = self.archive.read_bytes(), self.queue.read_bytes()
        self.assertIn("prefix changed", self.publish(candidate, code=2))
        self.assertEqual((self.archive.read_bytes(), self.queue.read_bytes()), before)


    def test_archive_lock_covers_publishers_from_two_queues_and_corrections(self):
        import fcntl

        self.capture("First queue")
        candidate = self.candidate()
        alternate = self.root / "team-two.md"
        alternate.write_text("## Open\n", encoding="utf-8")
        self.env["LESSONS_QUEUE"] = str(alternate)
        self.capture("Second queue")
        second = self.candidate("other")
        self.env["LESSONS_QUEUE"] = str(self.queue)
        process = self._paused_publication(candidate)
        lock = self.archive.with_name(f".{self.archive.name}.lock")
        with lock.open("rb") as handle:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        (self.root / "finish-cleanup").touch()
        self.assertEqual(process.wait(timeout=10), 0)
        self.env["LESSONS_QUEUE"] = str(alternate)
        self.assertIn("sequence collision", self.publish(second, code=2))
        self._correct(self._correction("cache-rule", rule="Correction survives."))
        second["preconditions"] = self.pending()["preconditions"]
        self.publish(second)
        self.assertEqual(len(self.archive.read_bytes().splitlines()), 3)
        self.assertIn("Correction survives.", self.command("render"))
        self.assertEqual(self.pending()["incidents"], [])

    def test_replay_rejects_an_id_retained_after_a_rule_edit(self):
        self.capture()
        before = self.queue.read_bytes()
        candidate = self.candidate()
        self.publish(candidate)
        self.queue.write_bytes(before)
        self.archive.write_bytes(self.archive.read_bytes().replace(b"Include the mtime.", b"Include the inode."))
        self.assertIn("drain ID does not match", self.command("check", "--structure-only", code=2))
        self.assertIn("drain ID does not match", self.publish(candidate, code=2))
        self.assertEqual(self.queue.read_bytes(), before)

    def test_publish_narrows_mode_before_copying_a_private_incident(self):
        self.queue.chmod(0o600)
        self.archive.chmod(0o644)
        self.capture()
        self.publish(self.candidate())
        self.assertEqual(self.archive.stat().st_mode & 0o777, 0o600)

    def test_correction_cannot_precede_its_target_and_replay_uses_the_projection(self):
        self.capture()
        candidate = self.candidate()
        self.publish(candidate)
        original = self.archive.read_bytes()
        correction = self._correction("cache-rule", rule="Clarified rule.")
        self.assertIn("correction timestamp", self._correct({**correction, "corrected_at": "1999-01-01T00:00:00Z"}, code=2))
        self.assertEqual(self.archive.read_bytes(), original)
        self._correct(correction)
        self.assertIn("Clarified rule.", self.command("render"))
        self.assertIn("already published", self.publish(candidate))

    def test_publish_holds_a_proposed_oscillation(self):
        for title, key, target in (("First", "first", None), ("Second", "second", "first"), ("Third", "third", "second")):
            self.capture(title)
            candidate = self.candidate(key)
            if target:
                candidate["decisions"][0]["edges"] = [{"kind": "reverses", "target": target}]
            if key == "third":
                before = self.archive.read_bytes(), self.queue.read_bytes()
                self.assertIn("would introduce an oscillation", self.publish(candidate, code=2))
                self.assertEqual((self.archive.read_bytes(), self.queue.read_bytes()), before)
            else:
                self.publish(candidate)
