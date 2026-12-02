import importlib.util
import unittest
from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1] / "plugins/skill-improver/skills/skill-improver/assets/lessons-loop"
spec = importlib.util.spec_from_file_location("lessons_archive", ASSETS / "scripts" / "lessons_archive.py")
archive = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive)


class LegacyHomeKinds(unittest.TestCase):
    def test_compound_cells_take_the_strongest_artefact(self):
        cases = {
            "`scripts/artifact_check.py` (`check_counts`) + `scripts/kb/tests/test_x.py`": "test",
            "`scripts/artifact_check.py` (`check_asserted_absences`) + `.claude/skills/evidence-manager/SKILL.md`": "code",
            "`scripts/kb/cite_check.py` (step of `make gate`) + `CLAUDE.md`": "ci",
            ".claude/hooks/check_docs.py": "hook",
            ".claude/skills/port-feature/SKILL.md": "skill",
            "`.claude/agents/validity-reviewer.md`": "skill",
            "tests/globalSetup.ts": "test",
            "CLAUDE.md": "instruction",
            "docs/architecture/notes.md": "reference",
            "Cargo.toml": "code",
            "somewhere unclear": None,
        }
        for cell, kind in cases.items():
            with self.subTest(cell=cell):
                self.assertEqual(archive.legacy_home_kind(cell), kind)

    def test_migration_keeps_the_cell_text_as_the_path(self):
        data = (
            "# Lessons — archive\n\n## Applied\n\n## 2026-01-31 — drain 1\n\n"
            "| id | rule | home | commit | edges |\n|---|---|---|---|---|\n"
            "| L1.1 | Run the checker. | `scripts/check.py` + `.claude/skills/x/SKILL.md` | abc1234 | — |\n"
        ).encode()
        ledger = archive.migrate_table(data)
        (decision,) = [d for r in ledger.records for d in r.get("decisions", [])]
        self.assertEqual(decision["homes"],
                         [{"kind": "code", "path": "scripts/check.py` + `.claude/skills/x/SKILL.md"}])


if __name__ == "__main__":
    unittest.main()
