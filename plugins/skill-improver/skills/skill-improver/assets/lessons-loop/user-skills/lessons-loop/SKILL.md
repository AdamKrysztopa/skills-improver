---
name: lessons-loop
description: Install, upgrade or check the Lessons Loop in a project from Codex or Antigravity, and choose its lesson-detection provider and model. Use when the user asks to set up, seed, upgrade, update or inspect the lessons loop, lesson detection, the detector provider or model, or the Codex and Antigravity hooks of the loop.
---

<!-- installed by skill-improver: seed_lessons.py --user-skills -->

# Lessons Loop installer

The installer is the same script Claude Code uses. Run it from the project root with `--root .`.

Installer: `@@SEED_SCRIPT@@`

If that path is missing (the plugin was updated), use the newest
`~/.claude/plugins/cache/*/skill-improver/*/skills/skill-improver/scripts/seed_lessons.py`,
or the `scripts/seed_lessons.py` of a skills-improver clone. Never write the installer's own files by hand.

## Steps

1. Look first: `python3 INSTALLER --dry-run --root .`. Show the owner what it printed, in particular the
   RUNTIMES table (what is registered now and what would change) and any duplicates with their removal step.
2. A project without the loop: `--seed` (or `--seed-from-session` to start with this session's mistakes).
   A project that has it: `--upgrade`. If the installer stages a merge conflict, show the staged files and the
   command it prints; resolve only with the owner, then run `--upgrade --resolve-merge`.
3. Lesson detection is the owner's choice and costs money. Never choose a provider or model for them. The
   dry-run lists which API keys are visible (names only) and the model each provider would use. Ask which one,
   then run `--detector-provider openrouter|typesafe|openai|gemini|off`, with `--detector-model ID` for a
   non-default model (`--list-models` prints OpenRouter's decision models with prices),
   `--include-reply` to also send a 240-character excerpt of each assistant reply (off by default) and
   `--runtimes claude,codex,antigravity` to limit where it runs. `--detector-provider off` stops all sending
   in every runtime at once.
4. In Codex, hooks need trust once: tell the owner to open `/hooks` and trust the lessons-loop hooks, then
   restart the session. Do not edit `~/.codex/config.toml` to trust them.
5. Check the result with `python3 .claude/hooks/lesson_detect.py --status` (add `--probe` for one counted
   call to the provider).

## Rules

- The installer writes outside the project: the detector config under `~/.local/state/lessons-loop/`, the
  dispatcher under `~/.local/share/skill-improver/`, the hooks files and skills of Codex and Antigravity. In a
  sandboxed session ask the owner to approve the command with write access to the home directory, or pass
  `--no-user-hooks` and `--no-user-skills`. Codex and Antigravity run only the engine the installer copies to
  `~/.local/share/skill-improver/lib/<version>/`; the repository's own `.claude/hooks` run for Claude Code only.
- Do not print, copy or store an API key. The installer reports key names only.
- `~/.codex/hooks.json` and `~/.gemini/config/hooks.json` are shared with other tools. The installer adds and
  removes only its own entries; `--no-user-hooks` leaves them alone and `--uninstall-user-hooks` removes the
  dispatcher registrations, this skill and the dispatcher file.
- Capture a confirmed lesson as part of ordinary work, without waiting to be asked, with
  `python3 scripts/lessons_graph.py capture --entry FILE.json` (format: `.claude/skills/lessons/SKILL.md`).
