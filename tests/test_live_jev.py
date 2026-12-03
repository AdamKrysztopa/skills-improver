"""Optional live check against the real provider. Skipped unless explicitly enabled:

    SKILL_IMPROVER_LIVE_JEV_TEST=1 OPENROUTER_API_KEY=... python3 -m unittest discover -s tests -p 'test_live*.py'

Set TYPESAFE_API_KEY, OPENAI_API_KEY or GEMINI_API_KEY as well to cover the other providers; OpenAI and Gemini
request and response shapes are from vendor documentation and are confirmed here. Costs a fraction of a cent.
"""

from __future__ import annotations

import hermetic  # noqa: F401
import importlib.util
import os
from pathlib import Path
import unittest

HOOK = (Path(__file__).resolve().parent.parent / "plugins" / "skill-improver" / "skills"
        / "skill-improver" / "assets" / "lessons-loop" / "hooks" / "lesson_detect.py")
_spec = importlib.util.spec_from_file_location("lesson_detect", HOOK)
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)

LIVE = os.environ.get("SKILL_IMPROVER_LIVE_JEV_TEST") == "1"

REPEATED_FAILURE = [
    {"k": "fail", "key": "Bash:pytest tests/test_dates.py", "err": "AssertionError: datetime(2024,3,10,2,30) != datetime(2024,3,10,3,30)"},
    {"k": "edit", "key": "src/dates.py"},
    {"k": "fail", "key": "Bash:pytest tests/test_dates.py", "err": "AssertionError: datetime(2024,3,10,2,30) != datetime(2024,3,10,3,30)"},
    {"k": "edit", "key": "src/dates.py"},
    {"k": "fail", "key": "Bash:pytest tests/test_dates.py", "err": "AssertionError: datetime(2024,3,10,2,30) != datetime(2024,3,10,3,30)"},
]
ROUTINE_TYPO = [
    {"k": "edit", "key": "src/x.py"},
    {"k": "fail", "key": "Bash:python src/x.py", "err": "SyntaxError: invalid syntax (x.py, line 14) missing colon"},
]


@unittest.skipUnless(LIVE, "set SKILL_IMPROVER_LIVE_JEV_TEST=1 to call the real provider")
class LiveJevTests(unittest.TestCase):
    def score(self, provider, window):
        plan = D.resolve_plan(provider)
        key = next((os.environ[name] for name in plan.env_vars if os.environ.get(name)), None)
        if not key:
            self.skipTest("no %s" % " or ".join(plan.env_vars))
        return D.call_jev(provider, key, D.plan_body(plan, window, "fail"), timeout=10, plan=plan)

    def check(self, provider):
        worthy = self.score(provider, REPEATED_FAILURE)
        routine = self.score(provider, ROUTINE_TYPO)
        self.assertTrue(0 <= worthy <= 1 and 0 <= routine <= 1)
        self.assertGreater(worthy, routine)

    def test_openrouter(self):
        self.check("openrouter")

    def test_typesafe_direct(self):
        self.check("typesafe")

    def test_openai(self):
        self.check("openai")

    def test_gemini(self):
        self.check("gemini")


if __name__ == "__main__":
    unittest.main()
