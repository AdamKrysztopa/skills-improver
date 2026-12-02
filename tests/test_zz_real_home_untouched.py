"""The suite must never write to the real home: it runs last and compares what the installer could have touched
there with what was there when the suite was loaded. Run alone it passes trivially; run with the rest of the suite
(`python3 -m unittest discover -s tests`) it is the check that every test isolated HOME, XDG and CODEX_HOME."""

from __future__ import annotations

import os
from pathlib import Path
import unittest

REAL_HOME = Path(os.path.expanduser("~"))
WATCHED = (".agents/skills/lessons-loop", ".gemini/config/skills/lessons-loop", ".local/state/lessons-loop",
           ".local/share/skill-improver", ".codex/hooks.json", ".gemini/config/hooks.json")
LIMIT = 5000


def snapshot() -> dict:
    found = {}
    for rel in WATCHED:
        base = REAL_HOME / rel
        paths = [base] if base.is_file() else [base, *base.rglob("*")] if base.is_dir() else []
        for path in paths[:LIMIT]:
            try:
                info = path.lstat()
            except OSError:
                continue
            found[str(path)] = (info.st_mtime_ns, info.st_size)
    return found


BEFORE = snapshot()


class RealHomeUntouched(unittest.TestCase):
    def test_nothing_the_installer_writes_changed_in_the_real_home_while_the_suite_ran(self):
        after = snapshot()
        changed = sorted(p for p in after.keys() | BEFORE.keys() if after.get(p) != BEFORE.get(p))
        self.assertEqual(changed, [], "a test wrote to the real home: isolate HOME, XDG_STATE_HOME and CODEX_HOME "
                                      "(tests/lessons_env.py: isolate)")


if __name__ == "__main__":
    unittest.main()
