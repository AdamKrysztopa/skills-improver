# Seeding the lessons-learned loop

How to install a self-improving lessons loop into a host project, and — more importantly — what
each piece is for, so you can adapt names to the project's conventions without hollowing it out.

**An implementation that keeps the file names and drops the reasoning will produce something that
looks like this and decays within a month.** Every choice below exists because the obvious
alternative fails in a specific, named way.

## The premise

Most projects capture lessons in a style guide, a retro doc, or a CONTRIBUTING file. All three
fail the same way: they only work if someone reads them at the moment the mistake is about to be
made. **A process improvement you have to remember to apply is one that decays.**

The fix is two-part: route each lesson to the artefact that is *already executing* at the moment
of the mistake, and make the capture itself something the workflow refuses to skip.

## The three failure modes any implementation must defeat

| Failure | What it looks like | What defeats it |
|---|---|---|
| **Capture-too-late** | lessons written at the end of a session; by then the bug is fixed, the diff looks clean, and the only trace is a correction nobody can reconstruct into a rule | the `lessons` skill fires *at the moment the mistake is caught*, and writes only |
| **Wrong-artefact** | a lesson whose honest moment was "while someone was typing an edit" lands as a sentence in a style guide — closed and not fixed; it recurs and looks handled | the routing ladder, and the `recurs` edge that makes the mis-route visible |
| **Oscillation** | a rule added, later removed as noisy, later re-learned and re-added; every step defensible alone, and invisible in a flat list because the queue is emptied between each step | the archive graph, the `reverses` edge, and a checker that exits non-zero on a reversal-of-a-reversal |

## What gets installed

`scripts/seed_lessons.py` installs the workflow and a test suite for the installed tools.

| Artefact | Default path | Role |
|---|---|---|
| the queue | `docs/lessons.md` | short-lived working list; **empty is the healthy state** |
| the archive | `docs/LESSONS-ARCHIVE.jsonl` | one complete drain per line in native mode |
| the Markdown ledger | `docs/LESSONS-ARCHIVE.md` | legacy archive and native format reference for fresh installs |
| the hook | `.claude/hooks/session_start_lessons.py` | injects applied rules + queue depth into every session |
| command-line entry point | `scripts/lessons_graph.py` | capture, publish, check, render, report and export |
| catch recorder | `scripts/lessons_catch.py` | record eligible check outcomes after personal opt-in |
| capture skill | `.claude/skills/lessons/` | writes one entry and stops |
| drain skill | `.claude/skills/implement-ll/` | groups, routes, applies, verifies, archives |

The hook restates only the rules that still need the model's judgment. A rule whose home is a safeguard that exists and is known to run — a Claude Code hook registered in `.claude/settings*.json`, an executable git hook, an installed pre-commit config — is enforced without anyone remembering it, so it is listed by id with a pointer to its archive row instead of being repeated. Rules homed in prose, in several files, in a path that only resembles a gate (`src/webhooks/retry.py`, `docs/hooks.rst`), in a test that may never run, a CI workflow that may filter out the change, a Makefile or task runner someone must invoke, or in a safeguard that is missing or unregistered, are still injected in full.

The installer detects the host's conventions (`doc/` vs `docs/`, `bin/` vs `scripts/`, an existing
`tests/`) and retargets every path inside the scripts, the skills and the prose. Names adapt; the
roles must stay distinct.

## Running it

```bash
SEED=<skill-dir>/scripts/seed_lessons.py

python3 "$SEED" --dry-run              # print the plan and the wiring candidates, write nothing
python3 "$SEED" --seed                 # install a native archive and an empty queue
python3 "$SEED" --seed-from-session    # install and hand off to the capture skill
python3 "$SEED" --upgrade              # refresh the machinery, preserve the ledger
python3 "$SEED" --upgrade --detector-provider openrouter   # optional: Jev-assisted detection (alias --jev-provider)
```

Useful overrides: `--root PATH`, `--docs-dir`, `--scripts-dir`, `--tests-dir`.

**Exit 2 means an installation is already there and nothing was written.** Report that to the user
and offer `--upgrade`. It backs up replaced code and preserves the existing queue and archive.
Compatible upgrades activate the native reader after checking the migrated baseline.

### Upgrading a project seeded by an older version

A project seeded by v1.2 and then upgraded at the plugin level still has the v1.2 machinery and no
Jev. `--dry-run` reports `EXISTING LOOP DETECTED`, compares the installed files to the
shipped assets, and shows what Jev is doing. Then run `--upgrade [--jev-provider ...]`.

- **Preserved:** `lessons.md` and `LESSONS-ARCHIVE.md` (never opened for writing), the existing
  SessionStart registration (even a hand-edited command), every other hook, permission and setting.
- **Archive format:** `.claude/lessons-loop.json` records the active format. The upgrader
  preserves the Markdown ledger, stages or reuses a matching JSONL baseline, and verifies it
  against the current Markdown before switching to native mode. Customized bundles and
  unsupported legacy layouts stay in legacy mode with a reason in the upgrade output.
- **Layout is read back from the installed hook**, not re-guessed from the directories the project
  has grown since; an install whose hook points somewhere the installer cannot reproduce stops with
  `--docs-dir` guidance and writes nothing.
- **A loop without the generated hook keeps its own ledger.** The installer locates it by its
  archive: the one `lessons-archive.md` (any case) at the root or under `docs/`, `doc/` or
  `documentation/`. A queue alone does not count, so a stale `docs/lessons.md` cannot pull a new
  archive beside it. No archive (and no queue in the default docs directory), or more than one,
  stops with exit 1 and `--docs-dir` guidance: a second, empty ledger is never created. The
  ledger's file names are kept as the filesystem spells them.
- **A project SessionStart hook that injects the ledger is kept, not doubled.** The installer runs
  each registered SessionStart script that mentions the ledger during an actual upgrade, and it counts only if what it
  injects names the archive's path or cites a rule the archive holds — a comment, a queue counter
  or an archive validator does not. The generated hook is then neither installed nor registered.
- **Refreshed:** exact older files and verified merges. A later upgrade adds `.bak.1` when needed,
  so a hand-edited hook stays recoverable. A formatting change without a recorded base
  requires review just like any other change.
- **The suite tests only what the plugin installed.** The checker, the hook or a skill kept as the
  project's own is listed in the suite's `PROJECT_OWNED`, and its checks are skipped and say so, so an
  edited hook no longer holds the suite at an older version. With both the checker and the hook the
  project's own, the suite is not installed. Importing the suite runs nothing; a project's pytest
  collects it as `test_lessons_loop`.
- **All or nothing:** merge staging leaves the live installation in place. If compatibility
  checks fail, the installer rolls back its changes and prints the cause. Rollback preserves
  native archives that gained a publication. Checker findings in the project archive are
  displayed and kept for the next drain.
- **Jev is a separate, explicit answer.** No flag leaves it exactly as found (`enabled (provider)`,
  `installed but not registered`, or `not enabled`); only `--jev-provider` changes it, and it never
  switches provider on its own. "Never chosen" and "chosen Off" leave identical artefacts and are
  treated identically — nothing acts on the difference.

The installer ends by *running* the checker against a deliberately broken fixture, triggering the
hook and printing what it injects, and running the loop's test suite. Read that output — a hook is
code, and a green test suite is not a working binary. Pass it along to the user.

## Resolving an upgrade merge conflict

Starting with v1.5, track `.claude/lessons-loop.json` with the installed workflow.
Its component hashes and versions identify the shipped files used as merge bases.
The installer refreshes exact matches and merges independent edits to known bases.
If a base is unknown or edits overlap, the installer stages `ours` and `proposed`
under `.claude/lessons-merge/` and leaves the live installation in place. Save the
reviewed file beside them as `resolved`, then run `--upgrade --resolve-merge`.
The installer checks the proposed native workflow and the registered SessionStart
command in a disposable checkout before activating JSONL.

## `--seed-from-session` — the high-value form

The loop arrives already carrying evidence, which is what makes the first drain worth running
rather than theoretical. After the installer finishes, re-read the current session's transcript
and write one queue entry per mistake **that was actually caught in it**.

What counts:

- a documented check that turned out to be prose rather than code;
- a claim made from intuition that a measurement falsified;
- a recommendation that contradicted text already settled in the repo;
- a defect found by running the software rather than by its tests;
- a bug that survived more than one fix attempt;
- something that only worked after a non-obvious discovery.

What does not: a typo, a one-off misreading with no general shape, a decision that was correctly
argued and went the other way. **A queue padded with those is a queue nobody drains.**

Each entry needs `What happened` (the specific fact, with `path:line` or a quotation, *and how it
was caught* — frequently the real finding), `Generalises to` (one sentence, as a rule someone
could follow — this field is the filter), and `Candidate home` (a suggestion, explicitly not a
decision).

Use the installed `lessons` skill to capture each entry through
`python3 scripts/lessons_graph.py capture --entry FILE.json` in native mode.

**Do not implement any of them.** Routing happens at the drain, where entries can be grouped;
implementing one in isolation is the reliable way to land it in the wrong artefact.

## Jev-assisted lesson detection (optional)

The loop only works if someone notices a mistake is worth capturing. This optional hook watches a
compact window of recent events and asks Jev (TypeSafe's decision model, which returns
probabilities, not text) one question: does this look like a lesson? **Jev detects; Claude writes.**
A high score injects a short nudge to run the `lessons` skill; the entry, queue, drain, routing,
archive and checker are unchanged. It changes *when* capture is suggested, nothing else.

- **Enable / disable:** `--detector-provider openrouter | typesafe | openai | gemini | off` (alias
  `--jev-provider`; with `--seed`, `--seed-from-session` or `--upgrade`). Off stops all sending in every
  runtime at once.
- **Consent lives outside the repository**, in `$XDG_STATE_HOME/lessons-loop/<repository key>/config.json`
  (mode 0600): provider, model, `include_reply`, the call and nudge caps and which runtimes may run it.
  Claude Code's hooks come from the plugin; without the plugin, or with `--claude-local-hooks`, three
  registrations for `.claude/hooks/lesson_detect.py` go in `.claude/settings.local.json` (personal; the
  installer adds the file to this clone's `.git/info/exclude`, writes no backup of it and refuses to register
  into a copy git tracks). Codex and Antigravity use one stable dispatcher registered in their user-wide hooks
  files. The detector script is committed and inert, so no commit can turn external calls on for a teammate,
  and `--upgrade` never enables it by itself.
- **Only installer-owned code runs from the global hooks.** The dispatcher starts the shipped engine
  (`~/.local/share/skill-improver/lib/<version>/`, or the plugin's own copy) with `python3 -I -B`; the
  repository supplies data (queue, archive, and the manifest's data contract and layout) and never code, so a
  drain that rewrites its hooks or scripts, or a clone with other files, changes nothing. Edits to
  `.claude/hooks` apply to the project's own Claude Code registrations only. A pre-1.6 loop, or a manifest this
  engine does not know, gets one upgrade notice per session. `--status` prints which engine runs.
- **Providers:** OpenRouter, TypeSafe, OpenAI (`gpt-6-luna`) and Gemini (`gemini-decision-1`). Each is
  asked one yes/no question and the detector reads the probability that the answer is yes, never a
  confidence. Only `jev-1.13` has a calibrated threshold (0.6); every other model starts at 0.6 marked
  uncalibrated. An OpenRouter loop keeps its `systemone` endpoint and `jev-1.13` until a model is chosen;
  other OpenRouter models use the decisions endpoint with data collection denied.
- **Credential, never in config:** `OPENROUTER_API_KEY`, `TYPESAFE_API_KEY`, `OPENAI_API_KEY` or
  `GEMINI_API_KEY` (then `GOOGLE_API_KEY`), from the process
  environment (shell profile, or an `env` block in a Claude Code settings file) or a project `.env`
  (git-ignore it; the installer warns if it isn't). The installer reports whether the key was found
  and makes one connectivity call; a missing or bad key never fails the install.
- **What it sends:** bounded, redacted event snippets, never the transcript or file contents: at
  most the last 8 events, truncated, secret-shaped values redacted, paths relative. Redaction is
  best-effort regex, not DLP. This is an external inference call. The assistant's last reply is
  sent only with `include_reply: true` in the detector config (default off), cut to 240 characters with
  code replaced by `[code]`. State lives under `$XDG_STATE_HOME/lessons-loop/<repo key>/`, shared by
  every worktree of the repository, not in the repo.
- **Failure:** the hook always exits 0. No key, timeouts, 429s, malformed replies: silent no-op
  (three transient failures in a row pause calls for 30 minutes). A key that is present but out of
  credit or rejected pauses detection for the session and warns once per session with the
  fix and how to turn it off. Off never warns.
- **Volume control:** one nudge per distinct problem, 10 minutes apart, 3 per session and 30 paid calls
  per project, both over a rolling 24 hours. `WORTHY_MIN` and the other constants sit at the top of the hook; they were set on a
  synthetic replay, so recalibrate against your own sessions.

### Measuring whether Claude acts on a nudge

Off by default. Set `SKILL_IMPROVER_JEV_EVAL` to a file (absolute, outside the repo, or relative to
the project and git-ignored) before starting Claude Code and the hook appends one JSON line per Jev
call, nudge and queue write: counts, scores and the `###` title of a written entry — never a
prompt, command, error text or key. It changes nothing the session or the state files can observe.

```bash
python3 <skill-dir>/scripts/jev_eval.py "$SKILL_IMPROVER_JEV_EVAL" --queue docs/lessons.md
```

reports calls, positives, nudges, nudges **followed** (an entry written to the queue after the
nudge, same session) vs **ignored**, entries Claude wrote on its own, and whether the followed
entries are still queued or drained. A skill invocation that ends in "routine, no entry" counts as
ignored. Native receipts match pending entries by queue ID and native decisions record those
IDs and their dispositions. Older evaluation records match titles. Imported Markdown decisions
lack the queue-to-decision link.

`tests/dogfood_nudge.py` measures the same thing with real `claude -p` sessions and a fixed nudge,
without Jev. Measured at v1.3.1 (sonnet, 3-9 runs per cell; indicative, not statistical): with the
user saying the mistake is a repeat, no nudge → `lessons` used 2/6; v1.3.0's imperative wording →
9/10; the factual wording → 9/9; a routine typo → 0/3 under both; a plain fix request with no
mistake in sight → 0/6 under all three. The nudge lifts capture on a real lesson without making
Claude capture non-lessons. The wording was changed because Claude Code's hook documentation says
text framed as a system command can trip prompt-injection defences; the data did not show the old
wording failing. Not measured: the PostToolUseFailure path end to end.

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

This is the step that is easiest to skip and most expensive to skip.

**The two skills must be called from checkpoints that already fire, never left as things to
remember — that is the failure the whole design exists to prevent.** The installer prints the
candidates it found: instructions files, docs indexes, and any existing definition-of-done or
checklist wording.

1. Find the project's **"definition of done"** and add the requirement that the queue is current
   before work closes. A task is not finished while a lesson from it is uncaptured.
2. Find its **"decision is settled"** moment (a phase close, a release, a PR merge) and add the
   drain there.
3. **Amend an existing checkpoint; do not invent a second ceremony beside one that already
   exists.** In a project with no checkpoints at all, create exactly one: a line in CLAUDE.md's
   contribution section.
4. **Register the two documents wherever the project indexes its docs**, so they are discoverable
   by someone who never read this.

## The edge vocabulary is closed

Six edges, spelled exactly: `refines`, `supersedes`, `moves`, `recurs`, `reverses`, `caused-by`.

Distinguishing `moves` / `recurs` / `reverses` is the crux — collapsing them into "we changed our
mind" is what makes oscillation undetectable. The archive template documents each one and why it
earns its own name; do not edit that table down.

Two rules that appear to contradict each other are almost always **one conditional rule whose
condition nobody wrote down.** Find the condition and record one `refines`/`supersedes` row naming
it. Never resolve a contradiction by picking a winner.

## The routing ladder

Ordered by the cost of being forgotten. **Reach for the top and only fall through when the moment
genuinely cannot be detected.**

hook → test/CI check → an existing skill → CLAUDE.md → a reference document → decline.

- A test/CI check must be **added to the canonical CI task in the same commit** — a check not in
  the gate never runs. Prefer a ratchet with its waiver constant pinned empty, so a waiver is a
  visible act in a diff.
- **Amend a skill rather than create one.** A new skill nobody invokes is worse than another
  sentence in one that is already invoked.
- **CLAUDE.md is the most expensive destination, not the default.** Every line competes for
  attention with every other line.
- **Decline is a real outcome** and the recorded reason is the whole value — it stops the same
  proposal arriving next cycle.

If a drain finishes and the only things that changed are markdown files, the weak version got
built.

## Adaptation

- **Non-Python projects** — the checker can be any language; only the three findings matter. The
  bundled one has no dependencies and reads one file, so there is rarely a reason to rewrite it.
- **No hook mechanism** — inject via whatever file is loaded unconditionally at session start, and
  say plainly in the report that this is a weaker substitute that will decay.
- **Monorepos** — teams can share an archive across queues. Use `publish` and
  `correct --record` for all archive changes so they share the archive lock.
  A stale candidate must be refreshed against the current prefix.
- **An existing retro process** — wire into it rather than replacing it. The queue is the artefact
  that matters; the ceremony around it can be whatever already exists.

## Acceptance — do not report success without these

- [ ] A fresh session, with nothing said by the user, begins with the archive's rules in context.
- [ ] A seeded oscillation and a 2× recurrence both make the checker exit non-zero and print the
      full chain. **Shown, not asserted.**
- [ ] The SessionStart hook does not report the archive's own format example as data.
- [ ] Publication removes only the drained entries. A capture that arrives during the drain stays pending.
- [ ] Both skills' descriptions trigger on the symptoms that call for them.
- [ ] A configured native archive that is missing or malformed produces a repair diagnostic.
      A missing optional legacy ledger leaves the legacy checker clean.
- [ ] A verification-mode check records an outcome, and reports and exports exclude it
      from work totals.

The bundled `tests/test_lessons_loop.py` exercises the installed commands and hook.
The installer runs it as part of verification.
