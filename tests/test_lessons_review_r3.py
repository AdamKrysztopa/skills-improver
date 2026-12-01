from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest import mock

from test_jev_eval import D
from test_lessons_review import ASSETS, CHECKER, DRAIN, FORMAT, V142, archive
from test_migrate_v12 import MigrationBase, S, snapshot

HOOK = ".claude/hooks/session_start_lessons.py"
ARCHIVE = "docs/LESSONS-ARCHIVE.md"
QUEUE = "docs/lessons.md"
BASELINE = "docs/LESSONS-ARCHIVE.jsonl"


class UpgradeRoundThree(MigrationBase):
    installer = V142

    def wait_for(self, path, process):
        deadline = time.monotonic() + 15
        while not path.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(path.exists(), f"missing process marker {path.name}")

    def test_moved_legacy_jev_registration_holds_cutover(self):
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        detector = self.root / ".claude/hooks/lesson_detect.py"
        moved = self.root / "tools/lesson_detect.py"
        moved.parent.mkdir()
        moved.write_bytes(detector.read_bytes())
        local = self.root / ".claude/settings.local.json"
        local.write_text(local.read_text().replace(".claude/hooks/lesson_detect.py", "tools/lesson_detect.py"))
        before = local.read_bytes()
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertEqual(archive.archive_format(self.root), "legacy")
        self.assertIn("tools/lesson_detect.py", out)
        self.assertEqual(local.read_bytes(), before)

    def test_pre_upgrade_jev_window_cannot_reach_the_provider(self):
        state = self.root / "state.json"
        marker = "legacy-private-payload"
        window = [{"k": "ok", "key": "Bash:payload", "cmd": f"payload={marker}"}]
        state.write_text(json.dumps({**D.new_state(), "v": 1, "window": window, "calls": 3}))
        upgraded = D.load_state(state, now=time.time())
        self.assertEqual(upgraded["calls"], 3)
        request = D.build_body("probe", upgraded["window"], "fail")
        self.assertNotIn(marker, json.dumps(request))

    def test_overlapping_upgrades_serialize_before_planning(self):
        self.make_old_project()
        a_ready = self.root / "a-ready"
        b_started = self.root / "b-started"
        b_planned = self.root / "b-planned"
        release = self.root / "release-a"
        installer = str(Path(S.__file__).resolve())
        code = """
import importlib.util
from pathlib import Path
import sys, time
spec = importlib.util.spec_from_file_location('seed_lessons', sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
root, side = Path(sys.argv[2]), sys.argv[3]
if side == 'a':
    verify = m.verify_cutover
    def pause(*args, **kwargs):
        (root / 'a-ready').touch()
        until = time.monotonic() + 20
        while not (root / 'release-a').exists() and time.monotonic() < until:
            time.sleep(.01)
        return verify(*args, **kwargs)
    m.verify_cutover = pause
else:
    plan = m.plan_states
    def announce(*args, **kwargs):
        (root / 'b-planned').touch()
        return plan(*args, **kwargs)
    m.plan_states = announce
    (root / 'b-started').touch()
sys.exit(m.main(['--root', str(root), '--upgrade']))
"""
        def launch(side):
            proc = subprocess.Popen([sys.executable, "-c", code, installer, str(self.root), side],
                                    env=self.env(), text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            def stop():
                if proc.poll() is None:
                    proc.kill()
                proc.communicate()
            self.addCleanup(stop)
            return proc

        first = launch("a")
        self.wait_for(a_ready, first)
        second = launch("b")
        self.wait_for(b_started, second)
        waited = time.monotonic() + .6
        while not b_planned.exists() and time.monotonic() < waited:
            time.sleep(.01)
        overlapped = b_planned.exists()
        release.touch()
        for proc in (first, second):
            out, _ = proc.communicate(timeout=25)
            self.assertEqual(proc.returncode, 0, out)
        self.assertFalse(overlapped)
        self.assertEqual(archive.archive_format(self.root), "native")
        self.assertIn("def publish", (self.root / "scripts/lessons_archive.py").read_text())

    def test_native_verification_sees_project_hook_and_checker_inputs(self):
        original_root = self.root
        for component, rel, source, check, insertion, expected in (
            ("hook", HOOK, "hooks/session_start_lessons.py", "def main() -> int:\n",
             """    if Path(".session-views.json").is_file() and json.loads((Path(os.environ["CLAUDE_PROJECT_DIR"]) / ".claude/lessons-loop.json").read_text())["archive_format"] == "native":
        print("[]")
        return 0
""", "expected a SessionStart object, got list"),
            ("checker", CHECKER, "scripts/lessons_graph.py", "def main(argv: list[str]) -> int:\n",
             """    if Path("pyproject.toml").is_file() and not argv and not os.getenv("LESSONS_ARCHIVE") and archive.archive_format(project_root()) == "native":
        return 3
""", "exited 3 on the active native archive"),
        ):
            with self.subTest(component=component):
                self.root = original_root / component
                self.root.mkdir()
                self.make_old_project()
                path = self.root / rel
                original = path.read_bytes()
                path.write_bytes(original + b"\n# Project integration.\n")
                for name in (".session-views.json", "pyproject.toml"):
                    (self.root / name).touch()
                self.run_installer("--upgrade")
                resolved = self.root / ".claude/lessons-merge" / component / "resolved"
                resolved.write_text((ASSETS / source).read_text().replace(check, check + insertion, 1))
                status, out = self.run_installer("--upgrade", "--resolve-merge")
                self.assertEqual(status, 1, out)
                self.assertIn(expected, out)
                self.assertEqual(archive.archive_format(self.root), "legacy")

    def test_manifested_git_conflict_is_held(self):
        self.make_old_project()
        ledger = self.root / ARCHIVE
        original = ledger.read_bytes()
        ledger.write_bytes(original + b"\n- L1.3: Run the gate.\n")
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertEqual(archive.archive_format(self.root), "legacy")
        self.assertIn(DRAIN, json.loads((self.root / FORMAT).read_bytes())["components"])
        ledger.write_bytes(original)
        skill = self.root / DRAIN
        skill.write_bytes(skill.read_bytes() + b"\n<<<<<<< HEAD\nRun the gate.\n=======\nSkip it.\n>>>>>>> topic\n")
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertIn("conflict markers", out)
        self.assertEqual(archive.archive_format(self.root), "legacy")

    def test_explicit_resolution_rejects_git_markers_and_accepts_setext(self):
        self.seed_old()
        skill = self.root / DRAIN
        skill.write_bytes(skill.read_bytes() + b"\nLocal instructions.\n")
        before = skill.read_bytes()
        self.run_installer("--upgrade")
        resolved = self.root / ".claude/lessons-merge/implement-ll/resolved"
        incoming = (ASSETS / "skills/implement-ll/SKILL.md").read_bytes()
        for marker in (b"<<<<<<< HEAD", b">>>>>>> topic", b"||||||| merged common ancestors", b"<<<<<<<"):
            with self.subTest(marker=marker):
                resolved.write_bytes(incoming + b"\r\n" + marker + b"\r\n")
                status, out = self.run_installer("--upgrade", "--resolve-merge")
                self.assertEqual(status, 0, out)
                self.assertIn("conflict markers", out)
                self.assertEqual(archive.archive_format(self.root), "legacy")
                self.assertEqual(skill.read_bytes(), before)
        resolved.write_bytes(incoming + b"\nSummary\n=======\n\nLocal instructions.\n")
        status, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertEqual(status, 0, out)
        self.assertEqual(archive.archive_format(self.root), "native")
        self.assertIn(b"Summary\n=======\n", skill.read_bytes())

    def test_registered_wrapper_is_probed_and_holds_cutover(self):
        self.make_old_project()
        settings = self.root / ".claude/settings.json"
        directory = self.root / "tools"
        directory.mkdir()
        (directory / "team_context.py").write_bytes((self.root / HOOK).read_bytes())
        (directory / "wrapper.py").write_text("import team_context\nraise SystemExit(team_context.main())\n")
        settings.write_text(settings.read_text().replace(HOOK, "tools/wrapper.py"))
        before = settings.read_bytes()
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertIn("held in legacy mode by tools/wrapper.py", out)
        self.assertEqual(archive.archive_format(self.root), "legacy")
        self.assertEqual(settings.read_bytes(), before)

    def test_completed_edit_after_backup_survives_upgrade(self):
        self.make_old_project()
        skill = self.root / DRAIN
        prior = skill.read_bytes()
        edit = prior + b"\nRun the receipt audit.\n"
        replace = S._replace_with

        def edit_after_backup(path, *args, **kwargs):
            if path == skill.resolve() and skill.read_bytes() == prior:
                self.assertTrue(skill.with_name("SKILL.md.bak").is_file())
                skill.write_bytes(edit)
            return replace(path, *args, **kwargs)

        with mock.patch.object(S, "_replace_with", side_effect=edit_after_backup):
            status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 1, out)
        self.assertEqual(skill.read_bytes(), edit)
        self.assertEqual(archive.archive_format(self.root), "legacy")

    def test_legacy_drain_immediately_before_cutover_is_preserved_and_holds_upgrade(self):
        self.make_old_project()
        ledger, queue = self.root / ARCHIVE, self.root / QUEUE
        edit = (b"\n\n## 2026-04-04 -- drain 2\n\n| ID | Rule | Home | Commit | Edges |\n"
                b"| --- | --- | --- | --- | --- |\n| L2.1 | Check the receipt. | CLAUDE.md | - | - |\n")
        write = S.Journal.write

        def drain_before_switch(journal, path, text, **kwargs):
            if path == (self.root / FORMAT).resolve() and json.loads(text)["archive_format"] == "native":
                self.assertEqual(archive.archive_format(self.root), "legacy")
                content = ledger.read_bytes()
                index = content.index(b"## 2026-", content.index(b"## Applied"))
                ledger.write_bytes(content[:index] + edit + content[index:])
                queue.write_text("## Open\n")
            return write(journal, path, text, **kwargs)

        with mock.patch.object(S.Journal, "write", autospec=True, side_effect=drain_before_switch):
            status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 1, out)
        self.assertIn("Markdown archive changed", out)
        self.assertEqual(archive.archive_format(self.root), "legacy")
        self.assertIn(b"L2.1", ledger.read_bytes())
        self.assertEqual(queue.read_text(), "## Open\n")
        self.assertFalse((self.root / BASELINE).exists())

    def test_ordered_list_lesson_keeps_the_legacy_archive_active(self):
        self.make_old_project()
        ledger = self.root / ARCHIVE
        ledger.write_bytes(ledger.read_bytes() + b"\n1. L1.3: Run the release smoke test.\n")
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertIn("unimported lesson L1.3", out)
        self.assertEqual(archive.archive_format(self.root), "legacy")

    def test_legacy_report_counts_every_open_section(self):
        self.make_old_project()
        queue = self.root / QUEUE
        queue.write_text("## Open\n\n### First pending\n\n## Open for next drain\n\n### Second pending\n")
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertIn("native queue would hide existing pending titles", out)
        result = subprocess.run([sys.executable, str(self.root / CHECKER), "report"], cwd=self.root, env=self.env(),
                                capture_output=True, text=True, check=True)
        self.assertIn("2 pending now", result.stdout)

    def test_resume_holds_when_resolved_inputs_were_restored_to_pristine(self):
        self.make_old_project()
        skill = self.root / DRAIN
        prior = skill.read_bytes()
        skill.write_bytes(prior + b"\nProject change.\n")
        self.run_installer("--upgrade")
        resolved = self.root / ".claude/lessons-merge/implement-ll/resolved"
        instruction = b"\nRun the billing gate before release.\n"
        resolution = (ASSETS / "skills/implement-ll/SKILL.md").read_bytes() + instruction
        resolved.write_bytes(resolution)
        skill.write_bytes(prior)
        status, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertEqual(status, 0, out)
        self.assertIn("saved resolution", out)
        self.assertEqual(archive.archive_format(self.root), "legacy")
        self.assertEqual(skill.read_bytes(), prior)
        self.assertEqual(resolved.read_bytes(), resolution)
        refreshed = resolved.parent / "revision-1/resolved"
        refreshed.write_bytes(resolution)
        status, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertEqual(status, 0, out)
        self.assertEqual(archive.archive_format(self.root), "native")
        self.assertIn(instruction, skill.read_bytes())


if __name__ == "__main__":
    unittest.main()
