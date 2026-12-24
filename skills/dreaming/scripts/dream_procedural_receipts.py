"""Immutable, agent-reported history in sanctioned MemPalace drawers.

Receipts neither refresh rule eligibility nor grant consent, support or credit.
No host store, outcome ledger or secondary journal participates in this history.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import re

from mempalace.config import wing_aliases

from dream_metadata import canonical_json, decode_dream_metadata, strict_json
from dream_procedural import utc_datetime
from dream_procedural_delivery import (
    _object, _require, _text, _uuid, consent, hash_data, validate_context, validate_packet,
)
from dream_procedural_palace import _wing, LEGACY_ROOM_RECEIPTS
from dream_procedural_store import store_for
from dream_procedural_sources import _check_chunk_identity

ROOM = LEGACY_ROOM_RECEIPTS
KIND = "procedural_receipt"
AUTHOR = "dream-procedure-receipt"
HEADER = "Procedural receipt; agent-reported history, not current eligibility or helpfulness.\n"
NOTICE = "Agent-reported history; not current eligibility or helpfulness."
MAX_RECEIPTS = 5000
MAX_RECORD_BYTES = 64 * 1024
MAX_WRAPPER_BYTES = 4 * 1024
MAX_METADATA_BYTES = 2 * 1024
FIELDS = {"schema_version", "kind", "receipt_id", "record_type", "recorded_at", "authority",
          "context_digest", "receipt_permission_ref", "payload", "digest"}


class ReceiptOutcomeUnknown(RuntimeError):
    code = "receipt_outcome_unknown"


def now_utc():
    return datetime.now(timezone.utc)


def receipt_id(value, record_type=None):
    _text(value, "receipt_id")
    prefix, separator, occurrence = value.partition(":")
    _require(separator and prefix in ("delivery", "application")
             and (record_type is None or prefix == record_type), "invalid receipt_id type")
    _uuid(occurrence, "receipt occurrence")
    return value


def _shape(record, now, *, archived=False):
    _object(record, FIELDS, "receipt")
    _require(type(record["schema_version"]) is int and record["schema_version"] == 1,
             "invalid receipt schema_version")
    _require(record["kind"] == KIND and record["authority"] == "agent_reported",
             "invalid receipt kind/authority")
    _require(record["record_type"] in ("delivery", "application"), "invalid receipt record_type")
    receipt_id(record["receipt_id"], record["record_type"])
    _text(record["receipt_permission_ref"], "receipt_permission_ref")
    _require(isinstance(record["context_digest"], str)
             and re.fullmatch(r"[0-9a-f]{64}", record["context_digest"]), "invalid context digest")
    _require(isinstance(record["recorded_at"], str), "recorded_at must be UTC")
    recorded = utc_datetime(record["recorded_at"])
    _require(recorded <= utc_datetime(now), "future receipt recorded_at")
    payload = record["payload"]
    if record["record_type"] == "delivery":
        _object(payload, {"packet", "acknowledgment"}, "delivery payload")
        _require(payload["acknowledgment"] == "read_full_packet", "invalid acknowledgment")
        packet = validate_packet(payload["packet"], now, archived=archived)
        _require(record["receipt_id"] == "delivery:" + packet["request_id"],
                 "delivery ID does not match packet request")
        _require(record["context_digest"] == packet["context_digest"], "receipt context digest mismatch")
        _require(recorded >= utc_datetime(packet["guidance"]["as_of"]),
                 "receipt recorded before packet")
    else:
        _object(payload, {"delivery_receipt_id", "rule_id", "disposition", "action", "action_reference"},
                "application payload")
        receipt_id(payload["delivery_receipt_id"], "delivery")
        _require(isinstance(payload["rule_id"], str)
                 and re.fullmatch(r"proc:[0-9a-f]{64}", payload["rule_id"]), "invalid application rule_id")
        _require(payload["disposition"] in ("applied", "not_applied"), "invalid disposition")
        # For not_applied, action is the explicit reason; no second scope/reason ledger.
        _text(payload["action"], "performed action or nonapplication reason", chars=1600)
        if payload["action_reference"] is not None:
            _text(payload["action_reference"], "action_reference")
    _require(record["digest"] == hash_data({k: v for k, v in record.items() if k != "digest"}),
             "receipt digest mismatch")


def record_data(record, wing, *, native_metadata=None):
    """One UTF-8 encoder/budget for preparation, append, reads and restore.

    Count native metadata AND the fallback trailer, even if only one is stored.
    Native storage/chunk bookkeeping is also bounded when reading actual bytes.
    """
    _wing(wing)
    serialized = canonical_json(record)
    packet = (canonical_json(record["payload"]["packet"])
              if record["record_type"] == "delivery" else "")
    _require(len(serialized.encode("utf-8")) - len(packet.encode("utf-8")) <= MAX_WRAPPER_BYTES,
             "receipt wrapper exceeds 4 KiB")
    metadata = dict(kind=KIND, schema_version=1, receipt_id=record["receipt_id"],
                    digest=record["digest"], generated_summary=True)
    native = (dict(metadata, wing=wing, room=ROOM, added_by=AUTHOR)
              if native_metadata is None else native_metadata)
    trailer = "\n\n<!--dreaming-meta: " + canonical_json(metadata) + "-->"
    overhead = HEADER + trailer + canonical_json(native) + "\n"
    _require(len(overhead.encode("utf-8")) <= MAX_METADATA_BYTES, "receipt metadata/header exceeds 2 KiB")
    body = HEADER + serialized + "\n"
    _require(len((body + trailer + canonical_json(native)).encode("utf-8")) <= MAX_RECORD_BYTES,
             "encoded receipt exceeds 64 KiB")
    return body, metadata


def validate_receipt(record, now, *, parent=None, wing=None, archived=False):
    _shape(record, now, archived=archived)
    if record["record_type"] == "delivery":
        context = record["payload"]["packet"]["context"]
    else:
        _require(parent is not None and parent.get("record_type") == "delivery",
                 "application delivery parent is missing")
        validate_receipt(parent, now, archived=archived)
        payload = record["payload"]
        _require(parent["receipt_id"] == payload["delivery_receipt_id"], "application parent mismatch")
        _require(parent["context_digest"] == record["context_digest"], "application context mismatch")
        _require(utc_datetime(record["recorded_at"]) >= utc_datetime(parent["recorded_at"]),
                 "application recorded before parent")
        packet = parent["payload"]["packet"]
        ids = {item["rule_id"] for section in ("rules", "anti_patterns", "trials")
               for item in packet["guidance"][section]}
        _require(payload["rule_id"] in ids, "application rule is not a parent packet member")
        context = packet["context"]
    _require(wing is None or context["wing"] == wing
             or (archived and context["wing"] in wing_aliases(wing, known=[context["wing"]])),
             "receipt wing mismatch")
    record_data(record, context["wing"])
    return record


def prepare_receipt(record, now, *, parent=None, wing=None):
    result = deepcopy(record)
    _require(isinstance(result, dict), "receipt must be an object")
    result.setdefault("digest", hash_data({k: v for k, v in result.items() if k != "digest"}))
    return validate_receipt(result, now, parent=parent, wing=wing)


def _groups(store, wing):
    groups = store.members(_wing(wing), ROOM)
    _require(len(groups) <= MAX_RECEIPTS, "receipt limit exceeded; refusing partial history")
    return groups


def _read_receipts(palace, wing, now, with_count=False):
    records = {}
    store = store_for(palace)
    groups = _groups(store, wing)
    rows = store.list_room(wing, ROOM)
    _require(groups == {row.id: row.member_ids for row in rows}, "receipt chunks changed")
    for row in rows:
        _check_chunk_identity(row)
        _require(len(row.body.encode("utf-8")) <= MAX_RECORD_BYTES, "encoded receipt exceeds 64 KiB")
        drawer = row.as_drawer()
        metadata = decode_dream_metadata(drawer)
        text = drawer["text"]
        _require(text.startswith(HEADER), "invalid receipt header")
        payload = text[len(HEADER):]
        trailer = "\n\n<!--dreaming-meta: "
        if trailer in payload:
            payload = payload[:payload.rfind(trailer)]
        record = strict_json(payload)
        _shape(record, now, archived=True)
        body, expected = record_data(record, wing, native_metadata=metadata)
        _require(all(type(metadata.get(k)) is type(v) and metadata[k] == v
                     for k, v in expected.items()) and metadata.get("added_by") == AUTHOR,
                 "receipt metadata/body mismatch")
        _require(text in (body, body + trailer + canonical_json(expected) + "-->"),
                 "receipt canonical body/chunk reconstruction mismatch")
        prior = records.get(record["receipt_id"])
        _require(prior is None or prior == record, "receipt ID conflict")
        records[record["receipt_id"]] = record
    for record in records.values():
        parent = records.get(record["payload"].get("delivery_receipt_id"))
        validate_receipt(record, now, parent=parent, wing=wing, archived=True)
    return (records, len(groups)) if with_count else records


def read_receipts(palace, wing, *, now=None):
    return _read_receipts(palace, _wing(wing), now or now_utc())


def _prior(records, record):
    prior = records.get(record["receipt_id"])
    _require(prior is None or prior == record, "receipt ID conflict")
    return prior is not None


def _result(status, record):
    return {"status": status, "receipt_id": record["receipt_id"], "digest": record["digest"],
            "notice": NOTICE}


def receipt_preflight(record, records, wing, permissions, now):
    parent = records.get(record["payload"].get("delivery_receipt_id"))
    validate_receipt(record, now, parent=parent, wing=wing)
    context = (record if record["record_type"] == "delivery" else parent)["payload"]["packet"]["context"]
    consent(context, permissions, now, receipt=True)
    _require(record["receipt_permission_ref"] == permissions["receipts_ref"],
             "receipt permission reference changed")


def append_receipt(palace, wing, record, *, permissions, writer_factory=None, clock=now_utc):
    """Read-only historical retry first; only absent records acquire a writer.

    The permission callable rereads current input immediately before submission.
    Post-effect failures are unknown, never permission to invent a replacement ID.
    """
    wing, record = _wing(wing), deepcopy(record)
    _shape(record, clock(), archived=True)
    records = read_receipts(palace, wing, now=clock())
    if _prior(records, record):
        return _result("already_exists", record)
    _shape(record, clock())
    store = store_for(palace, writer_factory() if writer_factory else None)
    records, count = _read_receipts(store, wing, clock(), True)
    if _prior(records, record):
        return _result("already_exists", record)
    _require(count < MAX_RECEIPTS, "receipt limit exceeded")
    body, metadata = record_data(record, wing)
    receipt_preflight(record, records, wing, permissions(), clock())
    try:
        result = store.append(wing, ROOM, body, metadata)
        readback = _read_receipts(store, wing, clock())
        if readback.get(record["receipt_id"]) != record or any(
                readback.get(key) != value for key, value in records.items()):
            raise RuntimeError("receipt exact readback mismatch")
    except Exception as exc:
        raise ReceiptOutcomeUnknown(
            "receipt outcome unknown; retry the identical artifact: " + str(exc)) from exc
    return _result("appended" if result.created else "already_exists", record)


def delivery_status(palace, wing, context, *, now=None):
    validate_context(context)
    _require(context["wing"] == wing, "context wing mismatch")
    records = read_receipts(palace, wing, now=now)
    matching, prior = [], []
    for record in records.values():
        if record["record_type"] != "delivery":
            continue
        old = record["payload"]["packet"]["context"]
        if old == context:
            matching.append(record)
        elif all(old[k] == context[k] for k in ("repository", "wing", "session_id", "actor_id", "task_id")) \
                and old["revision"] < context["revision"]:
            prior.append(record)
    selected = {r["receipt_id"] for r in matching + prior}
    reports = sorted((r for r in records.values() if r["record_type"] == "application"
                      and r["payload"]["delivery_receipt_id"] in selected),
                     key=lambda r: (r["recorded_at"], r["receipt_id"]))
    reported = {(r["payload"]["delivery_receipt_id"], r["payload"]["rule_id"]) for r in reports}
    unknown = [{"delivery_receipt_id": r["receipt_id"], "rule_id": item["rule_id"]}
               for r in sorted(matching + prior, key=lambda r: r["receipt_id"])
               for section in ("rules", "anti_patterns", "trials")
               for item in r["payload"]["packet"]["guidance"][section]
               if (r["receipt_id"], item["rule_id"]) not in reported]
    return {"status": "ok", "notice": NOTICE,
            "matching_delivery_ids": sorted(r["receipt_id"] for r in matching),
            "prior_revision_delivery_ids": sorted(r["receipt_id"] for r in prior),
            "reports": reports, "unknown_applications": unknown}
