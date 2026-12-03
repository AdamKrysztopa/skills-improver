from __future__ import annotations

import hermetic  # noqa: F401
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from test_lessons_review import ASSETS, CHECKER, DRAIN, FORMAT, V142, archive
from test_lessons_review_r3 import ARCHIVE, BASELINE, HOOK, QUEUE
from test_migrate_v12 import MigrationBase, S


class UpgradeRoundFour(MigrationBase):
    installer = V142

    def host(self, *args, input=None, env=None):
        return subprocess.run([sys.executable, str(self.root / CHECKER), *map(str, args)],
                              cwd=self.root, env=self.env(env), input=input, text=True, capture_output=True)

    def publish(self):
        pending = json.loads(self.host("pending").stdout)
        incident = pending["incidents"][0]
        batch = {**pending, "model": None, "incidents": [{
            **incident, "assessment": {"status": "none_found", "targets": []},
        }], "decisions": [{
            "rule_key": "test-published", "disposition": "applied", "rule": "Keep the signed receipt.",
            "reason": None, "homes": [{"kind": "instruction", "path": "CLAUDE.md"}],
            "implementation_revision": None, "edges": [], "queue_ids": [incident["queue_id"]],
        }]}
        path = self.root / "candidate.json"
        path.write_text(json.dumps(batch))
        return self.host("publish", "--drain", path)

    def register_start(self, name, body):
        settings = self.root / ".claude/settings.json"
        script = settings.parent / "hooks" / name
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(body)
        data = json.loads(settings.read_text()) if settings.exists() else {}
        data.setdefault("hooks", {}).setdefault("SessionStart", []).append({"hooks": [{
            "type": "command", "command": f'python3 "{script.resolve()}"',
        }]})
        settings.write_text(json.dumps(data))
        return script

    def test_existing_format_stays_visible_to_export_during_replacement(self):
        self.make_old_project()
        self.assertEqual(self.run_installer("--upgrade")[0], 0)
        self.assertEqual(self.publish().returncode, 0)
        target = (self.root / FORMAT).resolve()
        output = self.root / "during.json"
        observed = []

        def observe(operation):
            def intercept(src, dest, *args, **kwargs):
                if Path(dest) == target:
                    result = self.host("export", "--output", output)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    observed.append(len(json.loads(output.read_text())["drains"]))
                return operation(src, dest, *args, **kwargs)
            return intercept

        with mock.patch.object(S.os, "link", side_effect=observe(os.link)), \
                mock.patch.object(S.os, "replace", side_effect=observe(os.replace)):
            status, out = self.run_installer("--upgrade", "--jev-provider", "openrouter")
        self.assertEqual(status, 0, out)
        self.assertEqual(observed, [2])

    def test_report_and_export_reject_unreadable_format_even_with_archive_override(self):
        self.make_old_project()
        self.assertEqual(self.run_installer("--upgrade")[0], 0)
        format_path = self.root / FORMAT
        format_path.unlink()
        format_path.symlink_to("missing-format.json")
        for command in (("report",), ("export", "--output", self.root / "export.json")):
            for env in ({}, {"LESSONS_ARCHIVE": str(self.root / ARCHIVE)}):
                with self.subTest(command=command[0], override=bool(env)):
                    proc = self.host(*command, env=env)
                    self.assertEqual(proc.returncode, 2, proc.stdout)
                    self.assertIn("cannot read .claude/lessons-loop.json", proc.stderr)
        format_path.unlink()
        proc = self.host("report")
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn(".claude/lessons-loop.json is missing", proc.stderr)
        self.assertFalse((self.root / "export.json").exists())

    def test_upgrade_probe_keeps_the_live_one_time_handoff(self):
        self.make_old_project()
        handoff = self.root / "handoff.txt"
        handoff.write_text("Carry this to the next session.")
        script = self.register_start("handoff.py", """import json
from pathlib import Path
p = Path('handoff.txt')
if p.exists():
    print(json.dumps({'hookSpecificOutput': {'additionalContext': p.read_text()}}))
    p.unlink()
""")
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertEqual(archive.archive_format(self.root), "native")
        self.assertTrue(handoff.exists())
        proc = subprocess.run([sys.executable, str(script)], cwd=self.root, text=True, capture_output=True, check=True)
        self.assertIn("Carry this to the next session.", proc.stdout)

    def test_seed_modes_never_probe_an_existing_python_hook(self):
        original_root = self.root
        for mode in ("--seed", "--seed-from-session"):
            with self.subTest(mode=mode):
                self.root = original_root / mode[2:]
                self.root.mkdir()
                self.register_start("env_info.py", """from pathlib import Path
Path('ran-unrelated-hook').touch()
print('{"hookSpecificOutput":{"additionalContext":"env=dev"}}')
""")
                status, out = self.run_installer(mode)
                self.assertEqual(status, 0, out)
                self.assertTrue((self.root / HOOK).is_file())
                self.assertEqual(archive.archive_format(self.root), "native")
                self.assertFalse((self.root / "ran-unrelated-hook").exists())

    def test_inconclusive_upgrade_hooks_leave_settings_and_cutover_working(self):
        self.make_old_project()
        for name, response in (("plain", "Active branch: main"), ("continue", '{"continue": true}'),
                               ("message", '{"systemMessage": "Check the environment."}')):
            self.register_start(name + ".py", f"print({response!r})\n")
        settings = self.root / ".claude/settings.json"
        raw = settings.read_bytes()
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertEqual(archive.archive_format(self.root), "native")
        self.assertEqual(settings.read_bytes(), raw)

    def test_resume_marks_only_the_selected_resolution_applied(self):
        self.make_old_project()
        skill = self.root / DRAIN
        prior = skill.read_bytes()
        first = prior + b"\nFirst project change.\n"
        second = prior + b"\nSecond project change.\n"
        stage = self.root / ".claude/lessons-merge/implement-ll"
        for raw, folder, extra in ((first, stage, b""), (second, stage / "revision-1", b"Archive the signed invoice receipt.\n")):
            skill.write_bytes(raw)
            self.run_installer("--upgrade")
            resolved = (ASSETS / "skills/implement-ll/SKILL.md").read_bytes() + b"\nRun the billing gate.\n" + extra
            (folder / "resolved").write_bytes(resolved)
        skill.write_bytes(first)
        status, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertEqual(status, 0, out)
        self.assertEqual(skill.read_bytes(), (stage / "resolved").read_bytes())
        self.assertTrue((stage / "applied.json").is_file())
        self.assertFalse((stage / "revision-1/applied.json").exists())
        self.assertIn(b"Archive the signed invoice receipt.", (stage / "revision-1/resolved").read_bytes())
        status, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertEqual(status, 0, out)
        self.assertIn("revision-1/resolved", out)
        self.assertEqual(skill.read_bytes(), (stage / "resolved").read_bytes())
        self.assertFalse((stage / "revision-1/applied.json").exists())

    def test_markdown_report_keeps_queue_capture_timestamps_and_later_titles(self):
        self.make_old_project()
        self.assertEqual(self.run_installer("--upgrade")[0], 0)
        queue = self.root / QUEUE
        queue.write_text("## Open\n\n### Untimed legacy entry\n")
        capture = self.host("capture", "--entry", "-", input='{"title":"Timed capture","body":"Private note."}')
        self.assertEqual(capture.returncode, 0, capture.stderr)
        queue.write_bytes(queue.read_bytes() + b"\n## Open for next drain\n### Untimed later entry\n")
        report = self.host("report", "--since", "2000-01-01", env={"LESSONS_ARCHIVE": str(self.root / ARCHIVE)})
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertIn("1 recorded capture", report.stdout)
        self.assertIn("3 pending now · 2 with unknown capture time", report.stdout)

    def test_compatibility_copy_skips_a_named_pipe(self):
        self.make_old_project()
        path = self.root / "run/progress.fifo"
        path.parent.mkdir()
        os.mkfifo(path)
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertEqual(archive.archive_format(self.root), "native")
        self.assertTrue(path.is_fifo())

    def test_native_publication_cannot_start_during_tentative_cutover(self):
        self.make_old_project()
        ledger = self.root / ARCHIVE
        original = ledger.read_bytes()
        write = S.Journal.write
        attempts = []

        def try_publication(journal, path, text, **kwargs):
            if path != (self.root / FORMAT).resolve() or json.loads(text)["archive_format"] != "native":
                return write(journal, path, text, **kwargs)
            ledger.write_bytes(original + b"\nA just-completed legacy drain changed the archive.\n")
            write(journal, path, text, **kwargs)
            result = self.host("capture", "--entry", "-", input='{"title":"Would publish","body":"Keep this."}')
            attempts.append(result)
            if result.returncode == 0:
                attempts.append(self.publish())

        with mock.patch.object(S.Journal, "write", autospec=True, side_effect=try_publication):
            status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 1, out)
        self.assertEqual([attempt.returncode for attempt in attempts], [2])
        self.assertIn("installation", attempts[0].stderr)
        self.assertEqual(archive.archive_format(self.root), "legacy")
        self.assertFalse((self.root / BASELINE).exists())

    def test_renamed_legacy_jev_detector_keeps_cutover_on_hold(self):
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        detector = self.root / ".claude/hooks/lesson_detect.py"
        moved = self.root / "tools/project_detector.py"
        moved.parent.mkdir()
        moved.write_bytes(detector.read_bytes())
        local = self.root / ".claude/settings.local.json"
        local.write_text(local.read_text().replace(".claude/hooks/lesson_detect.py", "tools/project_detector.py"))
        status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 0, out)
        self.assertIn("tools/project_detector.py", out)
        self.assertEqual(archive.archive_format(self.root), "legacy")

    def test_edit_through_open_descriptor_after_comparison_is_preserved(self):
        self.make_old_project()
        skill = self.root / DRAIN
        prior = skill.read_bytes()
        edit = b"\nRun the receipt audit.\n"
        link = os.link

        with skill.open("ab", buffering=0) as writer:
            def finish_edit(src, dest, *args, **kwargs):
                if Path(dest) == skill.resolve() and str(src).endswith(".tmp"):
                    writer.write(edit)
                    os.fsync(writer.fileno())
                return link(src, dest, *args, **kwargs)
            with mock.patch.object(S.os, "link", side_effect=finish_edit):
                status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 1, out)
        self.assertEqual(skill.read_bytes(), prior + edit)
        self.assertEqual(archive.archive_format(self.root), "legacy")

    def test_native_verification_sees_git_project_metadata(self):
        self.make_old_project()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        checker = self.root / CHECKER
        checker.write_bytes(checker.read_bytes() + b"\n# Project-specific Git integration.\n")
        self.run_installer("--upgrade")
        resolution = self.root / ".claude/lessons-merge/checker/resolved"
        source = (ASSETS / "scripts/lessons_graph.py").read_text()
        signature = "def main(argv: list[str]) -> int:\n"
        integration = """    if Path(".git").exists() and not argv and not os.getenv("LESSONS_ARCHIVE") and archive.archive_format(project_root()) == "native":
        return 3
"""
        resolution.write_text(source.replace(signature, signature + integration, 1))
        status, out = self.run_installer("--upgrade", "--resolve-merge")
        self.assertEqual(status, 1, out)
        self.assertIn("exited 3 on the active native archive", out)
        self.assertEqual(archive.archive_format(self.root), "legacy")

    def test_late_legacy_queue_append_holds_cutover(self):
        self.make_old_project()
        queue = self.root / QUEUE
        original = queue.read_bytes()
        addition = b"\n## Open for next drain\n### Review the signed receipt\n"
        write = S.Journal.write

        def append_before_switch(journal, path, text, **kwargs):
            if path == (self.root / FORMAT).resolve() and json.loads(text)["archive_format"] == "native":
                queue.write_bytes(original + addition)
            return write(journal, path, text, **kwargs)

        with mock.patch.object(S.Journal, "write", autospec=True, side_effect=append_before_switch):
            status, out = self.run_installer("--upgrade")
        self.assertEqual(status, 1, out)
        self.assertIn("native queue would hide existing pending titles", out)
        self.assertEqual(archive.archive_format(self.root), "legacy")
        self.assertEqual(queue.read_bytes(), original + addition)


if __name__ == "__main__":
    unittest.main()
