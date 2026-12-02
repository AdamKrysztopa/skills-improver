#!/usr/bin/env python3
"""Give the lessons archive to every agent runtime, not only a Claude main session.

    lessons_for_agents.py subagent     Claude Code SubagentStart (SessionStart skips subagents)
    lessons_for_agents.py codex        Codex SessionStart, main sessions and spawned agents alike
    lessons_for_agents.py antigravity  Antigravity (agy) SessionStart, as injectSteps

The text comes from the generated session_start_lessons.py, so an --upgrade reaches every runtime.
Outside Claude Code no `.claude/hooks/` gate runs, so the rules those gates enforce are restated.
Always exits 0: a broken adapter must never stop an agent from starting.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def context(runtime: str) -> str:
    spec = importlib.util.spec_from_file_location("session_start_lessons", HERE / "session_start_lessons.py")
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    if runtime != "subagent":
        claude_gate = hook.enforced
        hook.enforced = lambda home, root: (
            not home.strip().strip("`").strip().lower().startswith(".claude/hooks/") and claude_gate(home, root)
        )
    return hook.build_context()


def main() -> int:
    runtime = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        sys.stdin.read()
    except Exception:
        pass
    try:
        text = context(runtime)
    except Exception:
        return 0
    if not text.strip():
        return 0
    if runtime == "subagent":
        out = {"hookSpecificOutput": {"hookEventName": "SubagentStart", "additionalContext": text}}
    elif runtime == "codex":
        out = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}
    elif runtime == "antigravity":
        out = {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    else:
        return 0
    json.dump(out, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
