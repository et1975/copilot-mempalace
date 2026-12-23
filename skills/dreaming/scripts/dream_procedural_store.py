"""Read and append complete logical drawers through a MemPalace hub only."""

from dataclasses import dataclass
from typing import Iterable, Protocol

from mempalace.config import sanitize_name, wing_aliases

from dream_hub import hub_call
from dream_metadata import (assemble_exact_chunks, canonical_json, content_hash,
                            decode_dream_metadata, strict_json)
from dream_procedural import ProceduralEvent, ReviewPayload, parse_event


@dataclass(frozen=True)
class StoredDrawer:
    id: str
    body: str
    metadata: dict
    filed_at: str | None
    authored_at: str | None
    authored_at_source: str
    last_modified: str | None
    sha256: str


@dataclass(frozen=True)
class StoreHealth:
    ok: bool
    reason: str | None
    backend: str | None
    capabilities: frozenset[str]


@dataclass(frozen=True)
class AppendResult:
    drawer_id: str
    created: bool


@dataclass(frozen=True)
class EventHistory:
    events: tuple[ProceduralEvent, ...]
    duplicate_create: tuple[str, ...]


class ProceduralStore(Protocol):
    def list_room(self, wing: str, room: str, *, page_size: int = 200) -> list[StoredDrawer]: ...
    def get(self, drawer_id: str) -> StoredDrawer: ...
    def health(self) -> StoreHealth: ...
    def append(self, wing: str, room: str, body: str, metadata: dict, *,
               expected_heads: frozenset[str] | None = None) -> AppendResult: ...


class StoreUnavailable(RuntimeError):
    """The hub could not service this request."""


class UnknownOutcome(StoreUnavailable):
    """An append may have committed but the hub did not confirm it."""


class HeadConflict(ValueError):
    """A review does not reference every current head of its rule."""


class StorageIntegrity(ValueError):
    """The hub returned an incomplete or inconsistent view."""

    def __init__(self, detail: str):
        super().__init__(f"storage_integrity: {detail}")


class _ListingChanged(StorageIntegrity):
    pass


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _content(body, metadata):
    # The hub has no metadata argument; retain the v1 canonical trailer.
    return f"{body}\n\n<!--dreaming-meta: {canonical_json(metadata)}-->" if metadata else body


def _event(body, metadata, *, drawer_id=None):
    writing = drawer_id is None
    if "kind" not in metadata and "event" not in metadata:
        data = strict_json(body)
        if body != canonical_json(data) or (writing and metadata):
            raise ValueError("noncanonical procedural event")
        return parse_event(data, drawer_id=drawer_id)

    # Existing v1 drawers carry the canonical envelope natively or in a trailer.
    from dream_procedural_palace import record_data

    if (metadata.get("kind") != "procedural_event" or type(metadata.get("schema_version")) is not int
            or metadata["schema_version"] != 1):
        raise ValueError("invalid procedural metadata/schema version")
    event = parse_event(metadata.get("event"), drawer_id=drawer_id)
    text, meta = record_data(event)
    if writing and (body != text or metadata != meta):
        raise ValueError("noncanonical procedural event")
    if not writing and body not in (text, _content(text, meta)):
        raise ValueError("procedural body/chunk reconstruction mismatch")
    return event


def _records(drawers):
    records = []
    by_id = {}
    for row in drawers:
        try:
            meta = decode_dream_metadata({"text": row.body, "metadata": row.metadata})
            event = _event(row.body, meta, drawer_id=row.id)
        except ValueError as exc:
            raise StorageIntegrity(f"invalid procedural drawer {row.id}: {exc}") from exc
        prior = by_id.setdefault(event.event_id, event)
        if prior.digest != event.digest:
            raise StorageIntegrity("conflicting procedural event ID")
        if event.event_kind == "dream_proposal" and prior.drawer_id != event.drawer_id:
            raise StorageIntegrity("ambiguous proposal drawer_id")
        records.append((row, event))
    return sorted(records, key=lambda item: (item[1].recorded_at, item[0].id))


def event_history(drawers: Iterable[StoredDrawer]) -> EventHistory:
    """Fold logical event drawers, preserving losing creation IDs for status."""
    seen, created = set(), set()
    events, duplicates = [], []
    for row, event in _records(drawers):
        if event.event_id in seen:
            continue
        seen.add(event.event_id)
        if event.event_kind == "proposal":
            if event.rule_id in created:
                duplicates.append(row.id)
                continue
            created.add(event.rule_id)
        events.append(event)
    return EventHistory(tuple(events), tuple(duplicates))


def _preflight(drawers, event, expected, author):
    reviews, parents = set(), set()
    for row, prior in _records(drawers):
        if prior.event_id == event.event_id:
            if prior.digest != event.digest:
                raise StorageIntegrity("conflicting procedural event ID")
            if row.metadata.get("added_by") != author:
                raise StorageIntegrity("procedural event author mismatch")
            # Exact retries include native/legacy copies and superseded reviews.
            return AppendResult(row.id, False)
        if prior.rule_id == event.rule_id and isinstance(prior.payload, ReviewPayload):
            reviews.add(prior.event_id)
            parents.update(prior.payload.parent_review_ids)
    heads = reviews - parents
    if (expected is not None and expected != heads) or (
            isinstance(event.payload, ReviewPayload) and set(event.payload.parent_review_ids) != heads):
        raise HeadConflict("review must reference every current review head")


def _scope(row):
    meta = row.get("metadata")
    if not isinstance(meta, dict):
        raise StorageIntegrity("missing drawer metadata")
    for key in ("wing", "room"):
        if not _text(meta.get(key)) or row.get(key) != meta[key]:
            raise StorageIntegrity("inconsistent drawer scope")
    return meta["wing"], meta["room"]


def _parent(meta):
    return meta.get("parent_drawer_id") or meta.get("parent_entry_id")


def _chunk_ids(row):
    meta = row["metadata"]
    if not _parent(meta):
        # The handler stamps chunk_index=0 even on an unchunked drawer.
        for source in (row, meta):
            if "chunk_ids" in source:
                raise StorageIntegrity("parentless chunk group")
            for key in ("chunk_index", "total_chunks", "chunk_count", "chunks"):
                expected = 0 if key == "chunk_index" else 1
                value = source.get(key, expected)
                if type(value) is not int or value != expected:
                    raise StorageIntegrity("incomplete parentless drawer")
        return ()
    ids = row.get("chunk_ids")
    if (_parent(meta) != row["drawer_id"] or not isinstance(ids, list)
            or not ids or not all(map(_text, ids)) or ids != meta.get("chunk_ids")
            or type(row.get("chunks")) is not int or row["chunks"] != len(ids)
            or meta.get("chunks") != len(ids)):
        raise StorageIntegrity("invalid logical chunk group")
    return tuple(ids)


def _membership(row):
    return _scope(row), _chunk_ids(row)


def _verify_hash(row, digest):
    # 3.12 normally supplies only the text. Check any explicit body digest too.
    for source in (row, row["metadata"]):
        if "sha256" in source and source["sha256"] != digest:
            raise StorageIntegrity("sha256 mismatch")


def _verify_group(row, parts):
    # Salience is per physical row, not part of a drawer's provenance.
    members = []
    for key in row["chunk_ids"]:
        part = next(parts)
        meta = {k: v for k, v in part["metadata"].items()
                if k not in {"access_count", "last_activated", "stability", "strength"}}
        meta["parent_drawer_id"] = _parent(meta)
        members.append({"id": key, "text": part["content"], "metadata": meta})
    try:
        group, = assemble_exact_chunks(members)
    except ValueError as exc:
        raise StorageIntegrity("inconsistent physical chunks") from exc
    if (group["id"] != row["drawer_id"] or group["member_ids"] != row["chunk_ids"]
            or group["text"] != row["content"]
            or any(row["metadata"].get(k) != v for k, v in group["metadata"].items()
                   if k != "parent_drawer_id")):
        raise StorageIntegrity("logical chunk content or provenance mismatch")


class HubStore:
    def __init__(self, call=hub_call):
        self.call = call

    def append(self, wing: str, room: str, body: str, metadata: dict, *,
               expected_heads: frozenset[str] | None = None) -> AppendResult:
        if not all(map(_text, (wing, room, body))) or not isinstance(metadata, dict):
            raise ValueError("explicit wing, room, body and metadata required")
        if room != sanitize_name(room, "room"):
            raise ValueError("canonical room required")
        author = {"procedural-sources": "dream-procedure-source",
                  "procedural-receipts": "dream-procedure-receipt"}.get(room, "dream-procedure")
        if room == "procedural" or expected_heads is not None:
            event = _event(body, metadata)
            # Fast failure only, not CAS. Concurrent siblings remain separate heads.
            prior = _preflight(self.list_room(wing, room), event, expected_heads, author)
            if prior is not None:
                return prior
        content = _content(body, metadata)
        args = {"wing": wing, "room": room, "content": content, "added_by": author}
        for attempt in range(3):
            try:
                value = self._add(args.copy())
            except StoreUnavailable as exc:
                if attempt:
                    raise UnknownOutcome(f"unknown_outcome: {exc}") from exc
                raise
            if value is not None:
                key = value.get("drawer_id")
                if not _text(key) or value.get("partial") or value.get("sqlite_integrity_failed"):
                    raise StorageIntegrity("invalid append reply")
                if not any(row.id == key and row.body == content and row.metadata.get("added_by") == author
                           for row in self.list_room(wing, room)):
                    raise StorageIntegrity("append readback missing or changed")
                return AppendResult(key, value.get("reason") != "already_exists")
        raise UnknownOutcome("unknown_outcome")

    def _call(self, tool, args):
        try:
            result = self.call(tool, args)
        except (OSError, ValueError, RuntimeError) as exc:
            raise StoreUnavailable("hub_unavailable") from exc
        if not result.handled:
            raise StoreUnavailable("hub_unavailable")
        return result

    def _add(self, args):
        result = self._call("mempalace_add_drawer", args)
        if result.unknown_outcome:
            return None
        value = result.value
        if not isinstance(value, dict) or value.get("success") is not True or value.get("error"):
            error = value.get("error") if isinstance(value, dict) else None
            raise StoreUnavailable(f"hub_refused: {error or 'add_drawer'}")
        return value

    def _read(self, tool, args):
        result = self._call(tool, args)
        if result.unknown_outcome:
            raise StoreUnavailable("unknown_outcome")
        value = result.value
        if not isinstance(value, dict) or value.get("error") or value.get("success") is False:
            raise StoreUnavailable("hub_refused")
        if value.get("partial") or value.get("sqlite_integrity_failed"):
            raise StorageIntegrity("partial hub response")
        return value

    def health(self) -> StoreHealth:
        try:
            status = self._read("mempalace_status", {})
        except (StoreUnavailable, StorageIntegrity) as exc:
            return StoreHealth(False, str(exc), None, frozenset())
        backend = status.get("backend")
        capabilities = status.get("capabilities", [])
        if not _text(backend) or not isinstance(capabilities, list) or not all(map(_text, capabilities)):
            return StoreHealth(False, "hub_unavailable", None, frozenset())
        return StoreHealth(True, None, backend, frozenset(capabilities))

    def _fetch(self, ids):
        # Bulk results are in input order, including an error slot for each miss.
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            reply = self._read("mempalace_get_drawers", {"drawer_ids": batch})
            rows = reply.get("results")
            if (not isinstance(rows, list) or len(rows) != len(batch)
                    or type(reply.get("count")) is not int or reply["count"] != len(rows)
                    or type(reply.get("errors")) is not int):
                raise StorageIntegrity("incomplete bulk drawer read")
            if reply["errors"]:
                raise _ListingChanged("missing or unreadable drawer")
            for key, row in zip(batch, rows):
                if (not isinstance(row, dict) or "error" in row or row.get("drawer_id") != key
                        or not isinstance(row.get("content"), str)):
                    raise StorageIntegrity("invalid bulk drawer result")
                _scope(row)
                yield row

    def _drawers(self, rows):
        # Logical reads carry only the first chunk's metadata. Verify all members
        # in batches, not one round trip per parent, before accepting the join.
        members = [key for row in rows for key in _chunk_ids(row)]
        if len(set(members)) != len(members):
            raise StorageIntegrity("duplicate physical chunk")
        parts = self._fetch(members)
        for row in rows:
            key, body, meta = row["drawer_id"], row["content"], row["metadata"]
            if "chunk_ids" in row:
                _verify_group(row, parts)
            digest = content_hash(body)
            _verify_hash(row, digest)
            yield StoredDrawer(key, body, meta, meta.get("filed_at"), meta.get("authored_at"),
                               meta.get("authored_at_source") or "unknown",
                               meta.get("last_modified"), digest)

    def get(self, drawer_id: str) -> StoredDrawer:
        row, = self._fetch([drawer_id])
        parent = _parent(row["metadata"])
        if parent and parent != drawer_id:
            # A physical ID resolves to just one slice on the wire.
            row, = self._fetch([parent])
            if drawer_id not in row.get("chunk_ids", []):
                raise StorageIntegrity("unrelated physical chunk")
        drawer, = self._drawers([row])
        return drawer

    def _listing(self, wing, room, page_size):
        listing = {}
        total = None
        while total is None or len(listing) < total:
            offset = len(listing)
            page = self._read("mempalace_list_drawers", {
                "wing": wing, "room": room, "limit": page_size, "offset": offset,
            })
            rows = page.get("drawers")
            if (not isinstance(rows, list)
                    or any(type(page.get(k)) is not int for k in ("count", "limit", "offset", "total"))
                    or page["offset"] != offset or not 0 < page["limit"] <= page_size
                    or page["total"] < 0):
                raise StorageIntegrity("malformed drawer page")
            if total is None:
                total = page["total"]
            # 3.12 clamps the requested limit; use the actual page envelope.
            if (page["total"] != total or page["count"] != len(rows)
                    or len(rows) != min(page["limit"], total - offset)):
                raise _ListingChanged("drawer page count changed")
            for row in rows:
                if not isinstance(row, dict) or not _text(row.get("drawer_id")):
                    raise StorageIntegrity("invalid listed drawer")
                key = row["drawer_id"]
                stored_wing, stored_room = _scope(row)
                if stored_room != room or stored_wing not in wing_aliases(wing, known=[stored_wing]):
                    raise StorageIntegrity("drawer outside requested scope")
                if key in listing:
                    raise _ListingChanged("duplicate listed drawer")
                listing[key] = row
        return listing

    def list_room(self, wing: str, room: str, *, page_size: int = 200) -> list[StoredDrawer]:
        if not _text(wing) or not _text(room) or type(page_size) is not int or page_size < 1:
            raise ValueError("explicit wing, room and positive page size required")
        for attempt in range(2):
            try:
                before = self._listing(wing, room, page_size)
                rows = list(self._fetch(list(before)))
                for row in rows:
                    listed = before[row["drawer_id"]]
                    if _membership(row) != _membership(listed):
                        raise StorageIntegrity("listed drawer changed scope or membership")
                drawers = list(self._drawers(rows))
                for drawer in drawers:
                    _verify_hash(before[drawer.id], drawer.sha256)
                after = self._listing(wing, room, page_size)
                if before.keys() != after.keys() or any(
                        _membership(before[key]) != _membership(after[key]) for key in before):
                    raise _ListingChanged("room membership changed")
                return drawers
            except _ListingChanged:
                if attempt:
                    raise
