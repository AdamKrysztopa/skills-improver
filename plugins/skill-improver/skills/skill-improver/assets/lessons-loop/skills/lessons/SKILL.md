---
name: lessons
description: >-
  Use the moment a mistake is caught, while the mechanism is still known — a
  documented check turns out to be prose rather than code, a claim made from
  intuition is falsified by a measurement, a recommendation contradicts text
  already settled in the repo, a defect is found by running the software rather
  than by its tests, a bug survives more than one fix attempt, a check passed
  something it should have caught, or something only worked after a non-obvious
  discovery, or when a "Possible lesson" nudge appears. Capture only — it does not implement
  the fix.
---

# Capture a lesson

Write one entry into the queue, now, and stop.

**Announce:** "Using `lessons` to capture this before it's lost."

## Capture it yourself

When you have confirmed a lesson in ordinary work, capture it yourself, now. Do not wait to be
asked and do not wait for a nudge: the detector only helps, and it can be off, out of budget or
unable to see the moment. Keep the receipt the command prints (`LESSONS_CAPTURE_V1 q-… "title"`)
and quote it in your report, so the lead can see the lesson reached the queue.

## Why now and not later

Writing lessons at the end of a session loses them. By then the bug is fixed, the diff looks
clean, and the only trace is a correction nobody can reconstruct into a rule. The lesson has to
be written **when it is paid for** — at the moment of the mistake, while the mechanism is still
known.

## Write the entry

Check `archive_format` in `.claude/lessons-loop.json`. For `native`, prepare a JSON
file with a short `title`, a Markdown `body` containing the three bullets below,
and a UTC `observed_at` if you know it. Use `null` or omit it when unknown.

```sh
python3 "scripts/lessons_graph.py" capture --entry FILE.json
```

A successful run prints a receipt. The command assigns the queue ID and capture time.

Two optional flags make a capture safe to repeat and let the loop measure itself:

- `--op-id ID` fixes the queue ID from your own operation ID. Running the same command again, even
  after the entry was drained into the archive, prints the same receipt and adds nothing; the same
  ID with different text is an error. Without it, a capture whose title and body equal an entry that
  is still pending also returns that entry's receipt instead of adding a copy.
- `--nudge-id ID` names the nudge that prompted the capture, if its text carried an ID. Without it
  the capture is counted as unattributed, which is fine.

For `legacy` or an absent format file, append the Markdown entry to `## Open` in
`docs/lessons.md`.

```markdown
### <short title>

- **What happened:** <the specific fact, with `path:line` or a quotation — and *how it was
  caught*, which is frequently the real finding>
- **Generalises to:** <one sentence, stated as a rule someone could follow>
- **Candidate home:** <a suggestion, explicitly not a decision>
```

In legacy mode the drain assigns the display ID.

### `Generalises to` is the filter

It must read as a rule someone could follow, in one sentence. If you cannot write it that way,
what you have is an anecdote, and it does not belong in the queue.

> ❌ "The renderer broke on the long title."
> ✅ "Any text that is laid out rather than measured needs a width assertion, because the failure
> is silent until a real string is long enough."

### `Candidate home` is a suggestion, not a decision

You are writing this entry alone, without seeing the next four. The routing decision belongs to
the drain, where several entries are read together and usually collapse into one rule that routes
differently from any of its members. Suggest, then let go.

### `How it was caught` is often the real finding

"Found by running it" and "found by a test" are different lessons about the same defect. The
second is a bug; the first is a gap in the gate.

## Working under a lead: the `Lessons` handoff

A subagent, or a session in a separate worktree that a lead will integrate, does not write into
the lead's queue. End your final report with a `## Lessons` section:

- One item per lesson: the evidence (what happened and how it was caught, with `path:line` or a
  quotation), the rule in one sentence (`Generalises to`), a candidate home, and an op-id you make
  up (any fresh string, such as a UUID). Add the nudge ID when a nudge prompted it.
- Or the line `Lessons: none` when there is nothing. Say it; silence cannot be told from forgetting.

The lead checks each item against its evidence, merges duplicates, and captures each distinct
lesson once, in the integration checkout, with `capture --entry FILE.json --op-id <the op-id>`
(plus `--nudge-id` when given). A repeated handoff then adds nothing, because the same op-id returns
the same receipt. The lead keeps the receipts and reports them.

## What is not a lesson

- A typo.
- A one-off misreading with no general shape.
- A decision that was correctly argued and went the other way.

A queue padded with those is a queue nobody drains. If it does not generalise past the file it
happened in, fix the file and move on.

A "Possible lesson" nudge (from the optional Jev detector) only says a moment may qualify. Apply the
same filter: if `Generalises to` cannot be written as a rule, ignore the nudge.

## Stop here

**This skill writes and stops. It does not apply the lesson.**

Implementing a lesson in isolation, before the rest of the drain's entries exist to be grouped
with it, is the single most reliable way to land it in the wrong artefact — where it will look
applied and will not be. Draining is `implement-ll`'s job, at a checkpoint.

If the fix to the *instance* is urgent, fix the instance. That is a work item, not the lesson;
the lesson is the generalisation, and it still goes in the queue.
