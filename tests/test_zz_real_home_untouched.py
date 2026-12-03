"""The suite must never write to the real home. `hermetic` records what the installer could have touched there when
the first test module is imported; this module runs last and fails on anything created, deleted or rewritten since.
It also fails when a test module does not isolate itself."""

from __future__ import annotations

import ast
import hermetic
import os
from pathlib import Path
import unittest

TESTS = Path(__file__).resolve().parent


class RealHomeUntouched(unittest.TestCase):
    def test_the_process_is_isolated_from_the_real_home(self):
        self.assertIsNotNone(hermetic.REAL_HOME)
        home = Path(os.environ["HOME"]).resolve()
        self.assertEqual(home, hermetic.HOME)
        self.assertNotEqual(home, hermetic.REAL_HOME.resolve())
        for name in ("XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "CODEX_HOME"):
            self.assertIn(str(hermetic.ROOT), os.environ[name], name)
        self.assertNotIn("CLAUDE_CONFIG_DIR", os.environ)

    def test_every_test_module_isolates_before_anything_else(self):
        late = []
        for path in sorted(TESTS.glob("test_*.py")):
            if path.name == Path(__file__).name:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            imports = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))
                       and not (isinstance(n, ast.ImportFrom) and n.module == "__future__")]
            first = imports[0] if imports else None
            if not (isinstance(first, ast.Import) and first.names[0].name == "hermetic"):
                late.append(path.name)
        self.assertEqual(late, [], "import hermetic before every other import")

    def test_nothing_the_installer_writes_changed_in_the_real_home_while_the_suite_ran(self):
        if not hermetic.REAL_PLACES:
            self.skipTest("this process was started by an already isolated one")
        changed = hermetic.changes(hermetic.BEFORE, hermetic.snapshot(hermetic.REAL_PLACES))
        self.assertEqual(changed, [], "a test created, deleted or rewrote these in the real home")


if __name__ == "__main__":
    unittest.main()
