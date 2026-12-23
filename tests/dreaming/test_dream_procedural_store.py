"""Read-only procedural storage over the public MemPalace hub tool contract."""

from hashlib import sha256

import pytest

from dream_hub import HubResult
from dream_procedural_store import HubStore, StorageIntegrity, StoreUnavailable
from fake_hub import fake_hub

LIST = "mempalace_list_drawers"
GET = "mempalace_get_drawers"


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
