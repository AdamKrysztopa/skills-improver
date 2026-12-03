# skill-improver

Skills Improver is a Claude Code plugin for capturing development mistakes and
turning recurring lessons into project safeguards such as tests, hooks and CI checks.
It also improves existing skills and checks for upstream updates.

1. **Seed a lessons loop.** Install a short-lived queue, a linked archive and two
   skills in any project. The first skill records a lesson as soon as someone catches
   a mistake. At a checkpoint, the second drains the queue and routes each lesson to
   the tool or document in use when the mistake happened. The graph checker reads
   the relationships (`recurs`, `reverses`, `moves`) that Claude records during a drain.
   Paths follow the project's conventions. `--seed-from-session` fills the queue with
   mistakes caught in the current session.
   - A SessionStart hook loads archived rules into every session. It lists a rule by
     ID when a registered hook enforces it. It gives the full text for a rule in a
     test, a CI workflow or a missing or unregistered safeguard.
   - Optional **lesson detection** (`--detector-provider
     openrouter|typesafe|openai|gemini`) works in Claude Code, Codex and Antigravity.
     A decision model reviews a short window of recent events and prompts the agent
     when it sees a possible lesson. The agent writes the entry. Detection is off by
     default. Its budget covers a rolling 24 hours. When detection stops, the session
     receives one notice with the time the next slot opens.
     `python3 .claude/hooks/lesson_detect.py --status --probe` checks hook registration,
     recent hook activity and the provider's response for each runtime.
   - `lessons_graph.py capture --op-id` makes a capture safe to repeat.
     `verify-drain` checks that every input entry reached the archive and left the queue.
   - The installer refuses paths outside the project.

   See [`references/lessons-loop.md`](plugins/skill-improver/skills/skill-improver/references/lessons-loop.md).
2. **Improve a skill.** A **standard** pass reviews triggers, structure and prompt
   quality and removes unnecessary material. A **deep** pass first researches current
   practice using web search, Context7 docs, the skills marketplace and GitHub. It cites
   a finding for every edit and labels research claims as retrieved live or recalled.
   Both passes follow the Claude 5 context rules. They trim repeated instructions and
   redundant emphasis while preserving decisions. They also flag stale model names,
   `model:` pins and hardcoded prices for verification.
3. **Scan for updates.** Check every globally installed plugin and standalone skill
   (`~/.agents/.skill-lock.json`) for newer versions and identify skills removed
   upstream. Before flagging a change, the scan checks recorded SHAs against versions,
   upstream release tags and marketplace snapshots to rule out stale installer records.

The plugin asks you to confirm proposed changes before writing them.

## How the loop works

```text
capture → queue → drain → route → archive → SessionStart
```

- The queue and archive formats, graph checks and SessionStart injection are
  deterministic. The native checker flags two distinct recorded incidents against
  the same live rule, or a reversal of a reversal. It rejects invalid archive
  structure, including missing native edge targets.
- The detector decides when to suggest a capture.
- Claude decides what to capture, where the rule belongs and which edges to record.
  When a mistake recurs, its rule can move from prose to a test, hook or CI gate.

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
If detection has been enabled, the final **Detection** section counts events delivered,
events skipped by reason, calls, nudges and notices for each runtime. It also counts
captures with and without a linked nudge. The section contains only counts, and its
source records exclude prompts, commands and lesson text.

This synthetic report includes one imported drain and one native drain.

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

- The checker can identify recurrence only through the relationships Claude records.
  It cannot infer from the text that two lessons describe the same mistake.
- The loop does not measure whether a safeguard reduced the failure rate.
- Each enabled runtime sends bounded, redacted event snippets to the provider you chose.
  The detector excludes transcripts and file contents. Redaction uses best-effort
  regular expressions and provides no DLP guarantee. The detector includes assistant
  replies only when the project config sets `include_reply: true` (`--include-reply`).
  It limits each reply to 240 characters and replaces code blocks with `[code]`.
- The loop complements Claude Code's auto-memory.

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

The baseline comparison of Jev with a Claude Haiku prompt-hook judge, a low-cost
LLM and a deterministic heuristic is pending. No results have been published.
The protocol is in [`bench/detector/README.md`](bench/detector/README.md).
Raw runs from using the loop in development will appear in [`bench/dogfood/`](bench/dogfood/).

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

Claude Code, Codex and Antigravity use the same installer (`seed_lessons.py`) and
read the same detector config for each repository.

**Claude Code.** Install or update the plugin, restart Claude Code and run
`/skill-improver:seed-lessons` in the project. Use `--upgrade` for an existing loop.
The plugin registers the Claude hooks. Its dispatcher handles detection and SessionStart
for the project. It stays idle in projects without an installed loop or provider choice.
For a standalone clone, the installer registers the same hooks in `.claude/settings.local.json`.
Use `--claude-local-hooks` to request local registrations even with the plugin installed.

**Codex.** Ask Codex to use the `lessons-loop` skill, or run
`python3 <skill-dir>/scripts/seed_lessons.py --upgrade --root <project>`. The installer
appends one dispatcher entry per event (SessionStart, UserPromptSubmit, PostToolUse, Stop)
to `~/.codex/hooks.json` and preserves existing groups. Open `/hooks` once and trust the
lessons-loop entries. Until then, `--status` reports `untrusted` and the hooks stay idle.

**Antigravity.** Use the same skill from `~/.gemini/config/skills/lessons-loop/`. The installer
adds the `skill-improver` set to `~/.gemini/config/hooks.json` and preserves all other sets.

The installer copies the `lessons-loop` skill to `~/.agents/skills/` for Codex (Antigravity
can also read it there) and to `~/.gemini/config/skills/` for Antigravity. It installs the
skill for each tool present, even without a detector provider. Use `--no-user-skills` to skip
these copies.

The installer registers `~/.local/share/skill-improver/lessons_dispatch.py` as
`python3 -I <that path>`. The first Python process imports nothing from the checkout.
The hook command stays the same across dispatcher updates, so Codex retains your trust
decision. The installer registers hooks for an installed tool only when you choose a
detector provider or pass `--user-hooks`.

Use `--no-user-hooks` to leave both hook files untouched. In every profile where the installer
registered hooks, `--uninstall-user-hooks` removes entries that exactly match what it wrote.
It removes the dispatcher and engine once no registration refers to them. Add `--dry-run` to
preview removals. Codex tracks trust by group position. The installer appends its groups and
leaves an empty group on removal if another group follows it.

**Which code runs.** Codex, Antigravity and the Claude Code plugin run only the shipped engine.
It includes the detector, provider and runtime modules, SessionStart hook and ledger readers.
The installer copies the engine to `~/.local/share/skill-improver/lib/<version>/`. The plugin
uses its own copy of the same files. The dispatcher starts the engine with `python3 -I -B`,
which excludes repository modules, scripts and cached bytecode. The repository supplies the
queue, archive and `.claude/lessons-loop.json` manifest, which specifies the data contract and layout.

Running the installer records your consent outside the repository, keyed to its git common
directory and seeded root. A clone, a worktree or a drain that rewrites project hooks cannot
change that consent. Edits to `.claude/hooks` affect only the project's own Claude Code
registrations in `.claude/settings*.json`. `--status` identifies which engine runs.
Without a configured provider, the config allows only SessionStart text and sends nothing.

For a loop installed before 1.6 or a manifest the engine does not recognize, each tool issues
one notice per session ("run `seed_lessons.py --upgrade` here"). The dispatcher skips events
already served by an active project registration. That requires a trusted Codex entry, an
enabled Antigravity set or a Claude registration whose matcher covers the event.

Choose a detector provider explicitly. It receives bounded, redacted event snippets.
Without a choice, the installer lists visible API key names and each provider's model
and leaves the configuration untouched.

```bash
python3 <skill-dir>/scripts/seed_lessons.py --dry-run --root <project>     # per-runtime table: now -> proposed
python3 <skill-dir>/scripts/seed_lessons.py --upgrade --root <project> \
  --detector-provider openrouter|typesafe|openai|gemini|off \
  [--detector-model ID] [--include-reply] [--runtimes claude,codex,antigravity] [--probe]
python3 <skill-dir>/scripts/seed_lessons.py --list-models                  # OpenRouter's decision models and prices
python3 .claude/hooks/lesson_detect.py --status [--probe]                   # run from the project root
```

`--jev-provider` remains an alias. `--detector-provider off` immediately stops all sending in
every tool. Linked worktrees share one config file outside the repository at
`$XDG_STATE_HOME/lessons-loop/<repository key>/config.json` (default state directory
`~/.local/state/`, file mode 0600).

## Upgrading to 1.6

Update the plugin, then run `/skill-improver:seed-lessons --upgrade` in each project. In Codex
or Antigravity, use the `lessons-loop` skill. If detection was enabled, the installer migrates
the provider, `jev-1.13` model and endpoint from `.claude/settings.local.json` into the shared
config for Claude Code only. Use `--runtimes` to enable other runtimes. The installer accepts
consent only from a personal file that git does not track and other users cannot write.

With the plugin active, the installer removes the project's own registration after it writes
the config. A standalone installation keeps the local registration. The installer refreshes
the detector, runtime and provider modules, and SessionStart hook using the same 3-way merge.
It stages files with local edits for review and prints the command to accept the shipped version.

Both `--dry-run` and `--status` list other registrations that deliver the same lessons and show
how to remove each one. These include a project `.codex/hooks.json` that runs `lesson_detect.py`
or `lessons_for_agents.py`, and a global `project-lessons` set. The installer leaves them in place.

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
