"""Regressions for large palace scans and add-only hub adoption."""

import json
from pathlib import Path
import subprocess
import sys

import numpy as np
import pytest

import dream_adopt
import dream_hub
import dream_insight
import dream_lib
import dream_palace
from fake_hub import installed_hub
from test_dream_procedural_palace import installed_palace


class PagedCollection:
    def __init__(self, rows):
        self.rows = rows

    def get(self, *, include, limit=None, offset=0, where=None):
        if limit is None or limit > 500:
            raise RuntimeError("too many SQL variables")
        clauses = where.get("$and", [where]) if where else []
        rows = [row for row in self.rows if all(
            row["metadata"].get(key) == value
            for clause in clauses for key, value in clause.items()
        )][offset:offset + limit]
        return {
            "ids": [row["id"] for row in rows],
            "documents": [row["text"] for row in rows] if "documents" in include else None,
            "metadatas": [row["metadata"] for row in rows] if "metadatas" in include else None,
            "embeddings": [[1.0, 0.0] for row in rows] if "embeddings" in include else None,
        }


def use_collection(monkeypatch, rows):
    collection = PagedCollection(rows)
    monkeypatch.setattr("mempalace.palace.get_collection", lambda path: collection)


def test_wing_enumeration_reads_all_pages(monkeypatch):
    use_collection(monkeypatch, [
        {"id": str(index), "text": "", "metadata": {
            "wing": "last" if index == 1200 else "first",
        }}
        for index in range(1201)
    ])

    assert dream_palace.list_wings("/unused") == ["first", "last"]


@pytest.mark.parametrize("observations", [False, True], ids=["logical", "observations"])
def test_scoped_chunks_are_reassembled_across_pages(monkeypatch, observations):
    rows = [
        {"id": f"chunk-{index}", "text": str(index), "metadata": {
            "wing": "wanted", "room": "diary", "parent_drawer_id": "parent",
            "chunk_index": index,
        }}
        for index in range(501)
    ]
    rows.extend([
        {"id": "other-wing", "text": "", "metadata": {"wing": "other", "room": "diary"}},
        {"id": "other-room", "text": "", "metadata": {"wing": "wanted", "room": "notes"}},
    ])
    use_collection(monkeypatch, rows)

    if observations:
        drawer, = dream_palace.load_observation_entries("/unused", wing="wanted")
    else:
        drawer, = dream_palace.load_logical_drawers("/unused", wing="wanted", room="diary")

    assert drawer["id"] == "parent"
    assert drawer["text"] == "\n".join(str(index) for index in range(501))
    assert len(drawer["member_ids"]) == 501


def test_paged_read_rejects_repeated_rows(monkeypatch):
    use_collection(monkeypatch, [
        {"id": str(index % 500), "text": "", "metadata": {"wing": "w"}}
        for index in range(501)
    ])

    with pytest.raises(RuntimeError, match="repeated rows"):
        dream_palace.list_wings("/unused")


@pytest.fixture
def large_drawers(monkeypatch):
    size = 131
    vectors = np.eye(size)
    vectors[-1] = vectors[0]
    vectors[1, :2] = [0.8, 0.6]

    class MemoryLimitedArray(np.ndarray):
        def __matmul__(self, other):
            if self.ndim == other.ndim == 2 and self.shape[0] == other.shape[1] == size:
                raise MemoryError("full all-pairs matrix exceeds the memory budget")
            return super().__matmul__(other)

    asarray = np.asarray
    monkeypatch.setattr(np, "asarray", lambda *args, **kwargs:
                        asarray(*args, **kwargs).view(MemoryLimitedArray))
    return [
        {"id": f"d{index:03}", "text": f"fact {index}", "embedding": vector.tolist(), "wing": "w"}
        for index, vector in enumerate(vectors)
    ]


def test_large_duplicate_scan_keeps_cross_block_pairs(large_drawers):
    clusters = dream_lib.cluster_duplicates(large_drawers, 0.99)
    cluster, = clusters
    assert [member["id"] for member in cluster["members"]] == ["d000", "d130"]
    assert cluster["pair_sims"] == [{"a": "d000", "b": "d130", "sim": 1.0}]


def test_large_redundancy_scan_compares_all_blocks(large_drawers):
    scores = dream_lib.compute_redundancy(large_drawers)
    assert scores["d000"] == scores["d130"] == 1.0
    assert scores["d001"] == pytest.approx(0.8)
    assert scores["d050"] == 0.0


def test_large_reflection_keeps_best_neighbors_across_blocks(large_drawers):
    cluster, = dream_insight.rank_survey_clusters(large_drawers, k=2, top_n=1)
    assert cluster["anchor_id"] == "d001"
    assert cluster["neighbor_ids"] == ["d000", "d130"]
    assert cluster["score"] == pytest.approx(1.8)


@pytest.fixture
def hub_pattern(monkeypatch, tmp_path):
    decisions = tmp_path / "decisions.json"
    decisions.write_text(json.dumps({
        "task": "pattern",
        "scope": {"wing": "w", "room": "lessons"},
        "params": {"min_support": 2},
        "items": [{
            "evidence": {"support_ids": ["one", "two"]},
            "decision": {"action": "surface", "text": "lesson", "supported_by": ["one", "two"]},
        }],
    }), encoding="utf-8")

    def forbid_local_writer():
        pytest.fail("explicit hub adoption touched the local writer")

    monkeypatch.setattr(dream_palace, "MempalaceWriter", forbid_local_writer)
    return ["--mcp-hub", "--palace", str(tmp_path), "--decisions", str(decisions)]


def test_hub_pattern_adoption_uses_bound_palace_and_preserves_provenance(
    hub_pattern, monkeypatch, tmp_path,
):
    def dispatch(tool, args, *, palace, timeout):
        assert palace == str(tmp_path)
        assert tool == "mempalace_add_drawer"
        assert args == {
            "wing": "w", "room": "lessons", "added_by": "dreaming",
            "content": 'lesson\n\n<!--dreaming-meta: {"kind":"lesson","supported_by":["one","two"]}-->',
        }
        return dream_hub.HubResult(True, {"success": True, "drawer_id": "new-drawer"}, False)

    monkeypatch.setattr(dream_hub, "hub_call", dispatch)
    assert dream_adopt.main(hub_pattern) == 0


@pytest.mark.parametrize("response, symptom", [
    (dream_hub.HubResult(False, None, False), "no writable hub"),
    (dream_hub.HubResult(True, None, True), "reconcile before retrying"),
    (dream_hub.HubResult(True, {"success": True}, False), "reconcile before retrying"),
    (dream_hub.HubResult(True, {"success": False, "error": "refused"}, False), "refused"),
])
def test_hub_adoption_reports_failure_without_replaying(
    hub_pattern, monkeypatch, capsys, response, symptom,
):
    decisions = Path(hub_pattern[-1])
    worklist = json.loads(decisions.read_text(encoding="utf-8"))
    worklist["items"] *= 2
    decisions.write_text(json.dumps(worklist), encoding="utf-8")
    calls = []

    def dispatch(tool, args, **kwargs):
        calls.append(tool)
        return response

    monkeypatch.setattr(dream_hub, "hub_call", dispatch)

    assert dream_adopt.main(hub_pattern) == 1
    assert symptom in capsys.readouterr().err
    assert calls == ["mempalace_add_drawer"]


def test_hub_pattern_adoption_stores_drawer_through_the_live_listener(hub_pattern, tmp_path):
    with installed_palace(str(tmp_path)) as server:
        assert server._acquire_mcp_writer_lock()[0]
        with installed_hub(str(tmp_path), server):
            result = subprocess.run(
                [sys.executable, dream_adopt.__file__, *hub_pattern],
                text=True, capture_output=True, timeout=90,
            )
        assert result.returncode == 0, result.stderr
        collection = server._get_collection(create=False)
        stored = collection.get(where={"room": "lessons"}, include=["documents"])
        assert stored["documents"] == [
            'lesson\n\n<!--dreaming-meta: {"kind":"lesson","supported_by":["one","two"]}-->',
        ]


@pytest.mark.parametrize("task", ["merge", "prune", "contradiction", "reflect"])
def test_hub_adoption_refuses_decisions_that_are_not_add_only(
    task, monkeypatch, tmp_path, capsys,
):
    def forbid_write(*args, **kwargs):
        pytest.fail("destructive decision reached the hub")

    monkeypatch.setattr(dream_hub, "hub_call", forbid_write)
    decisions = tmp_path / "decisions.json"
    decisions.write_text(json.dumps({
        "task": task,
        "items": [{
            "kind": task,
            "decision": {"action": "surface", "conclusion": {"kind": "connect", "text": "link"}},
        }],
    }), encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        dream_adopt.main(["--mcp-hub", "--palace", str(tmp_path), "--decisions", str(decisions)])

    assert exc_info.value.code == 2
    assert ("drawer rollback" if task == "reflect" else "only supports add-only") in capsys.readouterr().err
