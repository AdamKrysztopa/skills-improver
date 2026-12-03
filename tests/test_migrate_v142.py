"""Upgrade projects seeded by the v1.4.2 installer from commit 3182621."""

import hermetic  # noqa: F401
import json
from pathlib import Path
import stat
import subprocess
import sys
import unittest
from unittest import mock

from test_migrate_v12 import HERE, SKILL, S, MigrationBase, snapshot

FIXTURE = HERE / "fixtures/v1_4_2"
ASSETS = "assets/lessons-loop"
ARCHIVE = "docs/LESSONS-ARCHIVE.md"
BASELINE = "docs/LESSONS-ARCHIVE.jsonl"
FORMAT = ".claude/lessons-loop.json"
HOOK = ".claude/hooks/session_start_lessons.py"
CHECKER = "scripts/lessons_graph.py"


class SnapshotIsGenuine(unittest.TestCase):
    def test_installer_and_all_assets_match_the_release(self):
        for path in (FIXTURE / "scripts", FIXTURE / ASSETS):
            for file in sorted(p for p in path.rglob("*") if p.is_file() and p.suffix != ".pyc"):
                rel = file.relative_to(FIXTURE)
                proc = subprocess.run(["git", "show", f"3182621:{SKILL.relative_to(HERE.parent) / rel}"],
                                      cwd=HERE, capture_output=True)
                if proc.returncode != 0:
                    self.skipTest("commit 3182621 is not in this clone")
                self.assertEqual(file.read_bytes(), proc.stdout, rel)


class UpgradeFromV142(MigrationBase):
    installer = FIXTURE / "scripts/seed_lessons.py"

    def setUp(self):
        super().setUp()
        self.make_old_project("--seed")
        for rel, data in self.ledger.items():
            self.ledger[rel] = data.replace(b"\n", b"\r\n")
            (self.root / rel).write_bytes(self.ledger[rel])

    def run_host(self, script, *args, **env):
        return subprocess.run([sys.executable, str(self.root / script), *args],
                              cwd=self.root, env=self.env({"CLAUDE_PROJECT_DIR": str(self.root), **env}),
                              capture_output=True, text=True, check=True).stdout

    def test_upgrade_activates_the_baseline_and_preserves_ledger_and_hook_rules(self):
        (self.root / ARCHIVE).chmod(0o600)
        original = self.run_host(HOOK)
        settings = (self.root / ".claude/settings.json").read_bytes()
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        self.assert_ledger_intact()
        self.assertEqual((self.root / ".claude/settings.json").read_bytes(), settings)
        old_context = json.loads(original)["hookSpecificOutput"]["additionalContext"]
        current_context = json.loads(self.run_host(HOOK))["hookSpecificOutput"]["additionalContext"]
        self.assertEqual([line for line in current_context.splitlines() if line.startswith("- **")],
                         [line for line in old_context.splitlines() if line.startswith("- **")])
        self.assertIn(BASELINE, current_context)
        self.assertNotIn("Example —", current_context)
        self.assertEqual(json.loads((self.root / FORMAT).read_bytes())["archive_format"], "native")
        baseline = self.root / BASELINE
        self.assertEqual(stat.S_IMODE(baseline.stat().st_mode), 0o600)
        record, = map(json.loads, baseline.read_bytes().splitlines())
        self.assertEqual(record["provenance"], "migrated")
        self.assertIsNone(record["drained_at"])
        self.assertIsNone(record["model"])
        self.assertEqual(record["incidents"], [])
        self.assertEqual(record["source"]["date"], "2026-02-03")
        self.assertEqual([d["id"] for d in record["decisions"]], ["L1.1", "L1.2"])
        native = self.run_host(HOOK, LESSONS_ARCHIVE=str(self.root / BASELINE))
        self.assertIn("Every environment variable a script reads", native)
        self.assertIn("Migration must not lose me", native)
        self.assertNotIn("L1.2", native)

        before = snapshot(self.root)
        mtimes = {name: (self.root / name).stat().st_mtime_ns for name in before}
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual({name: (self.root / name).stat().st_mtime_ns for name in before}, mtimes)

    def test_failed_installed_verification_rolls_back_the_staged_baseline(self):
        before = snapshot(self.root)

        def fail(preview, *args, **kwargs):
            self.assertTrue((preview.root / BASELINE).is_file())
            self.assertEqual(json.loads((preview.root / FORMAT).read_bytes())["archive_format"], "native")
            self.assertFalse((self.root / BASELINE).exists())
            self.assertFalse((self.root / FORMAT).exists())
            return ["forced verification failure"]

        with mock.patch.object(S, "verify", side_effect=fail):
            rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 1, out)
        self.assertIn("rolled back", out)
        self.assertEqual(snapshot(self.root), before)

    def test_dry_run_does_not_execute_an_alternate_hook(self):
        (self.root / ".claude/settings.json").write_text(json.dumps({"hooks": {"SessionStart": [
            {"hooks": [{"type": "command", "command": 'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/local.py"'}]}
        ]}}))
        (self.root / ".claude/hooks/local.py").write_text(
            "from pathlib import Path\nPath('ran').touch()\nprint('docs/LESSONS-ARCHIVE.md')\n")
        before = snapshot(self.root)
        rc, out = self.run_installer("--upgrade", "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("legacy", out)
        self.assertIn(".claude/hooks/local.py", out)
        self.assertEqual(snapshot(self.root), before)

    def test_unsupported_rows_and_ambiguous_ids_hold_migration(self):
        original = (self.root / ARCHIVE).read_bytes()
        for archive, reason in (
            (b"# Archive\n\n## 2026-02-03\n\n- **L1.1** A bullet rule.\n", "shipped table"),
            (original + original[original.index(b"| L1.1"):original.index(b"| L1.2")], "duplicate"),
        ):
            with self.subTest(reason=reason):
                (self.root / ARCHIVE).write_bytes(archive)
                rc, out = self.run_installer("--upgrade")
                self.assertEqual(rc, 0, out)
                self.assertIn(reason, out)
                self.assertFalse((self.root / BASELINE).exists())
                self.assertEqual((self.root / ARCHIVE).read_bytes(), archive)

    def test_shipped_sections_keep_their_order_and_report_legacy_edge_issues(self):
        older = (self.root / ARCHIVE).read_text()
        header = "| id | rule | home | commit | edges |\n| --- | --- | --- | --- | --- |\n"
        newer = ("## 2026-02-03 — drain 4\n\n" + header
                 + "| L4.1 | Check the cache key in code. | `jobs/cache.py` | abc321 | moves L1.1 |\n"
                 + "| L4.2 | Recheck headers. | `CLAUDE.md` | abc321 | refines L9.8, changed-by L1.2 |\n\n")
        archive = older.replace("## 2026-02-03 — drain 1", newer + "## 2026-02-03 — drain 1").encode()
        (self.root / ARCHIVE).write_bytes(archive)
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        self.assertIn("unparsed legacy edge text", out)
        self.assertIn("unresolved legacy refines edge to L9.8", out)
        baseline = self.root / BASELINE
        records = [json.loads(line) for line in baseline.read_bytes().splitlines()]
        self.assertEqual([r["source"]["heading"] for r in records],
                         ["## 2026-02-03 — drain 1", "## 2026-02-03 — drain 4"])
        rendered = self.run_host(CHECKER, "render", LESSONS_ARCHIVE=str(baseline))
        self.assertLess(rendered.index("drain 4"), rendered.index("drain 1"))
        legacy_hook = json.loads(self.run_host(HOOK))["hookSpecificOutput"]["additionalContext"]
        migrated_hook = json.loads(self.run_host(HOOK, LESSONS_ARCHIVE=str(baseline)))
        migrated_hook = migrated_hook["hookSpecificOutput"]["additionalContext"]
        rules = [line for line in legacy_hook.splitlines() if line.startswith("- **")]
        self.assertEqual(rules, [line for line in migrated_hook.splitlines() if line.startswith("- **")])
        self.assertIn("- **L4.1** Check the cache key in code.", migrated_hook)
        self.assertNotIn("- **L1.1**", migrated_hook)
        self.assertEqual((self.root / ARCHIVE).read_bytes(), archive)

    def stage_verified_baseline(self):
        reader = S.load_archive_reader()
        data = reader.migrate_table((self.root / ARCHIVE).read_bytes()).data
        (self.root / BASELINE).write_bytes(data)
        (self.root / FORMAT).write_text('{"archive_format":"legacy","extra":true}\n', encoding="utf-8")
        return data

    def test_valid_existing_baseline_can_cut_over_without_being_rewritten(self):
        before = self.stage_verified_baseline()
        mtime = (self.root / BASELINE).stat().st_mtime_ns
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        config = json.loads((self.root / FORMAT).read_bytes())
        self.assertEqual((config["archive_format"], config["extra"]), ("native", True))
        self.assertIn(CHECKER, config["components"])
        self.assertEqual((self.root / BASELINE).read_bytes(), before)
        self.assertEqual((self.root / BASELINE).stat().st_mtime_ns, mtime)
        self.assert_ledger_intact()

        entry = self.root / "entry.json"
        entry.write_text('{"title":"A new capture after migration","body":"Record the observed failure."}',
                         encoding="utf-8")
        receipt = self.run_host(CHECKER, "capture", "--entry", str(entry))
        pending = json.loads(self.run_host(CHECKER, "pending"))
        self.assertEqual(pending["preconditions"]["drain_seq"], 2)
        incident = pending["incidents"][-1]
        self.assertIn(incident["queue_id"], receipt)
        batch = self.root / "batch.json"
        batch.write_text(json.dumps({**pending, "model": None, "incidents": [{
            **incident, "assessment": {"status": "none_found", "targets": []},
        }], "decisions": [{
            "rule_key": "new-rule", "disposition": "applied", "rule": "Record observation time.",
            "reason": None, "homes": [{"kind": "instruction", "path": "CLAUDE.md"}],
            "implementation_revision": None, "edges": [], "queue_ids": [incident["queue_id"]],
        }]}), encoding="utf-8")
        self.assertIn("Drain 2", self.run_host(CHECKER, "publish", "--drain", str(batch)))
        self.assertTrue((self.root / BASELINE).read_bytes().startswith(before))

    def test_changed_legacy_source_does_not_overwrite_the_staged_baseline(self):
        before = self.stage_verified_baseline()
        (self.root / ARCHIVE).write_bytes(self.ledger[ARCHIVE].replace(b"Every environment", b"Each environment"))
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        self.assertIn("differs from", out)
        self.assertEqual((self.root / BASELINE).read_bytes(), before)
        self.assertEqual(json.loads((self.root / FORMAT).read_bytes())["archive_format"], "legacy")

    def test_source_change_after_verified_install_prevents_cutover_and_rolls_back(self):
        before = snapshot(self.root)
        changed = before[ARCHIVE] + b"\nA concurrent edit.\n"

        def change_source(*args, **kwargs):
            (self.root / ARCHIVE).write_bytes(changed)
            return []

        with mock.patch.object(S, "verify", side_effect=change_source):
            rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 1, out)
        self.assertIn("changed after migration preflight", out)
        before[ARCHIVE] = changed
        self.assertEqual(snapshot(self.root), before)
