# Changelog

## 1.6.0

Lesson detection runs throughout long sessions in Claude Code, Codex and Antigravity.
Each runtime tells the session when detection stops.

- The detection budget uses a rolling 24-hour window. It allows 30 calls per project, 3 nudges per
  session and one nudge per distinct problem. All worktrees, sessions and runtimes share one state
  document per repository under `$XDG_STATE_HOME/lessons-loop/`. When detection stops, the session
  receives one notice per episode with the time the next slot opens.
- OpenRouter, TypeSafe, OpenAI and Gemini use three API formats. The detector reads the probability
  of a yes answer. Only `jev-1.13` has a calibrated threshold. The detector labels other models
  uncalibrated.
- One installer serves all three tools. The Claude plugin ships its hooks. Codex and Antigravity
  share a stable user-wide dispatcher and can run the installer through the `lessons-loop` skill.
  A consent record outside each repository identifies the exact code the owner approved for it.
- `lesson_detect.py --status [--probe] [--json]` reports status for each runtime.
  `seed_lessons.py --dry-run` shows proposed upgrade changes and duplicate registrations for each runtime.
- With `lessons_graph.py capture --op-id ID`, repeating a capture returns the same receipt even
  after a drain. Reusing the ID with different text is an error. A capture identical to a pending
  entry returns that entry's receipt. `--nudge-id` links a capture to the nudge that prompted it.
- `lessons_graph.py verify-drain --snapshot FILE | --ids FILE` checks that every input entry
  reached the archive and left the queue (exit 0, 1 or 2). `implement-ll` requires this check.
  The `publish` summary still has five lines.
- The state directory retains 90 days of content-free detection records, grouped by day and stage
  (delivered, skipped, called, nudged, notice, captured). `lessons_graph.py report` summarizes them
  in the **Detection** section. `LESSONS_LOOP_VERIFY=1` marks records as verification.
- Each nudge gives the capture command and the path to the `lessons` skill. In a subagent or linked
  worktree, it asks for the lesson in the `Lessons` handoff. The `lessons` skill describes the handoff
  and directs the agent to capture confirmed lessons without waiting for a request.
- `SKILL_IMPROVER_JEV_FAKE_SCORE` sets a fixed detector score for an end-to-end check that
  requires no API key or network access and incurs no cost.
- `references/lessons-loop.md` now covers the rolling budget, notices, providers, runtimes,
  consent, what the detector sends (replies only with `--include-reply`), status, the detection
  funnel and `verify-drain`.

To upgrade from 1.5.x, run `seed_lessons.py --upgrade` in each project. Detection stays off until
you choose a provider. The installer migrates existing 1.5 consent from `settings.local.json` for
Claude Code only.
