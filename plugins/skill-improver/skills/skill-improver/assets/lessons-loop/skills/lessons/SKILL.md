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

Write one queue entry as soon as you confirm the lesson, then stop.

**Announce:** "Using `lessons` to capture this before it's lost."

## When to capture

Capture confirmed lessons during ordinary work without waiting for a request or a nudge.
The detector can be off, exhaust its budget or miss the event. Keep the receipt
(`LESSONS_CAPTURE_V1 q-… "title"`) and quote it in your report so the lead can verify the capture.

Record what caused the mistake while you can still explain it. By the end of the session,
the fix and a clean diff can leave too little evidence to reconstruct the rule.

## Write the entry

Check `archive_format` in `.claude/lessons-loop.json`. For `native`, prepare a JSON
file with a short `title`, a Markdown `body` containing the three bullets below,
and a UTC `observed_at` if you know it. Use `null` or omit it when unknown.

```sh
python3 "scripts/lessons_graph.py" capture --entry FILE.json
```

The command assigns a queue ID and capture time and prints a receipt on success.
It accepts two optional flags.

- `--op-id ID` derives the queue ID from your operation ID. Repeating the command returns the
  same receipt without adding an entry, even after a drain. Reusing the ID with different text
  is an error. Without this flag, a title and body that match a pending entry return its receipt.
- `--nudge-id ID` links the capture to the nudge that prompted it. Supply the ID if the nudge
  includes one. Without it, the capture counts as unattributed.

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

### `Generalises to`

State the rule in one sentence someone could follow. If you cannot, leave the anecdote out
of the queue.

> ❌ "The renderer broke on the long title."
> ✅ "Any text that is laid out rather than measured needs a width assertion, because the failure
> is silent until a real string is long enough."

### `Candidate home`

Suggest a home at capture time. You cannot see the next four entries yet. During a drain,
several entries usually combine into one rule that belongs somewhere different from any
individual suggestion.

### `How it was caught`

A failing test identifies a bug. Finding the same defect by running the software also
reveals a gap in the checks.

## The `Lessons` handoff

If you are a subagent or work in a separate worktree that a lead will integrate, leave the
lead's queue untouched. End your final report with a `## Lessons` section.

- For each lesson, explain what happened and how you caught it. Include a `path:line` or a
  quotation, a one-sentence rule (`Generalises to`), a candidate home and a fresh op-id such
  as a UUID. Include the nudge ID if a nudge prompted the lesson.
- If there are no lessons, write `Lessons: none` so the lead knows you checked.

The lead verifies the evidence, merges duplicates and captures each distinct lesson once in
the integration checkout with `capture --entry FILE.json --op-id <the op-id>` (plus `--nudge-id`
when supplied). A repeated handoff returns the same receipt for the same op-id. The lead
keeps and reports the receipts.

## What is not a lesson

Skip typos, one-off misreadings without a broader pattern, and decisions where sound reasoning
led to a different outcome. These entries make the queue harder to drain. If the lesson applies
only to the file where it occurred, fix the file and move on.

Apply the same test to a "Possible lesson" nudge from the optional Jev detector. Ignore the
nudge if you cannot express `Generalises to` as a rule.

## Stop after capture

The capture skill does not apply the lesson. Leave implementation to `implement-ll` at a
checkpoint. Applying a lesson in isolation can put the rule in the wrong artefact, where it
looks resolved but fails to prevent the mistake.

Fix an urgent defect as a separate work item. Capture the general rule in the queue.
