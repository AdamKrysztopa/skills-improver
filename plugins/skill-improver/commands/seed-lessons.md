---
description: Install a self-improving lessons loop into this project — queue, archive, SessionStart hook, graph checker, and two skills
---

Load the `skill-improver` skill and run **Workflow 3: Seed the lessons-learned
loop** against the project the user names in the arguments (default: the current
project).

Read `references/lessons-loop.md` first — the reasoning behind each artefact is
the part that keeps the loop from decaying.

Pass along whatever the user said about form: "from this session" / "use what
went wrong today" means `--seed-from-session` (recommend it — the loop arrives
carrying evidence); "just set it up" means `--seed`; "show me what it would do"
means `--dry-run`. Pass an explicit `--upgrade` through to the installer, including
`--resolve-merge` when the user asks to apply reviewed staging files. Also offer the optional Jev-assisted lesson detection (Workflow 3, Step 1). Run `--dry-run` first: if it reports
`EXISTING LOOP DETECTED` (a project seeded by an earlier version), this is an upgrade — offer
the separate detector choice if the user wants to change it (OpenRouter / TypeSafe / OpenAI / Gemini / Off;
`--detector-provider`, with `--detector-model`, `--include-reply` and `--runtimes` as needed). The dry run prints a
per-runtime table for Claude Code, Codex and Antigravity; show it, and tell the user to trust the lessons-loop
hooks once in Codex (`/hooks`) when it says so.
The installer preserves the existing queue and archive. If it stages a merge conflict,
show the file and the verification command from its output.

Exit 3 means the files are installed but the SessionStart hook is not registered — show the user the
printed line to add to `.claude/settings.json`; do not report success.
