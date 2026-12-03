"""What `--upgrade` does with a 1.5.1 detector once the 1.6 detector and its runtime module ship."""

from __future__ import annotations

import hermetic  # noqa: F401
import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent / "plugins" / "skill-improver" / "skills" / "skill-improver"
_spec = importlib.util.spec_from_file_location("seed_lessons", SKILL / "scripts" / "seed_lessons.py")
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)
ASSETS = SKILL / "assets" / "lessons-loop"
V151 = "72c043f"


class Registered(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.lay = S.Layout(self.root, "docs", "scripts", ".claude/hooks", ".claude/skills", "tests")
        self.files = {f["dest"]: f for f in S.planned_files(self.lay, True, with_jev=True)}

    def test_the_snapshot_is_exactly_the_1_5_1_detector(self):
        shown = subprocess.run(["git", "show", f"{V151}:plugins/skill-improver/skills/skill-improver/"
                                "assets/lessons-loop/hooks/lesson_detect.py"], cwd=HERE, capture_output=True)
        if shown.returncode:
            self.skipTest(f"commit {V151} is not in this clone")
        self.assertEqual((ASSETS / "legacy/hooks/lesson_detect.v1.5.1.py").read_bytes(), shown.stdout)

    def test_the_detector_lists_it_and_the_runtime_module_installs_beside_it(self):
        detector = self.files[".claude/hooks/lesson_detect.py"]
        self.assertIn("legacy/hooks/lesson_detect.v1.5.1.py", detector["legacy"])
        runtime = self.files[".claude/hooks/lessons_runtime.py"]
        self.assertEqual((runtime["src"], runtime["kind"]), ("hooks/lessons_runtime.py", "code"))
        self.assertNotIn(".claude/hooks/lessons_runtime.py",
                         {f["dest"] for f in S.planned_files(self.lay, True, with_jev=False)})

    def install(self, text):
        path = self.root / ".claude/hooks/lesson_detect.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_an_untouched_1_5_1_detector_is_safe_to_refresh(self):
        self.install((ASSETS / "legacy/hooks/lesson_detect.v1.5.1.py").read_text(encoding="utf-8"))
        self.assertEqual(S.file_state(self.lay, self.files[".claude/hooks/lesson_detect.py"]), "outdated")

    def test_a_two_line_project_edit_is_kept_not_overwritten(self):
        text = (ASSETS / "legacy/hooks/lesson_detect.v1.5.1.py").read_text(encoding="utf-8")
        self.install(text.replace("WORTHY_MIN = 0.6", "WORTHY_MIN = 0.7").replace("COOLDOWN_S = 600", "COOLDOWN_S = 900"))
        self.assertEqual(S.file_state(self.lay, self.files[".claude/hooks/lesson_detect.py"]), "customised")

    def test_the_new_detector_is_current_and_the_runtime_module_is_created_when_absent(self):
        self.install(S.render(self.lay, self.files[".claude/hooks/lesson_detect.py"]))
        self.assertEqual(S.file_state(self.lay, self.files[".claude/hooks/lesson_detect.py"]), "current")
        self.assertEqual(S.file_state(self.lay, self.files[".claude/hooks/lessons_runtime.py"]), "create")

    def test_the_installer_renders_the_runtime_module_unchanged_for_every_layout(self):
        source = (ASSETS / "hooks/lessons_runtime.py").read_text(encoding="utf-8")
        for scripts, hooks in (("scripts", ".claude/hooks"), (".claude/scripts", ".claude/hooks")):
            lay = S.Layout(self.root, "docs", scripts, hooks, ".claude/skills", "tests")
            runtime = next(f for f in S.planned_files(lay, True, with_jev=True) if f["dest"].endswith("lessons_runtime.py"))
            self.assertEqual(S.render(lay, runtime), source, scripts)

    def test_the_rendered_markers_still_find_a_seeded_root(self):
        lay = S.Layout(self.root, "docs", "scripts", ".claude/hooks", ".claude/skills", "tests")
        for name in ("lessons_runtime.py", "lesson_providers.py", "lesson_detect.py"):
            f = next(f for f in S.planned_files(lay, True, with_jev=True) if f["dest"].endswith(name))
            dest = self.root / f["dest"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(S.render(lay, f), encoding="utf-8")
        spec = importlib.util.spec_from_file_location("installed_runtime", self.root / ".claude/hooks/lessons_runtime.py")
        installed = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installed)
        (self.root / ".claude/hooks/lesson_detect.py").unlink()
        (self.root / "src").mkdir()
        self.assertEqual(installed.seeded_root(self.root / "src"), self.root.resolve())
        self.assertNotIn(".claude/.claude", Path(installed.__file__).read_text(encoding="utf-8"))

    def test_verification_proves_the_detector_and_its_runtime_load_together(self):
        lay = S.Layout(self.root, "docs", "scripts", ".claude/hooks", ".claude/skills", "tests")
        for name in ("lessons_runtime.py", "lesson_providers.py", "lesson_detect.py"):
            f = next(f for f in S.planned_files(lay, True, with_jev=True) if f["dest"].endswith(name))
            dest = self.root / f["dest"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(S.render(lay, f), encoding="utf-8")
        self.assertEqual(S.verify_detector(lay), [])
        (self.root / ".claude/hooks/lessons_runtime.py").write_text("raise RuntimeError('customised and broken')\n")
        problems = S.verify_detector(lay)
        self.assertEqual(len(problems), 1)
        self.assertIn("cannot load its runtime module", problems[0])
        (self.root / ".claude/hooks/lessons_runtime.py").unlink()
        self.assertIn("cannot load its runtime module", S.verify_detector(lay)[0])

    def test_a_stale_runtime_module_from_the_first_m1_commit_is_not_accepted_as_the_pair(self):
        shown = subprocess.run(["git", "show", "8816577:plugins/skill-improver/skills/skill-improver/assets/"
                                "lessons-loop/hooks/lessons_runtime.py"], cwd=HERE, capture_output=True)
        if shown.returncode:
            self.skipTest("commit 8816577 is not in this clone")
        lay = S.Layout(self.root, "docs", "scripts", ".claude/hooks", ".claude/skills", "tests")
        for name in ("lessons_runtime.py", "lesson_providers.py", "lesson_detect.py"):
            f = next(f for f in S.planned_files(lay, True, with_jev=True) if f["dest"].endswith(name))
            dest = self.root / f["dest"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(S.render(lay, f), encoding="utf-8")
        (self.root / ".claude/hooks/lessons_runtime.py").write_bytes(shown.stdout)
        problems = S.verify_detector(lay)
        self.assertEqual(len(problems), 1)
        self.assertIn("cannot load its runtime module", problems[0])

    def test_retargeting_does_not_double_an_already_prefixed_hook_path_and_is_idempotent(self):
        lay = S.Layout(self.root, "docs", "scripts", ".claude/hooks", ".claude/skills", "tests")
        text = 'a ".claude/hooks/session_start_lessons.py" b "hooks/session_start_lessons.py" c'
        once = S.retarget(text, lay)
        self.assertEqual(once, 'a ".claude/hooks/session_start_lessons.py" b ".claude/hooks/session_start_lessons.py" c')
        self.assertEqual(S.retarget(once, lay), once)

    def test_the_runtime_and_provider_modules_install_before_the_detector(self):
        order = [f["dest"] for f in S.planned_files(S.Layout(self.root, "docs", "scripts", ".claude/hooks",
                                                             ".claude/skills", "tests"), True, with_jev=True)]
        for sibling in ("lessons_runtime.py", "lesson_providers.py"):
            self.assertLess(order.index(".claude/hooks/" + sibling), order.index(".claude/hooks/lesson_detect.py"))

    def test_a_missing_or_stale_provider_module_is_not_accepted_as_the_pair(self):
        lay = S.Layout(self.root, "docs", "scripts", ".claude/hooks", ".claude/skills", "tests")
        for name in ("lessons_runtime.py", "lesson_providers.py", "lesson_detect.py"):
            f = next(f for f in S.planned_files(lay, True, with_jev=True) if f["dest"].endswith(name))
            dest = self.root / f["dest"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(S.render(lay, f), encoding="utf-8")
        self.assertEqual(S.verify_detector(lay), [])
        providers = self.root / ".claude/hooks/lesson_providers.py"
        providers.write_text(providers.read_text().replace("CONTRACT = 1", "CONTRACT = 10", 1))
        self.assertIn("provider module", S.verify_detector(lay)[0])
        providers.unlink()
        self.assertIn("provider module", S.verify_detector(lay)[0])

    def test_the_capture_command_in_notices_follows_the_projects_script_directory(self):
        lay = S.Layout(self.root, "docs", ".claude/scripts", ".claude/hooks", ".claude/skills", "tests")
        detector = next(f for f in S.planned_files(lay, True, with_jev=True) if f["dest"].endswith("lesson_detect.py"))
        self.assertIn("python3 .claude/scripts/lessons_graph.py capture --entry -", S.render(lay, detector))


if __name__ == "__main__":
    unittest.main()
