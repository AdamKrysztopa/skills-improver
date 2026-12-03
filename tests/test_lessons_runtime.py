"""Runtime core of the Lessons Loop 1.6 hooks: where state lives, and how each runtime's payloads parse and render.

Codex payloads and replies are checked against the JSON schemas embedded in codex 0.172.0
(tests/fixtures/runtimes/codex-0.172.0). Claude Code and Antigravity payloads follow their
published hook documentation; no recording of a live session of either exists here.
"""

from __future__ import annotations

import hermetic  # noqa: F401
import importlib.util
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ASSETS = (Path(__file__).resolve().parent.parent / "plugins" / "skill-improver" / "skills"
          / "skill-improver" / "assets" / "lessons-loop")
_spec = importlib.util.spec_from_file_location("lessons_runtime", ASSETS / "hooks" / "lessons_runtime.py")
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)
SCHEMAS = Path(__file__).resolve().parent / "fixtures" / "runtimes" / "codex-0.172.0"


def schema(name):
    return json.loads((SCHEMAS / name).read_text(encoding="utf-8"))


def conforms(value, node, root):
    """True when `value` satisfies the subset of JSON Schema the Codex hook schemas use."""
    if node is True:
        return True
    if "$ref" in node:
        target = root
        for part in node["$ref"].lstrip("#/").split("/"):
            target = target[part]
        return conforms(value, target, root)
    if "allOf" in node:
        return all(conforms(value, part, root) for part in node["allOf"])
    for alternative in ("anyOf", "oneOf"):
        if alternative in node:
            return any(conforms(value, part, root) for part in node[alternative])
    if "const" in node and value != node["const"]:
        return False
    if "enum" in node and value not in node["enum"]:
        return False
    kind = node.get("type")
    kinds = {"string": str, "boolean": bool, "object": dict, "array": list, "null": type(None),
             "integer": int, "number": (int, float)}
    if isinstance(kind, list):
        return any(conforms(value, {**node, "type": k}, root) for k in kind)
    if kind and not isinstance(value, kinds[kind]):
        return False
    if kind == "object":
        properties = node.get("properties", {})
        if any(name not in value for name in node.get("required", [])):
            return False
        if node.get("additionalProperties") is False and set(value) - set(properties):
            return False
        return all(conforms(v, properties[k], root) for k, v in value.items() if k in properties)
    return True


def git_main(root: Path) -> Path:
    (root / ".git").mkdir(parents=True)
    return root


def git_worktree(main: Path, tree: Path, name: str = "wt1") -> Path:
    meta = main / ".git" / "worktrees" / name
    meta.mkdir(parents=True)
    (meta / "commondir").write_text("../..\n")
    tree.mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {meta}\n")
    (meta / "gitdir").write_text(f"{tree / '.git'}\n")
    return tree


def seed(root: Path) -> Path:
    marker = root / ".claude" / "hooks" / "lesson_detect.py"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("")
    return root


class Tmp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()


class RepoKey(Tmp):
    def test_linked_worktrees_share_one_key_with_the_main_checkout(self):
        main = seed(git_main(self.tmp / "main"))
        first = seed(git_worktree(main, self.tmp / "wt-a", "a"))
        second = git_worktree(main, self.tmp / "wt-b", "b")
        self.assertEqual(R.repo_key(first), R.repo_key(main))
        self.assertEqual(R.repo_key(second), R.repo_key(main), "an unseeded worktree still maps to the loop")
        self.assertEqual(R.repo_key(first / ".claude"), R.repo_key(main))

    def test_monorepo_sub_roots_have_their_own_keys_across_worktrees(self):
        main = git_main(self.tmp / "mono")
        for sub in ("pkg/a", "pkg/b"):
            seed(main / sub)
        wt = git_worktree(main, self.tmp / "wt")
        for sub in ("pkg/a", "pkg/b"):
            seed(wt / sub)
        keys = {R.repo_key(main / "pkg/a"), R.repo_key(main / "pkg/b"), R.repo_key(main)}
        self.assertEqual(len(keys), 3)
        self.assertEqual(R.repo_key(wt / "pkg/a"), R.repo_key(main / "pkg/a"))
        self.assertEqual(R.repo_key(wt / "pkg/a" / "src"), R.repo_key(main / "pkg/a"))

    def test_a_worktree_without_the_untracked_markers_still_resolves_the_main_checkouts_sub_root(self):
        main = git_main(self.tmp / "mono")
        seed(main / "pkg/a")
        wt = git_worktree(main, self.tmp / "wt")
        (wt / "pkg/a/src").mkdir(parents=True)
        self.assertEqual(R.repo_key(wt / "pkg/a/src"), R.repo_key(main / "pkg/a"))
        self.assertEqual(R.seeded_root(wt / "pkg/a/src"), wt / "pkg" / "a")
        self.assertEqual(R.project_name(wt / "pkg/a/src"), "a")

    def test_a_linked_worktree_of_a_submodule_finds_the_primary_checkout_and_its_markers(self):
        parent = git_main(self.tmp / "parent")
        modules = parent / ".git" / "modules" / "sub"
        modules.mkdir(parents=True)
        (modules / "config").write_text("[core]\n\tworktree = ../../../sub\n")
        primary = parent / "sub"
        seed(primary / "pkg" / "a")
        (primary / ".git").write_text("gitdir: ../.git/modules/sub\n")
        meta = modules / "worktrees" / "w"
        meta.mkdir(parents=True)
        (meta / "commondir").write_text("../..\n")
        wt = self.tmp / "sub-wt"
        (wt / "pkg" / "a" / "src").mkdir(parents=True)
        (wt / ".git").write_text(f"gitdir: {meta}\n")
        (meta / "gitdir").write_text(f"{wt / '.git'}\n")
        self.assertEqual(R.main_checkout(wt / "pkg/a/src"), primary / "pkg" / "a")
        self.assertEqual(R.repo_key(wt / "pkg/a/src"), R.repo_key(primary / "pkg/a"))
        self.assertEqual(R.seeded_root(wt / "pkg/a/src"), wt / "pkg" / "a")

    def test_a_quoted_core_worktree_with_spaces_and_hashes_is_read_the_way_git_reads_it(self):
        parent = git_main(self.tmp / "parent")
        modules = parent / ".git" / "modules" / "sub"
        modules.mkdir(parents=True)
        (modules / "config").write_text('[core]\n\tbare = false\n\tworktree = "../../../sub #2" ; moved\n')
        primary = parent / "sub #2"
        seed(primary / "pkg" / "a")
        (primary / ".git").write_text("gitdir: ../.git/modules/sub\n")
        meta = modules / "worktrees" / "w"
        meta.mkdir(parents=True)
        (meta / "commondir").write_text("../..\n")
        wt = self.tmp / "sub-wt"
        (wt / "pkg" / "a" / "src").mkdir(parents=True)
        (wt / ".git").write_text(f"gitdir: {meta}\n")
        (meta / "gitdir").write_text(f"{wt / '.git'}\n")
        self.assertEqual(R.main_checkout(wt / "pkg/a/src"), primary / "pkg" / "a")
        self.assertEqual(R.repo_key(wt / "pkg/a/src"), R.repo_key(primary / "pkg/a"))

    def test_git_config_values_follow_git_quoting_escapes_and_comments(self):
        read = R._git_config_value
        self.assertEqual(read('[core]\n worktree = a b # c\n', "core", "worktree"), "a b")
        self.assertEqual(read('[core]\n worktree = "a\\\\b\\"c"\n', "core", "worktree"), 'a\\b"c')
        self.assertEqual(read('[remote "x"]\n worktree = no\n[Core]\n WorkTree = yes\n', "core", "worktree"), "yes")
        self.assertIsNone(read('[core]\n bare = true\n', "core", "worktree"))

    def test_a_root_marked_only_by_the_session_start_hook_is_still_found(self):
        root = self.tmp / "old"
        (root / ".claude" / "hooks").mkdir(parents=True)
        (root / ".claude" / "hooks" / "session_start_lessons.py").write_text("")
        (root / "src").mkdir()
        self.assertEqual(R.seeded_root(root / "src"), root.resolve())
        self.assertEqual(R.repo_key(root / "src"), R.repo_key(root))

    def test_a_submodule_is_keyed_by_its_own_git_dir(self):
        parent = seed(git_main(self.tmp / "parent"))
        modules = parent / ".git" / "modules" / "sub"
        modules.mkdir(parents=True)
        sub = parent / "sub"
        sub.mkdir()
        (sub / ".git").write_text("gitdir: ../.git/modules/sub\n")
        self.assertNotEqual(R.repo_key(sub), R.repo_key(parent))

    def test_outside_git_the_canonical_seeded_root_is_the_key(self):
        root = seed(self.tmp / "plain")
        (root / "deep" / "er").mkdir(parents=True)
        link = self.tmp / "link"
        link.symlink_to(root)
        self.assertEqual(R.repo_key(root / "deep" / "er"), R.repo_key(root))
        self.assertEqual(R.repo_key(link), R.repo_key(root))
        self.assertNotEqual(R.repo_key(root), R.repo_key(self.tmp))

    def test_a_malformed_dot_git_file_does_not_raise(self):
        broken = self.tmp / "broken"
        broken.mkdir()
        (broken / ".git").write_text("not a pointer")
        self.assertEqual(len(R.repo_key(broken)), 16)

    def test_main_checkout_is_the_counterpart_root_in_the_main_tree(self):
        main = git_main(self.tmp / "mono")
        seed(main / "pkg/a")
        wt = git_worktree(main, self.tmp / "wt")
        seed(wt / "pkg/a")
        self.assertEqual(R.main_checkout(wt / "pkg/a"), main / "pkg" / "a")
        self.assertEqual(R.main_checkout(main / "pkg/a"), main / "pkg" / "a")
        self.assertIsNone(R.main_checkout(self.tmp))


class StateDir(Tmp):
    def test_xdg_state_home_is_honoured_and_a_relative_one_is_not(self):
        project = seed(self.tmp / "p")
        with_xdg = R.state_dir(project, {"XDG_STATE_HOME": str(self.tmp / "xdg")})
        self.assertEqual(with_xdg, self.tmp / "xdg" / "lessons-loop" / R.repo_key(project))
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp / "home")}):
            default = R.state_dir(project, {"XDG_STATE_HOME": "relative/dir"})
        self.assertEqual(default, self.tmp / "home" / ".local" / "state" / "lessons-loop" / R.repo_key(project))

    def test_a_per_run_tmpdir_does_not_move_the_state(self):
        project = seed(self.tmp / "p")
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp / "h"), "TMPDIR": str(self.tmp / "t1")}):
            first = R.state_dir(project, os.environ)
        with mock.patch.dict(os.environ, {"HOME": str(self.tmp / "h"), "TMPDIR": str(self.tmp / "t2")}):
            self.assertEqual(R.state_dir(project, os.environ), first)

    def test_directories_are_private_and_loosened_ones_are_tightened(self):
        target = self.tmp / "xdg" / "lessons-loop" / "abc"
        R.ensure_private_dir(target)
        for path in (target, target.parent):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        target.chmod(0o755)
        R.ensure_private_dir(target)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)

    def test_a_symlinked_state_directory_is_refused(self):
        real = self.tmp / "real"
        real.mkdir()
        link = self.tmp / "lessons-loop" / "k"
        link.parent.mkdir()
        link.symlink_to(real)
        with self.assertRaises(OSError):
            R.ensure_private_dir(link)


CLAUDE_PROMPT = {"hook_event_name": "UserPromptSubmit", "session_id": "c1", "cwd": "/p",
                 "prompt": "no, we use alembic here, not raw sql"}
CLAUDE_FAIL = {"hook_event_name": "PostToolUseFailure", "session_id": "c1", "cwd": "/p", "tool_use_id": "tu1",
               "tool_name": "Bash", "tool_input": {"command": "pytest -x"}, "error": "Exit code 1\nboom"}
CODEX_BASE = {"session_id": "x1", "cwd": "/p", "model": "gpt-6.2-sol", "permission_mode": "default",
              "transcript_path": None, "turn_id": "t1"}
CODEX_PROMPT = {**CODEX_BASE, "hook_event_name": "UserPromptSubmit", "prompt": "no, we use alembic here"}
CODEX_POST = {**CODEX_BASE, "hook_event_name": "PostToolUse", "tool_use_id": "call_1", "tool_name": "Bash",
              "tool_input": {"command": "pytest -x"}, "tool_response": "AssertionError: 3 != 4\n"}
AGY_BASE = {"conversationId": "g1", "workspacePaths": ["/p"], "cwd": "/p", "lastUserInput": "no, use alembic",
            "modelName": "auto", "transcriptPath": "/p/t.jsonl", "artifactDirectoryPath": "/p/a"}


class ClaudeContract(unittest.TestCase):
    def test_events_parse_with_the_payload_kept_as_is(self):
        prompt, fail = R.parse("claude", CLAUDE_PROMPT), R.parse("claude", CLAUDE_FAIL)
        self.assertEqual((prompt.name, prompt.effective, prompt.carrier), ("UserPromptSubmit", "UserPromptSubmit", True))
        self.assertEqual((fail.effective, fail.failed, fail.tool_use_id), ("PostToolUseFailure", True, "tu1"))
        self.assertIs(fail.payload, CLAUDE_FAIL)

    def test_stop_and_unknown_events_are_not_carriers_or_ignored(self):
        stop = R.parse("claude", {"hook_event_name": "Stop", "session_id": "c1"})
        self.assertFalse(stop.carrier)
        self.assertIsNone(R.parse("claude", {"hook_event_name": "Notification"}))
        self.assertIsNone(R.parse("claude", []))

    def test_render_sets_context_and_shows_notices_to_the_user(self):
        nudge = R.render("claude", "PostToolUseFailure", [{"text": "n", "user": False}])
        self.assertEqual(nudge, {"hookSpecificOutput": {"hookEventName": "PostToolUseFailure", "additionalContext": "n"}})
        both = R.render("claude", "UserPromptSubmit", [{"text": "n", "user": False}, {"text": "paused", "user": True}])
        self.assertEqual(both["hookSpecificOutput"]["additionalContext"], "n\n\npaused")
        self.assertEqual(both["systemMessage"], "paused")
        self.assertIsNone(R.render("claude", "Stop", [{"text": "x", "user": True}]))
        self.assertIsNone(R.render("claude", "PostToolUse", []))

    def test_project_dir_prefers_the_claude_project_dir(self):
        self.assertEqual(R.project_dir("claude", CLAUDE_FAIL, {"CLAUDE_PROJECT_DIR": "/q"}), "/q")
        self.assertEqual(R.project_dir("claude", CLAUDE_FAIL, {}), "/p")


class CodexContract(unittest.TestCase):
    def test_the_recorded_payload_shapes_satisfy_the_installed_input_schemas(self):
        for name, payload in (("user-prompt-submit", CODEX_PROMPT), ("post-tool-use", CODEX_POST),
                              ("stop", {**CODEX_BASE, "hook_event_name": "Stop", "last_assistant_message": "done",
                                        "stop_hook_active": False}),
                              ("session-start", {**{k: v for k, v in CODEX_BASE.items() if k != "turn_id"},
                                                 "hook_event_name": "SessionStart", "source": "startup"})):
            root = schema(f"{name}.input.json")
            self.assertTrue(conforms(payload, root, root), name)

    def test_replies_satisfy_the_installed_output_schemas_and_stop_stays_silent(self):
        text = [{"text": "Lesson detection paused.", "user": True}, {"text": "nudge", "user": False}]
        for event in ("UserPromptSubmit", "PostToolUse"):
            root = schema(f"{'user-prompt-submit' if event == 'UserPromptSubmit' else 'post-tool-use'}.output.json")
            out = R.render("codex", event, text)
            self.assertTrue(conforms(out, root, root), event)
            self.assertEqual(out["hookSpecificOutput"]["hookEventName"], event)
            self.assertEqual(out["systemMessage"], "Lesson detection paused.")
        self.assertIsNone(R.render("codex", "Stop", text))
        self.assertIsNone(R.render("codex", "SessionStart", text))

    def test_project_comes_from_cwd_only(self):
        self.assertEqual(R.project_dir("codex", CODEX_PROMPT, {"CLAUDE_PROJECT_DIR": "/other", "CODEX_PROJECT_DIR": "/o"}),
                         "/p")

    def test_raw_shell_output_is_context_only_even_when_it_looks_like_a_failure(self):
        for output in ("AssertionError: 3 != 4\n", "Process exited with code 1\nOutput:\nboom\n",
                       "Exit code: 2\nOutput:\nboom\n", ""):
            with self.subTest(output=output):
                event = R.parse("codex", {**CODEX_POST, "tool_response": output})
                self.assertEqual((event.failed, event.effective, event.skip),
                                 (False, "PostToolUse", "codex_no_exit_status"))
                self.assertEqual(event.payload["tool_input"], {"command": "pytest -x"})
        gone = R.parse("codex", {k: v for k, v in CODEX_POST.items() if k != "tool_response"} | {"tool_response": None})
        self.assertEqual((gone.failed, gone.skip), (False, "codex_no_exit_status"))

    def test_only_a_structured_result_carries_a_verdict(self):
        cases = (
            ({"exit_code": 2, "output": "bad"}, ("fail", "Exit code 2\nbad")),
            ({"exitCode": 3}, ("fail", "Exit code 3")),
            ({"exit_code": 0, "stdout": "fine"}, ("ok", "")),
            ({"is_error": True, "output": "denied"}, ("fail", "Tool error\ndenied")),
            ({"isError": True, "content": "denied"}, ("fail", "Tool error\ndenied")),
            ("Process exited with code 3\nOutput:\nline", (None, "")),
            ("apply_patch verification failed: no such file", (None, "")),
            ({"weird": [1]}, (None, "")),
            ({"exit_code": True}, (None, "")),
            (None, (None, "")),
        )
        for response, expected in cases:
            with self.subTest(response=response):
                self.assertEqual(R.codex_outcome(response), expected)

    def test_a_structured_failure_is_scored_like_claudes(self):
        event = R.parse("codex", {**CODEX_POST, "tool_response": {"exit_code": 1, "output": "boom"}})
        self.assertEqual((event.effective, event.skip, event.payload["error"]),
                         ("PostToolUseFailure", "", "Exit code 1\nboom"))

    def test_tool_name_and_argument_variants(self):
        for tool, args, command in (
                ("exec_command", {"cmd": "ls -la"}, "ls -la"),
                ("shell", {"command": ["bash", "-lc", "make test"]}, "make test"),
                ("shell_command", {"command": "git status"}, "git status")):
            with self.subTest(tool=tool):
                event = R.parse("codex", {**CODEX_POST, "tool_name": tool, "tool_input": args,
                                          "tool_response": "ok\n"})
                self.assertEqual((event.payload["tool_name"], event.payload["tool_input"]["command"]),
                                 ("Bash", command))

    def test_apply_patch_puts_the_first_changed_file_in_an_edit_event(self):
        patch = "*** Begin Patch\n*** Update File: src/a.py\n@@\n-x\n+y\n*** Add File: src/b.py\n+z\n*** End Patch"
        done = "Success. Updated the following files:\nM src/a.py\n"
        for tool_input in ({"command": patch}, patch):
            with self.subTest(tool_input=type(tool_input).__name__):
                event = R.parse("codex", {**CODEX_POST, "tool_name": "apply_patch", "tool_input": tool_input,
                                          "tool_response": done})
                self.assertEqual((event.payload["tool_name"], event.payload["tool_input"]["file_path"],
                                  event.failed, event.skip), ("Edit", "src/a.py", False, ""))

    def test_a_subagent_shares_its_leads_session_caps(self):
        lead, worker = R.parse("codex", CODEX_POST), R.parse("codex", {**CODEX_POST, "agent_id": "w1"})
        self.assertEqual(R.session_key("codex", lead.session), R.session_key("codex", worker.session))
        self.assertEqual(worker.agent, "w1")
        claude = R.parse("claude", {**CLAUDE_FAIL, "agent_id": "sub"})
        self.assertEqual(R.session_key("claude", claude.session), R.session_key("claude", R.parse("claude", CLAUDE_FAIL).session))


class AntigravityContract(Tmp):
    def pre(self, **changes):
        return {**AGY_BASE, "hookEventName": "PreInvocation", "invocationNum": 1, "initialNumSteps": 4,
                "executionId": "e1", **changes}

    def post(self, **changes):
        return {**AGY_BASE, "hookEventName": "PostToolUse", "stepIdx": 5,
                "toolCall": {"id": "toolu_1", "name": "run_command", "args": {"CommandLine": "pytest -x"}}, **changes}

    def test_pre_invocation_carries_the_prompt_and_a_stable_key(self):
        first, again = R.parse("antigravity", self.pre()), R.parse("antigravity", self.pre(invocationNum=2))
        self.assertEqual((first.payload["prompt"], first.carrier, first.invocation), ("no, use alembic", True, 1))
        self.assertEqual(first.prompt_key, again.prompt_key)
        self.assertNotEqual(first.prompt_key, R.parse("antigravity", self.pre(lastUserInput="other")).prompt_key)
        self.assertNotEqual(first.prompt_key, R.parse("antigravity", self.pre(executionId="e2")).prompt_key)

    def test_post_tool_use_failure_comes_from_the_error_field(self):
        ok = R.parse("antigravity", self.post())
        failed = R.parse("antigravity", self.post(error="exit status 2"))
        self.assertEqual((ok.failed, ok.carrier, ok.tool_use_id), (False, False, "toolu_1"))
        self.assertEqual((failed.effective, failed.payload["error"], failed.payload["tool_name"]),
                         ("PostToolUseFailure", "Exit code 2", "Bash"))
        for tool, key in (("write_to_file", "TargetFile"), ("edit_file", "Path"), ("write_file", "Path")):
            edit = R.parse("antigravity", self.post(toolCall={"id": "t", "name": tool, "args": {key: "/p/src/a.py"}}))
            self.assertEqual((edit.payload["tool_name"], edit.payload["tool_input"]["file_path"]),
                             ("Edit", "/p/src/a.py"), tool)

    def test_replies_are_always_valid_json_in_the_documented_shapes(self):
        note = [{"text": "nudge", "user": False}, {"text": "paused", "user": True}]
        self.assertEqual(R.render("antigravity", "PreInvocation", note), {"injectSteps": [
            {"systemMessage": {"systemMessage": "nudge"}},
            {"systemMessage": {"systemMessage": "paused", "metadata": {"user_markdown": "paused"}}}]})
        self.assertEqual(R.render("antigravity", "PreInvocation", []), {})
        self.assertEqual(R.render("antigravity", "PostToolUse", note), {})
        self.assertEqual(R.render("antigravity", "Stop", note), {"decision": ""})
        self.assertEqual(R.render("antigravity", "SomethingNew", []), {})

    def test_a_workspace_list_that_does_not_name_the_agents_directory_is_ambiguous(self):
        many = {"workspacePaths": ["/a", "/b"]}
        self.assertTrue(R.parse("antigravity", self.post(cwd="/elsewhere", **many)).ambiguous)
        picked = R.parse("antigravity", self.post(cwd="/b/src", **many))
        self.assertEqual((picked.ambiguous, picked.project_dir), (False, "/b/src"))
        self.assertFalse(R.parse("antigravity", self.post()).ambiguous)
        self.assertTrue(R.parse("antigravity", {k: v for k, v in self.post(**many).items() if k != "cwd"}).ambiguous)

    def test_symlinked_workspace_paths_still_match_the_agents_directory(self):
        real = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(lambda: __import__("shutil").rmtree(real, ignore_errors=True))
        (real / "a" / "src").mkdir(parents=True)
        (real / "b").mkdir()
        link = real / "link"
        link.symlink_to(real)
        picked = R.parse("antigravity", self.post(cwd=str(real / "a" / "src"),
                                                  workspacePaths=[str(link / "a"), str(link / "b")]))
        self.assertEqual((picked.ambiguous, picked.project_dir), (False, str(real / "a" / "src")))

    def test_a_workspace_path_that_is_not_a_list_is_ignored(self):
        event = R.parse("antigravity", self.post(workspacePaths="/a/b", cwd="/p"))
        self.assertEqual((event.project_dir, event.ambiguous), ("/p", False))

    def test_invocation_numbers_are_kept_including_zero_and_absent_means_unknown(self):
        self.assertEqual(R.parse("antigravity", self.pre(invocationNum=0)).invocation, 0)
        self.assertEqual(R.parse("antigravity", {k: v for k, v in self.pre().items() if k != "invocationNum"}).invocation, -1)

    def test_pre_invocations_of_one_turn_have_distinct_identities_but_a_repeat_has_the_same(self):
        first, second = R.parse("antigravity", self.pre()), R.parse("antigravity", self.pre(invocationNum=2))
        self.assertNotEqual(R.event_identity(first), R.event_identity(second))
        self.assertEqual(R.event_identity(first), R.event_identity(R.parse("antigravity", self.pre())))

    def test_the_working_directory_inside_a_workspace_picks_the_seeded_sub_root(self):
        root = git_main(self.tmp / "mono")
        for sub in ("pkg/a", "pkg/b"):
            seed(root / sub)
            (root / sub / "src").mkdir()
        keys = {}
        for sub in ("pkg/a", "pkg/b"):
            payload = {**AGY_BASE, "hookEventName": "PostToolUse", "workspacePaths": [str(root)],
                       "cwd": str(root / sub / "src"), "toolCall": {"id": "t", "name": "run_command", "args": {}}}
            project = R.project_dir("antigravity", payload, {})
            keys[sub] = R.repo_key(project)
            self.assertEqual(project, str(root / sub / "src"))
        self.assertNotEqual(keys["pkg/a"], keys["pkg/b"])
        self.assertNotEqual(keys["pkg/a"], R.repo_key(root))
        two = {"workspacePaths": [str(root), str(self.tmp / "other")], "cwd": str(root / "pkg/a/src")}
        self.assertEqual(R.project_dir("antigravity", {**AGY_BASE, **two}, {}), str(root / "pkg/a/src"))

    def test_the_runtime_states_a_contract_version_the_detector_can_check(self):
        self.assertEqual(R.CONTRACT, 4)

    def test_unknown_events_are_ignored(self):
        self.assertIsNone(R.parse("antigravity", {**AGY_BASE, "hookEventName": "PostInvocation"}))
        self.assertIsNone(R.parse("nowhere", {}))


if __name__ == "__main__":
    unittest.main()
