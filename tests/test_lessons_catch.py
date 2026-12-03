"""Tests for the public check recorder and its checkout-local state."""

import hermetic  # noqa: F401
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_migrate_v12 import SKILL

SCRIPTS = SKILL / "assets/lessons-loop/scripts"


class CatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "checkout"
        self.root.mkdir()
        self.state = Path(temp.name) / "state"
        self.env = {"XDG_STATE_HOME": str(self.state), "CLAUDE_PROJECT_DIR": str(self.root),
                    "LESSONS_LOOP_VERIFY": "0"}
        patch = mock.patch.dict(os.environ, self.env)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(sys.path.remove, str(SCRIPTS))
        sys.path.insert(0, str(SCRIPTS))
        import lessons_catch

        self.catch = lessons_catch
        key = hashlib.sha256(os.fsencode(self.root.resolve())).hexdigest()[:16]
        self.checkout_state = self.state / "lessons-loop" / key

    def enable(self):
        proc = subprocess.run([sys.executable, str(SCRIPTS / "lessons_catch.py"), "--enable"],
                              env=os.environ.copy(), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_outside_git_the_detectors_state_and_the_catch_log_do_not_share_a_directory(self):
        spec = importlib.util.spec_from_file_location("lessons_runtime", SCRIPTS.parent / "hooks" / "lessons_runtime.py")
        runtime = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runtime)
        detector = runtime.ensure_private_dir(runtime.state_dir(self.root, {"XDG_STATE_HOME": str(self.state)}))
        self.assertNotEqual(detector, self.checkout_state)
        config = detector / "config.json"
        config.write_text(json.dumps({"provider": "openrouter", "runtimes": {"codex": True}}))
        config.chmod(0o600)
        before = config.read_text()
        self.enable()
        self.assertEqual(config.read_text(), before, "--enable rewrote the detector's consent")
        self.assertTrue(self.catch.enabled(self.root))
        proc = subprocess.run([sys.executable, str(SCRIPTS / "lessons_catch.py")], env=os.environ.copy(), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_explicit_opt_in_and_verification_mode_are_checkout_local(self):
        self.assertFalse(self.catch.record("check-1", "blocked", "hook", "work"))
        self.assertFalse(self.state.exists())
        self.enable()
        self.assertTrue(self.catch.record("check-1", "clear", "hook", "work"))
        with mock.patch.dict(os.environ, {"LESSONS_LOOP_VERIFY": "1"}):
            self.assertTrue(self.catch.record("check-1", "blocked", "hook", "work"))
        files = list((self.checkout_state / "catches").glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        rows = [json.loads(line) for line in files[0].read_text().splitlines()]
        self.assertEqual([(row["rule_key"], row["outcome"], row["mode"]) for row in rows],
                         [("check-1", "clear", "work"), ("check-1", "blocked", "verification")])
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(files[0].parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.checkout_state / "config.json").stat().st_mode), 0o600)
        self.assertFalse(self.catch.enabled(self.root / "different"))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_a_logging_error_leaves_the_check_result_and_state_intact(self):
        self.enable()
        (self.checkout_state / "catches").write_text("cannot append here")

        def check(value):
            if value is None:
                return None
            self.catch.record("check-1", "blocked", "test", "work")
            return "block"

        self.assertIsNone(check(None))
        self.assertEqual(check("applicable"), "block")
        self.assertEqual((self.checkout_state / "catches").read_text(), "cannot append here")

    def test_concurrent_recording_keeps_one_line_per_evaluation(self):
        self.enable()
        with ThreadPoolExecutor(max_workers=8) as pool:
            writes = list(pool.map(lambda i: self.catch.record(f"rule-{i}", "clear", "ci", "work"), range(24)))
        self.assertEqual(writes, [True] * 24)
        events, invalid = self.catch.read_events(self.root)
        self.assertEqual(invalid, 0)
        self.assertEqual(len({event["event_id"] for event in events}), 24)
        self.assertCountEqual([event["rule_key"] for event in events], [f"rule-{i}" for i in range(24)])

    def test_relative_xdg_is_ignored_and_a_broken_segment_is_reported(self):
        self.enable()
        self.assertTrue(self.catch.record("check-1", "warned", "test", "work"))
        path, = (self.checkout_state / "catches").glob("*.jsonl")
        with path.open("ab") as handle:
            handle.write(path.read_bytes())
            handle.write(b'{"unfinished":')
        event = json.loads(path.read_bytes().splitlines()[0])
        future = datetime.now(timezone.utc) + timedelta(days=1)
        event.update(event_id="a" * 32, at=future.isoformat())
        fd = os.open(path.parent / f"{future.date()}.jsonl", os.O_WRONLY | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(event) + "\n")
        events, invalid = self.catch.read_events(self.root)
        self.assertEqual((len(events), invalid), (1, 1))
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state")}):
            self.assertFalse(self.catch.record("check-1", "blocked", "hook", "work"))
            self.assertFalse((self.root / "state").exists())
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "relative"}):
            self.assertEqual(self.catch.config_path(self.root).parts[:-3], (Path.home() / ".local/state").parts)

    def test_daily_retention_leaves_unrelated_files_alone(self):
        self.enable()
        directory = self.checkout_state / "catches"
        directory.mkdir(mode=0o700)
        old_day = (datetime.now(timezone.utc) - timedelta(days=95)).date()
        expired = directory / f"{old_day}.jsonl"
        expired.touch(mode=0o600)
        notes = directory / "notes.txt"
        notes.write_text("keep this")
        self.assertTrue(self.catch.record("check-1", "clear", "ci", "work"))
        self.assertFalse(expired.exists())
        self.assertEqual(notes.read_text(), "keep this")


    def test_status_distinguishes_invalid_config_from_opt_out(self):
        self.enable()
        config = self.checkout_state / "config.json"
        script = str(SCRIPTS / "lessons_catch.py")
        for broken, mode in (("{broken", 0o600), ('{"catches":true}', 0o644)):
            with self.subTest(mode=mode):
                config.write_text(broken)
                config.chmod(mode)
                proc = subprocess.run([sys.executable, script], env=os.environ.copy(), capture_output=True, text=True)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn("lessons_catch:", proc.stderr)
