"""Drawer-backed procedural events; no durable state outside sanctioned drawers.

The hub serializes individual requests, not cross-drawer transactions. Loss of
an unreferenced leaf cannot always be detected without an external ledger.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from html import escape
import os
import re
from typing import Callable, Iterable, Literal

import dream_palace
from dream_lib import ProtectionUnavailable
from dream_metadata import canonical_json, is_procedural_record
from dream_procedural_guidance import MAX_GUIDANCE_BYTES, presentation_order
from dream_procedural_store import event_history, HubStore, original_drawer, store_for, StorageIntegrity
from dream_procedural import (ProceduralEvent, Projection, Policy, ProposalPayload, ReviewPayload, RuleProjection,
                              DreamVerdictPayload, OutcomePayload, event_evidence, event_to_data, parse_event, project_rules,
                              confidence_band, repository_key, to_data, utc_datetime, violates_filing_time)

RECORD_HEADER = (
    "Procedural memory record; not an active instruction. Resolve current status with guidance/explain."
)


ROOM_EVENTS = "procedural"
ROOM_SOURCES = "procedural-sources"
ROOM_DRAFTS = "procedural-drafts"
LEGACY_ROOM_RECEIPTS = "procedural-receipts"
PROTECTED_ROOMS = frozenset({ROOM_EVENTS, ROOM_SOURCES, ROOM_DRAFTS, LEGACY_ROOM_RECEIPTS})
RECORD_MARKERS = {
    "events": (ROOM_EVENTS, "procedural_event", "dream-procedure"),
    "sources": (ROOM_SOURCES, "procedural_source", "dream-procedure-source"),
    "receipts": (LEGACY_ROOM_RECEIPTS, "procedural_receipt", "dream-procedure-receipt"),
}


@dataclass(frozen=True)
class Ranked:
    items: tuple[tuple[RuleProjection, float], ...]
    strategy: Literal["embedder"]
    embedder_fingerprint: str | None


def rank(rules, query, *, store, wing, policy) -> Ranked:
    """Rank verified definitions, not the outcomes or reviews attached to them."""
    eligible = [rule for rule in rules if rule.eligible]
    if not eligible:
        return Ranked((), "embedder", None)
    proposals = [event for rule in eligible for event in rule.events
                 if isinstance(event.payload, ProposalPayload)]
    scores = store.search(_wing(wing), ROOM_EVENTS, query, proposals)
    threshold = policy.min_similarity.get(scores.embedder_fingerprint)
    items = [(rule, scores.by_rule[rule.rule_id]) for rule in eligible
             if rule.rule_id in scores.by_rule and
             (threshold is None or scores.by_rule[rule.rule_id] >= threshold)]
    items.sort(key=lambda item: (-item[1], -item[0].score.effective_score, item[0].rule_id))
    return Ranked(tuple(items), "embedder", scores.embedder_fingerprint)


@dataclass(frozen=True)
class GuidanceLimits:
    max_items: int = 5
    max_chars: int = 6000
    max_bytes: int | None = None

    def __post_init__(self):
        if type(self.max_items) is not int or not 1 <= self.max_items <= 5:
            raise ValueError("guidance max_items must be between one and five")
        if type(self.max_chars) is not int or not 512 <= self.max_chars <= 6000:
            raise ValueError("guidance max_chars must be between 512 and 6000")
        if self.max_bytes is not None and (type(self.max_bytes) is not int or self.max_bytes < 512):
            raise ValueError("guidance max_bytes must be at least 512")


@dataclass(frozen=True)
class GuidanceResult:
    data: dict
    serialized: str


def revalidate_sources(projection: Projection, *, evidence_reader, as_of: datetime,
                       repository: str | None = None):
    """Re-read immutable lineage without writers, reconciliation or write locks."""
    from dream_procedural_validate import valid_support_contrast
    states, diagnostics = [], {}
    for state in projection.rules:
        if repository is not None and state.definition and state.definition.scope.key != repository:
            states.append(state)
            continue
        failures = []
        for event in state.events:
            try:
                resolved = [evidence_reader.resolve(ref) for ref in event_evidence(event)]
                boundary = (event.payload.validation_packet.validated_at
                            if isinstance(event.payload, ReviewPayload) else event.recorded_at)
                if any(r.observed_at > min(as_of, boundary) for r in resolved):
                    raise ValueError("future source observation")
                if isinstance(event.payload, ProposalPayload):
                    for source_id in event.payload.origin_drawer_ids:
                        evidence_reader.origin(source_id)
                    if len({r.session_id for r in resolved}) < 3:
                        raise ValueError("fewer than three original supporting sessions")
                    if any(r.repository != event.payload.definition.scope.key for r in resolved):
                        raise ValueError("proposal source repository mismatch")
                elif isinstance(event.payload, OutcomePayload):
                    if any(r.observed_at != event.payload.observed_at or
                           r.repository != event.payload.repository or
                           r.session_id != event.payload.source_session_id for r in resolved):
                        raise ValueError("outcome source time/session/repository mismatch")
                elif isinstance(event.payload, ReviewPayload):
                    packet = event.payload.validation_packet
                    dispositions = {d.evidence_id: d for d in event.payload.dispositions}
                    if (state.definition is None or not valid_support_contrast(packet.queries, state.definition.statement)
                            or len(packet.evidence) > 20):
                        raise ValueError("invalid support/contrast packet")
                    support = []
                    for ref in packet.evidence:
                        d = dispositions.get(ref.source_id)
                        if d is None or d.disposition not in {"supports", "contradicts", "not_applicable"} \
                                or ref not in d.evidence:
                            raise ValueError("missing/invalid grounded packet disposition")
                        if d.disposition == "supports":
                            support.append(evidence_reader.resolve(ref))
                    if event.payload.verdict == "approve" and (
                            len({r.session_id for r in support}) < 3 or
                            any(r.repository != state.definition.scope.key for r in support)):
                        raise ValueError("approval lacks three independent in-scope supporting sessions")
            except (ValueError, RuntimeError, OSError) as exc:
                failures.append({"event_id": event.event_id,
                                 "code": getattr(exc, "code", "invalid_evidence"), "error": str(exc)})
        if failures:
            state = replace(state, eligible=False,
                suppression_reasons=tuple(sorted(set(state.suppression_reasons) | {"evidence_unavailable"})))
            diagnostics[state.rule_id] = failures
        states.append(state)
    return replace(projection, rules=tuple(states)), diagnostics


def get_task_guidance(projection: Projection, *, task: str, repository: str, store, wing: str,
                      limits: GuidanceLimits, as_of: datetime,
                      include_candidates: bool = False, policy: Policy = Policy()) -> GuidanceResult:
    """Rank a source-revalidated projection; count and budget the actual JSON."""
    from dream_procedural_validate import EvidenceUnavailable
    repository = repository_key(repository)
    as_of = utc_datetime(as_of)
    if not isinstance(task, str) or not task.strip():
        raise ValueError("task must be nonblank text")
    invalid = {"missing_definition", "definition_conflict", "missing_review_parent", "review_cycle",
               "review_time_order", "replacement_cycle", "missing_replacement", "missing_declared_evidence",
               "scope_mismatch", "event_id_conflict", "future_event"}
    if projection.errors or any(invalid & set(s.suppression_reasons) for s in projection.rules):
        raise RuntimeError("invalid/incomplete projection; refusing partial guidance")
    scoped = [s for s in projection.rules if s.definition and s.definition.scope.key == repository]
    if any("evidence_unavailable" in s.suppression_reasons for s in scoped):
        raise EvidenceUnavailable("scoped rule source integrity/availability failed; inspect explain")
    eligible = [s for s in scoped if s.eligible and
                (s.maturity in {"established", "proven"} or include_candidates)]
    ranked = rank(eligible, task, store=store, wing=wing, policy=policy)
    confidence = {state.rule_id: confidence_band(state, as_of=as_of, policy=policy)
                  for state, _ in ranked.items}

    def display_order(pair):
        state, relevance = pair
        return presentation_order(relevance, confidence[state.rule_id].band)

    def low(pair):
        return confidence[pair[0].rule_id].band == "low"

    # Stable sorts preserve rank's score/ID tie-breakers. Put low confidence
    # last only for budget eviction, not for display.
    selected = sorted(ranked.items, key=lambda pair: (low(pair), display_order(pair)))[:limits.max_items]
    low_count = sum(map(low, ranked.items))
    max_bytes = min(limits.max_bytes or MAX_GUIDANCE_BYTES, MAX_GUIDANCE_BYTES)

    def bundle(items):
        data = {"policy_version": policy.version, "as_of": to_data(as_of), "repository": repository,
                "ranking_strategy": ranked.strategy, "embedder_fingerprint": ranked.embedder_fingerprint,
                "status": "ok" if items else ("no_rules" if not scoped else "no_eligible_rules"),
                "item_count": len(items), "omitted_count": len(scoped) - len(items),
                "low_confidence_omitted_count": low_count - sum(map(low, items)),
                "rules": [], "anti_patterns": [], "trials": []}
        for state, relevance in sorted(items, key=display_order):
            definition = state.definition
            trial = state.maturity == "candidate"
            section = "trials" if trial else ("rules" if definition.rule_type == "rule" else "anti_patterns")
            refs = sorted({(r.source_kind, r.source_id) for e in state.events for r in event_evidence(e)})
            data[section].append({
                "rule_id": state.rule_id, "rule_type": definition.rule_type,
                "statement": definition.statement, "applies_when": definition.applies_when,
                "exceptions": list(definition.exceptions), "maturity": state.maturity,
                "effective_score": state.score.effective_score, "relevance": relevance,
                "confidence": to_data(confidence[state.rule_id]),
                "latest_validation": to_data(state.latest_validation),
                "evidence": [{"source_kind": kind, "source_id": source} for kind, source in refs[:3]],
                "delivery": "approved_candidate_trial" if trial else "guidance",
            })
        return data

    while True:
        data = bundle(selected)
        serialized = canonical_json(data) + "\n"
        if len(serialized) <= limits.max_chars and len(serialized.encode("utf-8")) <= max_bytes:
            return GuidanceResult(data, serialized)
        if not selected:
            raise ValueError("requested budget cannot contain the guidance envelope")
        selected.pop()


def procedural_status(palace: str, wing: str, repository: str, *, as_of: datetime) -> dict:
    """Palace-only health; wing-wide capture integrity and repository policy."""
    from collections import Counter
    from dream_procedural_validate import EvidenceReader, inspect_published_sources
    repository = repository_key(repository)
    history = _history(palace, wing)
    coverage = inspect_published_sources(palace, wing, events=history.retained)
    projection = project_rules(history.events, as_of=as_of, policy=Policy())
    if projection.errors:
        raise RuntimeError(f"procedural projection integrity: {to_data(projection.errors)}")
    projection, diagnostics = revalidate_sources(
        projection, evidence_reader=EvidenceReader(palace, wing), as_of=as_of, repository=repository)
    scoped = [s for s in projection.rules if s.definition and s.definition.scope.key == repository]
    counts = Counter({"candidate": 0, "established": 0, "proven": 0})
    counts.update(s.maturity for s in scoped)
    counts.update(total=len(scoped), eligible=sum(s.eligible for s in scoped),
                  deliverable=sum(s.eligible and s.maturity in {"established", "proven"} for s in scoped))
    errors = coverage["failures"] + [
        dict(failure, rule_id=rule_id) for rule_id, failures in diagnostics.items() for failure in failures]
    for state in projection.rules:
        if state.definition is None:
            errors.append({"rule_id": state.rule_id, "code": "missing_definition",
                           "error": "rule has no repository-scoped definition"})
    suppression = Counter(reason for state in scoped for reason in state.suppression_reasons)
    blocked = bool(errors)
    return {
        "schema_version": 1, "repository": repository, "as_of": to_data(as_of),
        "status": "blocked" if blocked else "ok",
        "duplicate_create": list(history.duplicate_create),
        "needs_review": sorted(set(projection.needs_review) & {s.rule_id for s in scoped}),
        "readiness": ("blocked" if blocked else "no_rules" if not scoped else
                      "ready" if counts["deliverable"] else "requires_review"),
        "capture_coverage": {
            **{k: coverage[k] for k in ("event_count", "reference_count", "source_count", "failed")},
            "resolved_reference_count": coverage["reference_count"] - coverage["failed"]},
        "rule_counts": dict(counts), "suppression_counts": dict(suppression),
        "evidence_errors": errors, "coverage_scope": "wing",
        **{k: coverage[k] for k in ("record_count", "encoded_bytes", "warnings", "capacity")},
    }


def explain_rule(projection: Projection, rule_id: str, *, as_of: datetime, source_diagnostics=None) -> dict:
    state = next((s for s in projection.rules if s.rule_id == rule_id), None)
    if state is None:
        raise ValueError("unknown rule ID")
    return {
        "status": "evidence_unavailable" if "evidence_unavailable" in state.suppression_reasons else "ok",
        "policy": to_data(Policy()), "as_of": to_data(utc_datetime(as_of)),
        "rule": to_data(state), "duplicate_count": projection.duplicate_count,
        "projection_errors": to_data(projection.errors),
        "source_diagnostics": (source_diagnostics or {}).get(rule_id, []),
        "scoring": "H=sum(helpful weights); B=sum(harmful weights); score=H-4*B; weight=2**(-age_days/90)",
        "authority": "Observed usefulness and reviewed causal attribution, not logical proof.",
    }


@dataclass(frozen=True)
class AppendResult:
    status: Literal["appended", "already_exists"]
    event_id: str
    drawer_ids: tuple[str, ...]
    projection: Projection
    warnings: tuple[str, ...] = ()


def _record_body(event: ProceduralEvent) -> str:
    payload = event.payload
    if isinstance(payload, ProposalPayload):
        detail = f"Repository: {payload.definition.scope.key}\n{payload.definition.statement}"
    else:
        detail = payload.reason if isinstance(payload, ReviewPayload) else payload.attribution
    # Include immutable event identity even with native metadata: upstream IDs
    # may depend only on content, not on native metadata.
    return (f"{RECORD_HEADER}\nRule: {event.rule_id}\nEvent: {event.event_kind}"
            f"\nEvent ID: {event.event_id}\nDigest: {event.digest}\n{escape(detail, quote=False)}")


def record_data(event: ProceduralEvent) -> tuple[str, dict]:
    """One size gate for dry-run and append, including worst-case trailer."""
    if event.schema_version == 2:
        body = canonical_json(event_to_data(event))
        if len(body.encode("utf-8")) > 32 * 1024:
            raise ValueError("encoded procedural drawer exceeds 32 KiB")
        return body, {}
    body = _record_body(event)
    metadata = {"kind": "procedural_event", "schema_version": 1, "event": event_to_data(event)}
    if len(f"{body}\n\n<!--dreaming-meta: {canonical_json(metadata)}-->".encode("utf-8")) > 32 * 1024:
        raise ValueError("encoded procedural drawer exceeds 32 KiB")
    return body, metadata


def _wing(wing: str) -> str:
    if not isinstance(wing, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", wing):
        raise ValueError("an explicit canonical project wing is required")
    return wing


def _history(palace, wing: str, *, max_events: int = 5000):
    if type(max_events) is not int or not 1 <= max_events <= 5000:
        raise ValueError("max_events must be between 1 and 5000")
    rows = store_for(palace).list_room(_wing(wing), ROOM_EVENTS)
    return _checked_history(rows, max_events)


def _checked_history(rows, max_events=5000):
    if len(rows) > max_events:
        raise StorageIntegrity("procedural event limit exceeded; refusing partial history")
    if any(len(row.body.encode("utf-8")) > 32 * 1024 for row in rows):
        raise StorageIntegrity("encoded procedural drawer exceeds 32 KiB")
    history = event_history(rows)
    if any(row.metadata.get("added_by") != "dream-procedure" for row in rows):
        raise StorageIntegrity("procedural event author mismatch")
    if len({event.rule_id for event in history.events}) > 100:
        raise StorageIntegrity("procedural rule limit exceeded")
    return history


def read_events(palace: str, wing: str, *, max_events: int = 5000) -> list[ProceduralEvent]:
    """Complete, bounded, exact event read. Integrity errors never become []."""
    return list(_history(palace, wing, max_events=max_events).events)


def protected_drawer_ids(events: Iterable[ProceduralEvent]) -> set[str]:
    """All original/lineage drawer references, regardless of lifecycle status."""
    protected = set()
    for event in events:
        protected.update(ref.source_id for ref in event_evidence(event) if ref.source_kind == "drawer")
        if isinstance(event.payload, ProposalPayload):
            protected.update(event.payload.origin_drawer_ids)
        elif isinstance(event.payload, DreamVerdictPayload):
            protected.update(event.payload.evidence_refs)
        elif isinstance(event.payload, ReviewPayload) and event.payload.approval_ref:
            protected.add(event.payload.approval_ref)
    return protected


def reserved_family(meta):
    """A misplaced procedural marker cannot safely hide a referenced original."""
    matches = [family for family, (room, kind, author) in RECORD_MARKERS.items()
               if meta["room"] == room or meta.get("kind") == kind or meta.get("added_by") == author]
    if meta.get("added_by") == "dream-procedure-draft" and meta["room"] != ROOM_DRAFTS:
        raise StorageIntegrity("misplaced draft record")
    if not matches:
        return None
    if len(matches) != 1 or meta["room"] != RECORD_MARKERS[matches[0]][0]:
        raise StorageIntegrity("misplaced or conflicting reserved procedural record")
    return matches[0]


_maintenance = ContextVar("maintenance_protection", default=None)


@contextmanager
def maintenance_protection(palace, store, server, lease):
    """Freeze complete snapshot protection only for the lease that made the copy."""
    protected = frozenset(live_protected_drawer_ids(store))
    if lease is None or server._MCP_WRITER_LOCK_CM is not lease:
        raise ProtectionUnavailable("maintenance writer lease changed")
    token = _maintenance.set((os.path.realpath(palace), server, lease, protected))
    try:
        yield
    finally:
        _maintenance.reset(token)


def live_protected_drawer_ids(store) -> set[str] | frozenset[str]:
    """Global retention includes losing creations and physical evidence siblings."""
    try:
        store = store_for(store)
        if binding := _maintenance.get():
            path, server, lease, protected = binding
            if (store.palace_path != path or server._MCP_WRITER_LOCK_CM is not lease
                    or os.path.realpath(os.path.expanduser(server._config.palace_path)) != path):
                raise ProtectionUnavailable("maintenance palace binding changed")
            return protected
        protected, groups, events = set(), {}, {}
        with store.inventory() as inventory:
            for key, row in inventory.items():
                ids = {key, *row.get("chunk_ids", [])}
                if not groups.keys().isdisjoint(ids):
                    raise StorageIntegrity("ambiguous physical drawer identity")
                groups.update(dict.fromkeys(ids, ids))
                family = reserved_family(row["metadata"])
                if row["room"] in PROTECTED_ROOMS:
                    protected.update(ids)
                if family == "events":
                    event = store.get(key)
                    if (event.id != key or event.metadata["room"] != ROOM_EVENTS
                            or event.metadata["wing"] != row["wing"] or {key, *event.member_ids} != ids):
                        raise StorageIntegrity("event membership changed")
                    events.setdefault(row["wing"], []).append(event)
        for rows in events.values():
            for source in protected_drawer_ids(_checked_history(rows).retained):
                protected.update(groups.get(source, {source}))
        return protected
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        raise ProtectionUnavailable(f"protection_unavailable: {exc}") from exc


def exclude_protected_drawers(store, drawers: list[dict]) -> list[dict]:
    protected = live_protected_drawer_ids(store)
    return [d for d in drawers if d.get("room") not in PROTECTED_ROOMS and not is_procedural_record(d)
            and not protected.intersection([d["id"], *d.get("member_ids", [])])]


def verify_event_sources(palace: str, event: ProceduralEvent) -> None:
    """Legacy drawer text-integrity helper, NOT admission or publication.

    Kept for existing chunk-integrity callers. Raw evidence must use an explicit
    wing's EvidenceReader; this helper never opens a host session store.
    """
    from dream_metadata import content_hash, is_generated_observation
    for ref in event_evidence(event):
        if ref.source_kind != "drawer":
            raise ValueError("raw evidence requires a wing-scoped EvidenceReader")
        source = original_drawer(palace, ref.source_id)
        if source is None:
            raise ValueError(f"missing source drawer: {ref.source_id}")
        if is_generated_observation(source):
            raise ValueError(f"generated independent evidence: {ref.source_id}")
        text = source["text"]
        session, ambiguous = dream_palace._session_id_state(text)
        if ref.session_id is None or ambiguous or session != ref.session_id:
            raise ValueError(f"source session mismatch: {ref.source_id}")
        if content_hash(text) != ref.source_hash or not ref.quote.strip() or ref.quote not in text:
            raise ValueError(f"source hash/quote drift: {ref.source_id}")
    if isinstance(event.payload, ProposalPayload):
        for source_id in event.payload.origin_drawer_ids:
            if original_drawer(palace, source_id) is None:
                raise ValueError(f"missing origin drawer: {source_id}")


def _scope_check(event: ProceduralEvent, existing: list[ProceduralEvent]) -> None:
    definitions = [e.payload.definition for e in existing if e.rule_id == event.rule_id
                   and isinstance(e.payload, ProposalPayload)]
    if isinstance(event.payload, ProposalPayload):
        definitions.append(event.payload.definition)
    if not definitions:
        raise ValueError("missing proposal definition")
    if any(d != definitions[0] for d in definitions):
        raise ValueError("conflicting rule definitions")
    repository = definitions[0].scope.key
    if isinstance(event.payload, OutcomePayload) and event.payload.repository != repository:
        raise ValueError("outcome repository scope mismatch")
    if isinstance(event.payload, ReviewPayload) and event.payload.validation_packet.repository != repository:
        raise ValueError("review repository scope mismatch")


def _check_committed_time(events: Iterable[ProceduralEvent], event_id: str) -> None:
    # Filing time is only observable after publication. Retain the event for diagnosis.
    if any(e.event_id == event_id and violates_filing_time(e, policy=Policy()) for e in events):
        raise StorageIntegrity(f"future_event in committed history: {event_id}")


def append_event(palace: str | HubStore, wing: str, event: ProceduralEvent, *,
                 writer=None,
                 session_store: str | None = None,
                 preflight: Callable[[ProceduralEvent, Projection], None] | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> AppendResult:
    """Append through sanctioned handlers, then verify exact committed readback.

    Admission is mandatory even without the optional supplemental callback.
    Duplicate recognition precedes acquisition, freshness checks and capture.
    Sources are captured and read back before the event can be published.
    """
    wing = _wing(wing)
    event = parse_event(event_to_data(event))
    store = store_for(palace, writer)
    drawers = store.list_room(wing, ROOM_EVENTS)
    history = _checked_history(drawers)
    events = list(history.events)
    as_of = clock()
    projection = project_rules(events, as_of=as_of, policy=Policy())
    prior = [e for e in history.retained if e.event_id == event.event_id]
    if prior:
        if any(e.digest != event.digest for e in prior):
            raise ValueError("event ID already has a different digest")
        _check_committed_time(prior, event.event_id)
        keys = {e.drawer_id for e in prior}
        return AppendResult("already_exists", event.event_id,
                            tuple(pid for d in drawers if d.id in keys for pid in d.member_ids), projection)
    _scope_check(event, events)
    if len(drawers) >= Policy().max_events:
        raise ValueError("procedural event limit exceeded")
    from dream_procedural_validate import AdmissionReader, EvidenceReader, preflight_event
    reader = AdmissionReader(store, wing, session_store)
    preflight_event(event, projection=projection, evidence_reader=reader, as_of=as_of)
    reader.preflight_captures(at=as_of, actor=event.session_id)
    if preflight is not None:
        preflight(event, projection)
    body, metadata = record_data(event)
    warnings = reader.persist(writer=store, at=as_of, actor=event.session_id)
    # No prewrite memoized result or original-input fallback at publication.
    preflight_event(event, projection=projection,
                    evidence_reader=EvidenceReader(store, wing), as_of=as_of)
    heads = (frozenset(event.payload.parent_review_ids)
             if isinstance(event.payload, ReviewPayload) else None)
    result = store.append(wing, ROOM_EVENTS, body, metadata, expected_heads=heads)
    readback = store.list_room(wing, ROOM_EVENTS)
    after = _checked_history(readback)
    committed = [d for d in readback if d.id == result.drawer_id]
    if (not committed or not {(d.id, d.sha256) for d in drawers} <= {(d.id, d.sha256) for d in readback}
            or not any(e.digest == event.digest and e.drawer_id == result.drawer_id for e in after.retained)):
        raise RuntimeError("procedural append readback failed; retry the same event artifact")
    projection = project_rules(after.events, as_of=as_of, policy=Policy())
    _check_committed_time(after.retained, event.event_id)
    return AppendResult("appended" if result.created else "already_exists", event.event_id,
                        committed[0].member_ids, projection, warnings)
