"""Structural counts for Lessons Loop drains."""

from lessons_archive import live_rules

PROSE = {"skill", "instruction", "reference"}
CHECKS = {"hook", "test", "ci"}


def drain_counts(ledger, drain):
    prior = {}
    for previous in ledger.drains:
        if previous["drain_id"] == drain["drain_id"]:
            break
        prior.update({decision["rule_key"]: decision for decision in previous["decisions"]})

    move_targets = dict(prior)
    moved = set()
    mixed = set()
    recurring = 0
    applied = 0
    for decision in drain["decisions"]:
        applied += decision["disposition"] == "applied"
        destinations = {home["kind"] for home in decision["homes"]}
        recurring += any(edge["kind"] == "recurs" and edge["target"] in prior
                         for edge in decision["edges"])
        for edge in decision["edges"]:
            source = move_targets.get(edge["target"])
            if edge["kind"] != "moves" or source is None or not destinations & CHECKS:
                continue
            origins = {home["kind"] for home in source["homes"]}
            if origins and origins <= PROSE:
                pair = decision["rule_key"], edge["target"]
                moved.add(pair)
                if destinations & PROSE:
                    mixed.add(pair)
        move_targets[decision["rule_key"]] = decision

    decisions = len(drain["decisions"])
    return {
        "drained": len(drain["incidents"]) if drain["provenance"] == "native" else None,
        "decisions": decisions, "applied": applied, "declined": decisions - applied,
        "moves_to_checks": len(moved), "moves_with_prose": len(mixed), "recurring": recurring,
    }


def publish_summary(ledger, drain, already_published):
    counts = drain_counts(ledger, drain)
    repeat = " (already published)" if already_published else ""
    moved = counts["moves_to_checks"]
    mixed = counts["moves_with_prose"]
    companions = f" ({mixed} retain prose)" if mixed else ""
    return "\n".join((
        f"Drain {drain['drain_seq']}{repeat} · {counts['drained']} queue entries drained into {counts['decisions']} decisions",
        f"{counts['applied']} applied · {counts['declined']} declined",
        f"{moved} rules moved from prose to a hook, test, or CI check{companions}",
        f"{counts['recurring']} of {counts['decisions']} decisions recorded a recurrence",
        f"{len(live_rules(ledger.entries()))} live rules",
    ))
