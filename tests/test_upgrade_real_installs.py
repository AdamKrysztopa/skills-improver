"""Upgrades modelled on two real installs of the loop: rusty-pptx and phys-edu-proj.

rusty-pptx: a detector edited and ruff-formatted by its owner, a project `.codex/hooks.json` that runs the
detector for Codex without `--runtime`, and linked T3 worktrees that carry the tracked 1.5.1 hooks but none of
the untracked files. phys-edu-proj: its own `lessons_for_agents.py` adapter (Codex SessionStart, Claude
SubagentStart, a global Antigravity `project-lessons` set) wrapping the generated SessionStart hook.
"""

from __future__ import annotations

import hermetic  # noqa: F401
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest import mock

from test_migrate_v12 import HERE, SKILL, S, MigrationBase, DETECT

FIXTURE = HERE / "fixtures/v1_5_1"
ADAPTER = HERE / "fixtures/real_installs/phys_edu_lessons_for_agents.py"
_spec = importlib.util.spec_from_file_location("lessons_dispatch", SKILL / "assets/lessons-loop/dispatch/lessons_dispatch.py")
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)
DETECTOR = ".claude/hooks/lesson_detect.py"
SESSION = ".claude/hooks/session_start_lessons.py"
LOCAL = ".claude/settings.local.json"
GIT = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def ruff_like(text: str) -> str:
    """What a formatter does to a file nobody asked it to touch: spacing, parentheses, a local one-line edit."""
    lines = [line + "  " if line.startswith(("MAX_", "STATE_", "WORTHY", "COOLDOWN", "TIMEOUT", "WINDOW")) else line
             for line in text.splitlines()]
    return ("\n".join(lines) + "\n").replace("MAX_CALLS = 30", "MAX_CALLS = (30)").replace("MAX_NUDGES = 3", "MAX_NUDGES = (3)")


class RealInstall(MigrationBase):
    installer = FIXTURE / "scripts/seed_lessons.py"

    def git(self, *args, cwd=None):
        proc = subprocess.run(["git", *args], cwd=cwd or self.root, env=self.env(GIT), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc.stdout

    def commit_tracked(self, *untracked):
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        for rel in untracked:
            self.git("reset", "-q", "--", rel)
        self.git("commit", "-q", "-m", "state of the project")

    def runtime_env(self):
        base = self.home.parent
        return {**os.environ, "HOME": str(self.home), "XDG_STATE_HOME": str(base / "state"), "CODEX_HOME": str(base.parent / "nocodex")}

    def dispatch(self, runtime, payload, cwd):
        key = "hookEventName" if runtime == "antigravity" else "hook_event_name"
        raw = json.dumps({**payload, "cwd": str(cwd)}).encode()
        env = {**self.runtime_env(), "OPENROUTER_API_KEY": ""}
        out = D.dispatch(runtime, raw, env=env)
        return json.loads(out) if out else None

    def tools(self, *names):
        return mock.patch.object(S, "tool_available", lambda runtime, dirs: runtime in names)

    def trust_codex_entry(self, hooks_file, event, group=0, handler=0):
        """What Codex records in its config.toml once the owner trusts one entry of a hooks file."""
        codex = Path(self.runtime_env()["CODEX_HOME"])
        codex.mkdir(parents=True, exist_ok=True)
        key = f"{os.path.realpath(hooks_file)}:{DETECT.re.sub('(?<!^)(?=[A-Z])', '_', event).lower()}:{group}:{handler}"
        with open(codex / "config.toml", "a", encoding="utf-8") as handle:
            entry = json.loads(Path(hooks_file).read_text())["hooks"][event][group]
            handle.write(f'[hooks.state."{key}"]\ntrusted_hash = "{D._codex_hash(event, entry, entry["hooks"][handler])}"\n')


PROMPT = {"hook_event_name": "UserPromptSubmit", "session_id": "t3", "prompt": "no, that is wrong again, please check it"}


class RustyPptx(RealInstall):
    skeleton = ("docs", "scripts")

    def setUp(self):
        super().setUp()
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        (self.root / "tests").mkdir()
        (self.root / "tests/test_other.py").write_text("")
        for rel in (DETECTOR, SESSION):
            path = self.root / rel
            path.write_text(ruff_like(path.read_text(encoding="utf-8")), encoding="utf-8")
        self.record_installed_base(self.root / DETECTOR, self.root / SESSION, version="1.5.1")
        (self.root / ".codex").mkdir()
        (self.root / ".codex/hooks.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [{
            "type": "command", "timeout": 5,
            "command": 'root="$(git rev-parse --show-toplevel)" && CLAUDE_PROJECT_DIR="$root" python3 '
                       '"$root/.claude/hooks/lesson_detect.py" openrouter'}]}]}}))
        self.commit_tracked(LOCAL, ".claude/lessons-loop.json", ".claude/lessons-merge")
        self.worktrees = []
        for number in range(2):
            wt = self.home.parent / f"t3-{number}"
            self.git("worktree", "add", "-q", "-b", f"t3/feature-{number}", str(wt))
            self.worktrees.append(wt)

    def take_shipped(self):
        for rel in (DETECTOR, SESSION):
            (self.root / rel).rename(self.root / (Path(rel).name + ".aside"))

    def test_the_fixture_is_the_real_shape_untracked_files_missing_in_the_worktrees(self):
        wt = self.worktrees[0]
        self.assertTrue((wt / DETECTOR).exists() and (wt / ".codex/hooks.json").exists())
        self.assertFalse((wt / LOCAL).exists() or (wt / ".claude/lessons-loop.json").exists())
        self.assertFalse((wt / ".claude/hooks/lessons_runtime.py").exists())

    def test_a_worktree_of_a_1_5_1_loop_is_told_to_upgrade_instead_of_going_silent(self):
        for runtime in ("claude", "codex"):
            out = self.dispatch(runtime, PROMPT, self.worktrees[0])
            self.assertIsNotNone(out, runtime)
            self.assertIn("before 1.6", out["hookSpecificOutput"]["additionalContext"])

    def test_a_1_5_1_loop_gets_the_upgrade_notice_on_session_start_in_codex_and_antigravity_too(self):
        for runtime, key in (("codex", "hook_event_name"), ("antigravity", "hookEventName")):
            out = self.dispatch(runtime, {key: "SessionStart", "session_id": "t3", "conversationId": "t3"}, self.worktrees[0])
            text = (out["hookSpecificOutput"]["additionalContext"] if runtime == "codex"
                    else out["injectSteps"][0]["systemMessage"]["systemMessage"])
            self.assertIn("from before 1.6", text, runtime)
            self.assertIn("--upgrade", text)

    def test_after_the_upgrade_worktrees_with_different_hook_edits_and_a_drain_in_the_primary_all_keep_working(self):
        self.take_shipped()
        with self.tools("claude", "codex", "antigravity"):
            rc, out = self.run_installer("--upgrade", "--runtimes", "all", "--user-hooks")
        self.assertEqual(rc, 0, out)
        for number, wt in enumerate(self.worktrees):
            (wt / DETECTOR).write_text(f"# worktree {number} edits its own copy\nraise SystemExit(7)\n")
            (wt / SESSION).write_text(f"# worktree {number}\n")
        (self.root / "scripts/lessons_graph.py").write_text("# a drain amended this\n")
        (self.root / SESSION).write_text("# and this\n")
        for number, wt in enumerate((self.root, *self.worktrees)):
            out = self.dispatch("codex", {"hook_event_name": "SessionStart", "session_id": f"s{number}"}, wt)
            self.assertIsNotNone(out, f"SessionStart in {wt.name} went silent")
            out = self.dispatch("antigravity", {"hookEventName": "PreInvocation", "conversationId": f"s{number}",
                                                "lastUserInput": "no, wrong again, please check it"}, wt)
            self.assertIn("injectSteps", out, wt.name)

    def test_off_wins_when_the_ruff_formatted_detector_stages_a_conflict(self):
        rc, out = self.run_installer("--upgrade", "--detector-provider", "off")
        self.assertIn("stage merge conflict", out)
        config = json.loads(S.config_path(self.root).read_text())
        self.assertEqual(config["provider"], "off")
        settings = json.loads((self.root / LOCAL).read_text()) if (self.root / LOCAL).exists() else {}
        self.assertNotIn("lesson_detect.py", json.dumps(settings), "the local registration of the old detector is gone")
        self.assertIn("DETECTION OFF", out)
        self.assertNotIn("nothing is sent from any runtime", out, "the old route still sends, so that claim is false")
        self.assertIn("KEEP SENDING", out)
        self.assertIn("STILL SENDING — still registered: UserPromptSubmit runs lesson_detect.py", out)
        self.assertIn(".codex/hooks.json", out)
        self.assertIn("Remove it: remove the hook that runs lesson_detect.py", out)
        for runtime in ("claude", "codex", "antigravity"):
            self.assertEqual(DETECT.effective_provider("openrouter", DETECT.load_config(S.config_path(self.root).parent), runtime), "")

    def test_an_upgrade_that_stops_at_conflicts_enables_nothing_and_registers_nothing(self):
        with self.tools("claude", "codex", "antigravity"):
            rc, out = self.run_installer("--upgrade")
        self.assertIn("stage merge conflict", out)
        self.assertFalse(S.config_path(self.root).exists())
        self.assertFalse((self.home / ".codex/hooks.json").exists())
        self.assertFalse((self.home / ".gemini/config/hooks.json").exists())

    def test_after_taking_the_shipped_files_the_primary_is_claude_only_and_every_worktree_gets_detection(self):
        self.take_shipped()
        with self.tools("claude", "codex", "antigravity"):
            rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        config = json.loads(S.config_path(self.root).read_text())
        self.assertEqual(config["runtimes"], {"claude": True, "codex": False, "antigravity": False})
        self.assertFalse((self.home / ".codex/hooks.json").exists(), "a Claude-only consent registers nothing for Codex")
        for number, wt in enumerate(self.worktrees):
            out = self.dispatch("claude", {**PROMPT, "session_id": f"t3-{number}"}, wt)
            self.assertIsNotNone(out, "the worktree still carries the 1.5.1 hook; the primary's approved files run instead")
            self.assertIn("OPENROUTER_API_KEY", out["hookSpecificOutput"]["additionalContext"])
            self.assertIn("claude", out["hookSpecificOutput"]["additionalContext"])

    def test_the_legacy_codex_detector_does_not_bill_twice_once_the_global_codex_hook_is_trusted(self):
        self.take_shipped()
        with self.tools("claude", "codex", "antigravity"):
            self.run_installer("--upgrade", "--runtimes", "all")
        out = self.dispatch("codex", PROMPT, self.root)
        self.assertIsNotNone(out, "Codex has not trusted the project's own hook, so it never runs: the dispatcher serves")
        self.trust_codex_entry(self.root / ".codex/hooks.json", "UserPromptSubmit")
        out = self.dispatch("codex", PROMPT, self.root)
        self.assertIsNone(out, "the project's own Codex hook is trusted and owns this event; the dispatcher stays quiet")
        rc, text = self.run_installer("--dry-run")
        self.assertIn("duplicate: UserPromptSubmit runs lesson_detect.py", text)
        self.assertIn("remove the hook that runs lesson_detect.py", text)
        self.assertIsNotNone(self.dispatch("antigravity", {"hookEventName": "PreInvocation", "conversationId": "t3",
                                                           "lastUserInput": "no, wrong again, please check it"}, self.root))

    def test_a_legacy_codex_call_without_runtime_answers_to_codexs_consent_not_claudes(self):
        self.take_shipped()
        self.run_installer("--upgrade", "--runtimes", "claude")
        hook = self.root / DETECTOR
        codex_payload = {**PROMPT, "turn_id": "turn-1", "model": "gpt", "cwd": str(self.root), "transcript_path": None}
        env = {**self.runtime_env(), "OPENROUTER_API_KEY": "sk-or-v1-" + "ab12" * 16, "CLAUDE_PROJECT_DIR": str(self.root)}
        proc = subprocess.run([sys.executable, "-I", str(hook), "openrouter"], input=json.dumps(codex_payload), text=True,
                              capture_output=True, env=env)
        self.assertEqual((proc.returncode, proc.stdout), (0, ""), "Codex is switched off for this project")

    def test_the_conflict_instruction_does_not_lose_the_layout_of_a_project_with_its_own_tests_directory(self):
        self.assertTrue((self.root / "scripts/lessons_loop_tests/test_lessons_loop.py").is_file())
        self.take_shipped()
        rc, out = self.run_installer("--upgrade")
        self.assertEqual(rc, 0, out)
        self.assertFalse((self.root / "tests/lessons_loop").exists(), "no second copy of the loop's tests")
        self.assertTrue((self.root / "scripts/lessons_loop_tests/test_lessons_loop.py").is_file())


class TrackedManifest(RealInstall):
    """A 1.5.1 project that committed `.claude/lessons-loop.json` (as the docs say to), with linked worktrees made
    before the primary checkout was upgraded to 1.6."""

    def setUp(self):
        super().setUp()
        self.make_old_project("--seed", "--jev-provider", "openrouter")
        self.commit_tracked(LOCAL, ".claude/lessons-merge")
        self.worktree = self.home.parent / "t3-tracked"
        self.git("worktree", "add", "-q", "-b", "t3/tracked", str(self.worktree))

    def test_the_worktrees_committed_1_5_1_manifest_does_not_hide_the_primarys_1_6_one(self):
        self.assertTrue((self.worktree / ".claude/lessons-loop.json").is_file(), "the fixture commits the manifest")
        self.assertNotIn("contract", json.loads((self.worktree / ".claude/lessons-loop.json").read_text()))
        with self.tools("claude", "codex", "antigravity"):
            rc, out = self.run_installer("--upgrade", "--runtimes", "all", "--user-hooks")
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads((self.root / ".claude/lessons-loop.json").read_text())["contract"], 1)
        self.assertNotIn("contract", json.loads((self.worktree / ".claude/lessons-loop.json").read_text()))
        for runtime, payload in (("claude", PROMPT), ("codex", PROMPT),
                                 ("antigravity", {"hookEventName": "PreInvocation", "conversationId": "t3",
                                                  "lastUserInput": "no, wrong again, please check it"})):
            out = self.dispatch(runtime, payload, self.worktree)
            self.assertIsNotNone(out, runtime)
            self.assertNotIn("from before 1.6", json.dumps(out), runtime)
        out = self.dispatch("codex", {"hook_event_name": "SessionStart", "session_id": "t3"}, self.worktree)
        self.assertNotIn("from before 1.6", json.dumps(out))


class PhysEduProj(RealInstall):
    def setUp(self):
        super().setUp()
        self.make_old_project("--seed")
        loop = self.root / ".claude/lessons-loop.json"
        loop.write_text(json.dumps({**json.loads(loop.read_text()), "archive_format": "legacy"}))
        (self.root / ".claude/hooks/lessons_for_agents.py").write_text(ADAPTER.read_text())
        (self.root / ".codex").mkdir()
        (self.root / ".codex/hooks.json").write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [{
            "type": "command", "timeout": 20,
            "command": 'python3 "$(git rev-parse --show-toplevel)/.claude/hooks/lessons_for_agents.py" codex'}]}]}}))
        settings = self.root / ".claude/settings.json"
        document = json.loads(settings.read_text())
        document["hooks"]["SubagentStart"] = [{"hooks": [{
            "type": "command", "command": 'python3 "$CLAUDE_PROJECT_DIR/.claude/hooks/lessons_for_agents.py" subagent'}]}]
        settings.write_text(json.dumps(document))
        gemini = self.home / ".gemini/config"
        gemini.mkdir(parents=True)
        (gemini / "hooks.json").write_text(json.dumps({"project-lessons": {"SessionStart": [{
            "type": "command", "timeout": 20,
            "command": 'python3 "$(git rev-parse --show-toplevel)/.claude/hooks/lessons_for_agents.py" antigravity'}]}}))
        self.commit_tracked(LOCAL, ".claude/lessons-loop.json", ".claude/lessons-merge")

    def adapter(self, runtime):
        proc = subprocess.run([sys.executable, str(self.root / ".claude/hooks/lessons_for_agents.py"), runtime], input="{}",
                              text=True, capture_output=True, cwd=self.root, env=self.env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_the_adapter_works_before_the_upgrade(self):
        for runtime in ("codex", "antigravity", "subagent"):
            self.assertIn("L1.1", self.adapter(runtime), runtime)

    def test_the_adapter_keeps_working_after_the_upgrade_for_every_runtime_with_a_live_rule(self):
        with self.tools("claude", "codex", "antigravity"):
            rc, out = self.run_installer("--upgrade", "--user-hooks")
        self.assertEqual(rc, 0, out)
        self.assertIn("--runtime", (self.root / SESSION).read_text())
        for runtime in ("codex", "antigravity", "subagent"):
            text = self.adapter(runtime)
            self.assertIn("L1.1", text, f"{runtime}: the adapter went silent after the upgrade")
            json.loads(text)

    def test_the_dispatcher_leaves_each_event_to_the_adapter_so_nothing_is_injected_twice(self):
        with self.tools("claude", "codex", "antigravity"):
            rc, out = self.run_installer("--upgrade", "--user-hooks")
        self.assertEqual(rc, 0, out)
        start = {"hook_event_name": "SessionStart", "session_id": "p"}
        self.assertIsNotNone(self.dispatch("codex", start, self.root), "the adapter's Codex entry is not trusted yet")
        self.trust_codex_entry(self.root / ".codex/hooks.json", "SessionStart")
        self.assertIsNone(self.dispatch("codex", start, self.root))
        self.assertEqual(self.dispatch("antigravity", {"hookEventName": "SessionStart", "conversationId": "p"}, self.root), {})
        self.assertIsNone(self.dispatch("claude", {"hook_event_name": "SubagentStart", "session_id": "p"}, self.root))
        self.assertIsNone(self.dispatch("claude", start, self.root), "the project registers the SessionStart hook itself")

    def test_the_real_global_project_lessons_set_that_runs_project_lessons_py_keeps_antigravity_session_start(self):
        gemini = self.home / ".gemini/config/hooks.json"
        gemini.write_text(json.dumps({"project-lessons": {"SessionStart": [{
            "type": "command", "timeout": 20, "command": "python3 /Users/owner/.gemini/config/project-lessons.py"}]}}))
        with self.tools("claude", "codex", "antigravity"):
            rc, out = self.run_installer("--upgrade", "--user-hooks")
        self.assertEqual(rc, 0, out)
        start = {"hookEventName": "SessionStart", "conversationId": "p"}
        self.assertEqual(self.dispatch("antigravity", start, self.root), {}, "the set serves this project's adapter")
        gemini.write_text(json.dumps({"project-lessons": {"enabled": False, **json.loads(gemini.read_text())["project-lessons"]}}))
        self.assertIn("injectSteps", self.dispatch("antigravity", start, self.root), "a disabled set serves nothing")

    def test_the_report_lists_the_adapters_as_duplicates_and_removes_nothing(self):
        with self.tools("claude", "codex", "antigravity"):
            rc, out = self.run_installer("--upgrade", "--user-hooks")
        self.assertIn("lessons_for_agents.py", out)
        self.assertIn("project-lessons", out)
        self.assertIn("remove the hook that runs lessons_for_agents.py", out)
        self.assertTrue((self.root / ".codex/hooks.json").is_file())
        self.assertIn("project-lessons", (self.home / ".gemini/config/hooks.json").read_text())

    def test_the_upgrade_registers_the_dispatcher_beside_the_foreign_set_without_touching_it(self):
        before = json.loads((self.home / ".gemini/config/hooks.json").read_text())
        with self.tools("claude", "codex", "antigravity"):
            rc, out = self.run_installer("--upgrade", "--user-hooks")
        after = json.loads((self.home / ".gemini/config/hooks.json").read_text())
        self.assertEqual(after["project-lessons"], before["project-lessons"])
        self.assertIn("skill-improver", after)
