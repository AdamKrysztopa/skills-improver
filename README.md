# skill-improver

Skills Improver is a Claude Code plugin that turns development mistakes into a
project-local lessons loop, where lessons can be escalated from memory into
enforceable safeguards (tests, hooks, CI), with an optional semantic gate
deciding when Claude should consider capturing one. It also improves skills and
scans for updates.

Three jobs:

1. **Seed a lessons loop** — installs into any project the machinery by which
   its own tooling gets better from the mistakes made while working in it,
   without anyone having to remember the machinery exists: a short-lived
   **queue**, a linked **archive** whose rules a SessionStart hook injects into
   every session, and a **graph checker** over the edges (`recurs`, `reverses`,
   `moves`) Claude records when it drains the queue. Alongside them, two
   **skills** — one that captures at the moment a mistake is caught and stops,
   one that drains at a checkpoint and routes each lesson to the artefact that
   was actually running when the mistake happened. Paths adapt to the host
   project's conventions. `--seed-from-session` populates the queue from what
   went wrong in the current session.
   - SessionStart names rules enforced by a registered hook by id instead of
     restating them; a rule homed in a test, a CI workflow, or a missing or
     unregistered safeguard keeps its rule in full.
   - Optionally, **decision-model lesson detection** (`--detector-provider
     openrouter|typesafe|openai|gemini`) nudges the agent to capture a lesson
     when a compact window of recent events looks lesson-worthy, in Claude Code,
     Codex and Antigravity alike. The model only detects, the agent still writes
     the entry. Off by default. The budget is a rolling 24 hours, and the session
     is told once, with the time the next slot opens, whenever detection stops.
     `python3 .claude/hooks/lesson_detect.py --status --probe` checks, per
     runtime, that its hooks are registered, they have run, and the provider
     answers.
   - `lessons_graph.py capture --op-id` makes a capture safe to repeat, and
     `verify-drain` checks that a drain archived every entry it was built from
     and left none in the queue.
   - The installer refuses paths outside the project.

   See [`references/lessons-loop.md`](plugins/skill-improver/skills/skill-improver/references/lessons-loop.md).
2. **Improve** — takes one existing skill and improves it: a **standard** pass
   (triggering, structure, prompt quality, dead weight) or a **deep** pass that
   first researches the current state of the art (web search, Context7 docs,
   the skills marketplace, GitHub) and grounds every edit in a cited finding.
   Research claims are marked live-fetched vs recalled. Both passes apply the Claude 5 generation's context rules — trim
   restated rules and stacked emphasis, never a decision — and flag stale model
   names, `model:` pins and hardcoded prices for re-verification.
3. **Scan** — crawls every globally installed plugin *and* standalone skill
   (`~/.agents/.skill-lock.json`) and reports which have newer versions at
   their source, including skills that were **removed upstream**. No false
   positives from stale installer bookkeeping: recorded shas are verified
   against versions, upstream release tags, and marketplace snapshots before
   anything is flagged.

Changes are always proposed for your confirmation before anything is written.

## How the loop works

```text
capture → queue → drain → route → archive → SessionStart
```

- **Deterministic:** the queue and archive formats, the graph checker, and the
  SessionStart injection. The native checker flags two distinct recorded
  incidents against the same live rule, or a reversal of a reversal. It also
  rejects invalid archive structure, including missing native edge targets.
- **The detector decides** only *when* to suggest capturing a lesson.
- **Claude decides** what the lesson is, where it belongs, and which edges to
  declare; a re-learned rule moves from prose toward a test, hook or CI gate.

## What the loop shows you

Run the report from an installed project's root. The installer adapts the script path to
the project's layout.

```sh
python3 scripts/lessons_graph.py report
python3 scripts/lessons_graph.py report --since 2026-03-01 --format md
```

The report shows the latest five drains by default. It counts captured entries and
drain decisions, shows which rules moved to a check, and flags recurrence against
live rules. Check outcome counts come from instrumented safeguards that you've
[opted in to record](plugins/skill-improver/skills/skill-improver/references/lessons-loop.md#recording-check-outcomes).
When detection has been enabled, a final **Detection** section counts what the
detector did per runtime (events delivered, skipped and why, calls, nudges,
notices) and how many lessons were captured, linked to a nudge or not. It holds
counts only; the funnel it reads never contains a prompt, command or lesson.

Here is a synthetic report from a project with an imported drain and one native drain.

```text
Lessons Loop report

Latest five drains · 2 selected

Captured and drained
  2 recorded captures in the activity window
  1 pending now · 0 with unknown capture time across the ledger and queue
  Migrated 2026-03-01 · historical capture and drain-entry totals unknown · 1 decision
  Native drain 2 · 2026-03-03 · 1 drained entry · 1 decision

Homes and moves
  Decisions by home · instruction 1, reference 1, test 1
  1 live rule by home · instruction 1, test 1
  Migrated 2026-03-01 · 0 moves from prose to a hook, test, or CI check
  Native drain 2 · 2026-03-03 · 1 move from prose to a hook, test, or CI check (1 retained prose)
  L1.1 → L2.1 · test · retains prose

Recurrence
  Migrated 2026-03-01 · 0 of 1 decisions recorded a recurrence
  Native drain 2 · 2026-03-03 · 1 of 1 decisions recorded a recurrence
  No findings for live rule versions

Check catches
  Since native drain 2 at 2026-03-03T11:00:00Z
  Coverage unknown · no attributable work observations in this window
```

## Contribute your archive

Export a local snapshot with remapped identifiers and relative weeks.

```sh
python3 scripts/lessons_graph.py export --output lessons-share.json
python3 -m json.tool lessons-share.json
```

Add `--include-catches` to a new export if you want to share aggregate work check
outcomes. A snapshot of an empty native archive looks like this.

```json
{
  "export_schema_version": 1,
  "cutover_drain_id": null,
  "unresolved_migrated_rule_ids": [],
  "drains": []
}
```

Review the whole file locally before sharing it. Even remapped structure can be
recognizable. Contact the maintainer, Adam Krysztopa (`AdamKrysztopa`), to arrange
submission before attaching an export anywhere.

## What it does not do

- It does not discover recurrence semantically: the checker only sees the
  relationships Claude declared. It cannot tell on its own that two lessons are
  the same mistake.
- It does not measure whether a safeguard reduced the failure rate.
- The optional detector sends bounded, redacted event snippets from every
  runtime you enabled to the provider you chose, never the transcript or file
  contents. Redaction is best-effort regex, not DLP. The assistant's replies are
  not sent unless the project's detector config sets `include_reply: true`
  (`--include-reply`); then each reply is cut to 240 characters with code
  blocks replaced by `[code]`.
- It is not a replacement for Claude Code's auto-memory.

## Related work

- Claude Code [auto-memory](https://code.claude.com/docs/en/memory) and
  [prompt hooks](https://code.claude.com/docs/en/hooks) — the built-in
  mechanisms this plugin sits beside; it adds a queue, recurrence edges and a
  path from remembered rule to enforced one.
- [`sh5623/self-improvement`](https://github.com/sh5623/self-improvement) — the
  closest project: it also moves a convention toward the strongest enforcement
  layer.
- [`RasputinKaiser/Self-Improvement-Plugin`](https://github.com/RasputinKaiser/Self-Improvement-Plugin)
  — a broader, more instrumented harness (SIPS).
- [`liza-studio/skillmem`](https://github.com/liza-studio/skillmem) —
  procedural memory with retrieval and provenance.
- [`UniM0cha/self-improving-skills`](https://github.com/UniM0cha/self-improving-skills)
  — distills transcripts into skills.

## Evidence

The detector baseline (Jev against a Claude Haiku prompt-hook judge, a cheap
LLM and a deterministic heuristic) is pending; the protocol is in
[`bench/detector/README.md`](bench/detector/README.md). Raw dogfood runs will
land in [`bench/dogfood/`](bench/dogfood/). No numbers are published yet.

## Install

```text
/plugin marketplace add AdamKrysztopa/skills-improver
/plugin install skill-improver@skills-improver
```

Restart Claude Code, then:

- `/skill-improver:upgrade` — scan everything for updates
- `/skill-improver:improve <skill-name>` — improve a skill (say "deep" for the
  research pass)
- `/skill-improver:seed-lessons` — install the lessons loop into this project

Or just ask in plain language: "check my skills for updates", "make my
deck-builder skill best-in-class", "we keep making the same mistake — make this
project learn from it".

## Install and upgrade in Claude Code, Codex and Antigravity

One installer (`seed_lessons.py`) serves all three tools. Each tool reaches it differently, and all
three read the same per-repository detector config, so a choice made in one applies in the others.

**Claude Code.** Install or update the plugin, restart, and run `/skill-improver:seed-lessons` in the
project (`--upgrade` for a project that already has the loop). The plugin registers the Claude hooks:
a dispatcher inside the plugin runs the project's own detector and SessionStart hook, and does
nothing in a project that has not installed the loop and chosen a provider. Without the plugin (a
standalone clone) the installer registers the same hooks in `.claude/settings.local.json`; pass
`--claude-local-hooks` to ask for that even with the plugin.

**Codex.** Ask Codex to use the `lessons-loop` skill, or run the installer yourself:
`python3 <skill-dir>/scripts/seed_lessons.py --upgrade --root <project>`. The installer adds one
dispatcher entry per event (SessionStart, UserPromptSubmit, PostToolUse, Stop) to `~/.codex/hooks.json`
and never edits the groups already there. Codex asks you to trust a new hook: open `/hooks` once and
trust the lessons-loop entries. Until then `--status` reports `untrusted` and nothing runs.

**Antigravity.** The same skill, installed in `~/.gemini/config/skills/lessons-loop/`. The installer adds
one named set, `skill-improver`, to `~/.gemini/config/hooks.json` and leaves every other set alone.

The installer puts the `lessons-loop` skill in `~/.agents/skills/` (Codex, and Antigravity reads it too)
and in `~/.gemini/config/skills/` for every one of those tools that is installed, with or without a
detector provider (`--no-user-skills` skips them). It puts the dispatcher at
`~/.local/share/skill-improver/lessons_dispatch.py` and registers it as `python3 -I <that path>`, so the
first Python process never imports anything from the checkout it runs in. The hook command lines never
change, so a trusted Codex hook stays trusted when the dispatcher is updated. Hooks are registered for a tool
only when it is installed and a detector provider is chosen or you ask with `--user-hooks`.
`--no-user-hooks` leaves both hooks files alone. `--uninstall-user-hooks` removes only entries that are
exactly the ones the installer wrote, in every profile it registered them in, and then the dispatcher and
its engine (which stay while any registration still names them); with `--dry-run` it only says what it would
remove. Codex keys its trust on a group's position, so ours are appended and a removal leaves an empty group
behind when another group follows it.

**What runs, and whose code it is.** Codex, Antigravity and the Claude Code plugin run the shipped engine
and nothing else: the detector, the provider and runtime modules, the session-start hook and the scripts that
read the ledger. The installer copies the engine to `~/.local/share/skill-improver/lib/<version>/` (the
plugin runs its own copy of the same files), and the dispatcher starts it with `python3 -I -B`, so no
module, script or cached bytecode of the repository is ever imported. A repository supplies data only: its
queue, its archive, and the manifest `.claude/lessons-loop.json` with the data contract and the layout. Your
consent is your own installer run: it is recorded outside the repository for that repository's identity (git
common directory and seeded root), and a clone, a worktree or a drain that rewrites the project's hooks
changes nothing about it. Local edits to a project's `.claude/hooks` apply to the project's own Claude Code
registrations in `.claude/settings*.json`, exactly as before, and to nothing started by the dispatcher;
`--status` says so. Without a provider in the config nothing is ever sent; the config alone only allows the
session-start text.

A project whose loop is from before 1.6, or whose manifest this engine does not know, gets one notice per
session in each tool ("run `seed_lessons.py --upgrade` here") instead of silence. A project's own
registration that already serves an event wins and the dispatcher stays quiet for it, but only an active
one counts: a Codex entry you have trusted, an enabled Antigravity set, a Claude registration whose matcher
covers the event.

Choose the detector explicitly. It sends bounded, redacted event snippets to the provider you name, so the
installer never picks one for you; without a choice it lists which API keys are visible (names only) and the
model each provider would use, and changes nothing.

```bash
python3 <skill-dir>/scripts/seed_lessons.py --dry-run --root <project>     # per-runtime table: now -> proposed
python3 <skill-dir>/scripts/seed_lessons.py --upgrade --root <project> \
  --detector-provider openrouter|typesafe|openai|gemini|off \
  [--detector-model ID] [--include-reply] [--runtimes claude,codex,antigravity] [--probe]
python3 <skill-dir>/scripts/seed_lessons.py --list-models                  # OpenRouter's decision models and prices
python3 .claude/hooks/lesson_detect.py --status [--probe]                   # run from the project root
```

`--jev-provider` still works as an alias. `--detector-provider off` stops all sending at once, in every
tool. The choices live in `$XDG_STATE_HOME/lessons-loop/<repository key>/config.json` (default
`~/.local/state/`), outside the repository, mode 0600; linked worktrees of one repository share it.

## Upgrading to 1.6

Update the plugin, then run `/skill-improver:seed-lessons --upgrade` in each project (or the `lessons-loop`
skill from Codex or Antigravity). A project that had detection switched on keeps its provider, its
`jev-1.13` model and its endpoint: the choice moves from `.claude/settings.local.json` into the
config above, for Claude Code only (name more runtimes with `--runtimes`). Only a personal file counts:
one that git tracks or other users can write is not read as consent. With the plugin active the project's own registration is removed once the config is in
place; without it the local registration stays. The detector, the runtime and provider modules and the
SessionStart hook are refreshed with the same 3-way merge as before; a file that carries your edits is
staged for review, and the printed command takes the shipped version instead. Other registrations that
deliver the same lessons (a project `.codex/hooks.json` running `lesson_detect.py` or
`lessons_for_agents.py`, a global `project-lessons` set) are listed by `--dry-run` and `--status` with the
exact step to remove them; the installer never removes them.

## Upgrading to 1.5

Update the plugin, then run `/skill-improver:seed-lessons --upgrade` in each project.
The installer preserves existing queue and archive files and migrates supported tables into JSONL.
The installer merges edits when the shipped base is known and stages files it needs you to review.
Save each reviewed file as `resolved` in the named staging directory, then run
`--upgrade --resolve-merge`. The current workflow stays active during review.
After native cutover, use the installer's printed `report` command.

## Standalone (no plugin)

```bash
git clone https://github.com/AdamKrysztopa/skills-improver.git
ln -s "$PWD/skills-improver/plugins/skill-improver/skills/skill-improver" ~/.claude/skills/skill-improver
mkdir -p ~/.claude/commands/skill-improver
ln -s "$PWD/skills-improver/plugins/skill-improver/commands/"*.md ~/.claude/commands/skill-improver/
```

## Documentation

- **For humans:** [`plugins/skill-improver/skills/skill-improver/references/manual.md`](plugins/skill-improver/skills/skill-improver/references/manual.md) —
  how to read the scan report, apply updates, and make improvements stick.
- The skill itself: [`plugins/skill-improver/skills/skill-improver/SKILL.md`](plugins/skill-improver/skills/skill-improver/SKILL.md).

## How the scan decides

It reads four sources — `installed_plugins.json`, `known_marketplaces.json`,
each marketplace's `marketplace.json` (git clone or snapshot), and
`~/.agents/.skill-lock.json` — and compares versions first, shas second,
upstream release tags for disambiguation, and file-tree diffs for standalone
skills. Full details:
[`references/update-detection.md`](plugins/skill-improver/skills/skill-improver/references/update-detection.md).
