"""Procedural storage over the public MemPalace hub tool contract."""

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256

import pytest
from mempalace.ids import make_drawer_id_from_content

import dream_procedural_store as storage
from dream_hub import HubResult
from dream_metadata import canonical_json
from dream_procedural import Policy, project_rules
from dream_procedural_palace import record_data
from dream_procedural_store import HubStore, StorageIntegrity, StoreUnavailable
from fake_hub import fake_hub
from test_dream_procedural import NOW, definition, event_data, parsed
from test_procedural_verdicts import adoption_data, proposal_data

LIST = "mempalace_list_drawers"
GET = "mempalace_get_drawers"
ADD = "mempalace_add_drawer"


def test_health_unavailable_when_not_handled(fake_hub):
    fake_hub.responses["mempalace_status"].append(HubResult(False, None, False))
    health = HubStore(fake_hub).health()
    assert not health.ok and health.reason == "hub_unavailable"
    assert health.backend is None and not health.capabilities


def test_health_advertises_only_reported_capabilities(fake_hub):
    store = HubStore(fake_hub)
    health = store.health()
    assert health.ok and health.backend == "chroma" and not health.capabilities
    fake_hub.status["capabilities"] = ["search_nonpotentiating"]
    assert store.health().capabilities == frozenset({"search_nonpotentiating"})
    fake_hub.status["partial"] = True
    assert not store.health().ok


@pytest.mark.parametrize("outcome", [
    HubResult(False, None, False), HubResult(True, None, True),
    HubResult(True, {"success": False, "error": "refused"}, False),
    HubResult(True, {"error": "No palace"}, False),
])
def test_outage_is_not_an_empty_room(fake_hub, outcome):
    fake_hub.responses[LIST].append(outcome)
    with pytest.raises(StoreUnavailable):
        HubStore(fake_hub).list_room("project", "procedural")
    assert len(fake_hub.calls) == 1


def test_list_room_reads_legacy_hyphen_wing(fake_hub):
    fake_hub.seed("legacy", "old", wing="copilot-mempalace")
    fake_hub.seed("current", "new", wing="copilot_mempalace")
    fake_hub.seed("other", "foreign", wing="other")
    fake_hub.seed("draft", "draft", wing="copilot_mempalace", room="procedural-drafts")
    rows = HubStore(fake_hub).list_room("copilot_mempalace", "procedural", page_size=1)
    assert {row.id: row.metadata["wing"] for row in rows} == {
        "legacy": "copilot-mempalace", "current": "copilot_mempalace",
    }
    assert {tool for tool, _ in fake_hub.calls} == {LIST, GET}


def test_exact_logical_and_physical_read_with_dates(fake_hub):
    dates = {"filed_at": "2026-11-07", "authored_at": "2026-11-02",
             "authored_at_source": "explicit", "last_modified": "2026-11-09"}
    parts = ['  {"key":"π' + "x" * 250, '☃"}\r\n']
    for i in (1, 0):
        fake_hub.seed(f"event_chunk_{i:06d}", parts[i], chunk_index=i,
                      parent_drawer_id="event", **dates)
    store = HubStore(fake_hub)
    row, = store.list_room("project", "procedural")
    assert row == store.get("event") == store.get("event_chunk_000001")
    assert row.body == "".join(parts)
    assert row.sha256 == sha256("".join(parts).encode()).hexdigest()
    assert row.metadata["chunk_ids"] == ["event_chunk_000000", "event_chunk_000001"]
    assert {key: getattr(row, key) for key in dates} == dates


def test_incomplete_chunk_set_is_not_a_logical_body(fake_hub):
    for i in (0, 2):
        fake_hub.seed(f"event_chunk_{i:06d}", str(i), chunk_index=i, parent_drawer_id="event")
    with pytest.raises(StorageIntegrity):
        HubStore(fake_hub).get("event")


@pytest.mark.parametrize("metadata", [
    {"chunk_index": 1}, {"chunk_index": 0, "total_chunks": 2},
    {"chunk_count": 3}, {"chunks": 2}, {"chunk_ids": ["first", "second"]},
])
def test_parentless_fragment_is_not_a_complete_drawer(fake_hub, metadata):
    fake_hub.seed("orphan", "fragment", **metadata)
    store = HubStore(fake_hub)
    with pytest.raises(StorageIntegrity):
        store.get("orphan")
    with pytest.raises(StorageIntegrity):
        store.list_room("project", "procedural")


def test_standalone_initial_chunk_is_complete(fake_hub):
    fake_hub.seed("single", "whole", chunk_index=0, total_chunks=1)
    assert HubStore(fake_hub).get("single").body == "whole"


@pytest.mark.parametrize("metadata", [{"normalize_version": "v3", "chunk_total": 4},
                                      {"ingest_mode": "convos"}, {"ingest_mode": "extract"}])
def test_mined_standalone_index_is_not_procedural_chunk_membership(fake_hub, metadata):
    from dream_procedural_palace import live_protected_drawer_ids, PROTECTED_ROOMS
    store = HubStore(fake_hub)
    fields = dict(metadata, source_file="src/project.txt", chunk_index=2)
    fake_hub.seed("mined", "original", room="files", **fields)
    fake_hub.seed("draft", "lineage", room="procedural-drafts")
    assert live_protected_drawer_ids(store) == {"draft"}
    assert store.get("mined").body == "original"
    for room in PROTECTED_ROOMS:
        fake_hub.seed("fragment", "orphan", room=room, **fields)
        with pytest.raises(StorageIntegrity):
            store.list_room("project", room)


def test_misplaced_dream_event_in_drafts_cannot_hide_original_references(fake_hub):
    from dream_procedural_palace import live_protected_drawer_ids, ProtectionUnavailable
    store = HubStore(fake_hub)
    result = store.append("project", "procedural-drafts", "review only", {})
    assert store.get(result.drawer_id).metadata["added_by"] == "dream-procedure-draft"
    assert live_protected_drawer_ids(store) == {result.drawer_id}
    fake_hub.seed("misplaced", canonical_json(event_data()), room="procedural-drafts", added_by="dream-procedure")
    with pytest.raises(ProtectionUnavailable):
        live_protected_drawer_ids(store)


def test_first_chunk_cannot_mask_conflicting_provenance(fake_hub):
    for i, author in enumerate(("dream-procedure", "someone-else")):
        fake_hub.seed(f"x_chunk_{i:06d}", str(i), chunk_index=i, parent_drawer_id="x",
                      added_by=author)
    with pytest.raises(StorageIntegrity):
        HubStore(fake_hub).list_room("project", "procedural")


def test_sha256_mismatch_rejected(fake_hub):
    fake_hub.seed("event", "edited", sha256=sha256(b"original").hexdigest())
    with pytest.raises(StorageIntegrity, match="sha256"):
        HubStore(fake_hub).get("event")


def test_empty_room_and_large_room_respect_server_limits(fake_hub):
    store = HubStore(fake_hub)
    assert store.list_room("project", "procedural") == []
    for i in range(501):
        fake_hub.seed(str(i), f"event {i}")
    rows = store.list_room("project", "procedural")
    assert {r.body for r in rows} == {f"event {i}" for i in range(501)}


def test_page_count_drift_retries_once_then_storage_integrity(fake_hub):
    fake_hub.seed("first", "one")
    fake_hub.seed("second", "two")

    def change_count(hub, args):
        if args["offset"]:
            hub.seed(str(len(hub.rows)), "new")

    fake_hub.responses[LIST].extend([change_count] * 6)
    with pytest.raises(StorageIntegrity, match="storage_integrity"):
        HubStore(fake_hub).list_room("project", "procedural", page_size=1)
    assert [a["offset"] for t, a in fake_hub.calls if t == LIST] == [0, 1, 0, 1]


def test_same_count_id_drift_during_hydration_discards_first_read(fake_hub):
    fake_hub.seed("first", "one")

    def replace(hub, args):
        del hub.rows["first"]
        hub.seed("replacement", "two")

    fake_hub.responses[LIST].extend([lambda *_: None, replace])
    row, = HubStore(fake_hub).list_room("project", "procedural")
    assert row.id == "replacement" and row.body == "two"


def test_final_scan_detects_same_parent_rechunking(fake_hub):
    for i, body in enumerate(("old", " body")):
        fake_hub.seed(f"old-{i}", body, parent_drawer_id="event", chunk_index=i)

    def rechunk(hub, args):
        hub.rows.clear()
        for i, body in enumerate(("new", " body")):
            hub.seed(f"new-{i}", body, parent_drawer_id="event", chunk_index=i)

    fake_hub.responses[LIST].extend([lambda *_: None, rechunk])
    row, = HubStore(fake_hub).list_room("project", "procedural")
    assert row.body == "new body"
    assert row.metadata["chunk_ids"] == ["new-0", "new-1"]


def test_final_scan_detects_scope_change_between_aliases(fake_hub):
    fake_hub.seed("event", "one", wing="old-name")
    fake_hub.responses[LIST].extend([
        lambda *_: None, lambda hub, _: hub.seed("event", "one", wing="old_name"),
    ])
    row, = HubStore(fake_hub).list_room("old_name", "procedural")
    assert row.metadata["wing"] == "old_name"


def test_missing_bulk_slot_after_deletion_rechecks_membership(fake_hub):
    fake_hub.seed("gone", "deleted")
    fake_hub.seed("kept", "still present")
    fake_hub.responses[GET].append(lambda hub, _: hub.rows.pop("gone"))
    row, = HubStore(fake_hub).list_room("project", "procedural")
    assert row.id == "kept"


def test_repeated_id_in_page_cannot_hide_another_drawer(fake_hub):
    fake_hub.seed("x", "first")
    fake_hub.seed("y", "second")
    duplicate = {"drawer_id": "x", "wing": "project", "room": "procedural",
                 "metadata": {"wing": "project", "room": "procedural"}}
    second = {"drawers": [duplicate], "count": 1, "limit": 1, "offset": 1, "total": 2}
    fake_hub.responses[LIST].extend([lambda *_: None, HubResult(True, second, False)] * 2)
    with pytest.raises(StorageIntegrity):
        HubStore(fake_hub).list_room("project", "procedural", page_size=1)


@pytest.mark.parametrize("payload", [
    {"results": [{"drawer_id": "x", "error": "gone"}], "errors": 1, "count": 1},
    {"results": [], "errors": 0, "count": 1},
    {"results": [{"drawer_id": "other", "content": "bad", "metadata": {}}],
     "errors": 0, "count": 1},
])
def test_corrupt_bulk_read_never_returns_partial_data(fake_hub, payload):
    fake_hub.seed("x", "expected")
    fake_hub.responses[GET].extend([HubResult(True, payload, False)] * 2)
    with pytest.raises(StorageIntegrity):
        HubStore(fake_hub).list_room("project", "procedural")


def test_room_scope_changed_before_hydration_is_not_returned(fake_hub):
    fake_hub.seed("x", "event")
    fake_hub.responses[GET].append(lambda hub, _: hub.seed("x", "other", wing="other"))
    with pytest.raises(StorageIntegrity):
        HubStore(fake_hub).list_room("project", "procedural")


def _append(store, event, heads=None):
    return store.append("project", "procedural", *record_data(event), expected_heads=heads)


def test_identical_retry_returns_same_drawer_id(fake_hub, monkeypatch):
    monkeypatch.setattr(type(fake_hub.server._config), "chunk_size", 400)
    store = HubStore(fake_hub)
    event = parsed()
    first = _append(store, event)
    second = _append(store, event)
    assert first.created and not second.created
    row, = store.list_room("project", "procedural")
    body, metadata = record_data(event)
    wire = f"{body}\n\n<!--dreaming-meta: {canonical_json(metadata)}-->"
    assert row.body == wire and len(row.metadata["chunk_ids"]) > 1
    assert row.metadata["added_by"] == "dream-procedure"
    assert first.drawer_id == second.drawer_id == row.id == make_drawer_id_from_content(
        "project", "procedural", wire)


def test_unknown_outcome_retries_identical_body(fake_hub):
    writes = []

    def call(tool, args):
        result = fake_hub(tool, args)
        if tool == ADD:
            writes.append(args.copy())
            if len(writes) == 1:
                assert result.value["success"]
                return HubResult(True, None, True)
        return result

    result = _append(HubStore(call), parsed())
    assert not result.created
    assert len(writes) == 2 and writes[0] == writes[1]
    assert len(HubStore(fake_hub).list_room("project", "procedural")) == 1


def test_append_unknown_outcome_stops_after_two_retries(fake_hub):
    fake_hub.responses[ADD].extend([HubResult(True, None, True)] * 3)
    with pytest.raises(storage.UnknownOutcome):
        _append(HubStore(fake_hub), parsed())
    assert sum(tool == ADD for tool, _ in fake_hub.calls) == 3


@pytest.mark.parametrize("last_reply", [
    HubResult(False, None, False), HubResult(True, {"success": False, "error": "refused"}, False),
])
def test_append_refused_retry_does_not_disprove_first_write(fake_hub, last_reply):
    fake_hub.responses[ADD].extend([HubResult(True, None, True), last_reply])
    with pytest.raises(storage.UnknownOutcome):
        _append(HubStore(fake_hub), parsed())
    assert sum(tool == ADD for tool, _ in fake_hub.calls) == 2


def test_refusal_surfaces_error(fake_hub):
    fake_hub.responses[ADD].append(HubResult(True, {"success": False, "error": "read only"}, False))
    with pytest.raises(StoreUnavailable, match="read only"):
        _append(HubStore(fake_hub), parsed())
    assert sum(tool == ADD for tool, _ in fake_hub.calls) == 1


@pytest.mark.parametrize("existing", [None, "wrong content"])
def test_append_requires_exact_readback(fake_hub, existing):
    if existing:
        fake_hub.seed("claimed", existing, room="procedural-sources", added_by="dream-procedure-source")
    fake_hub.responses[ADD].append(HubResult(True, {"success": True, "drawer_id": "claimed"}, False))
    with pytest.raises(StorageIntegrity):
        HubStore(fake_hub).append("project", "procedural-sources", "expected", {})
    assert [tool for tool, _ in fake_hub.calls].count(ADD) == 1


@pytest.mark.parametrize("room,author", [
    ("procedural-sources", "dream-procedure-source"),
    ("procedural-receipts", "dream-procedure-receipt"),
])
def test_append_preserves_provenance_and_replays_through_the_hub(fake_hub, room, author):
    store = HubStore(fake_hub)
    first = store.append("project", room, "evidence", {"schema_version": 1, "key": "π"})
    second = store.append("project", room, "evidence", {"key": "π", "schema_version": 1})
    assert first.created and not second.created and first.drawer_id == second.drawer_id
    row, = store.list_room("project", room)
    assert row.metadata["added_by"] == author
    assert row.body == 'evidence\n\n<!--dreaming-meta: {"key":"π","schema_version":1}-->'
    assert [tool for tool, _ in fake_hub.calls].count(ADD) == 2


def test_append_content_collision_with_wrong_author_is_not_a_valid_receipt(fake_hub):
    key = make_drawer_id_from_content("project", "procedural-receipts", "receipt")
    fake_hub.seed(key, "receipt", room="procedural-receipts", added_by="other")
    with pytest.raises(StorageIntegrity):
        HubStore(fake_hub).append("project", "procedural-receipts", "receipt", {})


def test_appending_a_source_never_batches_unrelated_raw_bodies(fake_hub):
    fake_hub.seed("first", "one", room="procedural-sources")
    fake_hub.seed("second", "two", room="procedural-sources")
    result = HubStore(fake_hub).append("project", "procedural-sources", "three", {})
    reads = [args["drawer_ids"] for tool, args in fake_hub.calls if tool == GET]
    assert [result.drawer_id] in reads
    assert all(len(keys) == 1 for keys in reads)


def test_append_fast_fail_head_conflict(fake_hub):
    store = HubStore(fake_hub)
    _append(store, parsed())
    _append(store, parsed("review", 2), frozenset())
    with pytest.raises(storage.HeadConflict):
        _append(store, parsed("review", 3), frozenset())
    assert [tool for tool, _ in fake_hub.calls].count(ADD) == 2


def test_append_existing_native_record_does_not_duplicate_or_reuse_event_id(fake_hub):
    store = HubStore(fake_hub)
    event = parsed()
    body, metadata = record_data(event)
    fake_hub.seed("native", body, added_by="dream-procedure", **metadata)
    prior = _append(store, event)
    assert prior.drawer_id == "native" and not prior.created
    with pytest.raises(StorageIntegrity, match="conflicting"):
        _append(store, parsed(origin_drawer_ids=["other"]))
    assert not any(tool == ADD for tool, _ in fake_hub.calls)


@pytest.mark.parametrize("author", [{}, {"added_by": "different-writer"}])
def test_append_replay_requires_trusted_stored_author(fake_hub, author):
    fake_hub.seed("foreign", canonical_json(event_data()), **author)
    with pytest.raises(StorageIntegrity):
        _append(HubStore(fake_hub), parsed())
    assert not any(tool == ADD for tool, _ in fake_hub.calls)


@pytest.mark.parametrize("room", ["procedural ", " procedural-receipts", "procedural/sources"])
def test_append_refuses_noncanonical_room_before_any_hub_call(fake_hub, room):
    with pytest.raises(ValueError):
        HubStore(fake_hub).append("project", room, "not an event", {})
    assert not fake_hub.calls and not fake_hub.rows


def test_append_proposal_approval_roundtrips_logical_drawer_ids(fake_hub, monkeypatch):
    monkeypatch.setattr(type(fake_hub.server._config), "chunk_size", 200)
    store = HubStore(fake_hub)
    legacy = _append(store, parsed())
    proposal = store.append("project", "procedural", canonical_json(proposal_data()), {})
    assert proposal.drawer_id not in fake_hub.rows  # Only physical chunks are stored.
    history = storage.event_history(store.list_room("project", "procedural"))
    pending, = project_rules(history.events, as_of=NOW, policy=Policy()).rules
    assert pending.pending_proposals[0].drawer_id == proposal.drawer_id
    approval = adoption_data(approval_ref=proposal.drawer_id)
    review = store.append("project", "procedural", canonical_json(approval), {},
                          expected_heads=frozenset())
    history = storage.event_history(store.list_room("project", "procedural"))
    assert {e.drawer_id for e in history.events} == {legacy.drawer_id, proposal.drawer_id, review.drawer_id}
    state, = project_rules(history.events, as_of=NOW, policy=Policy()).rules
    assert not state.pending_proposals and "retired" in state.suppression_reasons


def test_projection_rejects_ambiguous_proposal_drawer_ids(fake_hub):
    wire = canonical_json(proposal_data())
    fake_hub.seed("first", wire, added_by="dream-procedure")
    fake_hub.seed("second", wire, added_by="dream-procedure")
    with pytest.raises(StorageIntegrity, match="ambiguous proposal"):
        storage.event_history(HubStore(fake_hub).list_room("project", "procedural"))


def test_append_canonical_json_and_legacy_reviews_share_one_head_set(fake_hub):
    store = HubStore(fake_hub)
    _append(store, parsed())
    review = parsed("review", 2)
    wire = canonical_json(event_data("review", 2))
    result = store.append("project", "procedural", wire, {}, expected_heads=frozenset())
    assert store.get(result.drawer_id).body == wire
    _append(store, parsed("review", 3, parent_review_ids=[review.event_id]),
            frozenset({review.event_id}))
    assert not _append(store, review, frozenset()).created
    rows = store.list_room("project", "procedural")
    assert len(rows) == 3
    history = storage.event_history(rows)
    assert replace(review, drawer_id=result.drawer_id) in history.events


def test_append_rejects_noncanonical_event_metadata_before_write(fake_hub):
    body, metadata = record_data(parsed())
    with pytest.raises(ValueError):
        HubStore(fake_hub).append("project", "procedural", body, dict(metadata, unexpected="extra"))
    assert not fake_hub.rows


def test_append_review_heads_are_scoped_to_the_rule(fake_hub):
    store = HubStore(fake_hub)
    _append(store, parsed())
    _append(store, parsed("review", 2), frozenset())
    rule = definition(statement="Different scope.")
    _append(store, parsed(number=3, rule=rule))
    _append(store, parsed("review", 4, rule=rule), frozenset())
    assert len(store.list_room("project", "procedural")) == 4


def test_concurrent_reviews_fork_heads_no_loss(fake_hub):
    store = HubStore(fake_hub)
    _append(store, parsed())
    head = parsed("review", 2)
    _append(store, head, frozenset())
    prior = frozenset({head.event_id})
    left = parsed("review", 3, parent_review_ids=[head.event_id])
    right = parsed("review", 4, parent_review_ids=[head.event_id])
    fake_hub.interleave(lambda: _append(HubStore(fake_hub), right, prior))
    _append(store, left, prior)
    history = storage.event_history(store.list_room("project", "procedural"))
    state, = project_rules(history.events, as_of=NOW, policy=Policy()).rules
    heads = frozenset({left.event_id, right.event_id})
    assert frozenset(state.review_heads) == heads
    stale = parsed("review", 5, parent_review_ids=[left.event_id])
    with pytest.raises(ValueError, match="review must reference every current review head"):
        _append(store, stale, heads)
    _append(store, parsed("review", 6, parent_review_ids=sorted(heads)), heads)
    assert not _append(store, left, prior).created


def test_projection_independent_of_listing_order(fake_hub):
    store = HubStore(fake_hub)
    proposal, review = parsed(), parsed("review", 2)
    body, metadata = record_data(proposal)
    fake_hub.seed("legacy", body, added_by="dream-procedure", **metadata)
    review_row = _append(store, review, frozenset())
    outcome_row = _append(store, parsed("outcome", 3))
    rows = store.list_room("project", "procedural")
    history = storage.event_history(rows)
    assert history == storage.event_history(reversed(rows))
    assert set(history.events) == {replace(proposal, drawer_id="legacy"),
                                   replace(review, drawer_id=review_row.drawer_id),
                                   replace(parsed("outcome", 3), drawer_id=outcome_row.drawer_id)}
    assert history.events[-1].drawer_id == "legacy"  # Same timestamp; "legacy" follows drawer_*.


@pytest.mark.parametrize("earlier", [True, False])
def test_concurrent_rule_create_deterministic_winner(fake_hub, earlier):
    store = HubStore(fake_hub)
    first = parsed(number=7, at=NOW - timedelta(days=int(earlier)))
    second = parsed(number=8)
    fake_hub.interleave(lambda: _append(HubStore(fake_hub), second, frozenset()))
    _append(store, first, frozenset())
    rows = store.list_room("project", "procedural")
    assert len(rows) == 2
    history = storage.event_history(reversed(rows))
    first_by_id = min(rows, key=lambda r: r.id)
    winner = first if earlier or first.event_id in first_by_id.body else second
    winning_row, = (row for row in rows if winner.event_id in row.body)
    assert history.events == (replace(winner, drawer_id=winning_row.id),)
    assert history.duplicate_create == tuple(r.id for r in rows if winner.event_id not in r.body)
