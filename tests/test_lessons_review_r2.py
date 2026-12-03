from __future__ import annotations

import hermetic  # noqa: F401
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_lessons_review import ASSETS, CHECKER, DRAIN, FORMAT, V142, archive
from test_migrate_v12 import MigrationBase, S, snapshot


class UpgradeRoundTwo(MigrationBase):
    installer = V142

    def stage(self, component, name="proposed"):
        return self.root / ".claude/lessons-merge" / component / name

    def resolve(self, component, source, transform=lambda text: text):
        self.stage(component, "resolved").write_text(transform((ASSETS / source).read_text()), encoding="utf-8")

    def live_snapshot(self):
        return {key: value for key, value in snapshot(self.root).items()
                if not str(key).startswith(".claude/lessons-merge")}

    def test_unknown_base_stages_both_files_without_upgrading_any_live_asset(self):
        self.seed_old()
        self.git_init()
        subprocess.run(["git", "add", "."], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=Testing", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "Legacy install"], cwd=self.root, check=True)
        skill = self.root / DRAIN
        skill.write_text(skill.read_text() + "\nRun the billing smoke suite.\n")
        before = self.live_snapshot()
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertIn("unknown base", out)
        self.assertEqual(self.live_snapshot(), before)
        self.assertEqual(self.stage("implement-ll", "ours").read_bytes(), skill.read_bytes())
        self.assertEqual(self.stage("implement-ll").read_bytes(), (ASSETS / "skills/implement-ll/SKILL.md").read_bytes())
        self.resolve("implement-ll", "skills/implement-ll/SKILL.md", lambda s: s + "\nRun the billing smoke suite.\n")
        status, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertEqual(status, 0, out)
        config = json.loads((self.root / FORMAT).read_bytes())
        self.assertEqual(config["archive_format"], "native")
        self.assertEqual(config["components"][DRAIN], {
            "sha256": hashlib.sha256((ASSETS / "skills/implement-ll/SKILL.md").read_bytes()).hexdigest(),
            "version": S.INSTALL_VERSION,
        })
        skill.write_text(skill.read_text().replace("Run the billing smoke suite.", "Run the receipt audit."))
        after = skill.read_bytes()
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertEqual(skill.read_bytes(), after)

    def test_explicitly_keeping_a_compatible_project_file_is_idempotent(self):
        self.seed_old()
        skill = self.root / DRAIN
        adapted = (ASSETS / "skills/implement-ll/SKILL.md").read_bytes() + b"\nRun the billing smoke suite.\n"
        skill.write_bytes(adapted)
        self.run_installer("--upgrade")
        self.stage("implement-ll", "resolved").write_bytes(adapted)
        status, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertEqual(status, 0, out)
        self.assertEqual(archive.archive_format(self.root), "native")
        before = self.live_snapshot()
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertIn("verified merge up to date", out)
        self.assertNotIn("stage merge conflict", out)
        self.assertEqual(self.live_snapshot(), before)

    def test_edited_jev_detector_is_in_bare_preview_and_rejects_bad_resolution(self):
        self.seed_old("--seed", "--jev-provider", "openrouter")
        detector = self.root / ".claude/hooks/lesson_detect.py"
        detector.write_text(detector.read_text() + "\n# Local behavior.\n")
        before = self.live_snapshot()
        status, out = self.run_installer("--dry-run")
        self.assertEqual(status, 0, out)
        self.assertIn("lesson_detect.py", out)
        self.assertIn("held in legacy mode", out)
        self.assertEqual(self.live_snapshot(), before)
        self.run_installer("--upgrade")
        self.resolve("detector", "hooks/lesson_detect.py", lambda s: s.replace(
            "def is_capture_command(", "def missing_capture_command("))
        status, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertIn("capture", out)
        self.assertEqual(self.live_snapshot(), before)

    def test_skill_resolution_validates_flag_and_exact_markers(self):
        self.seed_old()
        skill = self.root / DRAIN
        skill.write_text(skill.read_text() + "\nLocal text.\n")
        self.run_installer("--upgrade")
        src = "skills/implement-ll/SKILL.md"
        self.resolve("implement-ll", src, lambda s: s.replace("publish --drain ", "publish --drain-file "))
        before = self.live_snapshot()
        _, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertIn("--drain-file", out)
        self.assertEqual(self.live_snapshot(), before)
        original = (ASSETS / src).read_text()
        self.stage("implement-ll", "resolved").write_bytes((original + "\n<<<<<<< ours\nText\n").replace("\n", "\r\n").encode())
        _, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertIn("markers", out)
        self.assertEqual(self.live_snapshot(), before)
        self.stage("implement-ll", "resolved").write_bytes((original + "\nSummary\n=======\n\nBody.\n").replace("\n", "\r\n").encode())
        rc, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertEqual(rc, 0, out)
        self.assertIn("Active archive format: native", out)
        self.assertIn(b"Summary\r\n=======\r\n", skill.read_bytes())

    def test_moved_hook_and_inherited_overrides_cannot_certify_cutover(self):
        self.make_old_project()
        settings = self.root / ".claude/settings.json"
        moved = self.root / "tools/session_start_lessons.py"
        moved.parent.mkdir()
        original = self.root / ".claude/hooks/session_start_lessons.py"
        moved.write_bytes(original.read_bytes())
        settings.write_text(settings.read_text().replace(".claude/hooks/session_start_lessons.py", "tools/session_start_lessons.py"))
        rc, out = self.run_installer("--upgrade", env={"LESSONS_ARCHIVE": "/missing", "LESSONS_QUEUE": "/missing"})
        self.assertEqual(rc, 0, out)
        self.assertIn("tools/session_start_lessons.py", out)
        self.assertIn("held in legacy mode", out)
        self.assertNotEqual(archive.archive_format(self.root), "native")

    def test_alternate_ledger_hook_probes_with_clean_caller_environment(self):
        self.make_old_project()
        settings = self.root / ".claude/settings.json"
        alternate = self.root / "tools/team_context.py"
        alternate.parent.mkdir()
        alternate.write_bytes((self.root / ".claude/hooks/session_start_lessons.py").read_bytes())
        settings.write_text(settings.read_text().replace(".claude/hooks/session_start_lessons.py", "tools/team_context.py"))
        raw_registration = settings.read_bytes()
        status, out = self.run_installer("--upgrade", env={"LESSONS_ARCHIVE": "/missing", "LESSONS_QUEUE": "/missing"})
        self.assertEqual(status, 0, out)
        self.assertIn("held in legacy mode by tools/team_context.py", out)
        self.assertEqual(settings.read_bytes(), raw_registration)

    def test_nested_git_root_excludes_project_locks_and_accepts_empty_hook_group(self):
        outer = self.root
        self.git_init()
        self.root = outer / "apps/subproject"
        self.root.mkdir(parents=True)
        settings = self.root / ".claude/settings.json"
        settings.parent.mkdir()
        settings.write_text('{"hooks":{"SessionStart":[{"matcher":"startup"}]}}')
        status, out = self.run_installer("--seed")
        self.assertEqual(status, 0, out)
        for name in (".lessons.md.lock", ".LESSONS-ARCHIVE.jsonl.lock"):
            result = subprocess.run(["git", "check-ignore", "-q", f"apps/subproject/docs/{name}"], cwd=outer)
            self.assertEqual(result.returncode, 0)


    def test_publication_survives_rollback_at_the_commit_point(self):
        self.make_old_project()
        native = self.root / "docs/LESSONS-ARCHIVE.jsonl"
        queue = self.root / "docs/lessons.md"
        write = S.Journal.write

        def publish_before_failed_commit(journal, path, text, **kwargs):
            if path == (self.root / FORMAT).resolve() and json.loads(text)["archive_format"] == "native":
                self.assertEqual(archive.archive_format(self.root), "legacy")
                pending = archive.pending(queue, native)
                incident, = pending["incidents"]
                batch = {**pending, "model": None, "incidents": [{
                    **incident, "assessment": {"status": "none_found", "targets": []},
                }], "decisions": [{
                    "rule_key": "test-published", "disposition": "applied", "rule": "Keep the acknowledged rule.",
                    "reason": None, "homes": [{"kind": "instruction", "path": "CLAUDE.md"}],
                    "implementation_revision": None, "edges": [], "queue_ids": [incident["queue_id"]],
                }]}
                archive.publish(queue, native, batch, "1.5.0")
                raise OSError("the format file could not be committed")
            return write(journal, path, text, **kwargs)

        with mock.patch.object(S.Journal, "write", autospec=True, side_effect=publish_before_failed_commit):
            status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 1, out)
        self.assertIn("Preserved changed native archive during rollback", out)
        self.assertEqual(archive.archive_format(self.root), "legacy")
        self.assertEqual(archive.read_native(native).drains[-1]["decisions"][0]["rule_key"], "test-published")
        self.assertEqual(archive.parse_native_queue(queue.read_text())[1], [])
        _, preview = self.run_installer("--upgrade", "--dry-run")
        self.assertIn("contains published drains", preview)

    def test_native_verification_rejects_bad_registered_hook_json_and_checker_status(self):
        original_root = self.root
        hook = ".claude/hooks/session_start_lessons.py"
        captures = [
            ("hook", hook, "hooks/session_start_lessons.py", "def main() -> int:\n",
             """    if json.loads((Path(os.environ["CLAUDE_PROJECT_DIR"]) / ".claude/lessons-loop.json").read_text())["archive_format"] == "native":
        print("[]")
        return 0
""", "expected a SessionStart object, got list"),
            ("checker", CHECKER, "scripts/lessons_graph.py", "def main(argv: list[str]) -> int:\n",
             """    if not argv and not os.getenv("LESSONS_ARCHIVE") and archive.archive_format(project_root()) == "native":
        return 3
""", "exited 3 on the active native archive"),
        ]
        for component, rel, src, signature, body, diagnostic in captures:
            with self.subTest(component=component):
                self.root = original_root / component
                self.root.mkdir()
                self.make_old_project()
                path = self.root / rel
                original = path.read_bytes()
                path.write_bytes(original + b"\n# Local behavior.\n")
                before = self.live_snapshot()
                self.run_installer("--upgrade")
                self.resolve(component, src, lambda s: s.replace(signature, signature + body, 1))
                status, out = self.run_installer("--upgrade", "--resolve-merge")
                self.assertEqual(status, 1, out)
                self.assertIn(diagnostic, out)
                self.assertEqual(self.live_snapshot(), before)

    def test_incompatible_clean_merge_stages_a_proposal_and_can_resume(self):
        self.seed_old()
        self.record_installed_base(CHECKER)
        checker = self.root / CHECKER
        checker.write_text(checker.read_text() + "\n# Project note.\n")
        before = self.live_snapshot()
        with mock.patch.object(S, "verify_baseline", return_value=["check --structure-only failed (exit 3)"]):
            status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 1, out)
        self.assertEqual(self.live_snapshot(), before)
        self.assertIn("check --structure-only failed", out)
        self.assertIn("# Project note.", self.stage("checker").read_text())
        self.resolve("checker", "scripts/lessons_graph.py", lambda s: s + "\n# Project note.\n")
        status, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertEqual(status, 0, out)
        self.assertEqual(archive.archive_format(self.root), "native")

    def test_old_suite_can_be_preserved_when_a_checker_resolution_is_verified(self):
        self.seed_old()
        checker = self.root / CHECKER
        checker.write_text(checker.read_text() + "\n# Project note.\n")
        suite = self.root / "tests/lessons_loop/test_lessons_loop.py"
        suite.write_text('print("Project suite")\n')
        before = self.live_snapshot()
        self.run_installer("--upgrade")
        self.assertEqual(self.live_snapshot(), before)
        self.resolve("checker", "scripts/lessons_graph.py", lambda s: s + "\n# Project note.\n")
        status, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertEqual(status, 0, out)
        self.assertEqual(suite.read_bytes(), before["tests/lessons_loop/test_lessons_loop.py"])
        self.assertEqual(archive.archive_format(self.root), "native")

    def test_edit_to_initially_pristine_destination_is_preserved(self):
        self.seed_old()
        checker = self.root / CHECKER
        original = checker.read_bytes()
        plan = S.plan_states

        def edit_after_plan(*args, **kwargs):
            result = plan(*args, **kwargs)
            checker.write_bytes(original + b"\n# Added during planning.\n")
            return result

        with mock.patch.object(S, "plan_states", side_effect=edit_after_plan):
            status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 1, out)
        self.assertIn("changed after merge planning", out)
        self.assertEqual(checker.read_bytes(), original + b"\n# Added during planning.\n")

    def test_clean_merge_preserves_mode_and_crlf(self):
        self.seed_old()
        self.record_installed_base(CHECKER, DRAIN)
        checker = self.root / CHECKER
        checker.write_bytes(checker.read_bytes() + b"\n# Local private note.\n")
        checker.chmod(0o700)
        skill = self.root / DRAIN
        skill.write_bytes((skill.read_text() + "\nRun the billing smoke suite.\n").replace("\n", "\r\n").encode())
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertIn("Active archive format: native", out)
        self.assertEqual(checker.stat().st_mode & 0o777, 0o700)
        self.assertIn(b"Run the billing smoke suite.\r\n", skill.read_bytes())

    def test_adjacent_insertions_and_deletions_conflict_without_resurrecting_lines(self):
        base = "def foo():\n    return 1\n\ndef bar():\n    return 2\n"
        theirs = "def bar():\n    return 2\n"
        for ours in ("@local_guard\n" + base, base.replace("def bar():", "@local_guard\ndef bar():")):
            with self.subTest(ours=ours):
                result, conflict = S.merge_lines(base, ours, theirs)
                self.assertTrue(conflict)
                self.assertIn("<<<<<<< ours", result)
        clean, conflict = S.merge_lines("a\nb\nc\nd\ne\n", "a\nc\nd\ne\n", "a\nb\nc\nd\nnew\n")
        self.assertFalse(conflict)
        self.assertEqual(clean, "a\nc\nd\nnew\n")

    def test_existing_git_conflict_is_never_activated_automatically(self):
        self.seed_old()
        skill = self.root / DRAIN
        skill.write_bytes(skill.read_bytes() + b"\n<<<<<<< HEAD\nRun the gate.\n=======\nSkip it.\n>>>>>>> topic\n")
        before = self.live_snapshot()
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertIn("unknown base", out)
        self.assertEqual(self.live_snapshot(), before)
        self.assertIn(b"<<<<<<< HEAD", self.stage("implement-ll", "ours").read_bytes())


class ArchiveRoundTwo(unittest.TestCase):
    def test_replacing_private_queue_preserves_its_readers_and_shared_archive_narrows(self):
        queue = SimpleNamespace(st_mode=0o640, st_uid=501, st_gid=80)
        self.assertEqual(archive.shared_archive_mode(0o644, 501, 20, queue), 0o600)
        self.assertEqual(archive.shared_archive_mode(0o644, 501, 80, queue), 0o640)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lessons.md"
            path.write_text("## Open\n")
            initial = path.stat()
            different = next((gid for gid in os.getgroups() if gid != initial.st_gid), None)
            if different is not None:
                os.chown(path, -1, different)
                path.chmod(0o640)
                archive.capture(path, {"title": "Keep this private", "body": "A private body."})
                self.assertEqual(path.stat().st_gid, different)
                self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_only_known_numbered_fitness_notes_survive_migration(self):
        text = ("## 2026-03-01 — drain 1\n| ID | Rule | Home | Commit | Edges |\n"
                "| --- | --- | --- | --- | --- |\n| L1.1 | Check it. | CLAUDE.md | - | - |\n\n")
        archive.migrate_table((text + "- L1.1: This rule would have caught the defect.\n").encode())
        with self.assertRaisesRegex(archive.ArchiveError, "unimported lesson L1.3"):
            archive.migrate_table((text + "- L1.3: Run the release smoke test.\n").encode())

    def test_same_day_dated_sections_still_need_descending_drain_numbers(self):
        text = ("## 2026-03-01 — drain 1\n| ID | Rule | Home | Commit | Edges |\n"
                "| --- | --- | --- | --- | --- |\n| L1.1 | Check it. | CLAUDE.md | - | - |\n")
        newer = text.replace("drain 1", "drain 2").replace("L1.1", "L2.1")
        with self.assertRaisesRegex(archive.ArchiveError, "same-day"):
            archive.migrate_table((text + "\n" + newer).encode())
        ledger = archive.migrate_table((newer + "\n" + text).encode())
        self.assertEqual([d["decisions"][0]["id"] for d in ledger.drains], ["L1.1", "L2.1"])

    def test_correction_cannot_make_migrated_decline_retire_an_applied_rule(self):
        text = ("## 2026-03-02\n| ID | Rule | Home | Commit | Edges |\n"
                "| --- | --- | --- | --- | --- |\n| L2.1 | Declined: no rule. | - | - | - |\n\n"
                "## 2026-03-01\n| ID | Rule | Home | Commit | Edges |\n"
                "| --- | --- | --- | --- | --- |\n| L1.1 | Check it. | CLAUDE.md | - | - |\n")
        ledger = archive.migrate_table(text.encode())
        correction = {"type": "correction", "schema_version": 1, "correction_id": "c" * 64,
                      "target_drain_id": ledger.drains[-1]["drain_id"], "corrected_at": "2026-04-01T00:00:00Z",
                      "reason": "clarify", "changes": [{"type": "decision", "target": "legacy-L2.1",
                      "set": {"edges": [{"kind": "reverses", "target": "legacy-L1.1"}]}}]}
        with self.assertRaisesRegex(archive.ArchiveError, "declined decision cannot retire"):
            archive.validate_native(ledger.data + archive.encode_record(correction))


class WorkflowRoundTwo(unittest.TestCase):
    def test_drain_instructions_carry_the_snapshot_path_to_the_next_shell(self):
        skill = (ASSETS / "skills/implement-ll/SKILL.md").read_text()
        self.assertIn('printf \'%s\\n\' "$drain_dir"', skill)
        self.assertIn("Use the printed absolute directory", skill)
        self.assertIn("drain_dir='/absolute/directory/printed/in/step/2'", skill)

    def test_upgrade_guide_gates_report_and_parent_skill_describes_empty_seed(self):
        plugin = ASSETS.parent.parent
        readme = (plugin.parents[3] / "README.md").read_text().split("## Upgrading to 1.5", 1)[1]
        self.assertIn("After native cutover, use the installer's printed `report` command.", readme)
        parent = (plugin / "SKILL.md").read_text()
        self.assertIn("install an empty queue and an empty native archive", parent)


if __name__ == "__main__":
    unittest.main()
