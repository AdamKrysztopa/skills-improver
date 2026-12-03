---
name: lessons-loop
description: Install, upgrade or check the Lessons Loop in a project from Codex or Antigravity, and choose its lesson-detection provider and model. Use when the user asks to set up, seed, upgrade, update or inspect the lessons loop, lesson detection, the detector provider or model, or the Codex and Antigravity hooks of the loop.
---

<!-- installed by skill-improver: seed_lessons.py --user-skills -->

# Lessons Loop installer

Run the same installer as Claude Code from the project root with `--root .`.

Use the installer at `@@SEED_SCRIPT@@`. If a plugin update removed that path, use the newest
`~/.claude/plugins/cache/*/skill-improver/*/skills/skill-improver/scripts/seed_lessons.py`
or use `scripts/seed_lessons.py` from a skills-improver clone. Always use the installer to
manage its files.

## Steps

1. Run `python3 INSTALLER --dry-run --root .`. Show the owner the output. The RUNTIMES table
   lists current registrations and proposed changes. Point out any duplicates and how to remove them.
2. For a new installation, use `--seed` or use `--seed-from-session` to capture mistakes from this
   session. For an existing loop, use `--upgrade`. If the installer stages a merge conflict, show the
   owner the staged files and the printed command. Resolve it with the owner, then run `--upgrade --resolve-merge`.
3. Lesson detection costs money. Ask the owner to choose the provider and model. The dry run lists
   visible API key names and each provider's default model. Apply the choice with
   `--detector-provider openrouter|typesafe|openai|gemini|off`. Use `--detector-model ID` for a
   non-default model (`--list-models` lists OpenRouter's decision models and prices).
   `--include-reply` sends a 240-character excerpt of each assistant reply and is off by default.
   `--runtimes claude,codex,antigravity` limits where detection runs. `--detector-provider off`
   stops all sending immediately in every runtime.
4. In Codex, ask the owner to open `/hooks`, trust the lessons-loop hooks once, then restart the
   session. Never grant trust by editing `~/.codex/config.toml`.
5. Check the result with `python3 .claude/hooks/lesson_detect.py --status`. Add `--probe` to make
   one counted call to the provider.

## Rules

- The installer writes the detector config under `~/.local/state/lessons-loop/`, the dispatcher
  under `~/.local/share/skill-improver/`, and the hook files and skills for Codex and Antigravity.
  These locations are outside the project. In a sandboxed session, ask the owner to approve the
  command with write access to the home directory, or pass `--no-user-hooks` and `--no-user-skills`.
  Codex and Antigravity run only the engine the installer copies to
  `~/.local/share/skill-improver/lib/<version>/`. Only Claude Code runs the project's own `.claude/hooks`.
- Never print, copy or store an API key. The installer reports only key names.
- Other tools share `~/.codex/hooks.json` and `~/.gemini/config/hooks.json`. The installer adds
  and removes only its own entries. Use `--no-user-hooks` to leave both files untouched.
  `--uninstall-user-hooks` removes the dispatcher registrations, this skill and the dispatcher file.
- Capture confirmed lessons during ordinary work without waiting for a request. Run
  `python3 scripts/lessons_graph.py capture --entry FILE.json` using the format in `.claude/skills/lessons/SKILL.md`.
