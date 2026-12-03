# Seeding the lessons-learned loop

Adapt the file names to the host project's conventions, but preserve the role of each component.
Copying the names alone can leave a loop that falls out of use within a month.

## Why capture and routing matter

Most projects record lessons in a style guide, retrospective document or CONTRIBUTING file.
Those records help only if someone reads them before repeating the mistake. Make capture a
required part of the workflow, then route each rule to the tool or document already in use
when the mistake can be caught.

## Three failure modes

| Failure | What it looks like | What defeats it |
|---|---|---|
| **Late capture** | By the end of the session, the fix and a clean diff leave too little evidence to reconstruct the rule. | The `lessons` skill records the lesson as soon as someone catches the mistake, then stops. |
| **Wrong artefact** | A style guide records a rule that should run during an edit. The issue looks closed until the mistake recurs. | The routing ladder guides the choice of home. A `recurs` edge records when that choice failed. |
| **Oscillation** | A team adds a rule, removes it as noisy, then adds it again. Each decision makes sense on its own. Emptying the queue hides the sequence. | The archive graph links the decisions with `reverses` edges. The checker exits non-zero on a reversal of a reversal. |

## What gets installed

`scripts/seed_lessons.py` installs the workflow and a test suite for the installed tools.

| Artefact | Default path | Role |
|---|---|---|
| the queue | `docs/lessons.md` | short-lived working list; **empty is the healthy state** |
| the archive | `docs/LESSONS-ARCHIVE.jsonl` | one complete drain per line in native mode |
| the Markdown ledger | `docs/LESSONS-ARCHIVE.md` | legacy archive and native format reference for fresh installs |
| the hook | `.claude/hooks/session_start_lessons.py` | injects applied rules + queue depth into every session |
| command-line entry point | `scripts/lessons_graph.py` | capture, publish, verify-drain, check, render, report and export |
| catch recorder | `scripts/lessons_catch.py` | record eligible check outcomes after personal opt-in |
| capture skill | `.claude/skills/lessons/` | writes one entry and stops |
| drain skill | `.claude/skills/implement-ll/` | groups, routes, applies, verifies, archives |

When a safeguard is known to run, the SessionStart hook lists the rule by ID and points to its
archive row. This applies to Claude Code hooks registered in `.claude/settings*.json`,
executable git hooks and installed pre-commit configurations.

The hook gives the full rule when the model may still need to act on it. This includes rules
in prose, rules spread across several files and paths that merely resemble safeguards
(`src/webhooks/retry.py`, `docs/hooks.rst`). It also includes tests that may never run, CI
workflows that may filter out a change, Makefiles or task runners that require someone to
invoke them, and safeguards that are missing or unregistered.

The installer detects the project's conventions (`doc/` or `docs/`, `bin/` or `scripts/`, an
existing `tests/`) and updates paths throughout the scripts, skills and prose. Each component
keeps its distinct role.

## Running it

```bash
SEED=<skill-dir>/scripts/seed_lessons.py

python3 "$SEED" --dry-run              # print the plan and the wiring candidates, write nothing
python3 "$SEED" --seed                 # install a native archive and an empty queue
python3 "$SEED" --seed-from-session    # install and hand off to the capture skill
python3 "$SEED" --upgrade              # refresh the machinery, preserve the ledger
python3 "$SEED" --upgrade --detector-provider openrouter   # optional: Jev-assisted detection (alias --jev-provider)
```

Use `--root PATH`, `--docs-dir`, `--scripts-dir` and `--tests-dir` to override the default paths.

Exit 2 means the installer found an existing installation and wrote nothing. Tell the user and
offer `--upgrade`. An upgrade backs up replaced code and preserves the queue and archive.
Compatible upgrades activate the native reader after checking the migrated baseline.

### Upgrading a project seeded by an older version

Updating the plugin alone leaves a project seeded by v1.2 with its v1.2 tools and no Jev.
Run `--dry-run` to see `EXISTING LOOP DETECTED`, a comparison of installed and shipped files,
and Jev's current status. Then run `--upgrade [--jev-provider ...]`.

- **Existing files and settings.** The installer never opens `lessons.md` or `LESSONS-ARCHIVE.md`
  for writing. It preserves the SessionStart registration, including a hand-edited command, and
  all other hooks, permissions and settings.
- **Archive format.** `.claude/lessons-loop.json` records the active format. The installer
  preserves the Markdown ledger, stages or reuses a matching JSONL baseline and verifies it
  against the current Markdown before switching to native mode. Customized bundles and unsupported
  legacy layouts stay in legacy mode. The upgrade output explains why.
- **Layout.** The installer reads paths from the installed hook even if the project's directories
  have changed. If it cannot reproduce a path, it prints `--docs-dir` guidance and writes nothing.
- **Ledger discovery.** Without a generated hook, the installer looks for a single `lessons-archive.md`
  (case-insensitive) at the root or under `docs/`, `doc/` or `documentation/`. It preserves the
  ledger's file names as spelled on disk. A stale queue such as `docs/lessons.md` cannot cause the
  installer to create an archive beside it. If there is no archive and no queue in the default docs
  directory, or if several archives match, the installer exits 1 with `--docs-dir` guidance. It
  never creates a second, empty ledger.
- **SessionStart.** During an actual upgrade, the installer runs each registered SessionStart script
  that mentions the ledger. A script qualifies if its output names the archive path or cites an
  archived rule. A comment, queue count or archive validation alone does not qualify. If a
  qualifying hook already injects the ledger, the installer skips the generated hook and its registration.
- **File updates.** The installer refreshes exact matches to older files and applies verified merges.
  Later upgrades add `.bak.1` when needed so hand-edited hooks remain recoverable. Without a recorded
  base, even a formatting change requires review.
- **Tests.** The suite lists project-owned checkers, hooks and skills in `PROJECT_OWNED` and reports
  their checks as skipped. An edited hook therefore no longer prevents a suite update. If the project
  owns both the checker and hook, the installer skips the suite. Importing it runs nothing.
  The project's pytest collects it as `test_lessons_loop`.
- **Rollback.** Staging a merge leaves the live installation in place. If compatibility checks fail,
  the installer rolls back its changes and prints the cause. Rollback preserves native archives
  that gained a publication. The installer displays project archive findings and keeps them for
  the next drain.
- **Jev.** Without a provider flag, Jev keeps its current state (`enabled (provider)`,
  `installed but not registered` or `not enabled`). Changing the provider requires an explicit
  choice with `--jev-provider`. The installer treats "never chosen" and "chosen Off" identically
  and produces the same artefacts for both.

To verify the installation, the installer runs the checker against a deliberately broken fixture,
triggers the hook, prints what it injects and runs the loop's test suite. Read the hook output as
well as the test results and pass them to the user.

## Resolving an upgrade merge conflict

Starting with v1.5, track `.claude/lessons-loop.json` with the installed workflow.
Its component hashes and versions identify the shipped files used as merge bases.
The installer refreshes exact matches and merges independent edits to known bases.
If a base is unknown or edits overlap, the installer stages `ours` and `proposed`
under `.claude/lessons-merge/` and leaves the live installation in place. Save the
reviewed file beside them as `resolved`, then run `--upgrade --resolve-merge`.
The installer checks the proposed native workflow and the registered SessionStart
command in a disposable checkout before activating JSONL.

## Capture lessons from the current session with `--seed-from-session`

After installation, reread the current session's transcript. Give the first drain evidence
to work from by recording one queue entry for each qualifying mistake caught in the session.

The following cases qualify.

- a documented check that exists only in prose
- a measurement that disproves an assumption
- a recommendation that contradicts an established decision in the repository
- a defect caught by running the software that the tests missed
- a bug that survives more than one fix attempt
- a solution that depends on a non-obvious discovery

Skip typos, isolated misreadings without a broader pattern, and decisions where sound reasoning
led to a different outcome. These entries make the queue harder to drain.

In `What happened`, give the specific fact, a `path:line` or quotation, and how you caught the
mistake. The method of discovery often reveals the problem. In `Generalises to`, state a rule
someone could follow in one sentence. If you cannot, skip the entry. Use `Candidate home` to
suggest where the rule might belong.

Use the installed `lessons` skill to capture each entry through
`python3 scripts/lessons_graph.py capture --entry FILE.json` in native mode.

Leave implementation to the drain. Grouping related entries before choosing a home reduces
the risk of putting a rule in the wrong artefact.

## Jev-assisted lesson detection (optional)

The optional detector asks a decision model whether a short window of recent events suggests
a lesson. Jev and related models return a probability. A high score produces a short nudge with
the `lessons` skill name, its path and the exact capture command. The agent writes the entry
and uses the usual queue, drain, routing, archive and checker. Capture confirmed lessons even
without a nudge. Detection can be off, exhaust its budget or miss the event.

### Providers

The four providers use three API formats. Each receives one yes/no question. The detector
uses the probability of a yes answer as its score and ignores confidence values.

| Provider | Endpoint | Default model | Key variable |
|---|---|---|---|
| `openrouter` | `/api/v1/systemone` (existing installs) or `/api/alpha/decisions` (other models, data collection denied) | `jev-1.13` | `OPENROUTER_API_KEY` |
| `typesafe` | `https://api.typesafe.ai/v1/systemone` | `jev-1.13.0` | `TYPESAFE_API_KEY` |
| `openai` | `https://api.openai.com/v1/decisions` | `gpt-6-luna` | `OPENAI_API_KEY` |
| `gemini` | `https://generativelanguage.googleapis.com/v1beta/decisions` | `gemini-decision-1` | `GEMINI_API_KEY`, then `GOOGLE_API_KEY` |

Only `jev-1.13` has a calibrated threshold (0.6). Every other model starts at 0.6 and is labelled
uncalibrated in the status line, the funnel and the report. The OpenAI and Gemini contracts come from
the vendors' documentation and are checked live only by `--status --probe`. An OpenRouter loop keeps
its `systemone` endpoint and `jev-1.13` until a model is chosen (`--list-models` shows OpenRouter's
decision models and their prices).

The detector looks for a credential in the process environment, then the worktree's `.env`,
then the main checkout's `.env`. Keep the file git-ignored. The installer warns if it is not.
An `env` block in Claude Code settings supplies a key only for Claude Code. Discovery reports
key presence and keeps credential values out of the config and output.

Setup checks only the runtimes you enable. A key available only in Claude Code settings cannot
supply a Codex-only setup. Setup stays offline unless you request a connectivity check with
`--probe` (one counted call) or `lesson_detect.py --status --probe`. For a project Codex hook,
trust applies to its current declaration. If you edit a trusted declaration, the global hook
serves the event again.

### Runtimes

| Runtime | How the hooks arrive | What is scored |
|---|---|---|
| Claude Code | the plugin's `hooks/hooks.json`; without the plugin, or with `--claude-local-hooks`, registrations in `.claude/settings.local.json` | prompts and tool failures |
| Codex | one stable dispatcher in `~/.codex/hooks.json`; Codex asks the owner to trust it once (`/hooks`) | prompts only: Codex passes raw command output without an exit status, so a failure cannot be told from a success |
| Antigravity | one named key `skill-improver` in `~/.gemini/config/hooks.json` | prompts and tool failures |

Global hooks run only installer-owned code. The dispatcher starts the shipped engine
(`~/.local/share/skill-improver/lib/<version>/` or the plugin's own copy) with `python3 -I -B`.
The repository supplies the queue, archive, and manifest with the data contract and layout.
A drain that rewrites project hooks or scripts, or a clone with different files, cannot change
the code the dispatcher runs. Edits to `.claude/hooks` affect only the project's own Claude
Code registrations.

The dispatcher requires the owner's consent record to run the engine for a repository. A pre-1.6
loop or a manifest the engine does not recognize gets one upgrade notice per session. Use
`--status` to see which engine runs.

### Consent

The consent record is outside the repository at `$XDG_STATE_HOME/lessons-loop/<repository key>/config.json`
(mode 0600). It specifies the provider, model, `include_reply`, call and nudge limits, and enabled runtimes.

Choose `--detector-provider openrouter | typesafe | openai | gemini | off` (alias `--jev-provider`)
with `--seed`, `--seed-from-session` or `--upgrade` to change consent. Choosing `off` stops all
sending immediately across runtimes. Running `--upgrade` alone never enables detection. "Never
chosen" and "chosen off" leave identical artefacts. Without a choice, the installer lists visible
key names and each provider's model and leaves the settings untouched.

Use `--no-user-hooks` to preserve Codex and Antigravity hook registrations.
`--uninstall-user-hooks` removes only what the installer wrote there.

### What is sent, and what is not

Each provider request contains at most the last 8 events. It includes excerpts of prompts,
command names and the start of error messages. The detector truncates each event, makes paths
relative and redacts values that match secret patterns. Pattern matching provides only
best-effort redaction. It cannot guarantee data-loss prevention. Requests exclude transcripts
and file contents.

The detector includes the assistant's last reply only when `include_reply` is true
(`--include-reply`, off by default). It limits the excerpt to 240 characters and replaces code
with `[code]`. A reply alone never triggers a call. The detector sends credentials only to the
provider's endpoint, refuses redirects and removes credentials from error text.

### Budget and notices

The call budget covers a rolling 24 hours across sessions.

- All worktrees, sessions and runtimes of a repository share 30 paid calls per project.
- A session can receive 3 nudges, at least 10 minutes apart. Each nudge must concern a distinct
  problem. The detector suppresses repeats of the same problem for 24 hours.
- Three consecutive transient failures pause calls for 30 minutes. An authentication or credit
  failure blocks that provider and key until the key changes, six hours pass or `--status --probe` succeeds.

When detection stops, the session receives one notice per episode in the runtime's own channel.
It gives the scope, reason and local time of the next slot (for example, "Lesson detection paused for
rusty-pptx: all 30 calls of the last 24h used. Next slot 3 Dec 09:14 CET."). It also gives the
capture command so the agent can continue manually. A budget notice repeats at most once every
six hours per session.

For a stop without a stated end time (authentication, credit or a missing key), only sessions
that received the notice get a "detection resumed" line, and only after a successful provider
call. A failing hook still exits 0 and emits no output that would disrupt the session.
Antigravity always receives valid JSON.

### Status

Run `python3 .claude/hooks/lesson_detect.py --status [provider] [--probe] [--json]` to see the
provider, model, threshold, calibration status and visible key names. Each runtime has a row
showing availability, registration, trust, last event and visible keys. The output also gives
rolling counts, the next slot, any current episode and reasons for skipped events.

Status runs offline by default. `--probe` makes one counted diagnostic call. For Codex, the
detector reads trust from `codex app-server` using `hooks/list`. If the query is unavailable,
status shows `trust unverified`. Before making changes, `seed_lessons.py --dry-run` shows the
same per-runtime information. It lists duplicate registrations, such as a project detector hook,
a `lessons_for_agents.py` group or a global `project-lessons` key, with the exact removal step
for each.

### The detection funnel

The detector records activity for each event in
`$XDG_STATE_HOME/lessons-loop/<repository key>/funnel/YYYY-MM-DD.jsonl`. Files use UTC days and
mode 0600, with 90 days of retention. Each line is under 512 bytes. Records identify the runtime,
provider, model, threshold and calibration status. They use a fixed vocabulary and exclude
prompts, commands, error text, keys and lessons.

The stages are `delivered`, `skipped` with a reason, `called` with an outcome, `nudged` with a
nudge ID, `notice` with a kind, and `captured` with the new queue ID. The
`lessons_graph.py capture` command writes a `captured` record only for a new entry in a checkout
where detection has been enabled at least once. Logging cannot make a capture fail. Replays and
duplicates add no record. Use `--nudge-id` to link the capture to its nudge. Otherwise it counts
as unattributed. `LESSONS_LOOP_VERIFY=1` marks records as verification and the report excludes them.

The final **Detection** section of `python3 scripts/lessons_graph.py report` gives the period and
one row per runtime. It counts events delivered, skips by reason, calls by outcome, nudges as a
share of calls, and notices. It also lists models and their calibration status, linked and
unattributed captures, and the number of nudges answered.

### A no-cost canary

Set `SKILL_IMPROVER_JEV_FAKE_SCORE=0.97` in the process environment to test the path from an
event through a nudge to a capture receipt in a real session. The detector uses the fixed score
without an API key, network call or charge. Consent and budget limits still apply, and the
detector marks the records as verification. It ignores values outside 0 to 1.

### Measuring whether Claude acts on a nudge

Evaluation logging is off by default. Before starting Claude Code, set `SKILL_IMPROVER_JEV_EVAL`
to an absolute file path outside the repository or a git-ignored path relative to the project.
The hook appends one JSON line per Jev call, nudge and queue write. It records counts, scores
and the `###` title of a written entry. It excludes prompts, commands, error text and keys.
Logging has no effect on the session or state files.

```bash
python3 <skill-dir>/scripts/jev_eval.py "$SKILL_IMPROVER_JEV_EVAL" --queue docs/lessons.md
```

The report counts calls, positive responses, nudges and entries Claude wrote on its own. It
counts a nudge as **followed** if the agent wrote a queue entry later in the same session and
shows whether that entry is pending or drained. Other nudges count as **ignored**, including a
skill invocation that ends in "routine, no entry". Native receipts match pending entries by queue
ID. Native decisions record those IDs and their dispositions. Older evaluation records match by
title. Imported Markdown decisions lack the queue-to-decision link.

`tests/dogfood_nudge.py` measures the same behaviour in real `claude -p` sessions with a fixed
nudge and no Jev. At v1.3.1 (sonnet, 3-9 runs per condition), when the user identified a repeat
mistake, Claude used `lessons` in 2/6 runs without a nudge, 9/10 with v1.3.0's imperative
wording and 9/9 with factual wording. A routine typo prompted capture in 0/3 runs with either
wording. A plain fix request with no apparent mistake prompted capture in 0/6 under all three
conditions.

These small samples suggest that a nudge increases capture for a real lesson without prompting
capture for routine fixes. The earlier wording worked in these runs. The change to factual wording
follows Claude Code's hook documentation, which says that text phrased as a system command can
trigger prompt-injection defences. The measurements did not cover PostToolUseFailure end to end.

## Capturing from a subagent or a worktree

Subagents and sessions in worktrees that a lead will integrate leave the lead's queue untouched.
They end their report with a `## Lessons` section. Each item includes evidence, a one-sentence
rule, a candidate home and a fresh op-id. If there are no lessons, write `Lessons: none`.
The lead checks each item, merges duplicates and captures each distinct lesson once in the
integration checkout.

```sh
python3 scripts/lessons_graph.py capture --entry FILE.json --op-id <the op-id> [--nudge-id <id>]
```

With `--op-id`, the queue ID consists of `q-` followed by a hash of the op-id. Repeating the
capture returns the same receipt from the queue, or from the archive after a drain. Reusing the
op-id with different text is an error. Without an op-id, an exact title and body match returns
the pending entry's receipt. Archived entries are excluded from this match, so a recurrence
after a drain gets a new entry.

The nudge gives the capture command and skill path. For a subagent or worktree session, it asks
for the lesson in the handoff. SessionStart gives the same instructions in Codex and Antigravity.
The lead keeps the receipts.

## Closing a drain

Run `python3 scripts/lessons_graph.py verify-drain --snapshot FILE` (or `--ids FILE`) with the
input queue IDs from the candidate, a `pending` snapshot or a list of IDs. The check names the
drain that archived each entry and verifies that the entry has left the physical queue. Entries
captured after the snapshot must remain pending. The check counts them separately.

Exit 0 means the drain is closed. Exit 1 identifies an ID missing from the archive or still in
the queue. Exit 2 indicates an unreadable file or archive. `implement-ll` requires exit 0 before
reporting or committing the drain. `publish` still prints exactly five lines.

## Recording check outcomes

Capture and drain counts are available from the archive and queue. Check outcome
logging is personal and off by default. From the project root, run the installed helper.

```sh
python3 scripts/lessons_catch.py --enable
python3 scripts/lessons_catch.py
```

The helper stores its preference beside the catch segments in
`$XDG_STATE_HOME/lessons-loop/<checkout-key>/`. The fallback is
`~/.local/state/lessons-loop/<checkout-key>/`. The key comes from the real
checkout path, so other worktrees and CI runners have separate preferences
and logs. The state directory must be outside the checkout. Use
`--config-path` to locate the preference and `--disable` to stop future writes.

Instrument a safeguard at the point where it knows the evaluation is eligible.
Use the rule version's stable `rule_key`. With the installed scripts directory
on the import path, call `from lessons_catch import record` and then
`record(rule_key, outcome, source, mode="work")`. Valid outcomes are `blocked`,
`warned`, and `clear`. Valid sources are `hook`, `test`, `ci`, and `code`.
Keep the check's own result independent of the recorder. Set
`LESSONS_LOOP_VERIFY=1` for deliberate failures and fixture runs.

The daily UTC segments use owner-only files. Reports read the latest 90 UTC
days and say when a segment could not be read completely. The first write
to a new daily segment removes expired segments. Verification outcomes are
available locally for testing the recording path and excluded from work totals
and exports.

## Reading the report and export

Use `python3 scripts/lessons_graph.py report` for the latest five drains.
`--since` accepts a native drain sequence or a UTC date, inclusive, and scopes
archive activity and timed captures. Use `--format md` for Markdown. Live rules
and current findings use the whole archive. Check coverage has its own window
starting at the last native publication. In a migrated-only archive, the report
shows the retained observation range and says the native boundary is unavailable.

| Unit | How it is counted |
|---|---|
| Detection | Content-free funnel lines (see the detection funnel above) in the same window, per runtime, with their denominators; verification records left out. |
| Capture | One distinct queue ID with a recorded `captured_at` in the selected window, across the open queue and archive. Adopted entries with unknown times are shown separately across the ledger and queue. |
| Drain | Counts entries consumed by the selected drains, including entries captured before the window, and shows decisions separately. Historical entries in migrated Markdown have unknown capture and drain-entry totals. |
| Homes and moves | Counts each decision or live version once per declared home kind. A move from prose to a hook, test, or CI check counts once per source–target pair. Mixed destinations that retain prose remain visible. |
| Recurrence | The per-drain numerator counts decisions with a resolved recurrence to an earlier drain. The denominator is all decisions in the drain, including declines. Current findings count distinct recorded incidents against a live version and label migrated decision evidence separately. |
| Eligible evaluation | One recorded instrumented check that reached its decision point during ordinary work. `blocked` and `warned` are catches. `clear` contributes to the number of evaluations. Coverage is unknown without attributable work observations. |

The report's observation cutoff is the retained data present at the time of the
read. Its first and last work timestamps bound the retained records, which may
have gaps. Counts describe what was recorded. Comparing recurrence rates or
drawing conclusions about prevention requires evidence about applicable work
and coverage beyond this report. For a consenting pilot, check a small sample
of home assignments, refactor reasons, assessments, and outcomes against the
local account of what happened.

Use `python3 scripts/lessons_graph.py export --output lessons-share.json` to write
to a new file. Export schema version 1 uses fresh identifiers in each snapshot.
Weeks are relative to the UTC day of the first native drain, or to the earliest
archived day when the native boundary is absent. `--include-catches` adds optional
work counts by remapped rule, relative week and source, with their observation
window and coverage. Review the file locally and contact the maintainer to agree
on submission.

## Wiring it into the host project

Both skills need a checkpoint that already runs. Otherwise capture and draining depend on
someone remembering to invoke them. The installer identifies instruction files, documentation
indexes, definitions of done and checklists that may provide a checkpoint or a place to link the docs.

1. Add capture to the project's definition of done. Before closing a task, record any lessons
   it produced so the queue is current.
2. Add the drain where the project settles decisions, such as a phase close, release or PR merge.
3. Amend an existing checkpoint. If the project has none, add exactly one line to the
   contribution section of CLAUDE.md.
4. Add the queue and archive to the project's documentation indexes so readers can find both.

## The edge vocabulary is closed

The six edge names are `refines`, `supersedes`, `moves`, `recurs`, `reverses` and `caused-by`.

Keep `moves`, `recurs` and `reverses` distinct so the checker can detect oscillation.
Preserve the full table in the archive template. It defines each edge and explains what it records.

An apparent contradiction almost always points to an unstated condition. Determine when each
rule applies and record the condition in one `refines`/`supersedes` row. Picking one rule
would discard the circumstances in which the other applies.

## The routing ladder

The order reflects how much each option depends on someone remembering the rule. Start at the
top and move down only when the current option cannot detect the relevant event.

hook → test/CI check → an existing skill → CLAUDE.md → a reference document → decline.

- Add a test or CI check to the canonical CI task **in the same commit** so the gate runs it.
  Prefer a ratchet with its waiver constant pinned empty. Adding a waiver then shows up in the diff.
- Amend the skill that already runs during the relevant workflow. A new skill helps only if
  someone invokes it.
- Reserve CLAUDE.md for rules that belong nowhere else. It costs the most reader attention
  because each instruction competes with the rest of the file.
- Keep decline available. Record the reason so the same proposal need not return next cycle.

If a drain changes only Markdown files, the rules still depend on someone reading them.

## Adaptation

- **Non-Python projects.** A checker written in any language can report the three findings.
  The bundled checker has no dependencies and reads one file, so a rewrite is rarely necessary.
- **No hook mechanism.** Put the rules in a file that always loads at session start. Explain in
  the report that this fallback is weaker and loses effectiveness over time.
- **Monorepos.** Teams can share one archive across queues. Use `publish` and `correct --record`
  for every archive change so all writers use the same lock. Refresh stale candidates against
  the current archive prefix.
- **Existing retrospectives.** Integrate the queue into the project's current retrospective
  process.

## Acceptance — do not report success without these

- [ ] A fresh session starts with the archive's rules in context before the user says anything.
- [ ] Demonstrate that a seeded oscillation and a 2× recurrence each make the checker exit
      non-zero and print the full chain.
- [ ] The SessionStart hook does not report the archive's own format example as data.
- [ ] Publication removes only the drained entries. A capture that arrives during the drain stays pending.
- [ ] Both skills' descriptions trigger on the symptoms that call for them.
- [ ] A configured native archive that is missing or malformed produces a repair diagnostic.
      A missing optional legacy ledger leaves the legacy checker clean.
- [ ] A verification-mode check records an outcome, and reports and exports exclude it
      from work totals.

The bundled `tests/test_lessons_loop.py` exercises the installed commands and hook.
The installer runs it as part of verification.
