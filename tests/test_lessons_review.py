"""Regressions for the v1.5 archive, installer and workflow review."""

import hermetic  # noqa: F401
from pathlib import Path
import importlib
import json
import os
import stat
import subprocess
import sys
import unittest
from unittest import mock

from test_migrate_v12 import HERE, MigrationBase, S, SKILL, snapshot
import test_lessons_observability as observations

ASSETS = SKILL / "assets/lessons-loop"
sys.path.insert(0, str(ASSETS / "scripts"))
try:
    archive = importlib.import_module("lessons_archive")
    catch = importlib.import_module("lessons_catch")
finally:
    sys.path.remove(str(ASSETS / "scripts"))

V142 = HERE / "fixtures/v1_4_2/scripts/seed_lessons.py"
CHECKER = "scripts/lessons_graph.py"
DRAIN = ".claude/skills/implement-ll/SKILL.md"
FORMAT = ".claude/lessons-loop.json"


class ArchiveReview(unittest.TestCase):
    def test_fractional_seconds_are_portable(self):
        self.assertEqual(archive._utc("2026-03-04T12:23:34.1Z", "timestamp").microsecond, 100000)

    def test_migration_rejects_ambiguous_sections_and_oldest_first_order(self):
        newest = "## 2026-04-01\n| id | rule | home | commit | edges |\n| --- | --- | --- | --- | --- |\n| L2.1 | Check it. | CLAUDE.md | — | — |\n"
        older = newest.replace("2026-04-01", "2026-03-01").replace("L2.1", "L1.1")
        for text in (older + "\n" + newest, newest + "\n## Releasing\n- Run a cold install.\n",
                     "# Archive\n\n## Releasing\n- Run a cold install.\n"):
            with self.subTest(text=text):
                with self.assertRaises(archive.ArchiveError):
                    archive.migrate_table(text.encode())
        self.assertEqual(len(archive.migrate_table((newest + "\n- L2.1 would have caught it.\nL10n notes.\n").encode()).drains), 1)

    def test_unavailable_home_never_breaks_a_check(self):
        with mock.patch.object(Path, "home", side_effect=RuntimeError("no home")):
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": ""}):
                self.assertFalse(catch.enabled())
                self.assertFalse(catch.record("example", "blocked", "hook"))
                self.assertEqual(catch.read_events()[0], [])

    def test_declined_decisions_cannot_retire_a_native_rule(self):
        prior = {"first": (1, True)}
        decision = {"rule_key": "decline", "disposition": "declined", "queue_ids": [],
                    "edges": [{"kind": "moves", "target": "first", "reason": "refactor", "rationale": "Declined."}]}
        with self.assertRaises(archive.ArchiveError):
            archive._check_edges(decision, prior, 2, {}, False)

    def test_migrated_correction_cannot_create_a_self_edge(self):
        existing = archive.migrate_table(
            b"## 2026-06-01\n| id | rule | home | commit | edges |\n| --- | --- | --- | --- | --- |\n"
            b"| L1.1 | Keep it. | CLAUDE.md | - | - |\n")
        correction = {"type": "correction", "schema_version": 1, "correction_id": "c" * 64,
                      "target_drain_id": existing.drains[0]["drain_id"], "corrected_at": "2026-07-01T00:00:00Z",
                      "reason": "change", "changes": [{"type": "decision", "target": "legacy-L1.1",
                      "set": {"edges": [{"kind": "reverses", "target": "legacy-L1.1"}]}}]}
        with self.assertRaises(archive.ArchiveError):
            archive.validate_native(existing.data + archive.encode_record(correction))

    def test_pending_snapshot_retries_if_publication_moves_an_entry(self):
        with mock.patch.object(archive, "read_native", side_effect=[
                mock.Mock(data=b"before"), mock.Mock(data=b"after")]):
            path = mock.Mock()
            path.read_bytes.side_effect = [b"after", b"after"]
            with mock.patch.object(archive, "read_queue", side_effect=["", "updated queue"]):
                ledger, queue, problem = archive.native_snapshot(path, Path("lessons.md"))
        self.assertEqual((ledger.data, queue, problem), (b"after", "updated queue", None))
        path.read_bytes.side_effect = PermissionError("archive became unreadable")
        with mock.patch.object(archive, "read_native", return_value=ledger):
            with self.assertRaisesRegex(archive.ArchiveError, "archive became unreadable"):
                archive.native_snapshot(path, Path("lessons.md"))

    def test_resolved_display_id_does_not_match_an_unresolved_historical_target(self):
        old = archive.migrate_table(
            b"## 2026-03-01\n| id | rule | home | commit | edges |\n| --- | --- | --- | --- | --- |\n"
            b"| L1.1 | Keep it. | CLAUDE.md | - | moves L2.1 |\n")
        rule = {"id": "L2.1", "rule_key": "new-rule", "disposition": "applied", "rule": "Fresh native rule.",
                "reason": None, "homes": [{"kind": "instruction", "path": "CLAUDE.md"}],
                "implementation_revision": None, "edges": [], "queue_ids": []}
        native = {"schema_version": 1, "type": "drain", "provenance": "native", "model": None,
                  "drain_seq": 2, "drained_at": "2026-04-01T00:00:00Z", "workflow_version": "1.5.0",
                  "decisions": [rule], "incidents": []}
        native["drain_id"] = archive.native_drain_id(native)
        ledger = archive.validate_native(old.data + archive.encode_record(native))
        self.assertEqual({entry.id for entry in archive.live_rules(ledger.entries())}, {"L1.1", "L2.1"})

    def test_catch_state_cannot_resolve_inside_checkout_when_base_is_its_parent(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lessons-loop"
            root.mkdir(mode=0o700)
            with mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}):
                with self.assertRaises(ValueError):
                    catch.config_path(root)
                self.assertFalse(catch.record("example", "clear", "test", root=root))
            self.assertEqual(list(root.iterdir()), [])


class UpgradeReview(MigrationBase):
    installer = V142

    def change(self, rel, transform):
        path = self.root / rel
        path.write_text(transform(path.read_text()))
        return path

    def test_project_paragraph_and_checker_addition_merge_and_cut_over(self):
        self.seed_old()
        self.record_installed_base(DRAIN, CHECKER)
        skill = self.change(DRAIN, lambda text: text + "\n## Local gate\n\nRun the billing smoke suite.\n")
        checker = self.change(CHECKER, lambda text: text + "\n# Local checker constraint.\n")
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertIn("Run the billing smoke suite.", skill.read_text())
        self.assertIn("publish --drain", skill.read_text())
        self.assertIn("Local checker constraint.", checker.read_text())
        self.assertIn("Active archive format: native", out)

    def test_project_change_after_merge_planning_is_preserved(self):
        self.seed_old()
        self.record_installed_base(DRAIN)
        skill = self.change(DRAIN, lambda text: text + "\nRun the billing smoke suite.\n")
        first = skill.read_bytes()
        plan = S.plan_merge

        def change_during_planning(lay, file, files, resolve):
            state = plan(lay, file, files, resolve)
            if file["dest"] == DRAIN:
                skill.write_bytes(first + b"Also run the receipt smoke suite.\n")
            return state

        with mock.patch.object(S, "plan_merge", side_effect=change_during_planning):
            status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 1, out)
        self.assertIn("changed after merge planning", out)
        self.assertEqual(skill.read_bytes(), first + b"Also run the receipt smoke suite.\n")
        self.assertEqual(archive.archive_format(self.root), "legacy")

    def test_conflict_staged_and_agent_can_resume_without_losing_live_file(self):
        self.seed_old()
        self.record_installed_base(DRAIN)
        path = self.change(DRAIN, lambda text: text.replace("Route every open entry", "For billing, route each open entry"))
        old = path.read_bytes()
        before = snapshot(self.root)
        status, out = self.run_installer("--upgrade", "--dry-run")
        self.assertEqual(status, 0, out)
        self.assertEqual(snapshot(self.root), before)
        self.assertIn("conflict", out.lower())
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        staged = self.root / ".claude/lessons-merge/implement-ll"
        self.assertIn("<<<<<<< ours", (staged / "proposed").read_text())
        self.assertIn("--resolve-merge", out)
        self.assertEqual(path.read_bytes(), old)
        self.assertEqual(json.loads((self.root / FORMAT).read_text())["archive_format"], "legacy")
        (staged / "resolved").write_text((ASSETS / "skills/implement-ll/SKILL.md").read_text() + "\nFor billing, run the billing smoke suite.\n")
        status, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertEqual(status, 0, out)
        self.assertIn("Active archive format: native", out)
        self.assertIn("For billing", path.read_text())

    def test_unknown_base_stays_legacy_with_a_reason(self):
        self.seed_old()
        from argparse import Namespace
        lay = S.detect_layout(Namespace(root=str(self.root), docs_dir=None, scripts_dir=None, tests_dir=None))
        for file in S.planned_files(lay, empty_queue=True):
            path = self.root / file["dest"]
            if file.get("legacy") and path.is_file():
                if path.suffix == ".py":
                    path.write_text(path.read_text() + "\n# Entire bundle customised.\n")
                else:
                    path.write_text(path.read_text() + "\nLocal content.\n")
        status, out = self.run_installer("--upgrade", "--dry-run")
        self.assertEqual(status, 0, out)
        self.assertIn("unknown base", out)
        self.assertIn("held in legacy mode", out)

    def test_queue_permissions_and_environment_on_real_native_verification(self):
        self.make_old_project()
        (self.root / "docs/lessons.md").chmod(0o600)
        status, out = self.run_installer("--upgrade", env={"LESSONS_ARCHIVE": "/missing.jsonl", "LESSONS_QUEUE": "/missing.md"})
        self.assertEqual(status, 0, out)
        self.assertIn("docs/LESSONS-ARCHIVE.jsonl", out.split("SessionStart hook, triggered", 1)[1])
        self.assertEqual(stat.S_IMODE((self.root / "docs/LESSONS-ARCHIVE.jsonl").stat().st_mode), 0o600)

    def test_legacy_registration_environment_and_additional_queue_section_block_cutover(self):
        self.make_old_project()
        settings = self.root / ".claude/settings.json"
        original = settings.read_text()
        settings.write_text(original.replace("python3", "LESSONS_ARCHIVE=docs/LESSONS-ARCHIVE.md python3", 1))
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertIn("held in legacy mode", out)
        self.assertIn("LESSONS_ARCHIVE", out)
        settings.write_text(original)
        self.change("docs/lessons.md", lambda s: s + "\n## Open for next drain\n### Do not lose this\n")
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertIn("pending titles", out)
        self.assertEqual(json.loads((self.root / FORMAT).read_text())["archive_format"], "legacy")

    def test_spaced_scripts_directory_and_helper_collision(self):
        self.seed_old("--seed", "--scripts-dir", "build tools")
        custom = self.root / "build tools/lessons_archive.py"
        custom.write_text('"""Local helper."""\n')
        checker = self.root / "build tools/lessons_graph.py"
        old = checker.read_bytes()
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertEqual(checker.read_bytes(), old)
        self.assertIn("held in legacy mode", out)
        custom.rename(custom.with_suffix(".local"))
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertIn("Active archive format: native", out)
        self.assertIn('python3 "build tools/lessons_graph.py"', (self.root / DRAIN).read_text())

    def test_native_locks_are_locally_excluded_in_git(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        status, out = self.run_installer("--seed")
        self.assertEqual(status, 0, out)
        for rel in ("docs/.lessons.md.lock", "docs/.LESSONS-ARCHIVE.jsonl.lock"):
            status = subprocess.run(["git", "-C", str(self.root), "check-ignore", "-q", rel]).returncode
            self.assertEqual(status, 0, rel)

    def test_dry_run_does_not_claim_unverified_duplicate_hook(self):
        self.seed_old()
        settings = self.root / ".claude/settings.json"
        data = json.loads(settings.read_text())
        data["hooks"]["SessionStart"].append({"hooks": [{"type": "command",
            "command": 'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/other.py"'}]})
        settings.write_text(json.dumps(data))
        (self.root / ".claude/hooks/other.py").write_text("# docs/lessons.md\n")
        status, out = self.run_installer("--upgrade", "--dry-run")
        self.assertEqual(status, 0, out)
        self.assertIn("Upgrade will check whether it injects rules", out)
        self.assertNotIn("unregister one", out)

    def test_installed_hook_distinguishes_malformed_queue_from_empty_queue(self):
        self.make_old_project()
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        queue = self.root / "docs/lessons.md"
        queue.write_text("## Open\n\n### Undrained\n<!-- lessons-loop: {broken -->\n")
        result = subprocess.run([sys.executable, str(self.root / ".claude/hooks/session_start_lessons.py")],
                                capture_output=True, text=True, cwd=self.root, check=True)
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Lessons queue needs repair", context)
        self.assertIn("L1.1", context)


# Reuse the mixed ledger and event factory without rediscovering its contract tests.
class MeasurementReview(unittest.TestCase):
    setUp = observations.ObservationTests.setUp
    write_archive = observations.ObservationTests.write_archive
    command = observations.ObservationTests.command
    append_events = observations.ObservationTests.append_events
    event = observations.ObservationTests.event

    def test_partial_catch_export_fails_before_creating_output(self):
        self.append_events(self.event("clear"))
        path, = self.state.glob("lessons-loop/*/catches/*.jsonl")
        with path.open("ab") as handle:
            handle.write(b"{broken")
        self.assertIn("catch segment", self.command("export", "--include-catches", "--output", str(self.output), code=2))
        self.assertFalse(self.output.exists())

    def test_export_retains_work_window_and_remaps_sequence(self):
        self.append_events(self.event("clear"), {**self.event("warned", id_="b" * 32),
                                                "rule_key": "unmapped-key", "at": self.capture_time})
        self.command("export", "--include-catches", "--output", str(self.output))
        data = json.loads(self.output.read_text())
        self.assertEqual(data["drains"][1]["sequence"], 1)
        self.assertIn("cutoff_week", data["catches"])
        self.assertLess(data["catches"]["window"]["first_week"], data["catches"]["window"]["last_week"])
        self.assertEqual(len(data["catches"]["outcomes"]), 1)

    def test_report_identifies_each_move_and_its_destination(self):
        result = self.command("report")
        self.assertIn("L1.1 → L2.1 · test · retains prose", result)

    def test_migrated_recurrences_only_count_earlier_applied_targets(self):
        text = (
            "## 2026-04-01\n| id | rule | home | commit | edges |\n| --- | --- | --- | --- | --- |\n"
            "| L2.1 | First applied. | CLAUDE.md | - | - |\n"
            "| L2.2 | Same drain. | CLAUDE.md | - | recurs L2.1 |\n"
            "| L2.3 | A decline target. | CLAUDE.md | - | recurs L1.1 |\n"
            "## 2026-03-01\n| id | rule | home | commit | edges |\n| --- | --- | --- | --- | --- |\n"
            "| L1.1 | declined: no rule. | - | - | - |\n"
        )
        self.archive.write_bytes(archive.migrate_table(text.encode()).data)
        result = self.command("report")
        self.assertIn("0 of 3 decisions recorded a recurrence", result)
        self.assertIn("No findings for live rule versions", result)

    def test_native_list_uses_declared_home_kinds(self):
        self.assertIn("instruction,test", self.command("check", "--list"))


class WorkflowReview(unittest.TestCase):
    def test_native_instructions_use_private_scratch_and_verify_after_publication(self):
        skill = (ASSETS / "skills/implement-ll/SKILL.md").read_text()
        self.assertIn('drain_dir="$(mktemp -d)" || exit 1', skill)
        self.assertIn('pending > "$drain_dir/pending.json" || exit 1', skill)
        self.assertIn('publish --drain "$drain_dir/drain.json"', skill)
        self.assertIn("record(rule_key, outcome, source)", skill)
        self.assertLess(skill.index("choose its stable rule key before implementation"), skill.index("## Step 5"))
        self.assertIn("leave\nthe repair open", skill)
        step = skill.split("## Step 6", 1)[1]
        self.assertIn('After publication in either mode, run `python3 "scripts/lessons_graph.py" check`', step)

    def test_format_guide_leads_with_the_native_workflow(self):
        guide = (ASSETS / "docs/LESSONS-ARCHIVE.md").read_text().split("## Row format", 1)[0]
        self.assertIn("archive_format", guide)
        self.assertIn("publish --drain", guide)
        self.assertIn("apply to legacy mode", guide)
        manual = (SKILL / "references/manual.md").read_text()
        self.assertIn("prints a repair diagnostic", manual)
