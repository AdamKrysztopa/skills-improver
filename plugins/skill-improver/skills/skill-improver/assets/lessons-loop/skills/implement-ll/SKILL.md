---
name: implement-ll
description: >-
  Use at a checkpoint where work is being settled — a phase or work item is
  closing, a release is being cut, the lessons queue has entries waiting, or
  someone asks to clear, drain, fold in or act on the accumulated lessons. Also
  use when a rule that already exists in the archive turned out not to prevent a
  defect, and when a queue entry has been sitting through a previous checkpoint.
---

# Drain the lessons queue

Route every entry in the drain snapshot to something that binds and archive its edges.

**Announce:** "Using `implement-ll` to drain `<n>` open lessons."

Check `archive_format` in `.claude/lessons-loop.json`. Follow the native commands below
when the format is `native`. With `legacy` or an absent format file, use the Markdown
steps in Step 5.

**The question for every entry is not "where should this be written down" but "at what moment
could this have been caught, and what was running at that moment?"**

## Step 1 — Graph check first, before reading the queue

```sh
python3 "scripts/lessons_graph.py"     # exits 1 on a finding
```

Run this *before* routing anything, not after — its two findings change what you should **do**,
not merely what you should write. If the checker exits 2, repair the archive before routing.

**OSCILLATION** (a `reverses` of a `reverses`) is a stop, not an entry. You do not have a lesson;
you have an unsettled decision wearing a lesson's clothes. Take the whole chain to whatever this
project uses for deliberate decisions and settle it — usually by naming the condition under which
both sides are correct. A third rule continues the loop. Reversed entries are never deleted: the
chain is the argument.

**RECURRENCE at 2+** means review the live rule. If this snapshot contains a supporting
incident, link the failure move to that incident. Otherwise report the prior finding and leave
the repair open. Historical incident IDs belong to the drains that already consumed them.

Run `python3 "scripts/lessons_graph.py" render` in native mode and read **the
archive's existing entries for this drain's subject matter**. Use
`--list` with the checker or read the original Markdown in legacy mode. Half of what a queue
proposes has been proposed before, and the archive is the only place that says so.

## Step 2 — Read the whole queue, then group

In native mode take a snapshot before routing.

```sh
umask 077
drain_dir="$(mktemp -d)" || exit 1
drain_dir="$(cd "$drain_dir" && pwd -P)" || exit 1
python3 "scripts/lessons_graph.py" pending > "$drain_dir/pending.json" || exit 1
printf '%s\n' "$drain_dir"
```

Use the printed absolute directory for each subsequent read, write, and publish
command. Keep the snapshot and candidate in that private directory through integration.
Read every entry in the snapshot. Entries from the old queue receive IDs on the first
snapshot and retain unknown observation and capture times. In legacy mode read the
whole `## Open` section of `docs/lessons.md`.

Entries are written one at a time by someone who could not see the next four. Several usually
collapse into one rule — and **the grouped version routes differently from any of its members**,
most often upward: four prose sentences become one hook.

## Step 3 — Route each group

The ladder, ordered by the cost of being forgotten. **Reach for the top and only fall through when
the moment genuinely cannot be detected.**

| Home | Binds because | Use when |
|---|---|---|
| **A hook** | fires whether anyone remembers or not | the moment is mechanically detectable — this is the default, not the exception |
| **A test / CI check** | cannot be skipped, fails loudly | it is a property of the whole tree rather than of one edit |
| **An existing skill** | loaded at the moment that workflow runs | it is judgement at a known moment — **amend, do not create** |
| **CLAUDE.md** | loaded once, at the start | nothing above can hold it — the most expensive destination |
| **A reference document** | looked up deliberately | it is a design fact or a work item wearing a lesson's clothes |
| **Decline** | records that the question was asked and answered | it is not a rule — record the reason |

Notes that decide the hard cases:

- **A test/CI check must be added to the canonical CI task in the same commit.** A check that is
  not in the gate never runs. Prefer a ratchet with its waiver constant pinned empty, so adding a
  waiver is a visible act in a diff.
- **A new skill nobody invokes is worse than another sentence in one that is already invoked.**
  Amend an existing skill unless there is genuinely no owner for the moment.
- **CLAUDE.md is not the default.** Every line there competes for attention with every other line;
  a CLAUDE.md that grows every cycle is one that stops being read.
- **Decline is a real outcome and must stay available.** The recorded reason is the whole value —
  it is what stops the same proposal arriving next cycle.

If you finish a drain and the only things that changed are markdown files, you built the weak
version.

## Two traps

**A rule in the wrong place looks applied and is not.** It will recur, and it will look like it
was handled. When torn between a hook and a sentence, take the hook.

**Do not implement a finding as a rule.** Some entries carry a concrete defect *and* a
generalisation. The defect becomes a work item; only the generalisation becomes a rule. Fixing the
instance and closing the lesson leaves the class open.

Also: **check for contradictions you are creating.** An edit that contradicts a sentence already in
the target file leaves the file arguing with itself, and the older sentence usually wins because it
reads as settled. Search the target for the belief you are overturning and fix it in the same pass.

## Step 4 — Apply, then verify each change binds

For a participating check, choose its stable rule key before implementation. Add the
installed scripts directory to its Python import path and call
`lessons_catch.record(rule_key, outcome, source)` once per eligible result. Use
`blocked`, `warned`, or `clear` and the check's source kind. Keep the safeguard's result
independent of logging. On an opted-in host, run the deliberate failure with
`LESSONS_LOOP_VERIFY=1` and confirm that the recorded event has verification mode.

Apply and verify each change.

- **A new assertion or check: make it fail on purpose, once.** An assertion that has never fired is
  indistinguishable from one that checks nothing. Fire it, read the message, then restore.
- **A hook: trigger it and read what it prints.** A hook is code, and a green test suite is not a
  working binary.
- **A changed default:** run something that previously showed the old behaviour.
- **Prose:** re-read it at the point of use and confirm it says the thing where it is needed.

Run **the project's full gate, in the foreground**, before archiving. Set
`LESSONS_LOOP_VERIFY=1` for deliberate failures and fixture runs so instrumented
checks record these outcomes as verification.

## Step 5 — Publish the drain

### Native mode

Build `"$drain_dir/drain.json"` with `schema_version: 1`, the snapshot's `preconditions`, the
selected `incidents`, and the ordered `decisions`. Set `model` to an object with
`name` and `source` when known, or `null`.

- Copy each selected incident from the snapshot and add an `assessment` with
  `status` and `targets`. Use `matched` with the stable keys of prior rules that
  would have caught the incident, `none_found` with an empty list after checking,
  or `unknown` with an empty list when the evidence is insufficient.
- For each decision, supply a stable `rule_key` such as a UUID, and assign each
  selected incident to exactly one decision using `queue_ids`. Give the check
  the same rule key if it needs to refer to the decision before publication.
  Include `implementation_revision` when known, otherwise use `null`.
- For `disposition: "applied"`, supply the `rule`, a `reason` or `null`, and
  `homes` with one `{ "path": "...", "kind": "..." }` object per artefact.
  Kinds are `hook`, `test`, `ci`, `code`, `skill`, `instruction` and
  `reference`. For `disposition: "declined"`, give a `reason`, `rule: null`
  and `homes: []`.
- Supply an `edges` list, empty if there are no links. Each edge has a `kind`
  from the vocabulary below and a `target` stable rule key. For each matching
  assessment, record the same incident–target pair via the decision's `recurs`
  edge and its supporting `queue_ids`. A failure-driven `moves` needs
  `reason: "failure"` and a `recurs` edge to the same target. A proactive
  relocation uses `reason: "refactor"` and a short `rationale`.
- Include `related_queue_ids` if the analysis identified related open entries
  that remain pending. A capture after the snapshot remains available for the
  next drain.

Before publishing a `reverses` edge, inspect its target. If the target already reverses a rule,
take the chain to the project's decision process before publishing.

```sh
drain_dir='/absolute/directory/printed/in/step/2'
python3 "scripts/lessons_graph.py" publish --drain "$drain_dir/drain.json"
```

Publish assigns display IDs and publication metadata, appends the drain, and
removes its consumed entries. If interrupted, retry with the same candidate.
If the retry reports an edited residual entry, review it and capture any follow-up
under a fresh ID before removing the residual stanza.
If the archive prefix or a selected entry changed, refresh with `pending`,
revalidate the decisions against the updated state, and replay with the same
stable keys. Keep the candidate and original queue stanzas until integration.
If an unmerged drain collides with the updated base, start from that base's exact
archive bytes. Restore any unconsumed stanzas removed during local publication,
including their original metadata, while there are no other queue writers. Run
`pending` again, revalidate the candidate and publish with the same stable keys.

Edges are a closed vocabulary: `refines`, `supersedes`, `moves`, `recurs`, `reverses`, `caused-by`.
Two rules that appear to contradict each other are almost always one conditional rule whose
condition nobody wrote down — find the condition and record one `refines`/`supersedes` row naming
it, not a flip.

### Legacy mode

Move **every** entry from the queue to `docs/LESSONS-ARCHIVE.md`, newest drain section first:

```markdown
## <today> — drain <N>

| id | rule | home | commit | edges |
|------|------|------|--------|-------|
| L<N>.1 | <one sentence, imperative, readable cold by someone who was not there> | `<path>` | <sha> | moves L2.2 |
```

The rule sentence is what gets injected into every future session — it is the entire memory of the
loop. If it needs the original queue entry to make sense, it is not finished.



Then: `docs/lessons.md` ends **empty**. Declined entries are archived with their reason, not left
behind. **Nothing is carried across two drains** — an entry that survives one is an entry nobody
intends to implement.

## Step 6 — Check and report

After publication in either mode, run `python3 "scripts/lessons_graph.py" check`.
Include any findings in the drain report. Name the lesson IDs and their outcomes
in the drain commit.

In native mode the drain is not closed until this command exits 0:

```sh
python3 "scripts/lessons_graph.py" verify-drain --snapshot "$drain_dir/drain.json"
```

It reads the queue IDs the drain was built from (the candidate, or a `pending` snapshot when every
entry was drained, or a list with `--ids FILE`) and checks that each one is in the archive and none
is left in the physical queue. Entries captured after the snapshot must still be pending; it counts
them. Exit 1 means the drain is not closed: fix what it names and publish again with the same
candidate. Exit 2 is an error in the files or the archive. Paste its output into the drain report,
and do not commit the drain or call it done before it exits 0.

One table of what landed where. Then say plainly what was escalated and which home failed it, what
was declined and why, and any oscillation surfaced as a decision to settle rather than a rule that
was written.

For native drains, the per-incident assessments already record the answer.
For legacy drains, put the answer to this question in the drain section.

> **Which of this cycle's defects would a rule already in the archive have caught?**

- *"One, and it was in the queue"* → drain more often.
- *"One, and it was applied"* → record the supporting recurrence and move the rule when the
  evidence supports a change of home.
- *"None"* → say so. That is the healthy answer and it is worth being able to see over time.

## When not to use this

- **The queue is empty** — say so and stop. Do not invent lessons to justify a run.
- **Mid-task.** This edits shared config and hooks, and can change behaviour under work in flight.
  Capture during, drain at a checkpoint.
