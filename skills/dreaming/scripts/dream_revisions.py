"""Strict, lossless revision-log handling for archive-before-delete recovery."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from dream_metadata import strict_json


def validate_embedder_identity(identity: Any) -> dict:
    if not isinstance(identity, dict) \
            or set(identity) != {"schema", "model_name", "dimension"} \
            or type(identity["schema"]) is not int or identity["schema"] != 1 \
            or not isinstance(identity["model_name"], str) or not identity["model_name"].strip() \
            or type(identity["dimension"]) is not int or identity["dimension"] < 0:
        raise ValueError("recorded native embedder identity is unknown or unsupported")
    return identity


def validate_revisions(records: Any, allowed_ids: set[str] | None = None) -> list[dict]:
    if not isinstance(records, list):
        raise ValueError("revision records must be a list")
    seen = set()
    fields = {"revision_id", "drawer_id", "content", "metadata", "recorded_at"}
    for row in records:
        if not isinstance(row, dict) or set(row) != fields:
            raise ValueError("unsupported revision record shape")
        for field in ("revision_id", "drawer_id", "recorded_at"):
            if not isinstance(row[field], str) or not row[field].strip():
                raise ValueError(f"invalid revision {field}")
        if not isinstance(row["content"], str) or not isinstance(row["metadata"], dict):
            raise ValueError("invalid revision content or metadata")
        if "_mempalace_escaped" in row["metadata"]:
            raise ValueError("raw encoded native stored text in revision metadata")
        if row["revision_id"] in seen:
            raise ValueError("duplicate revision identity")
        seen.add(row["revision_id"])
        if allowed_ids is not None and row["drawer_id"] not in allowed_ids:
            raise ValueError("revision refers to an unrelated drawer")
        strict_json(json.dumps(row, ensure_ascii=True, allow_nan=False))
    return records


def read_revisions(palace_path: str) -> list[dict]:
    path = Path(palace_path) / "drawer_revisions.jsonl"
    try:
        with path.open(encoding="utf-8") as handle:
            records = [strict_json(line) for line in handle if line.strip()]
        return validate_revisions(records)
    except FileNotFoundError:
        return []
    except (UnicodeError, ValueError, TypeError) as error:
        raise ValueError(f"unsafe revision history: {error}") from error


def merge_revisions(current: list[dict], captured: list[dict]) -> list[dict]:
    """Keep both append orders, inserting missing history at surviving anchors."""
    by_id = {row["revision_id"]: row for row in current}
    incoming = {row["revision_id"]: row for row in captured}
    for identity in by_id.keys() & incoming.keys():
        if by_id[identity] != incoming[identity]:
            raise ValueError("revision identity collision")
    if [row["revision_id"] for row in current if row["revision_id"] in incoming] != [
        row["revision_id"] for row in captured if row["revision_id"] in by_id
    ]:
        raise ValueError("conflicting revision append order")
    pending = iter(captured)
    combined = []
    for existing in current:
        if existing["revision_id"] not in incoming:
            combined.append(existing)
            continue
        for row in pending:
            combined.append(row)
            if row["revision_id"] == existing["revision_id"]:
                break
    combined.extend(pending)
    return combined


def archive_revisions(record: dict) -> list[dict]:
    history = record["revision_history"]
    if not isinstance(history, dict) or set(history) != {"schema", "records"} \
            or type(history["schema"]) is not int or history["schema"] != 1:
        raise ValueError("unsupported revision history schema")
    if record.get("schema") != 1:
        raise ValueError("unsupported revision archive schema")
    identity = validate_embedder_identity(record.get("embedder_identity"))
    ids = record.get("member_ids")
    rows = record.get("rows")
    if not isinstance(record.get("id"), str) or not record["id"] \
            or not isinstance(ids, list) or not ids \
            or any(not isinstance(value, str) or not value for value in ids) \
            or len(set(ids)) != len(ids):
        raise ValueError("invalid revision archive member identities")
    if not isinstance(rows, list) or len(rows) != len(ids) \
            or any(not isinstance(row, dict) for row in rows) \
            or [row.get("id") for row in rows] != ids:
        raise ValueError("revision archive rows must match member identities in order")
    for row in rows:
        if set(row) != {"id", "document", "metadata", "embedding"} \
                or not isinstance(row["document"], str) or not isinstance(row["metadata"], dict):
            raise ValueError("unsupported revision archive row")
        if "_mempalace_escaped" in row["metadata"]:
            raise ValueError("raw encoded native stored text requires backend decoding")
        vector = row["embedding"]
        if not isinstance(vector, list) or not vector or any(
            isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) for value in vector
        ):
            raise ValueError("invalid revision archive embedding")
        if identity["dimension"] and len(vector) != identity["dimension"]:
            raise ValueError("archive embedding dimension differs from recorded identity")
    strict_json(json.dumps(record, ensure_ascii=True, allow_nan=False))
    return validate_revisions(history["records"], set(ids) | {record["id"]})
