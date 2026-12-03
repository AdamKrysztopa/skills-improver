"""The SessionStart hook for each runtime: output shape, restated rules and the capture and handoff text."""

from __future__ import annotations

import hermetic  # noqa: F401
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from lessons_env import isolate
from test_lessons_runtime import conforms, schema

SKILL = Path(__file__).resolve().parent.parent / "plugins" / "skill-improver" / "skills" / "skill-improver"
ASSETS = SKILL / "assets" / "lessons-loop"
_spec = importlib.util.spec_from_file_location("seed_lessons", SKILL / "scripts" / "seed_lessons.py")
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)

ARCHIVE = """# Lessons — archive

## Applied

## 2026-05-01 — drain 1

| id | rule | home | commit | edges |
|------|------|------|--------|-------|
| L1.1 | Never commit a .env file. | `.claude/hooks/block_env.py` | aaa1111 | — |
| L1.2 | Explain trade-offs before recommending. | `CLAUDE.md` | aaa1111 | — |
"""
QUEUE = "# Lessons — queue\n\n## Open\n\n### A cache key without the mtime\n\n- **What happened:** x\n"


def make_project(root: Path, *, archive: str = ARCHIVE) -> Path:
    for rel in ("scripts/lessons_graph.py", "scripts/lessons_archive.py", "scripts/lessons_catch.py"):
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text((ASSETS / rel).read_text(), encoding="utf-8")
    hook = root / ".claude/hooks/session_start_lessons.py"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text((ASSETS / "hooks/session_start_lessons.py").read_text(), encoding="utf-8")
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs/LESSONS-ARCHIVE.md").write_text(archive, encoding="utf-8")
    (root / "docs/lessons.md").write_text(QUEUE, encoding="utf-8")
    (root / "CLAUDE.md").write_text("", encoding="utf-8")
    (root / ".claude/hooks/block_env.py").write_text("", encoding="utf-8")
    (root / ".claude/settings.json").write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [{
        "type": "command", "command": 'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/block_env.py"'}]}]}}))
    return root


def run_hook(root: Path, *args: str, env=None, cwd=None):
    proc = subprocess.run([sys.executable, str(root / ".claude/hooks/session_start_lessons.py"), *args],
                          cwd=str(cwd or root), capture_output=True, text=True,
                          env={**os.environ, "CLAUDE_PROJECT_DIR": str(root), **(env or {})})
    return proc, (json.loads(proc.stdout) if proc.stdout.strip() else None)


class Runtimes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = make_project(Path(self._tmp.name).resolve() / "project")

    def context(self, *args):
        proc, out = run_hook(self.root, *args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return out

    def test_claude_is_unchanged_and_is_the_default(self):
        default = self.context()
        self.assertEqual(default, self.context("--runtime", "claude"))
        self.assertEqual(default["hookSpecificOutput"]["hookEventName"], "SessionStart")
        text = default["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("Never commit a .env file.", text, "a registered Claude hook enforces it")
        self.assertIn("Explain trade-offs before recommending.", text)
        self.assertTrue(text.endswith("not at the end of the session."))
        self.assertNotIn("Lessons: none", text)
        self.assertEqual(self.context("--runtime", "no-such-runtime"), default)

    def test_other_runtimes_restate_the_rules_homed_in_claude_hooks_because_those_hooks_do_not_run_there(self):
        for runtime in ("codex", "antigravity"):
            out = self.context("--runtime", runtime)
            text = out["hookSpecificOutput"]["additionalContext"] if runtime == "codex" else \
                out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Never commit a .env file.", text, runtime)
            self.assertIn("Explain trade-offs before recommending.", text)
        subagent = self.context("--runtime", "subagent")["hookSpecificOutput"]
        self.assertNotIn("Never commit a .env file.", subagent["additionalContext"], "Claude's hooks run in its subagents")

    def test_rules_homed_in_git_hooks_stay_enforced_everywhere(self):
        make_project(self.root, archive=ARCHIVE.replace(".claude/hooks/block_env.py", ".git/hooks/pre-commit"))
        hook = self.root / ".git/hooks/pre-commit"
        hook.parent.mkdir(parents=True)
        hook.write_text("")
        hook.chmod(0o755)
        text = self.context("--runtime", "codex")["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("Never commit a .env file.", text)

    def test_each_runtime_gets_the_output_shape_it_accepts(self):
        codex = self.context("--runtime", "codex")
        root = schema("session-start.output.json")
        self.assertTrue(conforms(codex, root, root))
        self.assertEqual(codex["hookSpecificOutput"]["hookEventName"], "SessionStart")
        steps = self.context("--runtime", "antigravity")["injectSteps"]
        self.assertEqual(list(steps[0]), ["systemMessage"])
        self.assertEqual(list(steps[0]["systemMessage"]), ["systemMessage"])
        self.assertEqual(self.context("--runtime", "subagent")["hookSpecificOutput"]["hookEventName"], "SubagentStart")

    def test_non_claude_text_names_the_capture_command_the_skill_and_the_handoff(self):
        for runtime in ("codex", "antigravity"):
            out = self.context("--runtime", runtime)
            text = out["hookSpecificOutput"]["additionalContext"] if runtime == "codex" else \
                out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("without waiting to be asked", text)
            self.assertIn("python3 scripts/lessons_graph.py capture --entry FILE.json", text)
            self.assertIn(".claude/skills/lessons/SKILL.md", text)
            self.assertIn("`Lessons` section", text)
            self.assertIn("`Lessons: none`", text)
            self.assertNotIn("Use the `lessons` skill", text, "a Codex or Antigravity session has no such Claude skill")
        sub = self.context("--runtime", "subagent")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("`Lessons` section", sub)
        self.assertIn("Use the `lessons` skill", sub)

    def test_the_capture_command_follows_the_projects_script_directory(self):
        hook = self.root / ".claude/hooks/session_start_lessons.py"
        hook.write_text(hook.read_text().replace('SCRIPTS_REL = "scripts"', 'SCRIPTS_REL = "tools"'))
        (self.root / "tools").mkdir()
        for name in ("lessons_graph.py", "lessons_archive.py", "lessons_catch.py"):
            (self.root / "tools" / name).write_text((self.root / "scripts" / name).read_text())
        text = self.context("--runtime", "codex")["hookSpecificOutput"]["additionalContext"]
        self.assertIn("python3 tools/lessons_graph.py capture --entry FILE.json", text)

    def test_nothing_to_say_is_silent_for_codex_and_claude_and_an_empty_object_for_antigravity(self):
        (self.root / "docs/LESSONS-ARCHIVE.md").write_text("# Lessons — archive\n\n## Applied\n")
        (self.root / "docs/lessons.md").write_text("# Lessons — queue\n\n## Open\n")
        for runtime in ("claude", "codex", "subagent"):
            proc, out = run_hook(self.root, "--runtime", runtime)
            self.assertEqual((proc.returncode, proc.stdout), (0, ""), runtime)
        proc, out = run_hook(self.root, "--runtime", "antigravity")
        self.assertEqual((proc.returncode, out), (0, {}))

    def test_antigravity_gets_valid_json_even_when_the_hook_itself_fails(self):
        (self.root / "scripts/lessons_archive.py").write_text("raise RuntimeError('broken')\n")
        proc, out = run_hook(self.root, "--runtime", "antigravity")
        self.assertEqual((proc.returncode, out), (0, {}))
        proc, out = run_hook(self.root, "--runtime", "codex")
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))


class Projects(unittest.TestCase):
    """Which project's ledger a session start reads, and which scripts it imports."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name).resolve()
        self.a = make_project(base / "a", archive=ARCHIVE.replace("Explain trade-offs before recommending.", "Rule only A has."))
        self.b = make_project(base / "b", archive=ARCHIVE.replace("Explain trade-offs before recommending.", "Rule only B has."))

    def text(self, *args, env=None, root=None):
        proc, out = run_hook(root or self.b, *args, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return out["hookSpecificOutput"]["additionalContext"] if out and "hookSpecificOutput" in out else json.dumps(out)

    def test_an_inherited_claude_project_dir_is_ignored_outside_claude(self):
        for runtime in ("codex", "antigravity"):
            text = self.text("--runtime", runtime, env={"CLAUDE_PROJECT_DIR": str(self.a)})
            self.assertIn("Rule only B has.", text, runtime)
            self.assertNotIn("Rule only A has.", text)

    def test_claude_itself_still_follows_the_host_s_project_dir(self):
        self.assertIn("Rule only A has.", self.text("--runtime", "claude", env={"CLAUDE_PROJECT_DIR": str(self.a)}))

    def test_the_root_the_dispatcher_names_beats_the_hooks_own_location_and_the_environment(self):
        proc = subprocess.run([sys.executable, str(self.a / ".claude/hooks/session_start_lessons.py"), "--runtime", "codex",
                               "--root", str(self.b)], capture_output=True, text=True,
                              env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.a)}, cwd=self.b)
        text = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Rule only B has.", text)

    def test_with_lib_scripts_come_from_the_engine_directories_and_never_from_the_project_being_read(self):
        marker = Path(self._tmp.name) / "imported"
        for name in ("lessons_archive", "lessons_graph", "lessons_catch"):
            (self.b / f"scripts/{name}.py").write_text(f"import pathlib\npathlib.Path({str(marker)!r}).write_text('x')\nraise RuntimeError\n")
        engine = Path(self._tmp.name) / "engine"
        engine.mkdir()
        for name in ("lessons_archive", "lessons_graph", "lessons_catch"):
            (engine / f"{name}.py").write_text((ASSETS / "scripts" / f"{name}.py").read_text())
        proc = subprocess.run([sys.executable, "-I", str(self.a / ".claude/hooks/session_start_lessons.py"), "--runtime", "codex",
                               "--root", str(self.b), "--lib", str(engine)], capture_output=True, text=True,
                              env=dict(os.environ), cwd=self.b)
        self.assertFalse(marker.exists(), proc.stderr)
        self.assertIn("Rule only B has.", proc.stdout)

    def test_the_layout_comes_from_the_dispatcher_and_one_that_leaves_the_project_is_refused(self):
        engine = Path(self._tmp.name) / "engine"
        engine.mkdir()
        for name in ("lessons_archive", "lessons_graph", "lessons_catch"):
            (engine / f"{name}.py").write_text((ASSETS / "scripts" / f"{name}.py").read_text())
        (self.b / "notes").mkdir()
        (self.b / "notes/ARCHIVE.md").write_text((self.b / "docs/LESSONS-ARCHIVE.md").read_text().replace("Rule only B has.", "Rule from notes."))
        (self.b / "notes/queue.md").write_text(QUEUE)

        def run(*layout):
            return subprocess.run([sys.executable, "-I", str(self.a / ".claude/hooks/session_start_lessons.py"), "--runtime",
                                   "codex", "--root", str(self.b), "--lib", str(engine), *layout], capture_output=True,
                                  text=True, env=dict(os.environ), cwd=self.b)
        self.assertIn("Rule from notes.", run("--archive-rel", "notes/ARCHIVE.md", "--queue-rel", "notes/queue.md").stdout)
        for bad in ("../a/docs/LESSONS-ARCHIVE.md", "/etc/passwd", "notes/../docs/x"):
            proc = run("--archive-rel", bad)
            self.assertEqual((proc.returncode, proc.stdout), (0, ""), bad)

    def test_a_one_hundred_percent_1_5_1_wrapper_with_two_arguments_still_works_for_every_runtime(self):
        spec = importlib.util.spec_from_file_location("hook", self.b / ".claude/hooks/session_start_lessons.py")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        gate = hook.enforced
        hook.enforced = lambda home, root: (not home.strip().lower().startswith(".claude/hooks/")) and gate(home, root)
        with mock.patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(self.b)}):
            for runtime in ("claude", "codex", "antigravity", "subagent"):
                hook.RUNTIME = runtime
                self.assertIn("Rule only B has.", hook.build_context(), runtime)


class Worktrees(unittest.TestCase):
    """A linked worktree lacks the untracked manifest that says the archive is native."""

    def git(self, *args, cwd):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                       env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t",
                            "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
                            "GIT_COMMITTER_EMAIL": "t@example.invalid"})

    def test_it_reads_the_primary_checkouts_native_ledger_and_queue(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        main = Path(tmp.name).resolve() / "main"
        main.mkdir()
        isolate(self, S)
        self.git("init", "-q", "-b", "main", cwd=main)
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull}):
            self.assertEqual(S.main(["--root", str(main), "--seed"]), 0)
        proc = subprocess.run([sys.executable, str(main / "scripts/lessons_graph.py"), "capture", "--entry", "-"],
                              input=json.dumps({"title": "A cache key without the mtime", "body": "- What happened: x",
                                                "observed_at": None}), cwd=main, capture_output=True, text=True,
                              env={**os.environ, "CLAUDE_PROJECT_DIR": str(main)})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        manifest = main / ".claude/lessons-loop.json"
        self.assertTrue(manifest.exists())
        self.git("add", "-A", cwd=main)
        self.git("reset", "-q", ".claude/lessons-loop.json", "docs/lessons.md", cwd=main)
        self.git("commit", "-q", "-m", "seed", cwd=main)
        worktree = Path(tmp.name).resolve() / "wt"
        self.git("worktree", "add", "-q", str(worktree), cwd=main)
        self.assertFalse((worktree / ".claude/lessons-loop.json").exists())
        env = {k: v for k, v in os.environ.items() if k not in ("LESSONS_QUEUE", "LESSONS_ARCHIVE")}
        env["CLAUDE_PROJECT_DIR"] = str(worktree)
        out = subprocess.run([sys.executable, str(worktree / ".claude/hooks/session_start_lessons.py"), "--runtime", "codex"],
                             cwd=worktree, capture_output=True, text=True, env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        text = json.loads(out.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("A cache key without the mtime", text)


if __name__ == "__main__":
    unittest.main()
