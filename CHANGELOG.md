# Changelog

## 1.6.0

Lesson detection that keeps working in long sessions and in Claude Code, Codex and Antigravity alike,
and tells you when it stops.

- Detection budget is a rolling 24 hours (30 calls per project, 3 nudges per session, one nudge per
  distinct problem), kept in one state document per repository under `$XDG_STATE_HOME/lessons-loop/`
  and shared by every worktree, session and runtime. A session is told once per episode, with the time
  the next slot opens, whenever detection stops.
- Four providers on three wire shapes: OpenRouter, TypeSafe, OpenAI and Gemini. The detector reads the
  probability that the answer is yes. Only `jev-1.13` has a calibrated threshold; other models are marked
  uncalibrated.
- One install for all three tools: the Claude plugin ships its hooks, Codex and Antigravity use one stable
  user-wide dispatcher, and a small `lessons-loop` skill lets Codex and Antigravity run the installer.
  Consent is a per-repository record outside the repository and covers the exact code approved to run.
- `lesson_detect.py --status [--probe] [--json]` reports per runtime; `seed_lessons.py --dry-run` shows
  what an upgrade would change per runtime, with duplicates.
- `lessons_graph.py capture --op-id ID` makes a capture safe to repeat: the same ID returns the same
  receipt, also after a drain; the same ID with other text is an error. A capture identical to a
  still-pending entry returns that entry's receipt. `--nudge-id` links a capture to the nudge that prompted it.
- `lessons_graph.py verify-drain --snapshot FILE | --ids FILE` checks that every entry a drain was built
  from is in the archive and none is left in the queue (exit 0, 1 or 2). `implement-ll` requires it.
  The `publish` summary is still five lines.
- A content-free daily detection funnel (delivered, skipped, called, nudged, notice, captured) in the state
  directory, 90 days, and a **Detection** section in `lessons_graph.py report`. `LESSONS_LOOP_VERIFY=1`
  marks records as verification.
- The nudge names the capture command and the `lessons` skill's path. In a subagent or linked worktree it
  asks for the lesson in the `Lessons` handoff instead. The `lessons` skill gains the handoff contract and
  the rule to capture without waiting to be asked.
- `SKILL_IMPROVER_JEV_FAKE_SCORE` makes the detector use a fixed score with no key and no network, for a
  no-cost canary of the whole path.
- `references/lessons-loop.md` is rewritten for the rolling budget, notices, providers, runtimes, consent,
  what is sent (replies only with `--include-reply`), status, the funnel and `verify-drain`.

Upgrading from 1.5.x: run `seed_lessons.py --upgrade` in each project. Detection stays off until you choose
a provider; a 1.5 consent in `settings.local.json` is migrated for Claude Code only.
