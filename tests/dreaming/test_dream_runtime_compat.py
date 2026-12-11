"""Regressions for large Chroma reads and adoption with a live HTTP writer."""
from __future__ import annotations

import io
import json
import os
import types
from unittest.mock import patch

import pytest

import dream_palace
import dream_lib
import dream_insight


class PagedCollection:
    def __init__(self, rows):
        self.rows = rows
        self.requests = []

    def get(self, *, include, limit=None, offset=0, where=None):
        if limit is None:
            raise RuntimeError("too many SQL variables")
        self.requests.append((offset, limit, where))
        rows = self.rows
        if where:
            rows = [row for row in rows if all(
                row["metadata"].get(key) == value for key, value in where.items()
            )]
        page = rows[offset:offset + limit]
        return {
            "ids": [row["id"] for row in page],
            "documents": [row["text"] for row in page] if "documents" in include else None,
            "metadatas": [row["metadata"] for row in page],
            "embeddings": [[1.0, 0.0] for row in page] if "embeddings" in include else None,
        }


def install_collection(monkeypatch, collection):
    package = types.ModuleType("mempalace")
    palace = types.ModuleType("mempalace.palace")
    palace.get_collection = lambda path: collection
    monkeypatch.setitem(__import__("sys").modules, "mempalace", package)
    monkeypatch.setitem(__import__("sys").modules, "mempalace.palace", palace)


def test_wing_enumeration_reads_every_page_without_unbounded_get(monkeypatch):
    rows = [
        {"id": str(index), "text": "", "metadata": {"wing": f"wing-{index % 7}"}}
        for index in range(1201)
    ]
    collection = PagedCollection(rows)
    install_collection(monkeypatch, collection)

    assert dream_palace.list_wings("/unused") == [f"wing-{index}" for index in range(7)]
    assert len(collection.requests) >= 3
    assert all(limit <= 500 for _, limit, _ in collection.requests)


def test_logical_chunks_spanning_pages_keep_all_content_and_wing_filter(monkeypatch):
    rows = [
        {"id": f"chunk-{index}", "text": str(index), "metadata": {
            "wing": "wanted", "room": "notes", "parent_drawer_id": "parent",
            "chunk_index": index,
        }}
        for index in range(501)
    ]
    rows.append({"id": "other", "text": "not in scope", "metadata": {"wing": "other"}})
    collection = PagedCollection(rows)
    install_collection(monkeypatch, collection)

    drawers = dream_palace.load_logical_drawers("/unused", wing="wanted")

    assert len(drawers) == 1
    assert drawers[0]["id"] == "parent"
    assert drawers[0]["text"] == "\n".join(str(index) for index in range(501))
    assert len(drawers[0]["member_ids"]) == 501
    assert all(where == {"wing": "wanted"} for _, _, where in collection.requests)


def test_paged_read_rejects_repeated_rows_instead_of_silently_duplicating(monkeypatch):
    collection = PagedCollection([
        {"id": "same", "text": "", "metadata": {"wing": "w"}}
        for _ in range(501)
    ])
    install_collection(monkeypatch, collection)
    with pytest.raises(RuntimeError, match="repeat|duplicate|changed"):
        dream_palace.list_wings("/unused")


@pytest.fixture
def hub(monkeypatch, tmp_path):
    package = types.ModuleType("mempalace")
    registry = types.ModuleType("mempalace.server_registry")
    state = types.SimpleNamespace(
        palace=os.path.realpath(tmp_path),
        requests=[],
        response={"success": True, "drawer_id": "new-drawer"},
        rpc_error=None,
        transport_error=None,
        is_error=False,
    )
    registry.read_live_serverinfo = lambda path: {
        "palace_path": state.palace,
        "read_only": False,
        "host": "127.0.0.1",
        "port": 1234,
    }
    registry.client_base_url = lambda info: "http://127.0.0.1:1234"

    def request(path, url, *, data, headers, timeout):
        state.requests.append((path, url, json.loads(data)))
        if state.transport_error:
            raise state.transport_error
        payload = {"jsonrpc": "2.0", "id": 1}
        if state.rpc_error:
            payload["error"] = state.rpc_error
        else:
            payload["result"] = {
                "isError": state.is_error,
                "content": [{"type": "text", "text": json.dumps(state.response)}],
            }
        return io.BytesIO(json.dumps(payload).encode())

    registry.urlopen_with_server_tokens = request
    package.server_registry = registry
    monkeypatch.setitem(__import__("sys").modules, "mempalace", package)
    monkeypatch.setitem(__import__("sys").modules, "mempalace.server_registry", registry)
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_path))
    return state


def test_hub_add_preserves_provenance_without_importing_local_writer(hub):
    writer = dream_palace.MempalaceWriter(use_hub=True)
    result = writer.add_drawer("w", "r", "fact", metadata={"kind": "merged", "supersedes": ["old"]})

    assert result == {"success": True, "drawer_id": "new-drawer"}
    path, url, envelope = hub.requests[-1]
    assert path == hub.palace
    assert url == "http://127.0.0.1:1234/mcp"
    assert envelope["method"] == "tools/call"
    assert envelope["params"]["name"] == "mempalace_add_drawer"
    arguments = envelope["params"]["arguments"]
    assert arguments["content"] == (
        'fact\n\n<!--dreaming-meta: {"kind":"merged","supersedes":["old"]}-->'
    )
    assert arguments["added_by"] == "dreaming"
    assert "metadata" not in arguments


def test_hub_delete_keeps_protection_and_readback_checks(hub):
    writer = dream_palace.MempalaceWriter(use_hub=True)
    hub.response = {"success": True, "deleted": "old"}
    with patch("dream_procedural_palace.live_protected_drawer_ids", return_value=set()), \
            patch.object(dream_palace, "protection_collection", return_value=object()), \
            patch.object(dream_palace, "load_source_drawer", return_value=None):
        assert writer.delete_drawer("old")["success"]
    assert hub.requests[-1][2]["params"] == {
        "name": "mempalace_delete_drawer", "arguments": {"drawer_id": "old"},
    }
    with patch("dream_procedural_palace.live_protected_drawer_ids", return_value={"protected"}), \
            patch.object(dream_palace, "protection_collection", return_value=object()):
        with pytest.raises(ValueError, match="protected"):
            writer.delete_drawer("protected")
    assert len(hub.requests) == 1


@pytest.mark.parametrize("failure", [
    "rpc", "tool", "success", "malformed", "timeout", "empty", "missing_id",
])
def test_hub_errors_never_fall_back_to_local_write_or_replay(hub, failure):
    if failure == "rpc":
        hub.rpc_error = {"code": -32001, "message": "read-only"}
    elif failure == "tool":
        hub.is_error = True
    elif failure == "success":
        hub.response = {"success": False, "error": "refused"}
    elif failure == "malformed":
        hub.response = ["not a tool result"]
    elif failure == "empty":
        hub.response = {}
    elif failure == "missing_id":
        hub.response = {"success": True}
    else:
        hub.transport_error = TimeoutError("unknown dispatch outcome")
    writer = dream_palace.MempalaceWriter(use_hub=True)

    with pytest.raises((RuntimeError, TimeoutError)):
        writer.add_drawer("w", "r", "fact")
    assert len(hub.requests) == 1


def test_hub_merge_rejects_reused_source_identity_before_deletion(hub):
    hub.response = {"success": True, "drawer_id": "source"}
    writer = dream_palace.MempalaceWriter(use_hub=True)
    with pytest.raises(RuntimeError, match="source|supersede"):
        writer.add_drawer("w", "r", "fact", metadata={
            "kind": "merged", "supersedes": ["source_chunk_000000"],
        })
    assert len(hub.requests) == 1


def test_hub_binding_rejects_wrong_palace_before_sending(hub):
    hub.palace = "/different-palace"
    with pytest.raises(RuntimeError, match="palace"):
        dream_palace.MempalaceWriter(use_hub=True)
    assert hub.requests == []


def test_hub_tunnel_accepts_native_tunnel_record_without_success_flag(hub):
    hub.response = {
        "id": "tunnel-1", "source": {"wing": "a", "room": "r"},
        "target": {"wing": "b", "room": "s"}, "label": "connection",
        "kind": "explicit", "created_at": "2026-10-06T22:00:00+00:00",
    }
    tunneler = dream_palace.MempalaceTunneler(dream_palace.MempalaceWriter(use_hub=True))
    assert tunneler.create_tunnel("a", "r", "b", "s", "connection")["id"] == "tunnel-1"
    assert hub.requests[-1][2]["params"]["name"] == "mempalace_create_tunnel"


def large_drawers():
    drawers = []
    for index in range(131):
        vector = [0.0] * 131
        vector[0 if index == 130 else index] = 1.0
        if index == 1:
            vector[0], vector[1] = 0.8, 0.6
        drawers.append({"id": f"d{index:03}", "text": f"fact {index}",
                        "embedding": vector, "wing": "w", "room": "r"})
    return drawers


def reject_dense_matrix(vectors):
    raise MemoryError("full all-pairs matrix exceeds the memory budget")


def test_large_merge_and_redundancy_preserve_results_without_dense_all_pairs(monkeypatch):
    monkeypatch.setattr(dream_lib, "_cosine_matrix", reject_dense_matrix)
    drawers = large_drawers()
    clusters = dream_lib.cluster_duplicates(drawers, 0.99)
    assert [[member["id"] for member in cluster["members"]] for cluster in clusters] == [
        ["d000", "d130"],
    ]
    assert clusters[0]["pair_sims"] == [{"a": "d000", "b": "d130", "sim": 1.0}]
    scores = dream_lib.compute_redundancy(drawers)
    assert scores["d000"] == scores["d130"] == 1.0
    assert scores["d001"] == pytest.approx(0.8)
    assert scores["d050"] == 0.0


def test_large_reflection_preserves_best_cluster_without_dense_all_pairs(monkeypatch):
    monkeypatch.setattr(dream_insight, "_cosine_matrix", reject_dense_matrix)
    clusters = dream_insight.rank_survey_clusters(large_drawers(), k=2, top_n=1)
    assert len(clusters) == 1
    assert clusters[0]["anchor_id"] == "d001"
    assert clusters[0]["neighbor_ids"] == ["d000", "d130"]
    assert clusters[0]["score"] == pytest.approx(1.8)
