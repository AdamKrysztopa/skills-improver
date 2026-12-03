import hermetic  # noqa: F401
import importlib.util
import unittest
from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1] / "plugins/skill-improver/skills/skill-improver/assets/lessons-loop"
spec = importlib.util.spec_from_file_location("lessons_archive", ASSETS / "scripts" / "lessons_archive.py")
archive = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive)

TABLE = ("# Lessons — archive\n\n## Applied\n\n## 2026-01-31 — drain 1\n\n"
         "| id | rule | home | commit | edges |\n|---|---|---|---|---|\n{rows}")


def kinds(cell):
    return [(h["kind"], h["path"]) for h in archive.legacy_homes(cell)]


class LegacyHomes(unittest.TestCase):
    def test_each_named_artefact_keeps_its_own_kind(self):
        self.assertEqual(
            kinds("`scripts/artifact_check.py` (`check_asserted_absences`) + `.claude/skills/evidence-manager/SKILL.md`"),
            [("code", "scripts/artifact_check.py"), ("skill", ".claude/skills/evidence-manager/SKILL.md")])
        self.assertEqual(kinds("`scripts/kb/cite_check.py` (step of `make gate`) + `CLAUDE.md` (\"Ask the graph\")"),
                         [("code", "scripts/kb/cite_check.py"), ("ci", "make gate"), ("instruction", "CLAUDE.md")])

    def test_single_artefacts(self):
        for cell, kind in {".claude/hooks/check_docs.py": "hook", "`.claude/agents/validity-reviewer.md`": "skill",
                           "tests/globalSetup.ts": "test", "Cargo.toml": "code", "docs/notes.md": "reference",
                           ".github/workflows/ci.yml": "ci", "CLAUDE.md": "instruction"}.items():
            with self.subTest(cell=cell):
                self.assertEqual([h["kind"] for h in archive.legacy_homes(cell)], [kind])

    def test_prose_dots_urls_and_versions_are_not_artefacts(self):
        self.assertEqual(kinds("see https://example.com/a.md, e.g. v1.4.2 and 3.5 claims"), [])
        self.assertEqual(kinds("somewhere unclear"), [])

    def test_migration_keeps_the_cell_text_and_records_every_home(self):
        cell = "`scripts/check.py` + `.claude/skills/x/SKILL.md`"
        ledger = archive.migrate_table(TABLE.format(rows=f"| L1.1 | Run the checker. | {cell} | abc1234 | — |\n").encode())
        (decision,) = [d for r in ledger.records for d in r.get("decisions", [])]
        self.assertEqual([h["kind"] for h in decision["homes"]], ["code", "skill"])
        self.assertEqual(decision["legacy"]["home_text"], archive._clean(cell))
        (entry,) = ledger.entries()
        self.assertEqual(entry.home, archive._clean(cell))

    def test_single_clean_path_needs_no_home_text(self):
        ledger = archive.migrate_table(TABLE.format(rows="| L1.1 | Hook it. | `.claude/hooks/a.py` | abc1234 | — |\n").encode())
        (decision,) = [d for r in ledger.records for d in r.get("decisions", [])]
        self.assertEqual(decision["homes"], [{"kind": "hook", "path": ".claude/hooks/a.py"}])
        self.assertNotIn("home_text", decision["legacy"])

    def test_unrecognised_cell_falls_back_to_one_unknown_home(self):
        ledger = archive.migrate_table(TABLE.format(rows="| L1.1 | Do it. | the release notes | abc1234 | — |\n").encode())
        (decision,) = [d for r in ledger.records for d in r.get("decisions", [])]
        self.assertEqual(decision["homes"], [{"kind": None, "path": "the release notes"}])



class PreviouslyMigrated(unittest.TestCase):
    def test_a_1_5_0_migration_gets_its_kinds_on_read(self):
        cell = "`scripts/check.py` (`fn`) + `.claude/skills/x/SKILL.md`"
        ledger = archive.migrate_table(TABLE.format(rows=f"| L1.1 | Run the checker. | {cell} | abc1234 | — |\n").encode())
        records = [dict(r) for r in ledger.records]
        for record in records:
            for decision in record.get("decisions", []):
                decision["homes"] = [{"kind": None, "path": archive._clean(cell)}]
                decision["legacy"] = {k: v for k, v in decision["legacy"].items() if k != "home_text"}
        old = archive.validate_native(b"".join(map(archive.encode_record, records)))
        (decision,) = [d for r in old.drains for d in r["decisions"]]
        self.assertEqual([h["kind"] for h in decision["homes"]], ["code", "skill"])
        (entry,) = old.entries()
        self.assertEqual(entry.home, archive._clean(cell))


class ReviewedCells(unittest.TestCase):
    def test_cells_from_review(self):
        cases = {
            "`.githooks/pre-commit` (installed via `Makefile`)": ["hook", "ci"],
            "`.claude/skills/deck-translator/assets/translate.py` + `.claude/skills/deck-translator/SKILL.md`": ["code", "skill"],
            "`tests/kit`": ["test"],
            "`.pre-commit-config.yaml`": ["hook"],
            "`~/.claude/skills/codex-fire/scripts/codex-fire`": ["code"],
            "`CLAUDE.md` (see https://docs.rs/)": ["instruction"],
            "`CLAUDE.md` (how to make gates explicit)": ["instruction"],
        }
        for cell, expected in cases.items():
            with self.subTest(cell=cell):
                self.assertEqual([h["kind"] for h in archive.legacy_homes(cell)], expected)


class NeonVerification(unittest.TestCase):
    def test_more_real_cells(self):
        for cell, expected in {"`~/.claude/hooks/owner_away_guard.py`": ["hook"],
                               "`scripts/kb/test_cite_tests.py`": ["test"],
                               "`tools/lanes_tests.py`": ["test"],
                               "`~/.claude/skills/codex-fire/SKILL.md`": ["skill"],
                               "`scripts/style.py` run by `make check` + `CLAUDE.md`": ["code", "ci", "instruction"]}.items():
            with self.subTest(cell=cell):
                self.assertEqual([h["kind"] for h in archive.legacy_homes(cell)], expected)

    def test_a_homes_correction_drops_the_migrated_display_text(self):
        cell = "`scripts/check.py` + `.claude/skills/x/SKILL.md`"
        ledger = archive.migrate_table(TABLE.format(rows=f"| L1.1 | Run the checker. | {cell} | abc1234 | — |\n").encode())
        (drain,) = ledger.drains
        correction = {"schema_version": archive.SCHEMA_VERSION, "type": "correction", "correction_id": "c" * 64,
                      "target_drain_id": drain["drain_id"], "corrected_at": "2026-02-01T00:00:00Z",
                      "reason": "the checker moved",
                      "changes": [{"type": "decision", "target": "legacy-L1.1",
                                   "set": {"homes": [{"kind": "hook", "path": ".claude/hooks/check.py"}]}}]}
        fixed = archive.validate_native(ledger.data + archive.encode_record(correction))
        (entry,) = fixed.entries()
        self.assertEqual(entry.home, ".claude/hooks/check.py")


if __name__ == "__main__":
    unittest.main()
