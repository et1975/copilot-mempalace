"""Read and append complete logical drawers through a MemPalace hub only."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
import json
import os
import subprocess
import sys
from threading import Timer
import unicodedata
from typing import ContextManager, Iterable, Protocol

from mempalace.config import canonical_wing, sanitize_name, wing_aliases
from mempalace._env import env_bool

import dream_hub
from dream_metadata import (assemble_exact_chunks, canonical_json, content_hash,
                            decode_dream_metadata, is_procedural_record, strict_json)
from dream_procedural import (Policy, ProceduralEvent, ReviewPayload, fold_event_copy,
                              parse_event, violates_filing_time)


HUB_QUERY_CHARS = 250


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
    original_text: str | None = None
    chunk_texts: tuple[str, ...] = ()

    @property
    def member_ids(self):
        return tuple(self.metadata.get("chunk_ids", [self.id]))

    def as_drawer(self, *, original=False):
        text = self.original_text if original and self.original_text is not None else self.body
        meta = {k: v for k, v in self.metadata.items() if k not in {"chunk_ids", "chunks"}}
        return {"id": self.id, "text": text, "metadata": meta, "member_ids": list(self.member_ids),
                "wing": meta["wing"], "room": meta["room"], "content_hash": content_hash(text)}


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
    retained: tuple[ProceduralEvent, ...]


@dataclass(frozen=True)
class SearchScores:
    by_rule: dict[str, float]
    embedder_fingerprint: str | None


class ProceduralStore(Protocol):
    def list_room(self, wing: str, room: str, *, page_size: int = 200) -> list[StoredDrawer]: ...
    def iter_room(self, wing: str, room: str) -> Iterable[StoredDrawer]: ...
    def inventory(self, wing: str | None = None, *, room: str | None = None) -> ContextManager[dict]: ...
    def members(self, wing: str, room: str) -> dict[str, tuple[str, ...]]: ...
    def search(self, wing: str, room: str, query: str, events: Iterable[ProceduralEvent]) -> SearchScores: ...
    def search_evidence(self, wing, query, limit, *, room=None, exclude=()) -> list[tuple[str, dict]]: ...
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


class MissingDrawer(_ListingChanged):
    """An explicit not-found, distinct from a failed or incomplete lookup."""


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def hub_query(text):
    """The HTTP schema counts Unicode characters, not bytes."""
    return unicodedata.normalize("NFC", text.strip())[:HUB_QUERY_CHARS].rstrip()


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


def _filing_time(value: str | None) -> datetime | None:
    """A missing or unzoned legacy clock cannot establish a filing instant."""
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return at.astimezone(timezone.utc) if at.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _records(drawers):
    records = []
    by_id = {}
    for row in drawers:
        try:
            meta = decode_dream_metadata({"text": row.body, "metadata": row.metadata})
            event = _event(row.body, meta, drawer_id=row.id)
            event = replace(event, filed_at=_filing_time(row.filed_at),
                            authored_at_source=row.authored_at_source)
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
    by_id, created = {}, set()
    events, duplicates, retained = [], [], []
    for _, event in _records(drawers):
        retained.append(event)
        prior = by_id.get(event.event_id)
        by_id[event.event_id] = fold_event_copy(prior, event) if prior else event
    # Order the elected locators, not the first copy encountered for each ID.
    for event in sorted(by_id.values(), key=lambda e: (e.recorded_at, e.drawer_id)):
        if event.event_kind == "proposal":
            if event.rule_id in created:
                duplicates.append(event.drawer_id)
                continue
            created.add(event.rule_id)
        events.append(event)
    return EventHistory(tuple(events), tuple(duplicates), tuple(retained))


def _preflight(drawers, event, expected, author):
    reviews, parents = set(), set()
    retry = None
    policy = Policy()
    records = _records(drawers)
    # Retries attest only the committed copies. New writes require valid history.
    matches = [(row, prior) for row, prior in records if prior.event_id == event.event_id]
    for row, prior in matches or records:
        if violates_filing_time(prior, policy=policy):
            raise StorageIntegrity(f"future_event in committed history: {prior.event_id}")
        if matches:
            if prior.digest != event.digest:
                raise StorageIntegrity("conflicting procedural event ID")
            if row.metadata.get("added_by") != author:
                raise StorageIntegrity("procedural event author mismatch")
            retry = fold_event_copy(retry, prior) if retry else prior
        elif prior.rule_id == event.rule_id and isinstance(prior.payload, ReviewPayload):
            reviews.add(prior.event_id)
            parents.update(prior.payload.parent_review_ids)
    if retry is not None:
        return AppendResult(retry.drawer_id, False)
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
        # Miner indices address independent records in a source file. They
        # are not evidence of a fragment of an MCP add_drawer chunk group.
        mined = (_text(meta.get("source_file")) and not is_procedural_record({"metadata": meta})
                 and not str(meta.get("added_by", "")).startswith("dream-procedure"))
        # The handler stamps chunk_index=0 even on an unchunked drawer.
        for source in (row, meta):
            if "chunk_ids" in source:
                raise StorageIntegrity("parentless chunk group")
            for key in ("chunk_index", "total_chunks", "chunk_count", "chunks"):
                expected = 0 if key == "chunk_index" else 1
                value = source.get(key, expected)
                if key == "chunk_index" and mined and type(value) is int and value >= 0:
                    continue
                if type(value) is not int or value != expected:
                    raise StorageIntegrity("incomplete parentless drawer")
        return ()
    ids = row.get("chunk_ids")
    if (_parent(meta) != row["drawer_id"] or not isinstance(ids, list)
            or not ids or not all(map(_text, ids)) or ids != meta.get("chunk_ids")
            or len(set(ids)) != len(ids)
            or any(type(meta.get(k, len(ids))) is not int or meta.get(k, len(ids)) != len(ids)
                   for k in ("total_chunks", "chunk_count"))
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
        raise StorageIntegrity(f"inconsistent physical chunks: {exc}") from exc
    if (group["id"] != row["drawer_id"] or group["member_ids"] != row["chunk_ids"]
            or group["text"] != row["content"]
            or any(row["metadata"].get(k) != v for k, v in group["metadata"].items()
                   if k != "parent_drawer_id")):
        raise StorageIntegrity("logical chunk content or provenance mismatch")
    # Historical mined evidence hashes included a newline between physical
    # records. Keep that convention separate from exact procedural bodies.
    from dream_palace import _reassemble_chunk_text
    return _reassemble_chunk_text(row["drawer_id"], members), tuple(m["text"] for m in members)


def store_for(palace, writer=None):
    """Bind every request to the explicit palace, never the process default."""
    if isinstance(palace, HubStore):
        if writer is not None and palace is not writer:
            raise ValueError("writer is bound to a different palace")
        return palace
    path = os.path.realpath(os.path.expanduser(palace))
    if writer is not None:
        if not writer.palace_path or os.path.realpath(writer.palace_path) != path:
            raise ValueError("writer is bound to a different palace")
        if isinstance(writer, HubStore):
            return writer
    return HubStore(partial(dream_hub.hub_call, palace=path), palace_path=path)


def original_drawer(palace, key):
    try:
        return store_for(palace).get(key).as_drawer(original=True)
    except MissingDrawer:
        return None


@contextmanager
def inspection_store(snapshot, backend, model):
    """Private, read-only MCP transport for an isolated maintenance copy.

    No network listener, live registry lookup or fallback to a local opener.
    The deadline covers the whole server lifetime, including blocked pipes.
    """
    from mempalace.hub_client import tool_result
    home = str(snapshot.parent)
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "LD_LIBRARY_PATH") if k in os.environ}
    env.update(HOME=home, USERPROFILE=home, TMPDIR=home, TMP=home, TEMP=home,
               MEMPALACE_BACKEND_EXPLICIT=backend, MEMPALACE_PALACE_PATH=str(snapshot),
               MEMPALACE_EMBEDDING_MODEL=model, MEMPALACE_MCP_READ_ONLY="1",
               MEMPALACE_HUB_FORWARD="0", MEMPALACE_EAGER_WARMUP="0", ANONYMIZED_TELEMETRY="False",
               HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    command = [sys.executable, "-I", "-B", "-m", "mempalace.mcp_server", "--read-only",
               "--palace", str(snapshot), "--backend", backend]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, encoding="utf-8", cwd=home, env=env) as child:
        sequence = 0

        def inspect(tool, args):
            nonlocal sequence
            if tool not in {"mempalace_status", "mempalace_list_drawers", "mempalace_get_drawers"}:
                raise StoreUnavailable("maintenance inspection is read-only")
            sequence += 1
            child.stdin.write(json.dumps({"jsonrpc": "2.0", "id": sequence, "method": "tools/call",
                "params": {"name": tool, "arguments": args}}) + "\n")
            child.stdin.flush()
            reply = json.loads(child.stdout.readline())
            if (not isinstance(reply, dict) or reply.get("id") != sequence or reply.get("jsonrpc") != "2.0"
                    or "error" in reply or not isinstance(reply.get("result"), dict)
                    or reply["result"].get("isError")):
                raise StoreUnavailable("maintenance server refused inspection")
            try:
                return dream_hub.HubResult(True, tool_result(reply), False)
            except (KeyError, IndexError, TypeError) as exc:
                raise StoreUnavailable("malformed maintenance server response") from exc

        deadline = Timer(300, child.kill)
        deadline.start()
        try:
            store = HubStore(inspect, palace_path=str(snapshot))
            health = store.health()
            if not health.ok or health.backend != backend:
                raise StoreUnavailable("maintenance inspection backend unavailable or mismatched")
            yield store
        finally:
            deadline.cancel()
            if child.poll() is None:
                child.kill()
            child.wait()


class HubStore:
    def __init__(self, call=dream_hub.hub_call, *, palace_path=None):
        self.call = call
        self.palace_path = palace_path

    def append(self, wing: str, room: str, body: str, metadata: dict, *,
               expected_heads: frozenset[str] | None = None) -> AppendResult:
        if env_bool("MEMPALACE_MCP_READ_ONLY", False):
            raise StoreUnavailable("procedural append refused: read-only")
        if not all(map(_text, (wing, room, body))) or not isinstance(metadata, dict):
            raise ValueError("explicit wing, room, body and metadata required")
        if room != sanitize_name(room, "room"):
            raise ValueError("canonical room required")
        author = {"procedural-sources": "dream-procedure-source",
                  "procedural-drafts": "dream-procedure-draft",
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
                if room == "procedural-drafts":
                    draft = self.get(key)
                    if draft.metadata["wing"] != canonical_wing(wing) or draft.metadata["room"] != room:
                        raise StorageIntegrity("draft readback outside requested scope")
                    rows = [draft]
                elif room == "procedural-sources":
                    # Check full membership but hydrate only the acknowledged source.
                    rows = list(self.iter_room(wing, room, only=key))
                else:
                    rows = self.list_room(wing, room)
                if not any(row.id == key and row.body == content and row.metadata.get("added_by") == author
                           for row in rows):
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
            message = value.get("error") if isinstance(value, dict) else None
            raise StoreUnavailable(f"hub_refused: {message}" if message else "hub_refused")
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
                if (len(batch) == 1 and reply["errors"] == 1 and isinstance(rows[0], dict)
                        and rows[0].get("drawer_id") == batch[0]
                        and rows[0].get("error") == f"Drawer not found: {batch[0]}"):
                    raise MissingDrawer(f"missing or unreadable drawer: {batch[0]}")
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
            original, chunks = _verify_group(row, parts) if "chunk_ids" in row else (None, ())
            digest = content_hash(body)
            _verify_hash(row, digest)
            # Bulk reads return raw metadata, unlike the hub's search date projection.
            # Mirror its disclosed fallback without treating filing as authorship.
            source = meta.get("authored_at_source")
            if source is None:
                source = "authored_at" if "authored_at" in meta else "filed_at"
                if not meta.get(source) or meta[source] == "unknown":
                    source = "unknown"
            yield StoredDrawer(key, body, meta, meta.get("filed_at"), meta.get("authored_at"),
                               source or "unknown",
                               meta.get("last_modified"), digest, original, chunks)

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
            # JSON-RPC validates the limit before the handler's own clamp.
            args = {"limit": min(page_size, 100), "offset": offset}
            if wing is not None:
                args["wing"] = wing
            if room is not None:
                args["room"] = room
            page = self._read("mempalace_list_drawers", args)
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
                if ((room is not None and stored_room != room) or
                        (wing is not None and stored_wing not in wing_aliases(wing, known=[stored_wing]))):
                    raise StorageIntegrity("drawer outside requested scope")
                if key in listing:
                    raise _ListingChanged("duplicate listed drawer")
                listing[key] = row
        return listing

    @contextmanager
    def inventory(self, wing=None, *, room=None):
        """Check the selected scope before and after the caller's reads."""
        before = self._listing(wing, room, 100)
        yield before
        after = self._listing(wing, room, 100)

        def identity(row):
            return _membership(row), row["metadata"].get("kind"), row["metadata"].get("added_by")

        if before.keys() != after.keys() or any(identity(before[k]) != identity(after[k]) for k in before):
            raise StorageIntegrity("inventory changed")

    def members(self, wing, room):
        """Read only logical IDs and membership before applying capacity gates."""
        if not _text(wing) or not _text(room):
            raise ValueError("explicit wing and room required")
        return {key: _chunk_ids(row) or (key,) for key, row in self._listing(wing, room, 100).items()}

    def search(self, wing, room, query, events):
        """Join raw vector similarities only to previously admitted event drawers."""
        if not all(map(_text, (wing, room, query))):
            raise ValueError("explicit wing, room and query required")
        expected = {event.drawer_id: event for event in events}
        if None in expected:
            raise StorageIntegrity("missing event drawer identity")
        response = self._read("mempalace_search", {
            "wing": wing, "room": room, "query": hub_query(query),
            "limit": 100, "candidate_strategy": "vector"})
        if response.get("vector_disabled"):
            raise StoreUnavailable("hub vector search unavailable")
        hits = response.get("results")
        if not isinstance(hits, list) or len(hits) > 100:
            raise StorageIntegrity("invalid vector search response")
        # A separate status probe cannot attest which model served this search.
        fingerprint = response.get("embedder_fingerprint", response.get("embedder"))
        if fingerprint is not None and not _text(fingerprint):
            raise StorageIntegrity("invalid hub embedder identity")
        matched = {}
        for hit in hits:
            if (not isinstance(hit, dict) or not _text(hit.get("drawer_id"))
                    or not _text(hit.get("wing")) or hit.get("room") != room
                    or hit["wing"] not in wing_aliases(wing, known=[hit["wing"]])):
                raise StorageIntegrity("invalid vector search scope")
            key = hit["drawer_id"]
            if key in expected:
                matched.setdefault(key, []).append(hit)

        # The hub returns logical IDs but scores physical chunks. Verify membership
        # and text in bulk; a nearby drawer in `also_in` has no score of its own.
        scores = {}
        rows = list(self._fetch(list(matched)))
        for row, event in _records(self._drawers(rows)):
            if (not event.same_drawer_snapshot(expected[row.id])
                    or row.metadata.get("added_by") != "dream-procedure"):
                raise StorageIntegrity("search event changed")
            for hit in matched[row.id]:
                score = hit.get("similarity")
                if (hit["wing"] != row.metadata["wing"] or room != row.metadata["room"]
                        or hit.get("text") not in (row.chunk_texts or (row.body,))
                        or type(score) not in (int, float) or not -1 <= score <= 1):
                    raise StorageIntegrity("invalid vector search match")
                scores[event.rule_id] = max(score, scores.get(event.rule_id, -1))
        return SearchScores(scores, fingerprint)

    def search_evidence(self, wing, query, limit, *, room=None, exclude=()):
        args = {"wing": wing, "query": hub_query(query), "limit": limit}
        if room:
            args["room"] = room
        # The server has no negated-room filter. If generated hits consume
        # the bounded window, widen it once before hydrating any evidence.
        for size in (limit, 100):
            args["limit"] = size
            hits = self._read("mempalace_search", args.copy()).get("results")
            if not isinstance(hits, list) or len(hits) > size:
                raise StorageIntegrity("invalid bounded search response")
            selected = []
            for hit in hits:
                if (not isinstance(hit, dict) or not _text(hit.get("drawer_id"))
                        or not _text(hit.get("wing")) or not _text(hit.get("room"))
                        or hit["wing"] not in wing_aliases(wing, known=[hit["wing"]])
                        or (room and room != hit["room"])):
                    raise StorageIntegrity("invalid bounded search metadata")
                if hit["room"] not in exclude:
                    selected.append(hit)
            if len(hits) < size or len(selected) >= limit:
                break
        results = []
        for hit in selected[:limit]:
            row = self.get(hit["drawer_id"])
            if any(hit[key] != row.metadata[key] for key in ("wing", "room")):
                raise StorageIntegrity("search source changed scope")
            results.append((hit["drawer_id"], row.metadata))
        return results

    def iter_room(self, wing, room, *, only=None):
        """Stream large source bodies one logical record at a time."""
        if not _text(wing) or not _text(room):
            raise ValueError("explicit wing and room required")
        listing = self._listing(wing, room, 100)
        for key, row in listing.items():
            if only is not None and key != only:
                continue
            current, = self._fetch([key])
            if _membership(current) != _membership(row):
                raise StorageIntegrity("listed drawer changed scope or membership")
            drawer, = self._drawers([current])
            _verify_hash(row, drawer.sha256)
            yield drawer
        after = self._listing(wing, room, 100)
        if listing.keys() != after.keys() or any(
                _membership(row) != _membership(after[key]) for key, row in listing.items()):
            raise StorageIntegrity("room membership changed")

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
