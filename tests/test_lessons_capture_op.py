"""Capture identity (`--op-id`, exact pending duplicates) and the drain closure check (`verify-drain`)."""

import hermetic  # noqa: F401
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_migrate_v12 import SKILL

ASSETS = SKILL / "assets/lessons-loop"
GRAPH = ASSETS / "scripts/lessons_graph.py"
sys.path.insert(0, str(ASSETS / "scripts"))
import lessons_archive as A  # noqa: E402


class Project(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.archive = self.root / "archive.jsonl"
        self.queue = self.root / "lessons.md"
        self.archive.touch()
        self.queue.write_text("# Queue\n\n## Open\n", encoding="utf-8")
        self.env = {**os.environ, "CLAUDE_PROJECT_DIR": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
                    "LESSONS_ARCHIVE": str(self.archive), "LESSONS_QUEUE": str(self.queue)}
        self.env.pop("LESSONS_LOOP_VERIFY", None)

    def run_graph(self, *args, data=None, code=0):
        proc = subprocess.run([sys.executable, str(GRAPH), *args], env=self.env, cwd=self.root, input=data,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        return proc.stdout if code == 0 or proc.stdout else proc.stderr

    def capture(self, title="Cache key", body="- What happened: a stale cache.", *flags, code=0):
        return self.run_graph("capture", "--entry", "-", *flags,
                              data=json.dumps({"title": title, "body": body}), code=code).strip()

    @staticmethod
    def qid(receipt):
        return receipt.split()[1]

    def pending(self):
        return json.loads(self.run_graph("pending"))

    def drain(self, snapshot, take=None, key="cache-rule"):
        incidents = snapshot["incidents"] if take is None else snapshot["incidents"][:take]
        candidate = {
            "schema_version": 1, "model": None, "preconditions": snapshot["preconditions"],
            "incidents": [{**i, "assessment": {"status": "none_found", "targets": []}} for i in incidents],
            "decisions": [{"rule_key": key, "disposition": "applied", "rule": "Include the mtime.",
                           "reason": None, "homes": [{"kind": "instruction", "path": "CLAUDE.md"}],
                           "implementation_revision": None, "edges": [],
                           "queue_ids": [i["queue_id"] for i in incidents]}],
        }
        path = self.root / "candidate.json"
        path.write_text(json.dumps(candidate), encoding="utf-8")
        return self.run_graph("publish", "--drain", str(path))


class OpId(Project):
    def test_a_replay_returns_the_same_receipt_and_adds_nothing(self):
        first = self.capture("Cache key", "- a stale cache", "--op-id", "worker-7/1")
        again = self.capture("Cache key", "- a stale cache", "--op-id", "worker-7/1")
        self.assertEqual(first, again)
        self.assertEqual(self.qid(first), A.op_queue_id("worker-7/1"))
        self.assertEqual(self.queue.read_text().count("### Cache key"), 1)

    def test_a_replay_after_the_drain_returns_the_same_receipt_from_the_archive(self):
        first = self.capture("Cache key", "- a stale cache", "--op-id", "op-1")
        self.drain(self.pending())
        self.assertNotIn("### Cache key", self.queue.read_text())
        self.assertEqual(self.capture("Cache key", "- a stale cache", "--op-id", "op-1"), first)
        self.assertNotIn("### Cache key", self.queue.read_text(), "the replay must not re-open a drained lesson")
        self.assertEqual(self.pending()["incidents"], [])

    def test_the_same_op_id_with_other_content_is_an_error_in_the_queue_and_in_the_archive(self):
        self.capture("Cache key", "- a stale cache", "--op-id", "op-2")
        message = self.capture("Cache key", "- something else", "--op-id", "op-2", code=2)
        self.assertIn("op-2", message)
        self.assertIn("different capture", message)
        self.drain(self.pending())
        self.assertIn("different capture", self.capture("Other title", "- a stale cache", "--op-id", "op-2", code=2))

    def test_different_op_ids_with_equal_text_are_two_entries(self):
        a = self.capture("Cache key", "- a stale cache", "--op-id", "a")
        b = self.capture("Cache key", "- a stale cache", "--op-id", "b")
        self.assertNotEqual(a, b)
        self.assertEqual(self.queue.read_text().count("### Cache key"), 2)

    def test_op_ids_are_checked(self):
        for bad in ("", "has space", "x" * 201, "tab\there"):
            with self.assertRaises(A.ArchiveError):
                A.op_queue_id(bad)
        self.assertRegex(A.op_queue_id("ok-1"), r"^q-[0-9a-f]{32}$")

    def test_op_id_replay_matches_across_line_ending_styles(self):
        self.queue.write_bytes(b"# Queue\r\n\r\n## Open\r\n")
        first = self.capture("Cache key", "- line one\n- line two", "--op-id", "crlf")
        self.assertEqual(self.capture("Cache key", "- line one\n- line two", "--op-id", "crlf"), first)

    def test_a_concurrent_pair_of_replays_writes_one_entry(self):
        procs = [subprocess.Popen([sys.executable, str(GRAPH), "capture", "--entry", "-", "--op-id", "race"],
                                  env=self.env, cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True) for _ in range(4)]
        outs = [p.communicate(json.dumps({"title": "Race", "body": "- b"}))[0].strip() for p in procs]
        self.assertEqual(len(set(outs)), 1)
        self.assertEqual(self.queue.read_text().count("### Race"), 1)


class PendingDuplicates(Project):
    def test_an_exact_pending_duplicate_returns_the_existing_receipt(self):
        first = self.capture("Cache key", "- a stale cache")
        self.assertEqual(self.capture("Cache key", "- a stale cache"), first)
        self.assertEqual(self.queue.read_text().count("### Cache key"), 1)

    def test_a_changed_title_or_body_is_a_new_entry(self):
        self.capture("Cache key", "- a stale cache")
        self.capture("Cache key", "- a stale cache, again")
        self.capture("Cache keys", "- a stale cache")
        self.assertEqual(len(self.pending()["incidents"]), 3)

    def test_an_archived_entry_is_never_matched(self):
        first = self.capture("Cache key", "- a stale cache")
        self.drain(self.pending())
        second = self.capture("Cache key", "- a stale cache")
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.pending()["incidents"]), 1)

    def test_an_entry_the_archive_already_holds_is_not_pending_even_if_the_queue_still_lists_it(self):
        first = self.capture("Cache key", "- a stale cache")
        saved = self.queue.read_text()
        self.drain(self.pending())
        self.queue.write_text(saved)
        self.assertNotEqual(self.capture("Cache key", "- a stale cache"), first)

    def test_the_receipt_format_is_unchanged(self):
        self.assertRegex(self.capture("Cache key", "- b"), r'^LESSONS_CAPTURE_V1 q-[0-9a-f]{32} "Cache key"$')

    def test_an_op_id_capture_is_not_collapsed_into_a_different_pending_entry(self):
        plain = self.capture("Cache key", "- a stale cache")
        keyed = self.capture("Cache key", "- a stale cache", "--op-id", "fresh")
        self.assertNotEqual(plain, keyed)


class VerifyDrain(Project):
    def setUp(self):
        super().setUp()
        self.receipts = [self.capture(f"Lesson {n}", f"- body {n}") for n in range(3)]
        self.snapshot = self.root / "snapshot.json"
        self.snapshot.write_text(json.dumps(self.pending()), encoding="utf-8")

    def verify(self, *args, code=0):
        return self.run_graph("verify-drain", *args, code=code)

    def test_a_complete_drain_with_later_entries_left_alone_passes(self):
        later = self.capture("Arrived later", "- after the snapshot")
        self.drain(json.loads(self.snapshot.read_text()))
        out = self.verify("--snapshot", str(self.snapshot))
        self.assertIn("archived: 3 (drain 1 x3)", out)
        self.assertIn("still in the queue: none", out)
        self.assertIn("later pending entries kept: 1", out)
        self.assertIn("OK", out.splitlines()[-1])
        self.assertIn(self.qid(later), self.queue.read_text())

    def test_an_id_still_in_the_queue_fails(self):
        self.drain(json.loads(self.snapshot.read_text()), take=2)
        out = self.verify("--snapshot", str(self.snapshot), code=1)
        self.assertIn(self.qid(self.receipts[2]), out)
        self.assertIn("not in the archive: " + self.qid(self.receipts[2]), out)
        self.assertIn("still in the queue: " + self.qid(self.receipts[2]), out)
        self.assertIn("FAILED", out.splitlines()[-1])

    def test_a_drained_id_that_returns_to_the_queue_fails(self):
        saved = self.queue.read_text()
        self.drain(json.loads(self.snapshot.read_text()))
        self.queue.write_text(saved)
        out = self.verify("--snapshot", str(self.snapshot), code=1)
        self.assertIn("archived: 3", out)
        self.assertIn("still in the queue: " + self.qid(self.receipts[0]), out)

    def test_ids_file_forms_are_accepted(self):
        self.drain(json.loads(self.snapshot.read_text()))
        ids = [self.qid(r) for r in self.receipts]
        for name, text in (("a.json", json.dumps(ids)), ("b.txt", "\n".join(ids) + "\n"),
                           ("c.txt", ", ".join(ids))):
            path = self.root / name
            path.write_text(text, encoding="utf-8")
            self.assertIn("archived: 3", self.verify("--ids", str(path)))

    def test_the_drain_candidate_names_the_selected_entries_and_leaves_the_others_pending(self):
        self.drain(json.loads(self.snapshot.read_text()), take=2)
        candidate = self.root / "candidate.json"
        out = self.verify("--snapshot", str(candidate))
        self.assertIn("2 frozen id(s)", out)
        self.assertIn("later pending entries kept: 1", out)

    def test_it_reports_each_drain_an_id_landed_in(self):
        self.drain(json.loads(self.snapshot.read_text()), take=1, key="first")
        self.drain(self.pending(), key="second")
        out = self.verify("--snapshot", str(self.snapshot))
        self.assertIn("drain 1 x1", out)
        self.assertIn("drain 2 x2", out)

    def test_errors_exit_two(self):
        missing = self.root / "nope.json"
        self.assertTrue(self.verify("--snapshot", str(missing), code=2))
        empty = self.root / "empty.json"
        empty.write_text("[]", encoding="utf-8")
        self.assertIn("no queue ids", self.verify("--ids", str(empty), code=2))
        bad = self.root / "bad.txt"
        bad.write_text("not an id!", encoding="utf-8")
        self.assertIn("not a queue id", self.verify("--ids", str(bad), code=2))

    def test_the_arguments_are_checked(self):
        self.assertIn("exactly one", self.run_graph("verify-drain", code=2))
        self.assertIn("exactly one", self.run_graph("verify-drain", "--ids", "a", "--snapshot", "b", code=2))
        self.assertIn("require capture", self.run_graph("pending", "--op-id", "x", code=2))

    def test_the_publish_summary_is_still_exactly_five_lines(self):
        self.assertEqual(len(self.drain(json.loads(self.snapshot.read_text())).splitlines()), 5)

    def test_it_changes_nothing(self):
        self.drain(json.loads(self.snapshot.read_text()))
        before = (self.archive.read_bytes(), self.queue.read_bytes())
        self.verify("--snapshot", str(self.snapshot))
        self.assertEqual(before, (self.archive.read_bytes(), self.queue.read_bytes()))


if __name__ == "__main__":
    unittest.main()
