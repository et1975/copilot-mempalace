"""Read-only inventory and reporting of recorded procedural evidence, not efficacy."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

import dream_palace
from dream_metadata import assemble_exact_chunks
from dream_procedural import OutcomePayload, Policy, project_rules, repository_key, to_data, utc_datetime
from dream_procedural_palace import _wing, nonmutating_read, read_events, revalidate_sources
from dream_procedural_receipts import read_receipts
from dream_procedural_validate import EvidenceReader, inspect_published_sources


MARKERS = {
    "events": ("procedural", "procedural_event", "dream-procedure"),
    "sources": ("procedural-sources", "procedural_source", "dream-procedure-source"),
    "receipts": ("procedural-receipts", "procedural_receipt", "dream-procedure-receipt"),
}
MAX_PHYSICAL_RECORDS = 50000
NOTICE = ("Recorded evidence only. Reading and application receipts are agent-reported history; "
          "outcomes are explicit reviewed attributions, not measured causal or efficiency effects. "
          "Missing records do not establish non-use. No application/outcome pairing is inferred.")


def _markers():
    return [{"room": room} for room, _, _ in MARKERS.values()] + [
        {field: values[index]} for values in MARKERS.values()
        for field, index in (("kind", 1), ("added_by", 2))]


def _inventory(rows, wing):
    counts = {key: {"physical": 0, "logical": 0} for key in MARKERS}
    seen = set()
    for row in rows:
        pid, meta = row["id"], row["metadata"]
        if not isinstance(pid, str) or pid in seen or not isinstance(meta, dict) or meta.get("wing") != wing:
            raise RuntimeError("invalid or duplicate impact inventory row")
        seen.add(pid)
        matches = [key for key, values in MARKERS.items()
                   if any(meta.get(field) == value
                          for field, value in zip(("room", "kind", "added_by"), values))]
        if len(matches) != 1 or meta.get("room") != MARKERS[matches[0]][0]:
            raise RuntimeError("conflicting reserved procedural inventory markers")
        counts[matches[0]]["physical"] += 1
    for drawer in assemble_exact_chunks(rows):
        meta = drawer["metadata"]
        key = next(key for key, values in MARKERS.items() if meta.get("room") == values[0])
        counts[key]["logical"] += 1
    return {"scope": {"wing": wing, "repository_filter": "unavailable"}, **counts}


def _collection_inventory(palace, wing):
    collection = dream_palace.procedural_collection(palace)
    rows = []
    where = {"$and": [{"wing": wing}, {"$or": _markers()}]}
    while True:
        page = collection.get(where=where, include=["documents", "metadatas"],
                              limit=256, offset=len(rows))
        ids, texts, metas = (page.get(key) for key in ("ids", "documents", "metadatas"))
        if not all(isinstance(value, list) for value in (ids, texts, metas)) or not (
                len(ids) == len(texts) == len(metas) <= 256):
            raise RuntimeError("incomplete impact inventory page")
        if not ids:
            return _inventory(rows, wing)
        rows.extend({"id": pid, "text": text, "metadata": meta}
                    for pid, text, meta in zip(ids, texts, metas))
        if len(rows) > MAX_PHYSICAL_RECORDS:
            raise RuntimeError("impact inventory limit exceeded; refusing partial history")


def _check_chroma_sidecars(db):
    wal, shm = (Path(str(db) + suffix) for suffix in ("-wal", "-shm"))
    if wal.exists() != shm.exists():
        raise RuntimeError("incomplete Chroma WAL/SHM pair; refusing partial inventory")
    if wal.exists() and wal.stat().st_size:
        # SQLite can silently ignore an invalid WAL header and read older main-DB
        # state. Refuse that apparent empty success before opening the database.
        with wal.open("rb") as source:
            header = source.read(32)
        if len(header) != 32 or header[:4] not in (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83"):
            raise RuntimeError("invalid Chroma WAL header")
        version, page_size = (int.from_bytes(header[start:start + 4], "big") for start in (4, 8))
        if version != 3007000 or not 512 <= page_size <= 65536 or page_size & (page_size - 1):
            raise RuntimeError("unsupported Chroma WAL header")
        if (wal.stat().st_size - 32) % (page_size + 24):
            raise RuntimeError("incomplete Chroma WAL frame")


def _chroma_inventory(palace, wing):
    """Inspect Chroma's committed SQLite metadata without opening a Chroma client.

    This deliberately does not decode procedural bodies or authorize their use.
    A single read transaction includes committed WAL data, not an immutable copy.
    """
    from mempalace.config import get_configured_collection_name
    db = Path(palace, "chroma.sqlite3")
    _check_chroma_sidecars(db)
    required = {
        "collections": {"id", "name"},
        "segments": {"id", "collection", "scope"},
        "embeddings": {"id", "segment_id", "embedding_id"},
        "embedding_metadata": {"id", "key", "string_value", "int_value", "float_value"},
    }
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        columns = {}
        for table, names in required.items():
            columns[table] = {row[1] for row in con.execute(f'PRAGMA table_info("{table}")')}
            if not names <= columns[table]:
                raise RuntimeError("unsupported Chroma metadata schema")
        collections = con.execute("SELECT id FROM collections WHERE name=?",
                                  (get_configured_collection_name(),)).fetchall()
        if len(collections) != 1:
            raise RuntimeError("configured Chroma collection is missing or ambiguous")
        segments = con.execute('SELECT id FROM segments WHERE collection=? AND scope=?',
                               (collections[0][0], "METADATA")).fetchall()
        if len(segments) != 1:
            raise RuntimeError("Chroma metadata segment is missing or ambiguous")
        marker_sql = " OR ".join("(m.key=? AND m.string_value=?)" for _ in _markers())
        marker_args = [value for marker in _markers() for value in next(iter(marker.items()))]
        selected = con.execute(
            "SELECT e.id,e.embedding_id FROM embeddings e "
            "WHERE e.segment_id=? AND EXISTS (SELECT 1 FROM embedding_metadata w "
            "WHERE w.id=e.id AND w.key='wing' AND w.string_value=?) "
            "AND EXISTS (SELECT 1 FROM embedding_metadata m WHERE m.id=e.id AND (" + marker_sql + ")) "
            "ORDER BY e.id LIMIT ?",
            [segments[0][0], wing, *marker_args, MAX_PHYSICAL_RECORDS + 1]).fetchall()
        if len(selected) > MAX_PHYSICAL_RECORDS:
            raise RuntimeError("impact inventory limit exceeded; refusing partial history")
        value_columns = [name for name in ("string_value", "int_value", "float_value", "bool_value")
                         if name in columns["embedding_metadata"]]
        rows = []
        for internal_id, pid in selected:
            meta, text = {}, None
            for record in con.execute("SELECT key," + ",".join(value_columns) +
                                      " FROM embedding_metadata WHERE id=?", (internal_id,)):
                key, values = record[0], [value for value in record[1:] if value is not None]
                if not isinstance(key, str) or key in meta or len(values) != 1:
                    raise RuntimeError("corrupt Chroma metadata values")
                if key == "chroma:document":
                    if text is not None or not isinstance(values[0], str):
                        raise RuntimeError("corrupt Chroma document")
                    text = values[0]
                else:
                    meta[key] = values[0]
            if text is None:
                raise RuntimeError("missing Chroma procedural document")
            rows.append({"id": pid, "text": text, "metadata": meta})
        result = _inventory(rows, wing)
    _check_chroma_sidecars(db)
    return result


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
    with nonmutating_read(palace):
        chroma = Path(palace, "chroma.sqlite3").exists()
        if chroma and Path(palace, "sqlite_exact.sqlite3").exists():
            raise RuntimeError("ambiguous palace storage: both Chroma and SQLite-exact databases exist")
        inventory = _chroma_inventory(palace, wing) if chroma else _collection_inventory(palace, wing)
        report = {
            "schema_version": 1, "kind": "procedural_impact", "status": "ok",
            "repository": repository, "as_of": to_data(as_of), "notice": NOTICE,
            "native_inventory": inventory,
            "evidence_status": ("native_records_present" if any(
                inventory[key]["physical"] for key in MARKERS) else "no_recorded_evidence"),
            "validated_history": "unsupported_backend" if chroma else "available",
            "unmeasured_stages": ["offered_only", "intended", "actual_usage", "causal_effect", "efficiency"],
            "rules": None, "evidence_errors": [],
        }
        if chroma:
            report["backend_notice"] = ("Chroma diagnostic inventory only; procedural content/history "
                                        "validation and advice remain unsupported. Counts are wing-wide.")
            return report
        coverage = inspect_published_sources(palace, wing)
        projection = project_rules(read_events(palace, wing), as_of=as_of, policy=Policy())
        if projection.errors:
            raise RuntimeError(f"procedural projection integrity: {to_data(projection.errors)}")
        if any(state.definition is None for state in projection.rules):
            raise RuntimeError("procedural rule definition is missing")
        projection, diagnostics = revalidate_sources(projection, evidence_reader=EvidenceReader(palace, wing),
                                                     as_of=as_of, repository=repository)
        records = read_receipts(palace, wing, now=as_of)
        report["rules"] = summarize_impact(projection, records, repository=repository, as_of=as_of)
        report["evidence_errors"] = coverage["failures"] + [
            dict(failure, rule_id=rid) for rid, failures in diagnostics.items() for failure in failures]
        if report["evidence_errors"]:
            report["status"] = "blocked"
        return report
