"""Hub-only procedural review. Harvest observations; never infer a verdict."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import TypedDict
from uuid import NAMESPACE_URL, uuid5

from mempalace.config import canonical_wing, sanitize_iso_temporal

from dream_metadata import (canonical_json, content_hash, decode_dream_metadata,
                            is_generated_observation, strict_json)
from dream_procedural import (DreamVerdictPayload, OutcomePayload, Policy, ProposalPayload,
                              ReviewPayload, event_evidence, event_to_data, last_reviewed_at,
                              parse_event, project_rules, to_data, utc_datetime)
from dream_procedural_drafts import is_procedural_echo
from dream_procedural_palace import (AppendResult, PROTECTED_ROOMS, ROOM_EVENTS, append_event,
                                     read_events, revalidate_sources)
from dream_procedural_sources import _verified_candidates
from dream_procedural_store import HubStore, StorageIntegrity, _filing_time
from dream_procedural_validate import EvidenceReader, SourceInvalid, preflight_event


TASK = "procedural-review"


class ReviewItem(TypedDict):
    kind: str
    wing: str
    rule_id: str
    definition: dict
    as_of: str
    last_reviewed_at: str | None
    history_digest: str
    reasons: list[str]
    evidence: list[dict]
    adverse_outcomes: list[dict]
    contrast_hits: list[dict]
    ended_facts: list[dict]
    decision: dict | None


def now():
    return datetime.now(timezone.utc)


def _digest(data):
    return content_hash(canonical_json(data))


def list_wings(store):
    """Survey the event room once, not every unrelated legacy wing."""
    events = store._listing(None, ROOM_EVENTS, 100)
    return sorted({canonical_wing(row["wing"]) for row in events.values()})


def _ended_facts(store, refs, as_of):
    # The hub exposes relationship tuples, not the storage engine's triple IDs.
    ended = {}
    by_subject = {}
    now_key = as_of.strftime("%Y-%m-%dT%H:%M:%SZ")
    for ref in refs:
        if not isinstance(ref, dict) or set(ref) != {"subject", "predicate", "object"} or not all(
                isinstance(v, str) and v.strip() for v in ref.values()):
            raise ValueError("invalid KG reference")
        subject = ref["subject"]
        if subject not in by_subject:
            query = {"entity": subject, "direction": "outgoing"}
            facts = store._read("mempalace_kg_query", query).get("facts")
            if not isinstance(facts, list) or not all(isinstance(f, dict) and
                    {"subject", "predicate", "object", "valid_to"} <= f.keys() for f in facts):
                raise StorageIntegrity("invalid KG response")
            by_subject[subject] = facts
        for fact in by_subject[subject]:
            if not all(fact[k] == v for k, v in ref.items()):
                continue
            end = sanitize_iso_temporal(fact["valid_to"], "valid_to")
            if not end:
                continue
            # The hub treats both UTC seconds and whole dates as inclusive.
            end_key = end if "T" in end else f"{end}T23:59:59Z"
            if end_key < now_key:
                data = dict(ref, valid_to=fact["valid_to"])
                ended[canonical_json(data)] = data
    return [ended[key] for key in sorted(ended)]


def _evidence(store, reader, rule, as_of):
    evidence, kg_refs = [], []
    definition = rule.definition
    texts = [definition.statement, definition.applies_when, *definition.exceptions]
    for ref in dict.fromkeys(ref for event in rule.events for ref in event_evidence(event)):
        capture = min((data for data, _ in _verified_candidates(ref, reader.sources, store)),
                      key=lambda c: utc_datetime(c["captured_at"]))
        data = dict(to_data(ref), captured_at=capture["captured_at"], observed_at=capture["observed_at"])
        texts.append(ref.quote)
        if ref.source_kind == "drawer":
            row = store.get(ref.source_id)
            drawer = row.as_drawer(original=True)
            if is_generated_observation(drawer) or is_procedural_echo(drawer["text"]):
                raise ValueError("generated drawer cannot ground review")
            data.update(current_hash=drawer["content_hash"], filed_at=row.filed_at,
                        last_modified=row.last_modified)
            refs = decode_dream_metadata(drawer).get("kg_refs", [])
            if not isinstance(refs, list):
                raise ValueError("invalid KG references")
            kg_refs.extend(refs)
        try:
            reader.resolve(ref)
        except SourceInvalid as exc:
            if exc.code != "original_drawer_drift" or data.get("current_hash") == ref.source_hash:
                raise
        evidence.append(data)
    for text in texts:
        for line in text.splitlines():
            if line.startswith("KG_REF:"):
                kg_refs.append(strict_json(line.removeprefix("KG_REF:")))
    return evidence, _ended_facts(store, kg_refs, as_of)


def _contrasts(store, wing, query, since, evidence):
    known = {ref["source_id"] for ref in evidence}
    hits = {}
    for key, meta in store.search_evidence(wing, query, 10, exclude=PROTECTED_ROOMS):
        if key in known:
            continue
        row = store.get(key)
        if any(row.metadata[field] != meta[field] for field in ("wing", "room")):
            raise StorageIntegrity("contrast hit changed scope")
        filed = _filing_time(row.filed_at)
        if row.id in known or filed is None or filed <= since:
            continue
        drawer = row.as_drawer(original=True)
        if is_generated_observation(drawer) or is_procedural_echo(drawer["text"]):
            continue
        hits[row.id] = {"drawer_id": row.id, "filed_at": row.filed_at,
                        "content_hash": drawer["content_hash"], "quote": drawer["text"][:800]}
    return [hits[key] for key in sorted(hits)]


def _history_digest(events):
    return _digest([(e.digest, e.drawer_id, to_data(e.filed_at), e.date_unverified) for e in events])


def _signals(item):
    # Unlike age, an edit or a KG invalidation can be backdated. Remember which
    # observations were adjudicated, not just the time of the last filing.
    modified = [(ref["source_id"], ref["last_modified"]) for ref in item["evidence"]
                if (changed := _filing_time(ref.get("last_modified")))
                and changed > utc_datetime(ref["captured_at"])]
    return {"modified": modified, "adverse": [e["digest"] for e in item["adverse_outcomes"]],
            "kg_ended": item["ended_facts"]}


def _candidate(store, reader, rule, as_of, *, checked_at=None):
    if {"retired", "replaced"} & set(rule.suppression_reasons):
        return None
    if not rule.definition or any(e.recorded_at > as_of for e in rule.events):
        raise ValueError("invalid procedural history")
    last = last_reviewed_at(rule, as_of=as_of)
    initial = next(e for e in rule.events if isinstance(e.payload, ProposalPayload))
    baseline = last or rule.latest_validation or initial.recorded_at
    review = next((e for e in reversed(rule.events) if isinstance(e.payload, ReviewPayload)), None)
    query = (review.payload.validation_packet.queries[-1] if review and review.payload.validation_packet.queries else
             f"Counterexample: {rule.definition.statement}")
    evidence, ended = _evidence(store, reader, rule, checked_at or as_of)
    contrasts = _contrasts(store, reader.wing, query, baseline, evidence)
    acknowledged = review.payload.acknowledged_evidence_ids if review else ()
    adverse = [event_to_data(e) for e in rule.events if isinstance(e.payload, OutcomePayload)
               and e.payload.outcome == "harmful" and e.event_id not in acknowledged]
    reasons = []
    item = ReviewItem(kind=TASK, wing=reader.wing, rule_id=rule.rule_id,
                      definition=to_data(rule.definition), as_of=to_data(as_of),
                      last_reviewed_at=to_data(last), history_digest=_history_digest(rule.events),
                      reasons=reasons, evidence=evidence, adverse_outcomes=adverse,
                      contrast_hits=contrasts, ended_facts=ended, decision=None)
    if as_of - baseline > timedelta(days=7):
        reasons.append("age")
    signals = _signals(item)
    latest = next((e for e in reversed(rule.events) if isinstance(e.payload, DreamVerdictPayload)), None)
    if not latest or not latest.payload.dream_run_id.endswith(":" + _digest(signals)):
        reasons.extend(name for name, values in signals.items() if values)
    if any(ref.get("current_hash", ref["source_hash"]) != ref["source_hash"] for ref in evidence):
        reasons.append("hash_drift")
    if contrasts:
        reasons.append("contrast")
    return item if reasons else None


def harvest_review(store: HubStore, wing: str, *, as_of: datetime) -> list[ReviewItem]:
    as_of = utc_datetime(as_of)
    projection = project_rules(read_events(store, wing), as_of=as_of, policy=Policy())
    if projection.errors:
        raise ValueError("invalid procedural history")
    reader = EvidenceReader(store, wing)
    return [item for rule in projection.rules if (item := _candidate(store, reader, rule, as_of))]


def _event(item):
    decision = item["decision"]
    action = decision.get("action")
    fields = {"action", "reason", "evidence_refs"}
    if action == "replace":
        fields.add("replacement_rule_id")
    reason, refs = decision.get("reason"), decision.get("evidence_refs")
    if (set(decision) != fields or not isinstance(reason, str) or not reason.strip()
            or not isinstance(refs, list) or not refs or not all(isinstance(r, str) for r in refs)
            or len(set(refs)) != len(refs)):
        raise ValueError("review requires a reason and original evidence references")
    # A retry of the same adjudicated artifact must replay the exact envelope.
    adjudication = _digest(item)
    event_id = str(uuid5(NAMESPACE_URL, adjudication))
    run = adjudication + ":" + _digest(_signals(item))
    if action in ("holds", "weakened", "needs_review"):
        payload = dict(kind="dream_verdict", verdict=action, origin="dream", dream_run_id=run,
                       evidence_refs=refs, observed_at=item["as_of"])
    else:
        payload = dict(kind="dream_proposal", action=action, status="pending_approval",
                       reason=f"{reason.strip()}\nEvidence: {canonical_json(refs)}", dream_run_id=run,
                       replacement_rule_id=decision.get("replacement_rule_id"))
    raw = dict(schema_version=2, event_id=event_id, rule_id=item["rule_id"],
               event_kind=payload["kind"], recorded_at=item["as_of"], actor_kind="agent",
               session_id=f"dream:{event_id}", payload=payload)
    return parse_event(dict(raw, digest=_digest(raw)))


def _check(store, item, event, projection, at):
    reader = EvidenceReader(store, item["wing"])
    rules = {rule.rule_id: rule for rule in projection.rules}
    rule = rules.get(event.rule_id)
    current = _candidate(store, reader, rule, event.recorded_at, checked_at=at) if rule else None
    if not current or current != dict(item, decision=None):
        raise ValueError("stale procedural review: re-harvest")
    decision = item["decision"]
    refs = {r["source_id"] for r in current["evidence"]
            if r.get("current_hash", r["source_hash"]) == r["source_hash"]}
    cited = set(decision["evidence_refs"])
    if not cited <= refs:
        raise ValueError("missing original evidence")
    histories = {rule.rule_id: current["history_digest"]}
    validate = ()
    if decision["action"] == "replace":
        other = rules.get(decision["replacement_rule_id"])
        if (not other or other == rule or not other.definition
                or other.definition.scope != rule.definition.scope
                or {"retired", "replaced"} & set(other.suppression_reasons)):
            raise ValueError("replacement requires a distinct same-repository proposal")
        histories[other.rule_id] = _history_digest(other.events)
        validate = (other,)
    if decision["action"] == "holds":
        validate = (rule,)
    # Do not reuse observations memoized before the contrast search. A negative
    # verdict can report drift in an uncited source, but cannot cite it as intact.
    fresh_reader = EvidenceReader(store, item["wing"])
    if validate:
        _, failures = revalidate_sources(replace(projection, rules=validate),
                                         evidence_reader=fresh_reader, as_of=at)
        if failures:
            raise ValueError("cannot confirm a rule with invalid original evidence")
    for prior in rule.events:
        for ref in event_evidence(prior):
            if ref.source_id in cited:
                fresh_reader.resolve(ref)
    fresh = read_events(store, item["wing"])
    for rule_id, expected in histories.items():
        if _history_digest(e for e in fresh if e.rule_id == rule_id) != expected:
            raise ValueError("rule changed during review: re-harvest")


def adopt_review(store: HubStore, decisions: list[ReviewItem], *, clock=None,
                 dry_run=False) -> list[AppendResult]:
    clock = clock or now
    results = []
    for item in decisions:
        if not isinstance(item, dict) or item.keys() != ReviewItem.__annotations__.keys() or item["kind"] != TASK:
            raise ValueError("invalid procedural review item")
        if item["decision"] in (None, {"action": "skip"}):
            continue
        if not isinstance(item["decision"], dict):
            raise ValueError("invalid procedural review decision")
        try:
            event = _event(item)
        except (TypeError, KeyError, AttributeError) as exc:
            raise ValueError("malformed procedural review evidence") from exc
        wing = item["wing"]
        # Earlier writers keyed by the harvest alone. Replay only an exact
        # legacy envelope, never a different decision on the same harvest.
        legacy_id = str(uuid5(NAMESPACE_URL, _digest(dict(item, decision=None))))
        history = read_events(store, wing)
        legacy = dict(event_to_data(event), event_id=legacy_id, session_id=f"dream:{legacy_id}")
        del legacy["digest"]
        if any(e.event_id == legacy_id and e.digest == _digest(legacy) for e in history):
            event = parse_event(dict(legacy, digest=_digest(legacy)))

        def check(event, projection):
            _check(store, item, event, projection, utc_datetime(clock()))

        if dry_run:
            at = utc_datetime(clock())
            projection = project_rules(history, as_of=at, policy=Policy())
            prior = next((e for rule in projection.rules for e in rule.events if e.event_id == event.event_id), None)
            if prior:
                if prior.digest != event.digest:
                    raise ValueError("event ID already has a different digest")
                continue
            preflight_event(event, projection=projection, evidence_reader=EvidenceReader(store, wing),
                            as_of=at)
            check(event, projection)
        else:
            results.append(append_event(store, wing, event, clock=clock, preflight=check))
    return results
