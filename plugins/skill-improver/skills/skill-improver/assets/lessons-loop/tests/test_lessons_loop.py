#!/usr/bin/env python3
"""Prove the lessons loop's machinery actually fires.

A checker only ever run against a clean archive has been verified to print
nothing. So every detector here is shown firing against a fixture that seeds the
defect on purpose, and shown staying quiet against one that does not.

    python3 tests/test_lessons_loop.py

No dependencies. Exits non-zero if any check fails. Importing it runs nothing, so a
project's pytest can collect it: `test_lessons_loop` runs the same checks.

A part listed in PROJECT_OWNED is the project's own version, not the one this
suite was written against, so its checks are skipped and the skip is printed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

# --- installer-templated layout (relative to this file) ---------------------
ROOT_UP = ".."
CHECKER_REL = "scripts/lessons_graph.py"
HOOK_REL = "hooks/session_start_lessons.py"
SKILLS_REL = "skills"
TEMPLATE_ARCHIVE_REL = "docs/LESSONS-ARCHIVE.md"
TEMPLATE_QUEUE_REL = "docs/lessons.md"
# --- installer-templated layout (relative to the project root) --------------
ARCHIVE_IN_PROJECT = "docs/LESSONS-ARCHIVE.md"
QUEUE_IN_PROJECT = "docs/lessons.md"
SCRIPTS_IN_PROJECT = "scripts"
PROJECT_OWNED = ""
# ---------------------------------------------------------------------------

HERE = Path(__file__).resolve().parent
LOOP = (HERE / ROOT_UP).resolve()
CHECKER = LOOP / CHECKER_REL
HOOK = LOOP / HOOK_REL
ARCHIVE_TEMPLATE = LOOP / TEMPLATE_ARCHIVE_REL
QUEUE_TEMPLATE = LOOP / TEMPLATE_QUEUE_REL
SKILLS = LOOP / SKILLS_REL
HOOK_IN_PROJECT = HOOK_REL
OWNED = set(PROJECT_OWNED.split())

failures: list[str] = []
passed = 0
skipped: list[str] = []


def owned_by_project(part: str, what: str) -> bool:
    if part in OWNED:
        skipped.append(part)
        print(f"\nSKIP {what} — this project keeps its own {part}; the shipped checks do not apply to it")
        return True
    return False


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failures.append(f"{name}: {detail}")
        print(f"  FAIL {name}  {detail}")


def run_checker(archive: Path, queue: Path | None = None, *, args=(), root=None, data=None):
    env = {**os.environ, "LESSONS_ARCHIVE": str(archive)}
    if queue:
        env["LESSONS_QUEUE"] = str(queue)
    return subprocess.run([sys.executable, str(CHECKER), *args], env=env, cwd=root,
                          input=data, capture_output=True, text=True)


def make_project(archive_text: str | None, queue_text: str | None) -> Path:
    """Assemble a throwaway project laid out the way the installer lays one out."""
    root = Path(tempfile.mkdtemp(prefix="lessons-loop-"))

    def place(rel: str, src: Path) -> Path:
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, dest)
        return dest

    place(f"{SCRIPTS_IN_PROJECT}/lessons_graph.py", CHECKER)
    for dependency in ("lessons_archive.py", "lessons_catch.py", "lessons_report.py", "lessons_export.py"):
        place(f"{SCRIPTS_IN_PROJECT}/{dependency}", CHECKER.with_name(dependency))
    place(HOOK_IN_PROJECT, HOOK)
    for rel, text in ((ARCHIVE_IN_PROJECT, archive_text), (QUEUE_IN_PROJECT, queue_text)):
        if text is None:
            continue
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
    return root


def gate(root: Path, *homes: str) -> None:
    """Make each home exist and, where its kind can be shown to run, make it run."""
    commands = []
    for home in homes:
        dest = root / home
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("", encoding="utf-8")
        if home.startswith(".claude/hooks/"):
            commands.append({"type": "command", "command": f'python3 "$CLAUDE_PROJECT_DIR/{home}"'})
        elif home.startswith(".git/hooks/"):
            dest.chmod(0o755)
        elif home == ".pre-commit-config.yaml":
            installed = root / ".git" / "hooks" / "pre-commit"
            installed.parent.mkdir(parents=True, exist_ok=True)
            installed.write_text("", encoding="utf-8")
            installed.chmod(0o755)
    if commands:
        settings = root / ".claude" / "settings.json"
        settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": commands}]}}), encoding="utf-8")


def run_hook(root: Path, *, env=None):
    proc = subprocess.run(
        [sys.executable, str(root / HOOK_IN_PROJECT)],
        env={**os.environ, "CLAUDE_PROJECT_DIR": str(root), **(env or {})},
        capture_output=True, text=True, cwd=str(root),
    )
    context = ""
    if proc.stdout.strip():
        context = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
    return proc, context


ENFORCED_ARCHIVE = """# Lessons — archive

## Applied

## 2026-05-01 — drain 1

| id | rule | home | commit | edges |
|------|------|------|--------|-------|
| L1.1 | Never commit a .env file. | `.claude/hooks/block_env.py` | aaa1111 | — |
| L1.2 | Dates are parsed with the project helper. | `tests/test_dates.py` | aaa1111 | — |
| L1.3 | Explain trade-offs before recommending. | `CLAUDE.md` | aaa1111 | — |
| L1.4 | Hooks guide wording stays current. | `docs/hooks-guide.md` | aaa1111 | — |
"""


# --------------------------------------------------------------------------
def checker_checks() -> None:
    print("\nCHECKER — fires on a seeded defect")

    broken = run_checker(HERE / "fixture-broken.md")
    out = broken.stdout

    check("exits non-zero on a broken archive", broken.returncode == 1,
          f"returncode={broken.returncode}")
    check("reports the oscillation", "OSCILLATION" in out)
    check("prints the full reversal chain",
          "L4.1 reverses L3.2 reverses L1.2" in out,
          f"chain line missing from:\n{out}")
    check("calls the oscillation a stop, not an entry", "stop, not an entry" in out)
    check("reports the recurrence with a count",
          "RECURRENCE" in out and "re-learned 2x" in out)
    check("names both re-learners", "L2.1, L3.1" in out)
    check("prints the MOVE IT verdict", "MOVE IT" in out)
    check("gives the reason for MOVE IT",
          "wrong artefact" in out and "`moves`" in out)
    check("reports the typo edge as dangling",
          "DANGLING" in out and "L9.9" in out)
    check("does not parse the fenced example rows",
          "L0.1" not in out and "L0.2" not in out,
          "the archive's own format example was read as data")

    print("\nCHECKER — quiet on a clean archive")

    clean = run_checker(HERE / "fixture-clean.md")
    check("exits zero on a clean archive", clean.returncode == 0,
          f"returncode={clean.returncode}\n{clean.stdout}")
    check("reports no oscillation or recurrence",
          "OSCILLATION" not in clean.stdout and "RECURRENCE" not in clean.stdout)
    check("counts only the real entries (not the fenced example)",
          "4 entries" in clean.stdout, clean.stdout)

    print("\nCHECKER — the shipped template parses as empty, not as its own example")

    template = run_checker(ARCHIVE_TEMPLATE)
    check("template archive exits zero", template.returncode == 0)
    check("template archive yields no entries",
          "holds no entries" in template.stdout, template.stdout)

    print("\nCHECKER — a deleted archive breaks nothing")

    missing = run_checker(HERE / "does-not-exist.md")
    check("missing archive exits zero", missing.returncode == 0)
    check("missing archive reports cleanly, not as a finding",
          "no archive" in missing.stdout and "OSCILLATION" not in missing.stdout)



def native_decision(seq, ordinal, key, rule, *homes, edges=(), queue_ids=()):
    return {
        "id": f"L{seq}.{ordinal}", "rule_key": key, "disposition": "applied",
        "rule": rule, "reason": None, "homes": [{"kind": k, "path": p} for k, p in homes],
        "implementation_revision": None, "edges": list(edges), "queue_ids": list(queue_ids),
    }


def native_drain(seq, decisions, *incidents):
    return {
        "schema_version": 1, "type": "drain", "provenance": "native",
        "drain_id": f"{seq:064x}", "drain_seq": seq, "drained_at": f"2026-06-{seq:02d}T12:00:00Z",
        "workflow_version": "1.5.0", "model": None, "decisions": decisions,
        "incidents": list(incidents),
    }


def native_incident(queue_id, *targets):
    return {
        "queue_id": queue_id, "captured_at": "2026-06-02T10:00:00Z", "observed_at": None,
        "title": f"Incident {queue_id}", "assessment": {
            "status": "matched" if targets else "none_found", "targets": list(targets),
        },
    }


def write_jsonl(path, *records):
    path.write_text("".join(json.dumps(record) + "\n" for record in signed_records(records)), encoding="utf-8")


def signed_records(records):
    ids = {}
    for record in records:
        if record.get("provenance") == "native":
            fields = ("schema_version", "model", "incidents", "related_queue_ids")
            candidate = {key: record[key] for key in fields if key in record}
            candidate["decisions"] = [{k: v for k, v in d.items() if k != "id"} for d in record["decisions"]]
            canonical = json.dumps(candidate, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
            identifier = hashlib.sha256(canonical.encode()).hexdigest()
            ids[record["drain_id"]] = identifier
            yield {**record, "drain_id": identifier}
        elif record["type"] == "correction":
            target = record["target_drain_id"]
            yield {**record, "target_drain_id": ids.get(target, target)}
        else:
            yield record


def native_checker_checks():
    print("\nCHECKER — native structure and recorded findings")
    first = native_drain(1, [native_decision(1, 1, "prior-rule", "Record the original time.",
                                           ("instruction", "CLAUDE.md"))])
    recurrence = {"kind": "recurs", "target": "prior-rule", "queue_ids": ["incident-a", "incident-b"]}
    second = native_drain(2, [native_decision(2, 1, "time-check", "Validate the timestamp.",
                                            ("test", "tests/test_time.py"), edges=[recurrence],
                                            queue_ids=["incident-a", "incident-b"])],
                          native_incident("incident-a", "prior-rule"),
                          native_incident("incident-b", "prior-rule"))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "archive.jsonl"
        write_jsonl(path, first, second)
        finding = run_checker(path, args=("check",))
        check("two incidents in one decision flag the live prior version",
              finding.returncode == 1 and "L1.1" in finding.stdout and "2 recorded incident" in finding.stdout,
              finding.stdout + finding.stderr)
        structure = run_checker(path, args=("check", "--structure-only"))
        check("structure-only permits actionable findings", structure.returncode == 0,
              structure.stdout + structure.stderr)
        rendered = run_checker(path, args=("render",))
        check("render shows display IDs and derived assessments",
              rendered.returncode == 0 and "L2.1" in rendered.stdout and "would_have_caught" in rendered.stdout
              and "incident-b" in rendered.stdout, rendered.stdout + rendered.stderr)

        repair = native_drain(3, [native_decision(3, 1, "time-repair", "Verify before storing.",
                                                ("hook", ".claude/hooks/time.py"), edges=[
                                                    {"kind": "supersedes", "target": "prior-rule"},
                                                ])])
        write_jsonl(path, first, second, repair)
        retired = run_checker(path, args=("check",))
        check("retiring a version clears its actionable finding",
              retired.returncode == 0 and "RECURRENCE" not in retired.stdout, retired.stdout + retired.stderr)

        second["incidents"].append(native_incident("incident-a", "prior-rule"))
        write_jsonl(path, first, second)
        reused = run_checker(path, args=("check", "--structure-only"))
        check("a queue entry cannot be consumed twice",
              reused.returncode == 2 and "repeated consumption" in reused.stderr, reused.stderr)
        second["incidents"].pop()

        second["incidents"][1]["assessment"]["targets"] = ["time-check"]
        write_jsonl(path, first, second)
        malformed = run_checker(path, args=("check", "--structure-only"))
        check("assessment and recurrence pairs must agree", malformed.returncode == 2,
              malformed.stdout + malformed.stderr)


def native_publish_checks():
    print("\nPUBLISH — capture reaches the archive")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ledger, queue = root / "archive.jsonl", root / "lessons.md"
        ledger.touch()
        queue.write_text("## Open\n", encoding="utf-8")
        capture = run_checker(ledger, queue, args=("capture", "--entry", "-"),
                              data='{"title":"Publish this","body":"A lesson worth recording."}')
        check("capture emits a receipt", capture.returncode == 0 and capture.stdout.startswith("LESSONS_CAPTURE_V1 "),
              capture.stderr)
        if capture.returncode:
            return
        staged = run_checker(ledger, queue, args=("pending",))
        if staged.returncode:
            check("pending returns the new entry", False, staged.stderr)
            return
        snapshot = json.loads(staged.stdout)
        incident, = snapshot["incidents"]
        decision = native_decision(1, 1, "verified-rule", "Record the lesson.",
                                   ("instruction", "CLAUDE.md"), queue_ids=[incident["queue_id"]])
        del decision["id"]
        batch = root / "drain.json"
        batch.write_text(json.dumps({**snapshot, "model": None, "incidents": [
            {**incident, "assessment": {"status": "none_found", "targets": []}},
        ], "decisions": [decision]}), encoding="utf-8")
        publish = run_checker(ledger, queue, args=("publish", "--drain", str(batch)))
        check("publish prints a five-line summary", publish.returncode == 0 and len(publish.stdout.splitlines()) == 5,
              publish.stdout + publish.stderr)
        if publish.returncode:
            return
        record = json.loads(ledger.read_bytes())
        check("publish archives the captured ID and clears the entry",
              record["incidents"][0]["queue_id"] == incident["queue_id"] and "Publish this" not in queue.read_text())


def native_observation_checks():
    print("\nOBSERVATION — personal opt-in, coverage and shareable export")
    root = make_project(None, "## Open\n")
    try:
        with tempfile.TemporaryDirectory() as state:
            path = (root / ARCHIVE_IN_PROJECT).with_suffix(".jsonl")
            path.parent.mkdir(parents=True, exist_ok=True)
            config = root / ".claude/lessons-loop.json"
            config.parent.mkdir(exist_ok=True)
            config.write_text('{"archive_format":"native"}\n', encoding="utf-8")
            rule_key = "private-rule-key-canary"
            rule_text = "private-rule-text-canary"
            payload = native_drain(1, [native_decision(1, 1, rule_key, rule_text, ("test", "tests/check.py"))])
            payload["drained_at"] = "2000-01-01T00:00:00Z"
            write_jsonl(path, payload)
            env = {"XDG_STATE_HOME": state, "LESSONS_ARCHIVE": str(path),
                   "CLAUDE_PROJECT_DIR": str(root), "LESSONS_QUEUE": str(root / QUEUE_IN_PROJECT),
                   "PYTHONPATH": str(root / SCRIPTS_IN_PROJECT), "LESSONS_LOOP_VERIFY": "1"}
            bin_dir = root / SCRIPTS_IN_PROJECT

            def cli(*args, environment=env):
                return subprocess.run([sys.executable, *args], env={**os.environ, **environment},
                                      cwd=root, capture_output=True, text=True)

            proc, ctx = run_hook(root, env=env)
            check("SessionStart stays quiet about an opt-out", proc.returncode == 0 and "Catch logging" not in ctx, ctx)
            opt_in = cli(str(bin_dir / "lessons_catch.py"), "--enable")
            proc, ctx = run_hook(root, env=env)
            check("SessionStart announces an opt-in with a live count and report pointer",
                  opt_in.returncode == 0 and proc.returncode == 0
                  and sum("Catch logging enabled" in line for line in ctx.splitlines()) == 1
                  and "1 live rules" in ctx and f"{shlex.quote(CHECKER_REL)} report" in ctx, opt_in.stderr + ctx)
            recorder = f"from lessons_catch import record; assert record({rule_key!r}, %r, 'test', 'work')"
            verify = cli("-c", recorder % "blocked")
            graph = str(bin_dir / "lessons_graph.py")
            unknown = cli(graph, "report")
            check("verification alone leaves report coverage unknown",
                  verify.returncode == 0 and unknown.returncode == 0 and "Coverage unknown" in unknown.stdout,
                  verify.stderr + unknown.stdout + unknown.stderr)
            work = cli("-c", recorder % "clear", environment={**env, "LESSONS_LOOP_VERIFY": "0"})
            observed = cli(graph, "report")
            check("work evaluations can record zero catches",
                  work.returncode == 0 and observed.returncode == 0 and "0 catches in 1 eligible evaluation" in observed.stdout,
                  work.stderr + observed.stdout + observed.stderr)

            output = root / "export.json"
            share = cli(graph, "export", "--output", str(output), "--include-catches")
            raw = output.read_text(encoding="utf-8") if output.is_file() else ""
            check("export remaps private values and excludes verification",
                  share.returncode == 0 and rule_key not in raw and rule_text not in raw
                  and "tests/check.py" not in raw and '"clear": 1' in raw and '"blocked": 0' in raw, share.stderr)
    finally:
        shutil.rmtree(root)


def native_history_checks():
    if shutil.which("git") is None:
        print("\nSKIP native history check — Git is unavailable")
        return
    print("\nCHECKER — append-only history and corrections")
    first = native_drain(1, [native_decision(1, 1, "old-rule-key", "Original wording.",
                                           ("reference", "docs/rule.md"))])
    correction = {
        "schema_version": 1, "type": "correction", "correction_id": "a" * 64,
        "target_drain_id": first["drain_id"], "corrected_at": "2026-06-02T12:00:00Z",
        "reason": "Correct the wording.", "changes": [
            {"type": "decision", "target": "old-rule-key", "set": {"rule": "Corrected wording."}}
        ],
    }
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "archive.jsonl"

        def git(*args):
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
            subprocess.run(["git", "-C", str(root), *args], env=env, check=True, capture_output=True)

        def compare(ref="HEAD"):
            return run_checker(path, args=("check", "--structure-only", "--base", ref), root=root)

        git("init", "--quiet")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "core.hooksPath=" + os.devnull,
            "commit", "--quiet", "--allow-empty", "-m", "Before the archive")
        write_jsonl(path, first)
        proc = compare()
        check("a trusted base without the archive permits first publication", proc.returncode == 0, proc.stderr)
        git("add", "archive.jsonl")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "-c", "core.hooksPath=" + os.devnull,
            "commit", "--quiet", "-m", "First drain")

        prefix = path.read_bytes()
        write_jsonl(path, first, correction)
        valid = compare()
        check("an appended correction preserves the base prefix", valid.returncode == 0, valid.stderr)
        view = run_checker(path, args=("render",))
        check("render uses the corrected projection and shows the correction reason",
              view.returncode == 0 and "Corrected wording." in view.stdout and "Original wording." not in view.stdout
              and "Correct the wording." in view.stdout, view.stdout + view.stderr)
        filtered = run_checker(path, args=("render", "--rule", "old-rule"))
        check("render resolves an unambiguous stable key prefix",
              filtered.returncode == 0 and "Corrected wording." in filtered.stdout,
              filtered.stdout + filtered.stderr)
        check("an unavailable base is invalid", compare("missing-base").returncode == 2)

        path.write_bytes(b" " + prefix)
        proc = compare()
        check("a historical byte edit fails even when the JSON is unchanged",
              proc.returncode == 2 and "committed prefix" in proc.stderr, proc.stderr)
        path.write_bytes(b"")
        check("deleting the historical suffix fails the base comparison", compare().returncode == 2)
        correction["changes"][0]["set"] = {"queue_ids": ["new-incident"]}
        write_jsonl(path, first, correction)
        proc = compare()
        check("a correction cannot change historical consumption",
              proc.returncode == 2 and "queue_ids" in proc.stderr, proc.stderr)


def native_validation_checks():
    print("\nCHECKER — malformed native data")
    first = native_drain(1, [native_decision(1, 1, "rule-one", "Check the format.",
                                           ("test", "tests/test_format.py"))])
    second = native_drain(2, [
        native_decision(2, 1, "rule-two", "Read the input first.", ("skill", "skills/read/SKILL.md")),
        native_decision(2, 2, "rule-three", "Skip blank lines.", ("code", "scripts/read.py"),
                        edges=[{"kind": "refines", "target": "rule-two"}]),
    ])
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "archive.jsonl"

        def invalid(name, expected):
            proc = run_checker(path, args=("check",))
            check(name, proc.returncode == 2 and expected in proc.stderr, proc.stderr)

        path.write_bytes(b'{"type":"drain","type":"correction"}\n')
        invalid("duplicate JSON keys are rejected", "duplicate JSON key")
        path.write_bytes(b'{"type"\n')
        invalid("malformed JSON is rejected", "line 1")
        write_jsonl(path, first, second)
        check("an earlier row in the same drain is a valid structural target", run_checker(path).returncode == 0)
        second["decisions"][0]["edges"] = [{"kind": "refines", "target": "rule-three"}]
        write_jsonl(path, first, second)
        invalid("forward targets in the same drain are rejected", "forward")
        second["decisions"][0]["edges"] = [{"kind": "move", "target": "rule-one"}]
        write_jsonl(path, first, second)
        invalid("unknown edge labels are rejected", "edge kind")
        second["decisions"][0]["edges"] = [{"kind": "moves", "target": "rule-one", "reason": "failure"}]
        write_jsonl(path, first, second)
        invalid("failure moves require recurrence to the same target", "same-target recurrence")
        second["decisions"][0]["edges"][0].update(reason="refactor", rationale="Move the check next to its parser.")
        write_jsonl(path, first, second)
        check("a refactor move can retire a target without a recurrence", run_checker(path).returncode == 0)
        second["decisions"][0]["rule_key"] = "rule-one"
        write_jsonl(path, first, second)
        invalid("duplicate stable rule keys are rejected", "duplicate decision ID or rule key")
        second["decisions"][0]["rule_key"] = "rule-two"
        second["drain_seq"] = 1
        write_jsonl(path, first, second)
        invalid("a native sequence collision is rejected", "expected drain_seq 2")
        second["drain_seq"] = 2
        second["drained_at"] = "2026-02-31T12:00:00Z"
        write_jsonl(path, first, second)
        invalid("an invalid publication date is rejected", "drained_at")
        path.unlink()
        invalid("a missing native archive is invalid", "archive.jsonl")


def native_hook_checks():
    print("\nSESSIONSTART — native projection and repair")
    root = make_project(ENFORCED_ARCHIVE, "## Open\n\n### Native queue title\n")
    try:
        config = root / ".claude/lessons-loop.json"
        config.parent.mkdir(exist_ok=True)
        config.write_text('{"archive_format":"native"}\n', encoding="utf-8")
        path = (root / ARCHIVE_IN_PROJECT).with_suffix(".jsonl")
        _, ctx = run_hook(root)
        check("a missing configured archive yields repair and queue context",
              "needs repair" in ctx and "Native queue title" in ctx and "Never commit a .env file." not in ctx, ctx)

        first = native_drain(1, [
            native_decision(1, 1, "old", "Old placement that should disappear.", ("instruction", "CLAUDE.md")),
            native_decision(1, 2, "refined", "Keep this rule after refinement.", ("instruction", "CLAUDE.md")),
        ])
        second = native_drain(2, [
            native_decision(2, 1, "new", "New rule with two homes.",
                            ("hook", ".claude/hooks/block_env.py"), ("instruction", "CLAUDE.md"),
                            edges=[{"kind": "moves", "target": "old", "reason": "refactor", "rationale": "Consolidate."}]),
            native_decision(2, 2, "other", "Apply the added constraint.", ("hook", ".claude/hooks/not_registered.py"),
                            edges=[{"kind": "refines", "target": "refined"}]),
        ])
        gate(root, ".claude/hooks/block_env.py")
        write_jsonl(path, first, second)
        proc, ctx = run_hook(root)
        check("native projection retires moves and keeps refinements live",
              proc.returncode == 0 and "Keep this rule after refinement." in ctx
              and "Old placement that should disappear." not in ctx, ctx)
        check("mixed homes and unverified hooks stay in context",
              "New rule with two homes." in ctx and "Apply the added constraint." in ctx, ctx)
        with path.open("ab") as handle:
            handle.write(b"{\n")
        proc, ctx = run_hook(root)
        check("a corrupt suffix withholds all native rules and preserves the queue",
              proc.returncode == 0 and "needs repair" in ctx and "Native queue title" in ctx
              and "New rule with two homes." not in ctx, ctx)
    finally:
        shutil.rmtree(root)



# --------------------------------------------------------------------------
def hook_checks() -> None:
    print("\nHOOK — enforced rules by id, queue as titles")

    root = make_project(
        (HERE / "fixture-clean.md").read_text(encoding="utf-8"),
        "# Lessons — queue\n\n## Open\n\n### first open thing\n\n- **What happened:** x\n\n"
        "### second open thing\n\n- **What happened:** y\n",
    )
    gate(root, ".claude/hooks/check_docs.py", "tests/test_render.py")
    proc, ctx = run_hook(root)

    check("hook exits zero", proc.returncode == 0, proc.stderr)
    check("emits SessionStart additionalContext", bool(ctx), proc.stdout)
    check("a hook-homed rule is named by id, not restated",
          "L2.1" in ctx and "Every documented check has a mechanical counterpart or is deleted." not in ctx, ctx)
    check("a test-homed rule is restated: a test may never run",
          "Rendered output is measured" in ctx, ctx)
    check("an enforced rule's home is not repeated", ".claude/hooks/check_docs.py" not in ctx, ctx)
    check("excludes declined lines from injection",
          "declined" not in ctx.lower(),
          "a decline is a decision, not a rule")
    check("excludes a rule that was moved elsewhere",
          "L1.1" not in ctx, "the stale pre-move row was injected too")
    check("prints queue entries as titles plus a count",
          "2 lesson(s) waiting" in ctx and "first open thing" in ctx)
    check("does not paste full queue entries",
          "What happened" not in ctx,
          "queue bodies leaked into the session-start block")
    check("points at the capture skill", "`lessons` skill" in ctx)

    print("\nSESSIONSTART — enforced rules are listed, not restated")

    root = make_project(ENFORCED_ARCHIVE, None)
    gate(root, ".claude/hooks/block_env.py", "tests/test_dates.py")
    _, ctx = run_hook(root)
    check("judgment rule is restated", "Explain trade-offs before recommending." in ctx, ctx)
    check("hook-enforced rule is not restated", "Never commit a .env file." not in ctx, ctx)
    check("test-homed rule is restated", "Dates are parsed with the project helper." in ctx, ctx)
    check("enforced rule is still named by id", "L1.1" in ctx, ctx)
    check("markdown home with 'hook' in its name stays injected", "Hooks guide wording stays current." in ctx, ctx)

    STAYS = [
        ("src/webhooks/retry.py", "Retries back off exponentially."),
        ("docs/hooks.rst", "Hook docs name the event."),
        ("docs/HOOKS.MD", "Hook guide stays current."),
        ("src/cities/map.py", "City keys are lowercase."),
        ("app/latest_report.py", "Reports sort newest first."),
        ("`CLAUDE.md`, `.claude/hooks/x.py`", "Two homes means a human still reads it."),
        ("Makefile", "Make target gates the build."),
        (".github/workflows/ci.yml", "CI may filter out the change."),
        ("tests/helpers/dates.py", "Helpers live under tests."),
        ("scripts/parse_test.py", "Parsers have a test."),
        ("tests/conftest.py", "Fixtures live in conftest."),
    ]
    GATES = [
        (".claude/hooks/lint.py", "A registered hook lints."),
        (".git/hooks/pre-push", "An executable git hook runs."),
        (".pre-commit-config.yaml", "An installed pre-commit config runs."),
    ]
    rows = "".join(f"| L2.{i} | {rule} | `{home}` | bbb2222 | — |\n"
                   for i, (home, rule) in enumerate(STAYS + GATES, 1))
    root = make_project(
        "# Lessons — archive\n\n## Applied\n\n## 2026-05-02 — drain 2\n\n"
        "| id | rule | home | commit | edges |\n|------|------|------|--------|-------|\n" + rows, None)
    gate(root, *(home for home, _ in STAYS[-5:] + GATES))
    _, ctx = run_hook(root)
    for home, rule in STAYS:
        check(f"home {home!r} stays injected", rule in ctx, ctx)
    for home, rule in GATES:
        check(f"home {home!r} is enforced, not restated", rule not in ctx, ctx)

    root = make_project(
        "# Lessons — archive\n\n## Applied\n\n## 2026-05-02 — drain 2\n\n"
        "| id | rule | home | commit | edges |\n|------|------|------|--------|-------|\n"
        "| L3.1 | Only gated. | `.claude/hooks/x.py` | ccc3333 | — |\n", None)
    gate(root, ".claude/hooks/x.py")
    _, ctx = run_hook(root)
    check("no advisory rule: the enforced line does not say 'more'",
          "1 applied rule(s) are enforced" in ctx and "more" not in ctx.split("enforced")[0], ctx)

    print("\nSESSIONSTART — a safeguard that is absent or inactive does not hide its rule")

    UNPROVEN = [
        (".claude/hooks/deleted.py", "A deleted hook protects nothing.", None),
        (".claude/hooks/unregistered.py", "An unregistered hook never runs.", "file"),
        (".git/hooks/pre-push", "A non-executable git hook never runs.", "file"),
        (".pre-commit-config.yaml", "An uninstalled pre-commit config never runs.", "file"),
        ("tests/test_gone.py", "A deleted test checks nothing.", None),
    ]
    rows = "".join(f"| L4.{i} | {rule} | `{home}` | ddd4444 | — |\n"
                   for i, (home, rule, _) in enumerate(UNPROVEN, 1))
    root = make_project(
        "# Lessons — archive\n\n## Applied\n\n## 2026-05-03 — drain 4\n\n"
        "| id | rule | home | commit | edges |\n|------|------|------|--------|-------|\n" + rows, None)
    for home, _, made in UNPROVEN:
        if made:
            (root / home).parent.mkdir(parents=True, exist_ok=True)
            (root / home).write_text("", encoding="utf-8")
    _, ctx = run_hook(root)
    for home, rule, _ in UNPROVEN:
        check(f"home {home!r} is not shown to run, so its rule is restated", rule in ctx, ctx)
    check("no unproven safeguard is claimed as enforcing", "enforced by" not in ctx, ctx)

    print("\nHOOK — does not report the archive's own format example as data")

    root = make_project(
        ARCHIVE_TEMPLATE.read_text(encoding="utf-8"),
        QUEUE_TEMPLATE.read_text(encoding="utf-8"),
    )
    proc, ctx = run_hook(root)
    check("hook exits zero on the shipped templates", proc.returncode == 0, proc.stderr)
    check("no rule from the fenced worked example is injected",
          "L4.1" not in ctx and "L4.2" not in ctx,
          f"documentation was injected as doctrine:\n{ctx}")
    check("no rule from the edge-vocabulary table is injected",
          "narrows or widens" not in ctx, ctx)

    print("\nHOOK — degrades silently, never invents")

    root = make_project(None, None)
    proc, ctx = run_hook(root)
    check("no ledger at all: exits zero", proc.returncode == 0, proc.stderr)
    check("no ledger at all: emits nothing", proc.stdout.strip() == "",
          f"invented output: {proc.stdout!r}")

    root = make_project("\x00\x01 not markdown \xff" * 200, "")
    proc, ctx = run_hook(root)
    check("unreadable archive: exits zero", proc.returncode == 0, proc.stderr)
    check("unreadable archive: emits nothing rather than something reassuring",
          proc.stdout.strip() == "", f"invented output: {proc.stdout!r}")

    root = make_project((HERE / "fixture-clean.md").read_text(encoding="utf-8"), None)
    (root / SCRIPTS_IN_PROJECT / "lessons_graph.py").unlink()
    proc, ctx = run_hook(root)
    check("missing checker: exits zero", proc.returncode == 0, proc.stderr)
    check("missing checker: emits nothing", proc.stdout.strip() == "")

    print("\nHOOK — an empty queue produces no queue block")

    root = make_project((HERE / "fixture-clean.md").read_text(encoding="utf-8"),
                        "# Lessons — queue\n\n## Open\n\n<!-- empty -->\n")
    proc, ctx = run_hook(root)
    check("empty queue: no waiting-lessons line", "waiting to be drained" not in ctx, ctx)
    check("empty queue: rules still named by id", "L2.1" in ctx, ctx)

    print("\nHOOK — surfaces a graph finding at session start")

    root = make_project((HERE / "fixture-broken.md").read_text(encoding="utf-8"), None)
    proc, ctx = run_hook(root)
    check("broken archive: hook still exits zero", proc.returncode == 0, proc.stderr)
    check("broken archive: finding is surfaced, not silently carried",
          "finding(s)" in ctx, ctx)


# --------------------------------------------------------------------------
def lessons_skill_checks() -> None:
    print("\nSKILLS — lessons: description triggers on symptoms, not on a phrase")
    body = (SKILLS / "lessons" / "SKILL.md").read_text(encoding="utf-8")
    desc = body.split("---")[1].lower()
    check("lessons: description does not lean on the phrase 'lessons learned'",
          "lessons learned" not in desc)
    for s in ("prose rather than code", "falsified", "contradicts", "running the software"):
        check(f"lessons: triggers on '{s}'", s in desc)
    check("lessons: states it writes and stops",
          "does not apply the lesson" in body.lower())
    check("lessons: states what is not a lesson",
          "What is not a lesson" in body)


def drain_skill_checks() -> None:
    print("\nSKILLS — implement-ll: description triggers on symptoms, not on a phrase")
    body = (SKILLS / "implement-ll" / "SKILL.md").read_text(encoding="utf-8")
    desc = body.split("---")[1].lower()
    check("implement-ll: description does not lean on the phrase 'lessons learned'",
          "lessons learned" not in desc)
    for s in ("checkpoint", "release", "queue", "drain"):
        check(f"implement-ll: triggers on '{s}'", s in desc)
    check("implement-ll: graph check comes before reading the queue",
          body.index("Graph check first") < body.index("Read the whole queue"))
    check("implement-ll: hook is the first rung of the ladder",
          body.index("**A hook**") < body.index("**CLAUDE.md**"))
    check("implement-ll: carries the fitness check",
          "would a rule already in the archive have caught" in body)


# --------------------------------------------------------------------------
def run() -> int:
    """Run every check that applies here; 0 when none failed."""
    global passed
    passed = 0
    failures.clear()
    skipped.clear()
    if not owned_by_project("checker", f"CHECKER ({CHECKER_REL})"):
        checker_checks()
        native_checker_checks()
        native_history_checks()
        native_validation_checks()
        if not owned_by_project("report", "PUBLISH"):
            native_publish_checks()
            if not ({"hook", "catch", "export"} & OWNED):
                native_observation_checks()
    # The hook parses the archive through the checker, so its checks run against whichever checker is
    # installed: a project checker the shipped hook cannot read is a broken hook, not a skipped one.
    if not owned_by_project("hook", "HOOK / SESSIONSTART"):
        hook_checks()
        native_hook_checks()
    if not owned_by_project("lessons", "SKILLS — lessons"):
        lessons_skill_checks()
    if not owned_by_project("implement-ll", "SKILLS — implement-ll"):
        drain_skill_checks()

    print(f"\n{passed} passed, {len(failures)} failed"
          + (f", skipped as this project's own: {', '.join(skipped)}" if skipped else ""))
    if failures:
        print("\nFAILURES:")
        for f in failures:
            print(f"  - {f}")
    return 1 if failures else 0


def test_lessons_loop() -> None:
    """The entry point for a project whose pytest collects this file."""
    assert run() == 0, "\n".join(failures)


if __name__ == "__main__":
    sys.exit(run())
