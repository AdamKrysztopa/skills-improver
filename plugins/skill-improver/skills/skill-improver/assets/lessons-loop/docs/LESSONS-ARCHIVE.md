# Lessons — archive

Check `archive_format` in `.claude/lessons-loop.json`. In native mode, use
`python3 "scripts/lessons_graph.py" publish --drain FILE.json` to write the archive
and `python3 "scripts/lessons_graph.py" render` to read it. The table instructions
below apply to legacy mode.


Where drained queue entries land. **One dated section per drain, newest first.** One row per entry.

This file is the entire memory of the loop: a SessionStart hook injects every applied rule below
into every session, so nobody has to open it. That has a consequence for how you write:

> The one-sentence rule must be readable **cold, months later, by someone who was not there.**
> If it needs the original queue entry to make sense, it is not finished.

Nothing here is ever deleted. Reversed entries especially — the chain is the argument.

## Row format

Each drain is a `## YYYY-MM-DD` section containing one table. Rows are parsed by
`scripts/lessons_graph.py` and by the SessionStart hook, so keep the five columns exact:

```markdown
## 2026-01-31 — drain 4

| id | rule | home | commit | edges |
|------|------|------|--------|-------|
| L4.1 | Every check named in prose must have a mechanical counterpart or be deleted. | `.claude/hooks/check_docs.py` | a1b2c3d | moves L2.2 |
| L4.2 | declined: proposed a naming convention nobody could state a failure for. | — | a1b2c3d | — |
```

- **id** — `L<drain>.<n>`, assigned at drain time.
- **rule** — one sentence, imperative, readable cold. `declined: <reason>` for a declined entry.
- **home** — the exact artefact path it landed in, or `—`.
- **commit** — the commit that carried it.
- **edges** — comma-separated `<edge> <id>` pairs, or `—`.

## Edge vocabulary

Closed. Six edges, spelled exactly.

| edge | means | why it is its own edge |
|---|---|---|
| `refines` | narrows or widens a rule without contradicting it | healthy — the rule was right and imprecise |
| `supersedes` | replaces a rule with a better one, same intent | healthy — the old rule stops being live |
| `moves` | same rule, relocated (usually prose → hook) | the expected repair: a rule that was applied and did not bite was in the wrong artefact, not wrong |
| `recurs` | same defect re-learned, after a rule for it existed | a finding about the rule, not a new rule |
| `reverses` | undoes a rule that fired on correct work | legitimate once; twice in a chain is oscillation |
| `caused-by` | this defect exists because of an earlier rule | rarest and most valuable — a rule that bought a problem |

Distinguishing `moves` / `recurs` / `reverses` is the crux. Collapsing them into "we changed our
mind" is what makes oscillation undetectable.

**Two rules that appear to contradict each other are almost always one conditional rule whose
condition nobody wrote down.** Find the condition and record one `supersedes` or `refines` row
naming it. Do not record a flip.

## The oscillation rule

**A `reverses` edge pointing at an entry that itself carries a `reverses` edge is a stop, not an
entry.** What is being held is an unsettled decision wearing a lesson's clothes. It goes to
whatever this project uses for deliberate decisions — a design doc, an ADR, a grilling session —
with the whole chain as its evidence. Answering an oscillation with a third rule continues it.

`scripts/lessons_graph.py` detects this and exits non-zero.

---

## Applied

<!-- Newest drain first. Append a new `## YYYY-MM-DD — drain N` section above the previous one. -->

_No drains yet._

## Native JSONL archive (schema 1)

The JSONL archive has the same basename as this file with the extension `.jsonl`.
The active format is set by `archive_format` in `.claude/lessons-loop.json`.
Fresh installs and compatible upgrades activate `native`. The upgrader validates
the native baseline against the current Markdown archive before activating it.
An upgrade preserves the original Markdown archive and queue. Check the installed
format before choosing the capture and drain commands.

Run these commands from the project root to inspect a staged or native archive.

```sh
LESSONS_ARCHIVE="docs/LESSONS-ARCHIVE.jsonl" python3 "scripts/lessons_graph.py" check
LESSONS_ARCHIVE="docs/LESSONS-ARCHIVE.jsonl" python3 "scripts/lessons_graph.py" render
```

`render --rule ID_OR_PREFIX` shows one native or migrated decision. Use a display ID or
stable rule key. Prefixes must identify exactly one decision. Rendered Markdown is a view
of the ledger with corrections applied.

### Native drain

The archive is UTF-8. Each line contains a complete JSON object and ends with a newline.
Records append in publication order. An empty native archive is a zero-byte file. Every
record has `schema_version: 1` and a `type` of `drain` or `correction`. Duplicate JSON keys
and unknown fields are invalid.

A native drain has these fields in addition to the record header.

| Field | Meaning |
|---|---|
| `provenance` | `native`. |
| `drain_id` | Stable ID with 64 lowercase hexadecimal characters. The publisher derives it from the candidate before assigning publication fields. |
| `drain_seq` | Consecutive positive number assigned on publication. Starts at 1 for an empty archive. With migrated history, start above the largest legacy display prefix so prior IDs stay unique. |
| `drained_at` | Publication timestamp in UTC. Use `YYYY-MM-DDTHH:MM:SSZ` or the explicit offset `+00:00`. Up to six fractional digits are supported. |
| `workflow_version` | Version of the workflow that published the drain. |
| `model` | An object with `name` and `source`, or `null` when unknown. |
| `incidents` | The consumed queue entries and their assessments. |
| `decisions` | One or more ordered decisions. |
| `related_queue_ids` | Optional list of related entries still pending at publication. |

Each decision has an `id` of the form `L<drain_seq>.<ordinal>` and a stable `rule_key`.
The ordinal starts at 1. Keys for rules and queue entries are up to 128 ASCII letters,
digits, dots, underscores or hyphens, beginning with a letter or digit. The `legacy-`
prefix is reserved for imported rule keys. Native keys use a different form from display IDs.

- Set `disposition` to `applied` with a `rule` and at least one entry in `homes`.
  `reason` may be `null`. Set `disposition` to `declined` with a `reason`, `rule: null`
  and `homes: []`.
- Each home has a `path` and a `kind` from `hook`, `test`, `ci`, `code`, `skill`,
  `instruction` or `reference`. List every artefact carrying part of the rule. For
  example, a test and an instruction file each get a home. Path-based suggestions in
  the checker are informational. SessionStart still checks whether a safeguard runs.
- Record a known `implementation_revision` or use `null`. Publication time records
  when the archive changed. Activation time can vary across checkouts.
- List the entries assigned to the decision in `queue_ids`. Each incident belongs to
  one decision in one drain. List typed `edges` using stable rule keys as targets.

An incident has a `queue_id`, a `title`, a UTC `captured_at` and an `observed_at`
timestamp or `null`. An entry adopted from the legacy queue has `null` for both
timestamps. An incident can carry its Markdown `body`. Its `assessment` has a `status`
of `matched`, `none_found` or `unknown`, and a `targets` list of rule keys. A match needs
at least one target. The two other statuses have empty target lists.

Each edge has a `kind` from the edge vocabulary above and a `target`. An earlier
decision in the same drain is a valid structural target. A `recurs` edge targets an
applied version from an earlier drain and carries the supporting `queue_ids` from
its own decision. Every assessed incident–target pair must match a pair on a `recurs`
edge and vice versa. The rendered `would_have_caught` list comes from those matches.

A `moves` edge has a `reason` of `failure` or `refactor`. For `failure`, the same
decision must record a recurrence to the same target. For `refactor`, add a
`rationale` describing the proactive change. `moves`, `supersedes` and `reverses`
retire the target in the live projection. `refines` leaves the target live.

### Corrections and history checks

Write the `correction` JSON record to a private file and run
`python3 "scripts/lessons_graph.py" correct --record FILE.json`. Publication and
correction use the same archive lock. Give the record a unique `correction_id` (64 lowercase hexadecimal
characters), an earlier `target_drain_id`, UTC `corrected_at`, a `reason` and a nonempty
`changes` list. Each change has a `type`, a `target` and a nonempty `set` object.

| Change type | Target | Fields it can set |
|---|---|---|
| `decision` | Rule key | `rule`, `reason`, `homes`, `implementation_revision`, `edges` |
| `incident` | Queue ID | `observed_at`, `assessment`, `title`, `body` |
| `drain` | Drain ID | `model` |

Changes in one correction are validated together at the corrected drain's original
position. For example, changing a recurrence edge may require an assessment change
in the same correction. The original records stay byte-for-byte intact. Identity,
publication order and consumption are fixed.

Run `python3 scripts/lessons_graph.py check --base REF` against a trusted Git commit.
The archive at that commit must be an exact byte prefix of the current native archive.
If the archive was absent from the trusted commit, the prefix is empty. Without a base
ref, the check reports that Git history was unchecked.

Native checks return **0** for valid data with no actionable findings, **1** for an
oscillation or two distinct recorded incidents against a live rule version, and **2**
for invalid or missing native data or a failed base check. `check --structure-only`
allows graph findings while still rejecting invalid data and failed base checks.
Markdown checks keep their existing behavior.

### Migrated drains

A migrated record has `provenance: "migrated"`, empty `incidents` and `null`
native publication metadata. Its `source` holds the original date, heading, line
number and the SHA-256 of the entire legacy file. Decision IDs, row order and dated
section order remain visible in the rendered archive. Each migrated decision
carries its source line and original edge text in `legacy`. Uncertain home kinds
are `null`. Historical recurrences are counted as distinct migrated decisions,
separately from captured native incidents.

The upgrader imports the shipped five-column table layout. It reports recognizable
legacy edge problems while preserving the original Markdown bytes. Duplicate IDs,
unaccounted rows, unsupported layouts and customized readers or writers hold the
migration in legacy mode. If an existing staged baseline differs from the current
Markdown archive, the upgrader reports the difference and preserves both files.


### Capture, publication, and replay

`capture --entry FILE.json` accepts a JSON object with `title`, `body` and optional
`observed_at`. Use `--entry -` to send JSON on stdin. The successful receipt contains
the queue ID and JSON-encoded title.

`pending` emits JSON with `schema_version`, `incidents` and `preconditions`.
The preconditions give the next `drain_seq`, the SHA-256 `archive_sha256` of the
current byte prefix, and `queue_digests` keyed by queue ID. Each queue digest covers
the entry text up to its separating line breaks. The snapshot adopts older entries
under the lock before returning them.

For `publish --drain FILE.json`, use the candidate fields in the installed
`implement-ll` skill. Its drain ID is the SHA-256 of the UTF-8 candidate with
`preconditions` omitted, object keys sorted, compact JSON separators, Unicode
characters preserved and a final line feed. Publication assigns the display
IDs, sequence, timestamp and workflow version. If an interruption occurs after
the append, retrying the same candidate removes remaining consumed entries whose
content matches the original publication. An edited residual entry stays in
Markdown for review. Pending reads exclude already consumed IDs.

Keep the candidate and the original selected queue stanzas locally until an
unmerged drain is integrated. If sequences collide, run `check --base REF` against
the integration base and recover the unmerged drain as follows.

1. Work from the updated base archive. Keep its exact bytes and set aside the
   conflicting local suffix.
2. Recover any selected entries that are still pending. If local publication
   removed a stanza, restore its saved Markdown and metadata while the queue
   has no other writer. Entries already consumed on the base require a new
   routing decision for the remaining work.
3. Run `pending` again and replace the candidate's preconditions. Revalidate
   the incident data, assessments and targets. Preserve the stable rule keys
   and queue IDs for the replayed work.
4. Run `publish` and check against the same base again. A new display sequence
   is assigned on the updated prefix.
