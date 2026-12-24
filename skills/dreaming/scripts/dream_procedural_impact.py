"""Read-only inventory and reporting of recorded procedural evidence, not efficacy."""
from __future__ import annotations

from dream_procedural import OutcomePayload, Policy, project_rules, repository_key, to_data, utc_datetime
from dream_procedural_palace import (
    _wing, read_events, revalidate_sources, RECORD_MARKERS, reserved_family,
)
from dream_procedural_receipts import read_receipts
from dream_procedural_store import store_for
from dream_procedural_validate import EvidenceReader, inspect_published_sources


MAX_PHYSICAL_RECORDS = 50000
NOTICE = ("Recorded evidence only. Reading and application receipts are agent-reported history; "
          "outcomes are explicit reviewed attributions, not measured causal or efficiency effects. "
          "Missing records do not establish non-use. No application/outcome pairing is inferred.")


def _inventory(store, wing):
    counts = {key: {"physical": 0, "logical": 0} for key in RECORD_MARKERS}
    total = 0
    with store.inventory(wing) as inventory:
        for row in inventory.values():
            family = reserved_family(row["metadata"])
            if family is None:
                continue
            size = len(row.get("chunk_ids", [row["drawer_id"]]))
            total += size
            if total > MAX_PHYSICAL_RECORDS:
                raise RuntimeError("impact inventory limit exceeded; refusing partial history")
            counts[family]["physical"] += size
            counts[family]["logical"] += 1
    return {"scope": {"wing": wing, "repository_filter": "unavailable"}, **counts}


def summarize_impact(projection, receipts, *, repository, as_of):
    """Aggregate already validated history; counts are not a usage/outcome funnel."""
    repository, as_of = repository_key(repository), utc_datetime(as_of)
    states = {state.rule_id: state for state in projection.rules
              if state.definition and state.definition.scope.key == repository}
    deliveries = {rid: record for rid, record in receipts.items()
                  if record["record_type"] == "delivery"
                  and record["payload"]["packet"]["context"]["repository"] == repository}
    by_rule = {rid: [] for rid in states}
    for receipt_id, record in deliveries.items():
        packet = record["payload"]["packet"]
        for section in ("rules", "anti_patterns", "trials"):
            for item in packet["guidance"][section]:
                by_rule.setdefault(item["rule_id"], []).append(receipt_id)
    result = []
    for rid, delivery_ids in sorted(by_rule.items()):
        state = states.get(rid)
        applications = [record for record in receipts.values()
                        if record["record_type"] == "application"
                        and record["payload"]["delivery_receipt_id"] in delivery_ids
                        and record["payload"]["rule_id"] == rid]
        reported = {record["payload"]["delivery_receipt_id"] for record in applications}
        outcomes = [event for event in state.events if isinstance(event.payload, OutcomePayload)] if state else []
        counts = {polarity: sum(event.payload.outcome == polarity for event in outcomes)
                  for polarity in ("helpful", "harmful", "neutral")}
        result.append({
            "rule_id": rid,
            "current_rule": None if state is None else {
                "definition": to_data(state.definition), "maturity": state.maturity,
                "eligible": state.eligible, "suppression_reasons": list(state.suppression_reasons)},
            "reading": {"authority": "agent_reported", "receipt_ids": sorted(delivery_ids),
                        "occurrence_count": len(delivery_ids)},
            "applications": {
                **{disposition: sorted(record["receipt_id"] for record in applications
                                       if record["payload"]["disposition"] == disposition)
                   for disposition in ("applied", "not_applied")},
                "occurrence_count": len(applications),
                "unknown_delivery_ids": sorted(set(delivery_ids) - reported)},
            "outcomes": {"event_counts": counts,
                         "event_ids": sorted(event.event_id for event in outcomes),
                         "source_session_count": len({event.payload.source_session_id for event in outcomes})},
            "score": None if state is None else to_data(state.score),
        })
    return result


def impact_report(palace, wing, repository, *, as_of):
    wing, repository, as_of = _wing(wing), repository_key(repository), utc_datetime(as_of)
    store = store_for(palace)
    health = store.health()
    if not health.ok:
        raise RuntimeError(f"impact storage unavailable: {health.reason}")
    inventory = _inventory(store, wing)
    coverage = inspect_published_sources(palace, wing)
    projection = project_rules(read_events(palace, wing), as_of=as_of, policy=Policy())
    if projection.errors:
        raise RuntimeError(f"procedural projection integrity: {to_data(projection.errors)}")
    if any(state.definition is None for state in projection.rules):
        raise RuntimeError("procedural rule definition is missing")
    projection, diagnostics = revalidate_sources(projection, evidence_reader=EvidenceReader(palace, wing),
                                                 as_of=as_of, repository=repository)
    records = read_receipts(palace, wing, now=as_of)
    errors = coverage["failures"] + [
        dict(failure, rule_id=rid) for rid, failures in diagnostics.items() for failure in failures]
    return {
        "schema_version": 1, "kind": "procedural_impact", "status": "blocked" if errors else "ok",
        "repository": repository, "as_of": to_data(as_of), "notice": NOTICE,
        "native_inventory": inventory,
        "evidence_status": ("native_records_present" if any(
            inventory[key]["physical"] for key in RECORD_MARKERS) else "no_recorded_evidence"),
        "validated_history": "available",
        "unmeasured_stages": ["offered_only", "intended", "actual_usage", "causal_effect", "efficiency"],
        "rules": summarize_impact(projection, records, repository=repository, as_of=as_of),
        "evidence_errors": errors,
    }
