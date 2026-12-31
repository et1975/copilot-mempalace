"""Regressions for large palace scans and add-only hub adoption."""

import hashlib
import json
import os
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


@pytest.mark.parametrize("task,flags", [
    ("pattern", ["--verify"]),
    ("pattern", ["--dry-run"]),
    ("reflect", []),
    ("reflect", ["--task", "pattern"]),
    ("merge", ["--task", "pattern"]),
])
def test_hub_rejects_local_reads_and_task_relabeling_before_binding(
    hub_pattern, task, flags, monkeypatch, capsys,
):
    path = Path(hub_pattern[-1])
    worklist = json.loads(path.read_text())
    worklist["task"] = task
    worklist["items"][0]["kind"] = task
    path.write_text(json.dumps(worklist))

    def forbidden(*args, **kwargs):
        pytest.fail("unsupported hub mode reached the palace")

    monkeypatch.setattr(dream_palace, "bind_palace", forbidden)
    monkeypatch.setattr(dream_hub, "hub_call", forbidden)
    with pytest.raises(SystemExit) as exc:
        dream_adopt.main([*hub_pattern, *flags])
    assert exc.value.code == 2
    assert "--mcp-hub" in capsys.readouterr().err


def reviewed_worklist(palace, task):
    def source(key):
        return {"id": key, "wing": "w", "room": "notes", "member_ids": [f"chunk-{key}"],
                "text": key, "content_hash": hashlib.sha256(key.encode()).hexdigest()}

    if task == "merge":
        item = {"kind": task, "members": [source("a"), source("b")],
                "supersedes": ["chunk-a", "chunk-b"],
                "decision": {"action": task, "text": "combined"}}
    else:
        item = {"kind": task, **source("a"), "salience": {"usage": {}, "kg_degree": 0},
                "decision": {"action": task}}
    return {"version": 1, "task": task, "items": [item],
            "scope": {"palace": str(palace), "wing": "w", "room": "notes"}}


@pytest.fixture
def no_palace(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("accessed the palace before accepting the review")

    monkeypatch.setattr(dream_adopt, "_default_palace_from_config", forbidden)
    monkeypatch.setattr(dream_palace, "bind_palace", forbidden)
    monkeypatch.setattr(dream_hub, "hub_call", forbidden)
    monkeypatch.setattr(dream_palace, "exclusive_adoption", forbidden)


@pytest.mark.parametrize("task", ["merge", "prune"])
def test_queue_only_creates_new_attended_decisions_file(tmp_path, no_palace, task, capsys):
    palace = tmp_path / "palace"
    source, target = tmp_path / "reviewed.json", tmp_path / "queued.json"
    review = reviewed_worklist(palace, task)
    source.write_text(json.dumps(review))
    args = ["--decisions", str(source), "--queue", str(target)]
    previous = os.umask(0o022)
    try:
        assert dream_adopt.main(args) == 0
    finally:
        os.umask(previous)
    assert target.stat().st_mode & 0o077 == 0
    assert json.loads(target.read_text()) == review
    assert "queued" in capsys.readouterr().err
    target.write_text("do not replace")
    assert dream_adopt.main(args) != 0
    assert target.read_text() == "do not replace"
    assert not palace.exists()


@pytest.mark.parametrize("version", [None, True, 0, 2])
def test_queue_requires_explicit_supported_version(tmp_path, no_palace, version):
    source, target = tmp_path / "reviewed.json", tmp_path / "queued.json"
    review = reviewed_worklist(tmp_path / "palace", "merge")
    if version is None:
        del review["version"]
    else:
        review["version"] = version
    source.write_text(json.dumps(review))
    assert dream_adopt.main(["--decisions", str(source), "--queue", str(target)]) != 0
    assert not target.exists()


@pytest.mark.parametrize("flag", ["--verify", "--offline", "--mcp-hub", "--dry-run", "--strict"])
def test_queue_excludes_live_and_preview_modes(tmp_path, no_palace, flag):
    target = tmp_path / "queued.json"
    with pytest.raises(SystemExit) as exc:
        dream_adopt.main(["--decisions", str(tmp_path / "in"), "--queue", str(target), flag])
    assert exc.value.code == 2
    assert not target.exists()


@pytest.mark.parametrize("task,change", [
    ("merge", "unreviewed"), ("merge", "empty"), ("merge", "missing scope"),
    ("merge", "unscoped"), ("merge", "skip without reason"),
    ("merge", "wrong palace"), ("merge", "wrong wing"), ("merge", "missing hash"),
    ("merge", "wrong hash"), ("merge", "extra target"), ("merge", "duplicate"),
    ("prune", "wrong room"), ("prune", "wrong hash"), ("prune", "override"),
    ("prune", "extra target"), ("prune", "unknown action"), ("prune", "only keep"),
])
def test_queue_rejects_incomplete_or_unreviewed_worklists(tmp_path, no_palace, task, change):
    palace = tmp_path / "palace"
    source, target = tmp_path / "reviewed.json", tmp_path / "queued.json"
    review = reviewed_worklist(palace, task)
    item = review["items"][0]
    member = item["members"][0] if task == "merge" else item
    if change == "unreviewed":
        item["decision"] = None
    elif change == "empty":
        item["decision"]["text"] = "  "
    elif change == "missing scope":
        del review["scope"]["palace"]
    elif change == "unscoped":
        review["scope"]["wing"] = None
    elif change == "skip without reason":
        review["items"].append({"kind": "merge", "decision": {"action": "skip", "reason": " "}})
    elif change == "wrong palace":
        review["scope"]["palace"] = str(tmp_path / "other")
    elif change == "wrong wing":
        member["wing"] = "other"
    elif change == "wrong room":
        item["decision"]["room"] = "other"
    elif change == "missing hash":
        del member["content_hash"]
    elif change == "wrong hash":
        member["text"] = "changed"
    elif change == "extra target":
        item["decision"]["supersedes" if task == "merge" else "member_ids"] = ["unreviewed"]
    elif change == "duplicate":
        review["items"].append(item)
    elif change == "override":
        item["decision"]["id"] = "other"
    elif change == "unknown action":
        item["decision"]["action"] = "delete"
    else:
        item["decision"]["action"] = "keep"
    source.write_text(json.dumps(review))
    assert dream_adopt.main(["--palace", str(palace), "--decisions", str(source),
                             "--queue", str(target)]) != 0
    assert not target.exists()


@pytest.mark.parametrize("task", ["merge", "prune"])
@pytest.mark.parametrize("change", ["wrong palace", "targets", "hash", "legacy targets", "legacy wrong palace"])
def test_attended_adoption_checks_review_before_lease(tmp_path, no_palace, task, change):
    palace = tmp_path / "palace"
    source = tmp_path / "reviewed.json"
    review = reviewed_worklist(palace, task)
    item = review["items"][0]
    if change.startswith("legacy "):
        del review["version"]
        change = change.removeprefix("legacy ")
    if change == "wrong palace":
        review["scope"]["palace"] = str(tmp_path / "other")
    elif change == "targets":
        item["decision"]["supersedes" if task == "merge" else "member_ids"] = ["unreviewed"]
    else:
        member = item["members"][0] if task == "merge" else item
        del member["content_hash"]
    source.write_text(json.dumps(review))
    assert dream_adopt.main(["--palace", str(palace), "--decisions", str(source), "--offline"]) != 0


def test_legacy_unhashed_merge_cannot_apply_to_the_wrong_palace(tmp_path, monkeypatch, capsys):
    from contextlib import nullcontext
    from fake_hub import empty_inventory

    source = tmp_path / "reviewed.json"
    review = reviewed_worklist(tmp_path / "other", "merge")
    del review["version"]
    for member in review["items"][0]["members"]:
        del member["content_hash"]
    source.write_text(json.dumps(review))
    monkeypatch.setattr(dream_hub, "hub_call", empty_inventory)
    monkeypatch.setattr(dream_palace, "exclusive_adoption", lambda _: nullcontext())
    monkeypatch.setattr(dream_palace, "MempalaceWriter", dream_adopt._DryRunWriter)
    monkeypatch.setattr(dream_palace, "Archiver", lambda *a, **kw: dream_adopt._DryRunArchiver())
    assert dream_adopt.main(["--palace", str(tmp_path), "--decisions", str(source), "--offline"]) != 0
    assert "palace" in capsys.readouterr().err


@pytest.mark.parametrize("task", ["merge", "prune"])
def test_harvested_queue_rechecks_live_sources_and_lease(tmp_path, task, capsys):
    import dream_harvest

    palace = tmp_path / "palace"
    palace.mkdir()
    source, target = tmp_path / "reviewed.json", tmp_path / "queued.json"
    with installed_palace(str(palace)) as server:
        assert server._acquire_mcp_writer_lock()[0]
        collection = server._get_collection(create=True)
        meta = {"wing": "w", "room": "notes", "filed_at": "2000-01-01"}
        collection.add(ids=["a", "b"], documents=["old note"] * 2, metadatas=[meta, meta])
        args = ["--palace", str(palace), "--task", task]
        assert dream_harvest.main([*args, "--wing", "w", "--out", str(source)]) == 0
        review = json.loads(source.read_text())
        assert review["items"]
        item = review["items"][0]
        item["decision"] = {"action": "merge", "text": "combined"} if task == "merge" else {"action": "prune"}
        for other in review["items"][1:]:
            other["decision"] = {"action": "keep"}
        source.write_text(json.dumps(review))
        assert dream_adopt.main([*args, "--decisions", str(source), "--queue", str(target)]) == 0
        adopt = [*args, "--decisions", str(target)]
        assert dream_adopt.main([*adopt, "--offline"]) == 3
        assert dream_adopt.main([*adopt, "--dry-run"]) == 0
        changed = item["members"][0] if task == "merge" else item
        collection.update(ids=[changed["id"]], metadatas=[{**meta, "room": "moved"}])
        assert dream_adopt.main([*adopt, "--dry-run"]) == 1
        assert "drift" in capsys.readouterr().err
        assert collection.count() == 2
        assert not (palace / "dream-archive.jsonl").exists()
