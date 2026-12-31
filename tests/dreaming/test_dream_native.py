"""Native merge and prune contract against the combined fork."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

import dream_adopt
import dream_harvest
import dream_hub
import dream_palace
import dream_lib
import dream_survey
from dream_metadata import content_hash
from fake_hub import fake_hub
from test_dream_procedural_palace import installed_palace


@pytest.fixture
def native_hub(fake_hub, monkeypatch):
    def dispatch(tool, args, **kwargs):
        if tool != "mempalace_find_duplicates":
            return fake_hub(tool, args)
        fake_hub.calls.append((tool, args))
        result = {"clusters": [], **fake_hub.reply}
        result["params"] = {"wing": None, "room": None, "max_clusters": None,
                            "neighbor_bound": len(fake_hub.rows), **args, **result.get("params", {})}
        return dream_hub.HubResult(True, result, False)

    monkeypatch.setattr(dream_hub, "hub_call", dispatch)
    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **kw: pytest.fail("local fallback"))
    fake_hub.reply = {}
    return fake_hub


def test_native_threshold_chunk_identity_and_component_rebuild(native_hub, tmp_path):
    hub = native_hub
    for key in ["a", "b", "c", "d"]:
        hub.seed(key, key, room="notes")
    hub.seed("bridge", "reserved", room="procedural-drafts")
    hub.seed("cross", "other", room="other")
    for i in (1, 0):
        hub.seed(f"p{i}", f"part{i}", room="notes", parent_entry_id="legacy", chunk_index=i)
    ids = ["legacy", "a", "bridge", "b", "c", "cross", "d"]
    hub.reply["clusters"] = [{"drawer_ids": ids, "pairs": [
        {"a": a, "b": b, "distance": .1} for a, b in zip(ids, ids[1:])]}]
    out = tmp_path / "work.json"
    assert dream_harvest.main(["--palace", str(tmp_path), "--wing", "project",
                               "--tau", ".9", "--out", str(out)]) == 0
    first, second = json.loads(out.read_text())["items"]
    assert first["supersedes"] == ["a", "p0", "p1"]
    assert first["content_hashes"]["legacy"] == content_hash("part0\npart1")
    assert first["evidence"]["pair_sims"] == [{"a": "a", "b": "legacy", "sim": .9}]
    assert first["mixed_room_split"] and second["mixed_room_split"]
    assert second["supersedes"] == ["b", "c"]
    assert next(args for name, args in hub.calls if name == "mempalace_find_duplicates")["threshold"] > .1


def test_exact_threshold_and_scope_survive_unrelated_large_wing(native_hub, tmp_path):
    for index in range(513):
        native_hub.seed(f"outside{index}", "other", room="other")
    for key in ("a", "b"):
        native_hub.seed(key, key, room="notes")
    native_hub.reply["clusters"] = [{"drawer_ids": ["a", "b"], "pairs": [
        {"a": "a", "b": "b", "distance": 0}]}]
    native_hub.reply["params"] = {"neighbor_bound": 2}
    work = dream_harvest.harvest_merge_worklist(str(tmp_path), wing="project", room="notes", tau=1)
    assert work["items"][0]["supersedes"] == ["a", "b"]


@pytest.mark.parametrize("bad", [
    {"vector_disabled": True}, {"error": "failure"}, {"truncated": True}, {"complete": False},
    {"partial": True}, {"params": {"wing": "different"}},
    {"params": {"wing": "project", "room": "notes", "threshold": .5,
                "neighbor_bound": 1, "max_clusters": None}},
    {"clusters": [{"drawer_ids": ["a", "b"], "pairs": []}]},
    {"clusters": [{"drawer_ids": ["a", "x"], "pairs": [{"a": "a", "b": "x", "distance": 0}]}]},
])
def test_failed_scan_never_overwrites_with_empty_success(native_hub, tmp_path, bad, capsys):
    for key in ("a", "b"):
        native_hub.seed(key, key, room="notes")
    native_hub.reply = bad
    out = tmp_path / "work.json"
    out.write_text('{"items":[{"stale":true}]}')
    args = ["--palace", str(tmp_path), "--wing", "project", "--room", "notes"]
    assert dream_harvest.main([*args, "--out", str(out)]) == 2
    work = json.loads(out.read_text())
    assert work["status"] == "blocked" and not work["items"]
    import dream_verify
    assert dream_verify.main(args) == 2
    report = json.loads(capsys.readouterr().out)
    assert not report["complete"] and not report["converged"] and report["residual"] is None


def test_neighbor_cap_counts_chunks_and_survives_reharvest_errors(native_hub, tmp_path, capsys, monkeypatch):
    from contextlib import nullcontext
    import dream_verify
    for i in range(2):
        native_hub.seed(f"p{i}", f"part{i}", room="notes", parent_drawer_id="parent", chunk_index=i)
    native_hub.reply["params"] = {"neighbor_bound": 1}
    assert dream_verify.main(["--palace", str(tmp_path), "--tau", "0"]) == 2
    assert "physical_rows=2" in json.loads(capsys.readouterr().out)["errors"][0]
    with pytest.raises(RuntimeError, match="physical_rows=2"):
        dream_survey.harvest("merge", str(tmp_path), tau=0)
    monkeypatch.setattr(dream_palace, "exclusive_adoption", lambda p: nullcontext())
    monkeypatch.setattr(dream_palace, "MempalaceWriter", lambda: None)
    out = tmp_path / "work.json"
    out.write_text(json.dumps({"task": "merge", "params": {"tau": 0}, "items": []}))
    assert dream_adopt.main(["--palace", str(tmp_path), "--decisions", str(out), "--verify", "--strict"]) == 2
    error = capsys.readouterr().err
    assert "physical_rows=2" in error and "0 residual" not in error


def test_oversized_scope_is_rejected_before_expensive_scan(native_hub, tmp_path):
    for i in range(513):
        native_hub.seed(f"row{i}", "body", room="notes")
    with pytest.raises(RuntimeError, match="neighbor_bound=512.*physical_rows=513.*wing='project'.*room='notes'"):
        dream_harvest.harvest_merge_worklist(str(tmp_path), wing="project", room="notes")
    assert not any(name == "mempalace_find_duplicates" for name, _ in native_hub.calls)


def test_survey_keeps_room_scopes_and_reports_oversized_room(native_hub, tmp_path):
    for index in range(513):
        native_hub.seed(f"large{index}", "other", room="large")
    for key in ("a", "b"):
        native_hub.seed(key, key, room="notes")
    native_hub.reply["params"] = {"neighbor_bound": 2}
    native_hub.reply["clusters"] = [{"drawer_ids": ["a", "b"], "pairs": [
        {"a": "a", "b": "b", "distance": 0}]}]
    report = dream_survey.survey(str(tmp_path), ["project"], ["merge"], worklists_dir=str(tmp_path))
    assert report["tasks"]["merge"]["by_wing"] == {"project": 1}
    assert [row["room"] for row in report["unverified"]] == ["large"]
    work = json.loads((tmp_path / "merge.project.notes.json").read_text())
    assert work["scope"] == {"palace": str(tmp_path), "wing": "project", "room": "notes"}
    assert work["items"][0]["supersedes"] == ["a", "b"]
    assert not (tmp_path / "merge.project.json").exists()
    assert [(args["wing"], args["room"]) for name, args in native_hub.calls
            if name == "mempalace_find_duplicates"] == [("project", "notes")]
    listings = [args for name, args in native_hub.calls if name == "mempalace_list_drawers"]
    assert sum(args.get("room") == "notes" for args in listings) == 2
    work["items"][0]["decision"] = {"action": "merge", "text": "combined"}
    reviewed, queued = tmp_path / "review.json", tmp_path / "pending.json"
    reviewed.write_text(json.dumps(work))
    with pytest.raises(SystemExit):
        dream_adopt.main(["--decisions", str(reviewed), "--queue", str(queued), "--verify"])
    assert not queued.exists()
    with tempfile.TemporaryDirectory() as directory:
        queued = Path(directory) / "pending.json"
        assert dream_adopt.main(["--decisions", str(reviewed), "--queue", str(queued)]) == 0
        assert json.loads(queued.read_text()) == work


def test_survey_accepts_exact_bound_and_never_queries_unscoped(native_hub, tmp_path):
    for index in range(512):
        native_hub.seed(f"row{index}", "text", room="notes")
    report = dream_survey.survey(str(tmp_path), ["project"], ["merge"])
    assert not report["unverified"]
    with pytest.raises(RuntimeError, match="wing"):
        dream_harvest.harvest_merge_worklist(str(tmp_path))
    assert [(args.get("wing"), args.get("room")) for name, args in native_hub.calls
            if name == "mempalace_find_duplicates"] == [("project", None)]


@pytest.mark.parametrize("tau", ["nan", "inf", "-.01", "1.01"])
def test_invalid_tau_is_a_json_error_not_convergence(native_hub, tmp_path, tau, capsys):
    import dream_verify
    assert dream_verify.main(["--palace", str(tmp_path), "--tau", tau]) == 2
    report = json.loads(capsys.readouterr().out)
    assert not report["complete"] and not report["converged"] and report["residual"] is None
    assert not native_hub.calls


@pytest.mark.skipif(os.environ.get("MPTASK_LIVE_HUB") != "1", reason="isolated native hub")
@pytest.mark.parametrize("backend", ["sqlite_exact", "chroma"])
def test_real_native_finder_and_report_only_convergence(tmp_path, backend):
    path = tmp_path / "palace"
    path.mkdir()
    scripts = Path(dream_harvest.__file__).parent

    def run(name, room, *flags):
        return subprocess.run([sys.executable, str(scripts / name), "--palace", str(path),
                               "--wing", "w", "--room", room, *flags],
                              text=True, capture_output=True, timeout=90)

    with installed_palace(str(path), backend=backend) as server:
        assert server._acquire_mcp_writer_lock()[0]
        col = server._get_collection(create=True)
        col.add(ids=["a", "b", "c"], documents=["Identical source evidence."] * 3,
                metadatas=[{"wing": "w", "room": room} for room in ("notes", "notes", "other")])
        out = tmp_path / "work.json"
        harvested = run("dream_harvest.py", "notes", "--out", str(out))
        assert harvested.returncode == 0, harvested.stderr
        items = json.loads(out.read_text())["items"]
        assert [item["supersedes"] for item in items] == [["a", "b"]]
        for strict, expected in (([], 0), (["--strict"], 1)):
            result = run("dream_verify.py", "notes", *strict)
            assert result.returncode == expected, result.stderr
            report = json.loads(result.stdout)
            assert report["items"] == items and report["residual"] == 1
            assert report["complete"] and not report["converged"]
        result = run("dream_verify.py", "other", "--strict")
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["converged"]
        assert col.count() == 3 and not (path / "dream-archive.jsonl").exists()


def test_access_is_bounded_protection_only():
    from datetime import datetime
    args = ({"id": "key", "filed_at": "2026-01-01"}, 0., 0, datetime(2026, 1, 1))
    unused = dream_lib.drawer_salience(*args, usage={"access_count": 0, "strength": 5})
    active = dream_lib.drawer_salience(*args, usage={"access_count": 1, "strength": 5})
    assert unused["v"] == .4 and unused["usage_boost"] == 0
    assert active["v"] == .55 and active["usage_boost"] == .15
    with pytest.raises(ValueError):
        dream_lib.drawer_salience(*args, usage={"access_count": True})


def test_real_retrieval_blocks_previously_approved_prune(tmp_path, monkeypatch, capsys):
    path = tmp_path / "palace"
    path.mkdir()
    out = tmp_path / "work.json"
    with installed_palace(str(path)) as server:
        assert server._acquire_mcp_writer_lock()[0]
        col = server._get_collection(create=True)
        meta = {"wing": "w", "room": "notes", "filed_at": "2000-01-01",
                "strength": .05, "last_activated": "2000-01-01", "access_count": 0}
        col.add(ids=["a", "b"], documents=["Original source evidence."] * 2, metadatas=[meta, meta])
        assert dream_harvest.main(["--palace", str(path), "--task", "prune", "--out", str(out)]) == 0
        work = json.loads(out.read_text())
        item = next(item for item in work["items"] if item["id"] == "a")
        item["decision"] = {"action": "prune"}
        out.write_text(json.dumps(work))
        monkeypatch.setenv("MEMPALACE_SALIENCE_POTENTIATE", "1")
        response = server.tool_search("Original source evidence.", wing="w")
        assert "a" in [row["drawer_id"] for row in response["results"]]
        assert dream_adopt.main(["--palace", str(path), "--decisions", str(out), "--dry-run"]) == 1
        assert "usage changed" in capsys.readouterr().err
        assert col.count() == 2


@pytest.mark.parametrize("change", [
    {"access_count": 2}, {"last_activated": "2023-03-01"}, {"strength": 2}, {"stability": 2},
    {"by_member": "invalid"},
])
def test_usage_drift_marks_prune_for_review(monkeypatch, tmp_path, change):
    from fake_hub import empty_inventory
    monkeypatch.setattr(dream_hub, "hub_call", empty_inventory)
    usage = {"access_count": 1, "last_activated": "2023-01-01", "strength": 1., "stability": 1.}
    drawer = {"id": "key", "member_ids": ["key"], "room": "notes", "text": "old",
              "usage": {**usage, **change}, "metadata": {"filed_at": "2000-01-01"}}
    peer = {**drawer, "id": "peer", "member_ids": ["peer"], "usage": {}}
    monkeypatch.setattr(dream_palace, "load_prune_drawers", lambda *a, **kw: [drawer, peer])
    monkeypatch.setattr(dream_palace, "kg_protection_degree", lambda _: {})
    decision = {"action": "prune", "id": "key", "salience": {"usage": usage}}
    result, errors = dream_adopt._preflight_prune_decisions(str(tmp_path), [decision])
    assert result == [{"action": "keep"}] and errors[0]["stage"] == "usage"


@pytest.mark.parametrize("broken", ["missing_api", "invalid_telemetry", "short_page"])
def test_incomplete_usage_cannot_issue_prune_worklist(fake_hub, tmp_path, monkeypatch, broken):
    from test_dream_procedural_palace import DrawerCollection
    monkeypatch.setattr(dream_hub, "hub_call", lambda tool, args, **kw: fake_hub(tool, args))
    collection = DrawerCollection()
    for key in ("a", "b"):
        meta = {"filed_at": "2000-01-01", "room": "notes", "wing": "project", "access_count": 1}
        if broken == "invalid_telemetry" and key == "b":
            meta["access_count"] = -1
        fake_hub.seed(key, "note", **meta)
        if broken != "short_page" or key == "a":
            collection.rows[key] = {"id": key, "text": "note", "metadata": meta}
    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **kw: collection)
    if broken == "missing_api":
        monkeypatch.delattr("mempalace.dynamics.drawer_salience")
    out = tmp_path / "work.json"
    assert dream_harvest.main(["--palace", str(tmp_path), "--task", "prune", "--out", str(out)]) == 2
    assert json.loads(out.read_text())["status"] == "blocked"


@pytest.mark.parametrize("vector", [None, [], [float("nan"), 0.], [0., float("inf")], [1., 0., 1.]])
def test_invalid_physical_vector_cannot_be_hidden_by_a_sibling(fake_hub, tmp_path, monkeypatch, vector):
    from test_dream_procedural_palace import DrawerCollection
    monkeypatch.setattr(dream_hub, "hub_call", lambda tool, args, **kw: fake_hub(tool, args))
    collection = DrawerCollection()
    for i, embedding in enumerate(([1., 0.], vector)):
        key = f"p{i}"
        meta = {"wing": "w", "room": "r", "parent_drawer_id": "p", "chunk_index": i}
        fake_hub.seed(key, "note", **meta)
        collection.rows[key] = {"id": key, "text": "note", "metadata": meta, "embedding": embedding}
    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **kw: collection)
    out = tmp_path / "work.json"
    assert dream_harvest.main(["--palace", str(tmp_path), "--task", "prune", "--out", str(out)]) == 2
    assert json.loads(out.read_text())["reason"] == "native_scan_failed"


def test_by_id_rehydrates_all_legacy_siblings(monkeypatch):
    from test_dream_procedural_palace import DrawerCollection
    collection = DrawerCollection({
        f"p{i}": {"id": f"p{i}", "text": f"part{i}", "metadata": {
            "parent_entry_id": "legacy", "chunk_index": i}} for i in (1, 0)})
    monkeypatch.setattr("mempalace.palace.get_collection", lambda path: collection)
    live = dream_palace.load_drawer_by_id("/unused", "p1")
    assert live["member_ids"] == ["p0", "p1"]
    assert live["content_hash"] == content_hash("part0\npart1")


@pytest.mark.parametrize("backend", ["sqlite_exact", "chroma"])
def test_real_prune_usage_decay_legacy_members_and_fresh_preflight(tmp_path, backend):
    path = tmp_path / "palace"
    path.mkdir()
    out = tmp_path / "work.json"
    with installed_palace(str(path), backend=backend) as server:
        assert server._acquire_mcp_writer_lock()[0]
        col = server._get_collection(create=True)
        meta = {"wing": "w", "room": "notes", "filed_at": "2000-01-01"}
        chunk = {**meta, "parent_entry_id": "old", "strength": 5., "stability": 1.,
                 "last_activated": "2000-01-01T00:00:00+00:00", "access_count": 1}
        col.add(ids=["p0", "p1", "peer"],
                documents=["first chunk", "second chunk", "other topic"],
                metadatas=[{**chunk, "chunk_index": 0}, {**chunk, "chunk_index": 1, "access_count": 4},
                           {**meta, "pinned": True}])
        script = Path(dream_harvest.__file__)
        result = subprocess.run([sys.executable, str(script), "--palace", str(path), "--task", "prune",
                                 "--wing", "w", "--room", "notes", "--out", str(out)],
                                text=True, capture_output=True, timeout=90)
        assert result.returncode == 0, result.stderr
        work = json.loads(out.read_text())
        item, = work["items"]
        assert item["id"] == "old" and item["member_ids"] == ["p0", "p1"]
        assert item["content_hash"] == content_hash("first chunk\nsecond chunk")
        usage = item["salience"]["usage"]
        assert usage["access_count"] == 4 and usage["strength"] == .05
        assert item["salience"]["usage_boost"] == .08
        assert col.get(ids=["p0"], include=["metadatas"])["metadatas"][0]["strength"] == 5
        item["decision"] = {"action": "prune"}
        out.write_text(json.dumps(work))
        args = ["--palace", str(path), "--decisions", str(out), "--dry-run"]
        assert dream_adopt.main(args) == 0
        col.update(ids=["p0"], metadatas=[{**chunk, "chunk_index": 0, "access_count": 2}])
        assert dream_adopt.main(args) == 1
        assert col.count() == 3 and not (path / "dream-archive.jsonl").exists()


@pytest.mark.parametrize("change", ["pin", "degree", "usage", "members", "topic", "age", "threshold"])
def test_prune_preflight_rechecks_current_population(monkeypatch, tmp_path, change):
    from fake_hub import empty_inventory
    monkeypatch.setattr(dream_hub, "hub_call", empty_inventory)
    usage = {"access_count": 1, "strength": .05}
    item = {"id": "d", "member_ids": ["p"], "wing": "w", "room": "r", "text": "original",
            "content_hash": content_hash("original"), "salience": {"usage": usage},
            "decision": {"action": "prune", "salience": {"usage": {"access_count": 2}}}}
    current = {**item, "metadata": {"filed_at": "2000-01-01"}, "usage": usage, "embedding": [1., 0.]}
    peer = {**current, "id": "peer", "member_ids": ["peer"], "embedding": [0., 1.]}
    params = {"v_min": .35, "age_floor_days": 30}
    work = {"task": "prune", "scope": {"wing": "w", "room": "r"}, "items": [item], "params": params}
    if change == "pin":
        current["metadata"]["pinned"] = True
    elif change == "usage":
        current["usage"] = {"access_count": 2}
    elif change == "members":
        current["member_ids"] = ["new"]
    elif change == "topic":
        peer["room"] = "other"
    elif change == "age":
        current["metadata"]["filed_at"] = "2999-01-01"
    elif change == "threshold":
        params["v_min"] = .05
    monkeypatch.setattr(dream_palace, "kg_protection_degree", lambda _: {"p": 1} if change == "degree" else {})
    monkeypatch.setattr(dream_palace, "load_prune_drawers", lambda *a, **kw: [current, peer])
    out = tmp_path / "work.json"
    out.write_text(json.dumps(work))
    assert dream_adopt.main(["--palace", str(tmp_path), "--decisions", str(out), "--dry-run"]) == 1
