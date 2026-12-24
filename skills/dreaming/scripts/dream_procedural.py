"""Immutable procedural contracts and pure, order-independent projection.

Repository keys are NFC, outer-trimmed and lowercase. Normative text is NFC
and outer-trimmed, never case-folded. Scores describe observed usefulness, not
truth or probability. No clock, storage, embedding, or KG access occurs here.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import datetime, timedelta, timezone
import math
import re
from types import MappingProxyType
from typing import Any, Iterable, Literal
import unicodedata
from uuid import UUID

from dream_metadata import canonical_json, content_hash

RuleType = Literal["rule", "anti_pattern"]
Category = Literal["debugging", "testing", "architecture", "workflow", "documentation",
                   "integration", "security", "performance"]
EventKind = Literal["proposal", "review", "outcome", "dream_verdict", "dream_proposal"]
Verdict = Literal["approve", "hold", "retire", "replace"]
DreamVerdict = Literal["holds", "weakened", "needs_review"]
Polarity = Literal["helpful", "harmful", "neutral"]
DispositionKind = Literal["supports", "contradicts", "not_applicable", "invalid"]
Maturity = Literal["candidate", "established", "proven"]


@dataclass(frozen=True)
class RepositoryScope:
    kind: Literal["repository"]
    key: str


@dataclass(frozen=True)
class RuleDefinition:
    rule_type: RuleType
    statement: str
    scope: RepositoryScope
    category: Category
    applies_when: str
    exceptions: tuple[str, ...]


@dataclass(frozen=True)
class EvidenceReference:
    source_kind: Literal["drawer", "session_turn"]
    source_id: str
    session_id: str | None
    quote: str
    source_hash: str
    turn_index: int | None = None
    field: Literal["user_message", "assistant_response"] | None = None


@dataclass(frozen=True)
class ValidationPacket:
    rule_id: str
    repository: str
    validated_at: datetime
    queries: tuple[str, ...]
    evidence: tuple[EvidenceReference, ...]


@dataclass(frozen=True)
class EvidenceDisposition:
    evidence_id: str
    disposition: DispositionKind
    reason: str
    evidence: tuple[EvidenceReference, ...]


@dataclass(frozen=True)
class ProposalPayload:
    definition: RuleDefinition
    origin_drawer_ids: tuple[str, ...]
    evidence: tuple[EvidenceReference, ...]


@dataclass(frozen=True)
class ReviewPayload:
    verdict: Verdict
    parent_review_ids: tuple[str, ...]
    validation_packet: ValidationPacket
    validation_digest: str
    dispositions: tuple[EvidenceDisposition, ...]
    acknowledged_evidence_ids: tuple[str, ...]
    reason: str
    replacement_rule_id: str | None
    approval_ref: str | None = None


@dataclass(frozen=True)
class OutcomePayload:
    outcome: Polarity
    observation_id: str
    source_session_id: str
    repository: str
    observed_at: datetime
    evidence: tuple[EvidenceReference, ...]
    attribution: str


@dataclass(frozen=True)
class DreamVerdictPayload:
    verdict: DreamVerdict
    dream_run_id: str
    evidence_refs: tuple[str, ...]
    observed_at: datetime
    kind: Literal["dream_verdict"] = "dream_verdict"
    origin: Literal["dream"] = "dream"


@dataclass(frozen=True)
class DreamProposalPayload:
    action: Literal["replace", "retire", "maturity"]
    replacement_rule_id: str | None
    reason: str
    dream_run_id: str
    kind: Literal["dream_proposal"] = "dream_proposal"
    status: Literal["pending_approval"] = "pending_approval"


@dataclass(frozen=True)
class ProceduralEvent:
    schema_version: int
    event_id: str
    rule_id: str
    event_kind: EventKind
    recorded_at: datetime
    actor_kind: Literal["agent", "human"]
    session_id: str
    payload: ProposalPayload | ReviewPayload | OutcomePayload | DreamVerdictPayload | DreamProposalPayload
    digest: str
    drawer_id: str | None = None
    filed_at: datetime | None = field(default=None, compare=False)
    authored_at_source: str = field(default="unknown", compare=False)
    unverified_copy: bool = field(default=False, compare=False)

    @property
    def date_unverified(self) -> bool:
        return self.unverified_copy or self.filed_at is None or self.authored_at_source == "unknown"

    def same_drawer_snapshot(self, other: ProceduralEvent) -> bool:
        return (self == other and self.filed_at == other.filed_at
                and self.authored_at_source == other.authored_at_source)


def fold_event_copy(first: ProceduralEvent, other: ProceduralEvent) -> ProceduralEvent:
    """Identical signed clocks must satisfy every filing, hence the earliest bound."""
    def order(event):
        return (event.filed_at is None, event.filed_at, event.drawer_id is None,
                event.drawer_id, event.authored_at_source)

    earliest = min((first, other), key=order)
    return replace(earliest, unverified_copy=first.date_unverified or other.date_unverified)


def policy_version(number: int) -> str:
    return f"procedural-v{number}"


POLICY_V2_VERSION = policy_version(2)


@dataclass(frozen=True)
class Policy:
    version: str = POLICY_V2_VERSION
    half_life_days: float = 90
    harmful_multiplier: float = 4
    established_helpful: float = 3
    established_sessions: int = 3
    proven_helpful: float = 10
    proven_sessions: int = 10
    max_events: int = 5000
    max_rules: int = 100
    band_high_days: int = 7
    band_low_days: int = 30
    future_skew_s: int = 300
    min_similarity: Mapping[str, float] = field(
        default_factory=lambda: {"all-MiniLM-L6-v2": 0.25}, hash=False)
    outcome_half_life_days: int = 90

    def __post_init__(self):
        if self.version != POLICY_V2_VERSION:
            raise ValueError("unsupported procedural policy")
        for name in ("half_life_days", "harmful_multiplier",
                     "established_helpful", "proven_helpful"):
            value = getattr(self, name)
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"invalid policy {name}")
        for name in ("established_sessions", "proven_sessions", "max_events", "max_rules",
                     "band_high_days", "band_low_days", "outcome_half_life_days"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"invalid policy {name}")
        if self.band_high_days >= self.band_low_days:
            raise ValueError("invalid policy band_high_days must be less than band_low_days")
        if type(self.future_skew_s) is not int or self.future_skew_s < 0:
            raise ValueError("invalid policy future_skew_s")
        if not isinstance(self.min_similarity, Mapping):
            raise ValueError("invalid policy min_similarity")
        thresholds = dict(self.min_similarity)
        for model, threshold in thresholds.items():
            if (not isinstance(model, str) or not model.strip()
                    or type(threshold) not in (int, float) or not 0 <= threshold <= 1):
                raise ValueError("invalid policy min_similarity")
        object.__setattr__(self, "min_similarity", MappingProxyType(thresholds))


def load_policy(packet: Mapping) -> Policy:
    """Only the version is transported; packets cannot override local thresholds."""
    if not isinstance(packet, Mapping) or packet.get("policy_version") != POLICY_V2_VERSION:
        raise ValueError("unsupported procedural policy")
    return Policy()


@dataclass(frozen=True)
class ScoreTerm:
    event_id: str
    source_session_id: str
    outcome: Polarity
    observed_at: datetime
    weight: float


@dataclass(frozen=True)
class ScoreBreakdown:
    helpful: float
    harmful: float
    effective_score: float
    helpful_sessions: int
    harmful_sessions: int
    terms: tuple[ScoreTerm, ...]


@dataclass(frozen=True)
class ProjectionError:
    code: str
    rule_ids: tuple[str, ...]
    event_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class PendingProposal:
    event_id: str
    drawer_id: str | None


@dataclass(frozen=True)
class RuleProjection:
    rule_id: str
    definition: RuleDefinition | None
    events: tuple[ProceduralEvent, ...]
    review_heads: tuple[str, ...]
    dispositions: tuple[EvidenceDisposition, ...]
    latest_validation: datetime | None
    score: ScoreBreakdown
    maturity: Maturity
    eligible: bool
    suppression_reasons: tuple[str, ...]
    latest_dream_verdict: DreamVerdict | None = None
    pending_proposals: tuple[PendingProposal, ...] = ()

    @property
    def confidence_cap(self) -> Literal["low"] | None:
        return "low" if self.latest_dream_verdict in ("needs_review", "weakened") else None


@dataclass(frozen=True)
class Projection:
    rules: tuple[RuleProjection, ...]
    errors: tuple[ProjectionError, ...]
    duplicate_count: int = 0

    @property
    def needs_review(self) -> tuple[str, ...]:
        return tuple(rule.rule_id for rule in self.rules if rule.latest_dream_verdict == "needs_review")


def _object(data: Any, required: set[str], optional: set[str] = frozenset()) -> dict:
    if not isinstance(data, dict) or not required <= data.keys() or data.keys() - required - optional:
        raise ValueError(f"expected exactly fields {sorted(required)} (optional {sorted(optional)})")
    return data


def _text(value: Any, name: str, maximum: int | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be nonblank text")
    normalized = unicodedata.normalize("NFC", value.strip())
    if maximum is not None and len(normalized) > maximum:
        raise ValueError(f"{name} exceeds {maximum} characters")
    return normalized


def _enum(value: Any, choices: tuple[str, ...], name: str):
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"invalid {name}: {value!r}")
    return value


def _list(value: Any, name: str, *, nonempty: bool = False) -> list:
    if not isinstance(value, list) or (nonempty and not value):
        raise ValueError(f"{name} must be {'nonempty ' if nonempty else ''}list")
    return value


def _strings(value: Any, name: str) -> tuple[str, ...]:
    result = tuple(_text(v, name) for v in _list(value, name))
    if len(result) != len(set(result)):
        raise ValueError(f"duplicate {name}")
    return result


def _hash(value: Any, name: str = "hash") -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError(f"invalid {name}")
    return value


def _rule_id(value: Any) -> str:
    if not isinstance(value, str) or not value.startswith("proc:"):
        raise ValueError("invalid rule_id")
    _hash(value[5:], "rule_id")
    return value


def _uuid(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("event ID must be UUID text")
    if str(UUID(value)) != value:
        raise ValueError("event ID must be canonical UUID text")
    return value


def repository_key(value: Any) -> str:
    key = _text(value, "repository").lower()
    if not re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", key):
        raise ValueError("repository must be owner/repository")
    return key


def utc_datetime(value: Any) -> datetime:
    if isinstance(value, str):
        if "T" not in value:
            raise ValueError("timestamp must include date, time and UTC offset")
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be explicit UTC")
    return value.astimezone(timezone.utc)


def parse_definition(data: Any) -> RuleDefinition:
    if isinstance(data, RuleDefinition):
        data = _data(data)
    d = _object(data, {"rule_type", "statement", "scope", "category", "applies_when", "exceptions"})
    scope = _object(d["scope"], {"kind", "key"})
    _enum(scope["kind"], ("repository",), "scope")
    return RuleDefinition(
        _enum(d["rule_type"], ("rule", "anti_pattern"), "rule_type"),
        _text(d["statement"], "statement", 800),
        RepositoryScope("repository", repository_key(scope["key"])),
        _enum(d["category"], ("debugging", "testing", "architecture", "workflow",
                             "documentation", "integration", "security", "performance"), "category"),
        _text(d["applies_when"], "applies_when", 800),
        tuple(sorted(_strings(d["exceptions"], "exceptions"))))


def canonical_rule_id(definition: RuleDefinition | dict) -> str:
    return "proc:" + content_hash(canonical_json(_data(parse_definition(definition))))


def _evidence(data: Any) -> tuple[EvidenceReference, ...]:
    result = []
    sessions = {}
    for value in _list(data, "evidence", nonempty=True):
        d = _object(value, {"source_kind", "source_id", "session_id", "quote", "source_hash"},
                    {"turn_index", "field"})
        kind = _enum(d["source_kind"], ("drawer", "session_turn"), "source_kind")
        session = None if d["session_id"] is None else _text(d["session_id"], "session_id")
        index, field = d.get("turn_index"), d.get("field")
        if kind == "session_turn":
            if type(index) is not int or index < 0 or session is None:
                raise ValueError("session evidence requires original session and nonnegative turn index")
            field = _enum(field, ("user_message", "assistant_response"), "turn field")
            if d["source_id"] != session:
                raise ValueError("session turn source_id must be the original session_id")
        elif index is not None or field is not None:
            raise ValueError("drawer evidence cannot name a turn")
        quote = d["quote"]
        _text(quote, "quote")
        source_key = (kind, d["source_id"])
        if source_key in sessions and sessions[source_key] != session:
            raise ValueError("conflicting source session attribution")
        sessions[source_key] = session
        result.append(EvidenceReference(kind, _text(d["source_id"], "source_id"), session,
                                        quote, _hash(d["source_hash"]), index, field))
    return tuple(result)


def _packet(data: Any) -> ValidationPacket:
    d = _object(data, {"rule_id", "repository", "validated_at", "queries", "evidence"})
    queries = _strings(d["queries"], "queries")
    if not queries:
        raise ValueError("validation packet needs explicit queries")
    return ValidationPacket(_rule_id(d["rule_id"]), repository_key(d["repository"]),
                            utc_datetime(d["validated_at"]), queries, _evidence(d["evidence"]))


def _data(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat().replace("+00:00", "Z")
    if isinstance(value, EvidenceReference):
        result = {f.name: _data(getattr(value, f.name)) for f in fields(value)}
        if value.source_kind == "drawer":
            del result["turn_index"]
            del result["field"]
        return result
    if is_dataclass(value) and not isinstance(value, type):
        result = {f.name: _data(getattr(value, f.name)) for f in fields(value)}
        if isinstance(value, ProceduralEvent):
            # Neither the locator nor the storage clocks belong to the signed envelope.
            for name in ("drawer_id", "filed_at", "authored_at_source", "unverified_copy"):
                del result[name]
        if isinstance(value, ReviewPayload) and value.approval_ref is None:
            del result["approval_ref"]  # Preserve canonical v1 reviews and their digests.
        return result
    if isinstance(value, MappingProxyType):
        return dict(value)
    if isinstance(value, tuple):
        return [_data(v) for v in value]
    return value


def event_to_data(event: ProceduralEvent) -> dict:
    """Return the canonical JSON-compatible envelope (no storage fields)."""
    return _data(event)


def to_data(value: Any) -> Any:
    """JSON-compatible representation for typed packets, scores and projections."""
    return _data(value)


def _replacement(action: str, target: Any) -> str | None:
    if action == "replace":
        return _rule_id(target)
    if target is not None:
        raise ValueError("only replace may specify replacement_rule_id")
    return None


def parse_event(data: dict, *, drawer_id: str | None = None, filed_at: datetime | None = None,
                authored_at_source: str = "unknown") -> ProceduralEvent:
    """Strict versioned parser; digest covers the canonical normalized envelope.

    Kind payload field names are the corresponding frozen dataclass fields.
    Evidence uses source_id=session_id for session_turn, with turn_index/field.
    Quotes are kept byte-for-byte; only normative identity text is normalized.
    The store supplies the actual drawer_id and date metadata separately.
    """
    d = _object(data, {"schema_version", "event_id", "rule_id", "event_kind", "recorded_at",
                       "actor_kind", "session_id", "payload", "digest"})
    if len(canonical_json(d).encode("utf-8")) > 32 * 1024:
        raise ValueError("event exceeds 32 KiB")
    version = d["schema_version"]
    if type(version) is not int or version not in (1, 2):
        raise ValueError("unknown schema version")
    raw = {k: v for k, v in d.items() if k != "digest"}
    if _hash(d["digest"], "digest") != content_hash(canonical_json(raw)):
        raise ValueError("event digest mismatch")
    kinds = (("proposal", "review", "outcome") if version == 1
             else ("dream_verdict", "dream_proposal", "review"))
    kind = _enum(d["event_kind"], kinds, "event_kind")
    actor = _enum(d["actor_kind"], ("agent", "human"), "actor_kind")
    at = utc_datetime(d["recorded_at"])
    rule_id = _rule_id(d["rule_id"])
    if kind == "proposal":
        p = _object(d["payload"], {"definition", "origin_drawer_ids", "evidence"})
        definition = parse_definition(p["definition"])
        if rule_id != canonical_rule_id(definition):
            raise ValueError("definition rule_id mismatch")
        payload = ProposalPayload(definition, _strings(p["origin_drawer_ids"], "origin_drawer_ids"),
                                  _evidence(p["evidence"]))
    elif kind == "review":
        required = {"verdict", "parent_review_ids", "validation_packet", "validation_digest",
                    "dispositions", "acknowledged_evidence_ids", "reason", "replacement_rule_id"}
        if version == 2:
            required.add("approval_ref")
        p = _object(d["payload"], required)
        packet = _packet(p["validation_packet"])
        if packet.rule_id != rule_id or packet.validated_at > at:
            raise ValueError("invalid validation packet scope/time")
        packet_digest = _hash(p["validation_digest"], "validation_digest")
        if packet_digest != content_hash(canonical_json(p["validation_packet"])):
            raise ValueError("validation packet digest mismatch")
        dispositions = []
        for value in _list(p["dispositions"], "dispositions"):
            v = _object(value, {"evidence_id", "disposition", "reason", "evidence"})
            dispositions.append(EvidenceDisposition(
                _text(v["evidence_id"], "evidence_id"),
                _enum(v["disposition"], ("supports", "contradicts", "not_applicable", "invalid"),
                      "disposition"), _text(v["reason"], "disposition reason"), _evidence(v["evidence"])))
        if len({v.evidence_id for v in dispositions}) != len(dispositions):
            raise ValueError("duplicate evidence disposition")
        verdict = _enum(p["verdict"], ("approve", "hold", "retire", "replace"), "verdict")
        replacement = _replacement(verdict, p["replacement_rule_id"])
        approval_ref = None
        if version == 2:
            _enum(actor, ("human",), "approval actor")
            _enum(verdict, ("replace", "retire"), "approval verdict")
            approval_ref = _text(p["approval_ref"], "approval_ref")
        parents = tuple(_uuid(v) for v in _strings(p["parent_review_ids"], "parent_review_ids"))
        payload = ReviewPayload(verdict, parents, packet, packet_digest, tuple(dispositions),
                                _strings(p["acknowledged_evidence_ids"], "acknowledged_evidence_ids"),
                                _text(p["reason"], "reason"), replacement, approval_ref)
    elif kind == "dream_proposal":
        p = _object(d["payload"], {"kind", "action", "replacement_rule_id", "reason",
                                   "dream_run_id", "status"})
        _enum(actor, ("agent",), "dream actor")
        _enum(p["kind"], (kind,), "payload kind")
        _enum(p["status"], ("pending_approval",), "proposal status")
        action = _enum(p["action"], ("replace", "retire", "maturity"), "proposal action")
        payload = DreamProposalPayload(action, _replacement(action, p["replacement_rule_id"]),
                                       _text(p["reason"], "reason"),
                                       _text(p["dream_run_id"], "dream_run_id"))
    elif kind == "dream_verdict":
        p = _object(d["payload"], {"kind", "verdict", "dream_run_id", "evidence_refs",
                                   "observed_at", "origin"})
        _enum(actor, ("agent",), "dream actor")
        _enum(p["kind"], (kind,), "payload kind")
        _enum(p["origin"], ("dream",), "origin")
        refs = _strings(p["evidence_refs"], "evidence_refs")
        if not refs:
            raise ValueError("dream verdict requires evidence references")
        observed = utc_datetime(p["observed_at"])
        if observed > at:
            raise ValueError("future observation relative to recording")
        payload = DreamVerdictPayload(
            _enum(p["verdict"], ("holds", "weakened", "needs_review"), "dream verdict"),
            _text(p["dream_run_id"], "dream_run_id"), refs, observed)
    else:
        p = _object(d["payload"], {"outcome", "observation_id", "source_session_id", "repository",
                                   "observed_at", "evidence", "attribution"})
        observed = utc_datetime(p["observed_at"])
        if observed > at:
            raise ValueError("future observation relative to recording")
        payload = OutcomePayload(
            _enum(p["outcome"], ("helpful", "harmful", "neutral"), "outcome"),
            _text(p["observation_id"], "observation_id"),
            _text(p["source_session_id"], "source_session_id"), repository_key(p["repository"]),
            observed, _evidence(p["evidence"]), _text(p["attribution"], "attribution"))
        if any(ref.session_id is not None and ref.session_id != payload.source_session_id
               for ref in payload.evidence):
            raise ValueError("outcome source session mismatch")
    if drawer_id is not None and _text(drawer_id, "drawer_id") != drawer_id:
        raise ValueError("noncanonical drawer_id")
    event = ProceduralEvent(version, _uuid(d["event_id"]), rule_id, kind, at, actor,
                            _text(d["session_id"], "session_id"), payload, d["digest"], drawer_id,
                            utc_datetime(filed_at) if filed_at is not None else None, authored_at_source)
    # Re-encoding must be stable; otherwise a retry could change its digest.
    canonical = event_to_data(event)
    if canonical != d:
        raise ValueError("event must use canonical normalized values")
    return event


def event_evidence(event: ProceduralEvent) -> tuple[EvidenceReference, ...]:
    payload = event.payload
    if isinstance(payload, (DreamVerdictPayload, DreamProposalPayload)):
        return ()
    if isinstance(payload, ReviewPayload):
        return payload.validation_packet.evidence + tuple(
            ref for disposition in payload.dispositions for ref in disposition.evidence)
    return payload.evidence


def violates_filing_time(event: ProceduralEvent, *, policy: Policy) -> bool:
    """Storage chronology is independent of the clock used to replay an exact retry."""
    if event.filed_at is None:
        return False
    if isinstance(event.payload, ReviewPayload):
        skew = event.payload.validation_packet.validated_at - event.filed_at
        return skew.total_seconds() > policy.future_skew_s
    return isinstance(event.payload, OutcomePayload) and event.payload.observed_at > event.filed_at


def _future_event(event: ProceduralEvent, as_of: datetime, policy: Policy) -> bool:
    return event.recorded_at > as_of or violates_filing_time(event, policy=policy)


def _validation_time(review: ProceduralEvent) -> datetime:
    validated = review.payload.validation_packet.validated_at
    return min(validated, review.filed_at) if review.filed_at is not None else validated


def last_reviewed_at(rule: RuleProjection, *, as_of: datetime) -> datetime | None:
    """Confidence clock only. A dream observation never confers approval."""
    dates = []
    for event in rule.events:
        if event.recorded_at > as_of:
            continue
        if (isinstance(event.payload, ReviewPayload) and event.actor_kind == "human"
                and event.payload.verdict == "approve"):
            dates.append(_validation_time(event))
        elif (isinstance(event.payload, DreamVerdictPayload) and event.payload.verdict == "holds"
              and event.filed_at is not None and event.filed_at <= as_of):
            dates.append(event.filed_at)
    return max(dates, default=None)


@dataclass(frozen=True)
class Confidence:
    band: Literal["high", "medium", "low"]
    reasons: list[str]


def confidence_band(rule: RuleProjection, *, as_of: datetime, policy: Policy) -> Confidence:
    """Grade a projection at its assessment time, independently of eligibility."""
    as_of = utc_datetime(as_of)
    last = last_reviewed_at(rule, as_of=as_of)
    low, caps = [], []
    if last is None:
        low.append("never reviewed")
    elif as_of - last > timedelta(days=policy.band_low_days):
        low.append(f"review older than {policy.band_low_days} days")
    elif as_of - last > timedelta(days=policy.band_high_days):
        caps.append(f"review older than {policy.band_high_days} days")
    if rule.confidence_cap == "low":
        low.append(rule.latest_dream_verdict)
    # Use the same session winners and original decay anchors as maturity.
    recent = math.fsum(
        term.weight if term.outcome == "helpful" else -policy.harmful_multiplier * term.weight
        for term in rule.score.terms if as_of - term.observed_at <= timedelta(days=30))
    if recent < 0:
        low.append("net-negative recent outcomes")
    if rule.maturity == "candidate":
        caps.append("candidate")
    if not rule.eligible:
        caps.extend(rule.suppression_reasons)
    if any(e.date_unverified for e in rule.events):
        caps.append("date_unverified")
    if low or caps:
        return Confidence("low" if low else "medium", low + caps)
    return Confidence("high", [f"reviewed within {policy.band_high_days} days", rule.maturity])


def score_outcomes(outcomes: Iterable[ProceduralEvent], *, as_of: datetime,
                   policy: Policy) -> ScoreBreakdown:
    as_of = utc_datetime(as_of)
    sessions: dict[str, list[ProceduralEvent]] = {}
    ids = {}
    for event in outcomes:
        if not isinstance(event.payload, OutcomePayload):
            raise ValueError("score_outcomes accepts only outcome events")
        if event.event_id in ids and ids[event.event_id] != event.digest:
            raise ValueError("conflicting event ID")
        ids[event.event_id] = event.digest
        if event.payload.observed_at > as_of or _future_event(event, as_of, policy):
            raise ValueError("future outcome")
        sessions.setdefault(event.payload.source_session_id, []).append(event)
    terms = []
    for session, events in sorted(sessions.items()):
        harmful = [e for e in events if e.payload.outcome == "harmful"]
        helpful = [e for e in events if e.payload.outcome == "helpful"]
        winners = harmful or helpful
        if not winners:
            continue
        winner = min(winners, key=lambda e: (e.payload.observed_at, e.event_id))
        age_days = (as_of - winner.payload.observed_at).total_seconds() / 86400
        weight = 2 ** (-age_days / policy.half_life_days)
        terms.append(ScoreTerm(winner.event_id, session, winner.payload.outcome,
                               winner.payload.observed_at, weight))
    helpful = math.fsum(t.weight for t in terms if t.outcome == "helpful")
    harmful = math.fsum(t.weight for t in terms if t.outcome == "harmful")
    return ScoreBreakdown(helpful, harmful, helpful - policy.harmful_multiplier * harmful,
                          sum(t.outcome == "helpful" for t in terms),
                          sum(t.outcome == "harmful" for t in terms), tuple(terms))


def _cyclic_nodes(edges: dict[str, set[str]]) -> set[str]:
    """Bounded reachability; mark cycle participants, not unrelated ancestors."""
    cyclic = set()
    for start in edges:
        pending = list(edges[start])
        seen = set()
        while pending:
            node = pending.pop()
            if node == start:
                cyclic.add(start)
                break
            if node in seen:
                continue
            seen.add(node)
            pending.extend(edges.get(node, set()) - seen)
    return cyclic


def _review_dispositions(reviews: dict[str, ProceduralEvent], head: str
                         ) -> tuple[tuple[EvidenceDisposition, ...], bool]:
    """Propagate reviewed dispositions along the DAG, never by filing order.

    A descendant overrides its ancestors explicitly. Independent dispositions
    require a joining review's explicit resolution when they disagree.
    """
    ancestors = {}
    for eid in reviews:
        seen = set()
        pending = list(reviews[eid].payload.parent_review_ids)
        while pending:
            parent = pending.pop()
            if parent not in seen and parent in reviews:
                seen.add(parent)
                pending.extend(reviews[parent].payload.parent_review_ids)
        ancestors[eid] = seen
    candidates: dict[str, list[tuple[str, EvidenceDisposition]]] = {}
    for eid in ancestors[head] | {head}:
        event = reviews[eid]
        for disposition in event.payload.dispositions:
            candidates.setdefault(disposition.evidence_id, []).append((eid, disposition))
    result = []
    conflicted = False
    for _, alternatives in sorted(candidates.items()):
        maximal = [(eid, d) for eid, d in alternatives
                   if not any(eid in ancestors[other] for other, _ in alternatives)]
        if len({d.disposition for _, d in maximal}) > 1:
            conflicted = True
        elif maximal:
            result.append(min(maximal, key=lambda item: item[0])[1])
    return tuple(result), conflicted


def adverse_evidence_ids(events: Iterable[ProceduralEvent]) -> set[str]:
    """Adverse history survives later review verdicts and relabeling."""
    adverse = set()
    for event in events:
        if isinstance(event.payload, OutcomePayload) and event.payload.outcome == "harmful":
            adverse.add(event.event_id)
        elif isinstance(event.payload, ReviewPayload):
            adverse.update(d.evidence_id for d in event.payload.dispositions
                           if d.disposition == "contradicts")
    return adverse


def _pending_proposals(group: list[ProceduralEvent], drawers: dict[str, ProceduralEvent],
                       reviews: Iterable[ProceduralEvent]
                       ) -> tuple[PendingProposal, ...]:
    """Resolve adoptions by actual drawer, independently of listing order."""
    proposals = [e for e in group if isinstance(e.payload, DreamProposalPayload)]
    first_request = {}
    for proposal in proposals:
        action = proposal.payload.action, proposal.payload.replacement_rule_id
        first_request.setdefault(action, proposal.recorded_at)
    adopted = set()
    for review in reviews:
        payload = review.payload
        if payload.verdict not in ("replace", "retire"):
            continue
        ref = payload.approval_ref
        if ref is None:
            # Legacy terminal reviews remain valid, but cannot bypass a pending request.
            requested = first_request.get((payload.verdict, payload.replacement_rule_id))
            if requested is not None and requested <= review.recorded_at:
                raise ValueError("terminal review requires a dream proposal approval_ref")
            continue
        proposal = drawers.get(ref)
        if (proposal is None or proposal.rule_id != review.rule_id
                or not isinstance(proposal.payload, DreamProposalPayload)
                or proposal.recorded_at > review.recorded_at
                or proposal.payload.action != payload.verdict
                or proposal.payload.replacement_rule_id != payload.replacement_rule_id):
            raise ValueError("approval_ref must cite a matching prior dream proposal drawer")
        adopted.add(ref)
    return tuple(PendingProposal(e.event_id, e.drawer_id) for e in proposals if e.drawer_id not in adopted)


def project_rules(events: Iterable[ProceduralEvent], *, as_of: datetime,
                  policy: Policy) -> Projection:
    as_of = utc_datetime(as_of)
    groups: dict[str, list[ProceduralEvent]] = {}
    by_event: dict[str, dict[str, ProceduralEvent]] = {}
    drawers: dict[str, ProceduralEvent] = {}
    dream_drawers = set()
    duplicates = 0
    for index, event in enumerate(events):
        if index >= policy.max_events:
            return Projection((), (ProjectionError("event_limit", ()),))
        parsed = parse_event(event_to_data(event), drawer_id=event.drawer_id,
                             filed_at=event.filed_at, authored_at_source=event.authored_at_source)
        event = replace(parsed, unverified_copy=True) if event.unverified_copy else parsed
        if event.drawer_id is not None:
            if isinstance(event.payload, (DreamVerdictPayload, DreamProposalPayload)):
                dream_drawers.add(event.drawer_id)
            if not event.same_drawer_snapshot(drawers.setdefault(event.drawer_id, event)):
                raise ValueError("ambiguous event drawer_id")
        copies = by_event.setdefault(event.event_id, {})
        if event.digest in copies:
            locator = copies[event.digest].drawer_id
            if isinstance(event.payload, DreamProposalPayload) and locator != event.drawer_id:
                raise ValueError("ambiguous proposal drawer_id")
            duplicates += 1
            event = fold_event_copy(copies[event.digest], event)
        copies[event.digest] = event
    for copies in by_event.values():
        for event in copies.values():
            if dream_drawers and any(ref.source_kind == "drawer" and ref.source_id in dream_drawers
                                     for ref in event_evidence(event)):
                raise ValueError("dream drawer cannot supply original evidence")
            groups.setdefault(event.rule_id, []).append(event)
    if len(groups) > policy.max_rules:
        return Projection((), (ProjectionError("rule_limit", tuple(sorted(groups))),), duplicates)
    errors = []
    reasons: dict[str, set[str]] = {rid: set() for rid in groups}
    for event_id, copies in sorted(by_event.items()):
        if len(copies) > 1:
            affected = tuple(sorted({e.rule_id for e in copies.values()}))
            errors.append(ProjectionError("event_id_conflict", affected, (event_id,)))
            for rid in affected:
                reasons[rid].add("event_id_conflict")
    for group in groups.values():
        group.sort(key=lambda e: (e.recorded_at, e.drawer_id or e.event_id, e.event_id, e.digest))
    # Retain future adoptions for integrity diagnostics, not for heads or terminal effects.
    reviews_by_rule = {
        rid: [e for e in group if isinstance(e.payload, ReviewPayload)
              and (e.payload.approval_ref is None or not _future_event(e, as_of, policy))]
        for rid, group in groups.items()}
    replacement_edges = {rid: {e.payload.replacement_rule_id for e in reviews
                                if e.payload.replacement_rule_id is not None}
                         for rid, reviews in reviews_by_rule.items()}
    for rid in _cyclic_nodes(replacement_edges):
        reasons[rid].add("replacement_cycle")
    states = []
    for rid, group in sorted(groups.items()):
        suppressed = reasons[rid]
        future = [e for e in group if _future_event(e, as_of, policy)]
        if future:
            suppressed.add("future_event")
            errors.append(ProjectionError("future_event", (rid,), tuple(e.event_id for e in future)))
        proposals = [e.payload.definition for e in group if isinstance(e.payload, ProposalPayload)]
        definition = proposals[0] if proposals else None
        if definition is None:
            suppressed.add("missing_definition")
        elif any(d != definition for d in proposals):
            suppressed.add("definition_conflict")
        pending = _pending_proposals(group, drawers, reviews_by_rule[rid])
        reviews = {e.event_id: e for e in reviews_by_rule[rid]}
        edges = {eid: set(e.payload.parent_review_ids) for eid, e in reviews.items()}
        referenced = set().union(*edges.values()) if edges else set()
        heads = tuple(sorted(set(reviews) - referenced))
        if referenced - reviews.keys():
            suppressed.add("missing_review_parent")
        if _cyclic_nodes(edges):
            suppressed.add("review_cycle")
        for e in reviews.values():
            if any(reviews[p].recorded_at > e.recorded_at for p in edges[e.event_id] if p in reviews):
                suppressed.add("review_time_order")
        if len(heads) > 1:
            suppressed.add("conflicted")
        if any(e.payload.verdict == "retire" for e in reviews.values()):
            suppressed.add("retired")
        if replacement_edges[rid]:
            suppressed.add("replaced")
            if replacement_edges[rid] - groups.keys():
                suppressed.add("missing_replacement")
        head = reviews[heads[0]] if len(heads) == 1 else None
        approved = head is not None and head.payload.verdict == "approve"
        if not approved:
            suppressed.add("unapproved")
        validation = _validation_time(head) if head else None
        dispositions, disposition_conflict = _review_dispositions(reviews, head.event_id) if head else ((), False)
        if disposition_conflict:
            suppressed.add("disposition_conflict")
        declared = {e.event_id for e in group if not isinstance(
            e.payload, (DreamVerdictPayload, DreamProposalPayload))} | {
            ref.source_id for e in group for ref in event_evidence(e)}
        for review in reviews.values():
            mentioned = set(review.payload.acknowledged_evidence_ids) | {
                d.evidence_id for d in review.payload.dispositions}
            if mentioned - declared:
                suppressed.add("missing_declared_evidence")
        outcomes = [e for e in group if isinstance(e.payload, OutcomePayload)]
        if definition is not None:
            if any(e.payload.repository != definition.scope.key for e in outcomes) or any(
                    e.payload.validation_packet.repository != definition.scope.key for e in reviews.values()):
                suppressed.add("scope_mismatch")
        ack = set(head.payload.acknowledged_evidence_ids) if approved else set()
        if adverse_evidence_ids(group) - ack:
            suppressed.add("unacknowledged_conflict")
        if any(d.disposition == "contradicts" for d in dispositions):
            suppressed.add("unresolved_conflict")
        # Only the current explicit approval can invalidate an adverse attribution.
        dismissed = {d.evidence_id for d in dispositions
                     if approved and d.evidence_id in ack and d.disposition in {"invalid", "not_applicable"}}
        harmful = [e for e in outcomes if e.payload.outcome == "harmful"]
        if any(e.event_id not in dismissed or (head and e.recorded_at > head.recorded_at) for e in harmful):
            suppressed.add("unresolved_harm")
        eligible_outcomes = [e for e in outcomes if e.event_id not in dismissed
                             and not _future_event(e, as_of, policy)]
        score = score_outcomes(eligible_outcomes, as_of=as_of, policy=policy)
        maturity: Maturity = "candidate"
        if score.effective_score > 0:
            if score.helpful_sessions >= policy.proven_sessions and score.helpful >= policy.proven_helpful:
                maturity = "proven"
            elif score.helpful_sessions >= policy.established_sessions and score.helpful >= policy.established_helpful:
                maturity = "established"
        latest = next((e.payload.verdict for e in reversed(group)
                       if isinstance(e.payload, DreamVerdictPayload) and e.recorded_at <= as_of), None)
        states.append(RuleProjection(rid, definition, tuple(group), heads, dispositions, validation,
                                     score, maturity, not suppressed, tuple(sorted(suppressed)),
                                     latest, pending))
    return Projection(tuple(states), tuple(sorted(errors, key=lambda e: (e.code, e.rule_ids, e.event_ids))),
                      duplicates)
