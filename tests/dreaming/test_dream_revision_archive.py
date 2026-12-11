"""Revision-aware archives preserve native identity without changing legacy replay."""
from copy import deepcopy
from datetime import datetime, timezone
import io
import json
from types import SimpleNamespace
from contextlib import nullcontext
import multiprocessing

import pytest

import dream_lib
import dream_palace
import dream_restore
import dream_revisions
from test_dream_palace import DrawerCollection


def revision(drawer_id="logical"):
    return {
        "revision_id": "original-revision", "drawer_id": drawer_id,
        "content": "verbatim prior\ntext \udcff",
        "metadata": {"source_file": "notes", "nested": {"keep": [1, False]}},
        "recorded_at": "2026-10-01T10:00:00+00:00",
    }


def archived():
    return {
        "schema": 1, "id": "logical", "member_ids": ["chunk"],
        "wing": "w", "room": "r", "reason": "prune",
        "rows": [{"id": "chunk", "document": "current \udcfe\n",
                  "metadata": {"wing": "w", "room": "r", "parent_drawer_id": "logical"},
                  "embedding": [1.0, 0.0]}],
        "embedder_identity": {"schema": 1, "model_name": "fixture-model", "dimension": 2},
        "revision_history": {"schema": 1, "records": [revision()]},
    }


def test_archives_history_before_delete_purges_it_including_parent(tmp_path):
    history = tmp_path / "drawer_revisions.jsonl"
    prior = revision()
    history.write_text(json.dumps(prior) + "\n", encoding="utf-8")
    collection = DrawerCollection({
        "chunk": {"id": "chunk", "text": "current",
                  "metadata": {"parent_drawer_id": "logical"}, "embedding": [1.0]},
    })
    archive = tmp_path / "dream-archive.jsonl"

    def delete(drawer_id):
        stored = json.loads(archive.read_text())
        assert stored["revision_history"] == {"schema": 1, "records": [prior]}
        history.unlink()
        collection.delete(drawer_id)

    dream_palace.Archiver(str(tmp_path), collection=collection,
                          writer=SimpleNamespace(delete_drawer=delete)).archive_then_delete(
        {"id": "logical", "member_ids": ["chunk"]})
    assert not history.exists()


@pytest.mark.parametrize("bad", [
    "{torn", "[]", '{"drawer_id":"chunk"}',
    '{"revision_id":"r","revision_id":"s","drawer_id":"chunk","content":"x",'
    '"metadata":{},"recorded_at":"2026-01-01"}',
])
def test_invalid_history_refuses_before_archive_or_delete(tmp_path, bad):
    (tmp_path / "drawer_revisions.jsonl").write_text(bad + "\n")
    collection = DrawerCollection({"chunk": {
        "id": "chunk", "text": "current", "metadata": {}, "embedding": [1.0],
    }})
    deleted = []
    with pytest.raises(ValueError, match="revision"):
        dream_palace.Archiver(str(tmp_path), collection=collection,
                              writer=SimpleNamespace(delete_drawer=deleted.append)
                              ).archive_then_delete({"id": "chunk"})
    assert deleted == []
    assert not (tmp_path / "dream-archive.jsonl").exists()


def test_restore_routes_revision_archive_to_physical_writer_and_legacy_to_add():
    calls = []
    writer = SimpleNamespace(
        restore_archive=lambda record: calls.append(("physical", deepcopy(record))),
        add_drawer=lambda *args, **kwargs: calls.append(("logical", args)),
    )
    current = archived()
    legacy = deepcopy(current)
    legacy.pop("revision_history")
    report = dream_restore.restore([current, legacy], writer)
    assert report["errors"] == []
    assert [kind for kind, _ in calls] == ["physical", "logical"]
    assert calls[0][1] == current


@pytest.mark.parametrize("change", ["version", "foreign", "duplicate", "procedural"])
def test_history_preflight_rejects_entire_selection_before_writes(change):
    bad = archived()
    if change == "version":
        bad["revision_history"]["schema"] = 99
    elif change == "foreign":
        bad["revision_history"]["records"][0]["drawer_id"] = "unrelated"
    elif change == "duplicate":
        bad["revision_history"]["records"] *= 2
    else:
        bad["revision_history"]["records"][0]["metadata"] = {"kind": "procedural_event"}
    report = dream_restore.restore([archived(), bad], object(), dry_run=True, out=io.StringIO())
    assert report["errors"]
    assert report["skipped"] == 0


def test_native_salience_is_read_only_review_evidence_with_unknown_not_zero():
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    metadata = {
        "strength": 1.2, "stability": 2.0,
        "last_activated": "2026-11-30T00:00:00+00:00", "access_count": 700,
    }
    original = deepcopy(metadata)
    evidence = dream_palace.native_salience_evidence({"metadata": metadata}, now=now)
    assert metadata == original
    assert evidence["benefit"] == "unknown"
    try:
        from mempalace.dynamics import drawer_salience
    except ImportError:
        assert evidence["status"] == "unavailable"
        assert evidence["values"] is None
    else:
        assert evidence["status"] == "available"
        assert evidence["values"] == drawer_salience(metadata, now=now)
    missing = dream_palace.native_salience_evidence({"metadata": {}}, now=now)
    assert missing["status"] == "unknown"
    candidate = {"id": "x", "salience": {"v": 0.01}, "native_salience": evidence}
    item = dream_lib.build_prune_worklist([candidate], {}, {})["items"][0]
    assert item["native_salience"] == evidence
    assert item["salience"] == {"v": 0.01}


@pytest.mark.parametrize("missing", ["strength", "stability", "last_activated", "access_count"])
def test_partial_recorded_native_activity_is_unknown_not_backfilled(missing):
    metadata = {
        "strength": 1.2, "stability": 2.0,
        "last_activated": "2026-11-30T00:00:00+00:00", "access_count": 700,
        "filed_at": "2026-01-01T00:00:00+00:00",
    }
    del metadata[missing]
    original = deepcopy(metadata)
    evidence = dream_palace.native_salience_evidence(
        {"metadata": metadata}, now=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert evidence["status"] == "unknown"
    assert evidence["values"] is None
    assert evidence["benefit"] == "unknown"
    assert metadata == original


@pytest.mark.parametrize("field,value", [
    ("strength", True), ("strength", -1.0), ("strength", float("nan")),
    ("stability", 0), ("stability", "invalid"), ("stability", float("inf")),
    ("last_activated", None), ("last_activated", "not-a-timestamp"),
    ("access_count", False), ("access_count", -1), ("access_count", 1.5),
])
def test_malformed_recorded_native_activity_is_unknown_not_normalized(field, value):
    metadata = {
        "strength": 1.2, "stability": 2.0,
        "last_activated": "2026-11-30T00:00:00+00:00", "access_count": 700,
        "filed_at": "2026-01-01T00:00:00+00:00",
    }
    metadata[field] = value
    original = metadata.copy()
    evidence = dream_palace.native_salience_evidence(
        {"metadata": metadata}, now=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert evidence["status"] == "unknown"
    assert evidence["values"] is None
    assert evidence["benefit"] == "unknown"
    assert metadata == original


def test_hub_archive_refuses_nonatomic_revision_capture_before_delete(tmp_path):
    collection = DrawerCollection({"chunk": {
        "id": "chunk", "text": "current", "metadata": {}, "embedding": [1.0],
    }})
    deleted = []
    writer = SimpleNamespace(_use_hub=True, delete_drawer=deleted.append)
    with pytest.raises(RuntimeError, match="revision|offline"):
        dream_palace.Archiver(str(tmp_path), collection=collection, writer=writer
                              ).archive_then_delete({"id": "chunk"})
    assert deleted == []
    assert not (tmp_path / "dream-archive.jsonl").exists()


def test_physical_restore_preserves_rows_and_history_and_refuses_collision(tmp_path, monkeypatch):
    from mempalace.backends.sqlite_exact import SQLiteExactBackend
    import mempalace.palace

    backend = SQLiteExactBackend()
    collection = backend.get_or_create_collection(str(tmp_path), "drawers")
    from mempalace.backends.base import EmbedderIdentity
    collection.set_embedder_identity(EmbedderIdentity("fixture-model"))
    monkeypatch.setattr(mempalace.palace, "get_collection", lambda path: collection)
    writer = dream_palace.MempalaceWriter.__new__(dream_palace.MempalaceWriter)
    writer._use_hub = False
    writer.palace_path = str(tmp_path)
    writer._server = SimpleNamespace(_invalidate_overview_caches=lambda: None)
    monkeypatch.setattr(writer, "mutation", lambda *args, **kwargs: nullcontext())
    record = archived()
    try:
        try:
            import mempalace.revisions
        except ImportError:
            with pytest.raises(RuntimeError, match="native revision restore support unavailable"):
                writer.restore_archive(record)
            assert not (tmp_path / "drawer_revisions.jsonl").exists()
            assert not collection.get(ids=["chunk"])["ids"]
            record["revision_history"]["records"] = []
            # The legacy SQLite adapter cannot store surrogateescaped text.
            record["rows"][0]["document"] = "legacy current\n"
        writer.restore_archive(record)
        rows = collection.get(ids=["chunk"], include=["documents", "metadatas", "embeddings"])
        assert list(rows["documents"]) == [record["rows"][0]["document"]]
        assert list(rows["metadatas"]) == [record["rows"][0]["metadata"]]
        assert list(map(list, rows["embeddings"])) == [[1.0, 0.0]]
        history = tmp_path / "drawer_revisions.jsonl"
        if record["revision_history"]["records"]:
            assert json.loads(history.read_text()) == revision()
        before = history.read_bytes() if history.exists() else None
        with pytest.raises(ValueError, match="exist|collision"):
            writer.restore_archive(record)
        assert (history.read_bytes() if history.exists() else None) == before
    finally:
        backend.close()


def test_native_update_delete_purge_and_archive_restore_share_admitted_writer(tmp_path):
    from test_dream_procedural_palace import installed_palace

    path = str(tmp_path)
    with installed_palace(path) as server:
        writer = dream_palace.MempalaceWriter()
        added = writer.add_drawer("w", "r", "Original café\r\nobservation.")
        drawer_id = added["drawer_id"]
        with writer.mutation("mempalace_update_drawer"):
            updated = server.tool_update_drawer(
                drawer_id=drawer_id, content="Replacement café\r\nobservation.")
        assert updated["success"], updated
        history = tmp_path / "drawer_revisions.jsonl"
        prior = [json.loads(line) for line in history.read_text().splitlines()] \
            if history.exists() else []
        if "revision_id" in updated:
            assert prior[0]["revision_id"] == updated["revision_id"]
            assert prior[0]["content"] == "Original café\r\nobservation."
        else:
            assert prior == []
        collection = server._get_collection()
        before = dream_palace._rows_from_collection_result(collection.get(
            ids=[drawer_id], include=["documents", "metadatas", "embeddings"]))
        dream_palace.Archiver(path, writer=writer).archive_then_delete({
            "id": drawer_id, "member_ids": [drawer_id], "wing": "w", "room": "r",
        })
        record = json.loads((tmp_path / "dream-archive.jsonl").read_text())
        assert record["revision_history"]["records"] == prior
        assert not history.exists() or not history.read_text().strip()
        assert not server._get_collection().get(ids=[drawer_id])["ids"]
        report = dream_restore.restore([record], writer)
        assert report["errors"] == [], report
        assert report["restored"] == 1
        after = dream_palace._rows_from_collection_result(server._get_collection().get(
            ids=[drawer_id], include=["documents", "metadatas", "embeddings"]))
        assert after == before
        restored = [json.loads(line) for line in history.read_text().splitlines()] \
            if history.exists() else []
        assert restored == prior


@pytest.mark.parametrize("operation", ["archive", "restore"])
def test_dispatch_admission_without_writer_lease_cannot_replay_sidecars(tmp_path, operation):
    collection = DrawerCollection({"chunk": {
        "id": "chunk", "text": "current", "metadata": {}, "embedding": [1.0],
    }})
    writer = dream_palace.MempalaceWriter.__new__(dream_palace.MempalaceWriter)
    writer._use_hub = False
    writer.palace_path = str(tmp_path)
    writer._server = SimpleNamespace(
        _config=SimpleNamespace(palace_path=str(tmp_path)), _MCP_WRITER_LOCK_CM=None,
        _mcp_tool_preflight_refusal=lambda *args: None,
        _release_mcp_writer_lock=lambda: None,
    )
    deleted = []
    writer.delete_drawer = deleted.append
    with pytest.raises(RuntimeError, match="lease"):
        if operation == "archive":
            dream_palace.Archiver(str(tmp_path), collection=collection, writer=writer
                                  ).archive_then_delete({"id": "chunk"})
        else:
            writer.restore_archive(archived())
    assert deleted == []
    assert not (tmp_path / "dream-archive.jsonl").exists()


@pytest.mark.parametrize("operation", ["archive", "restore"])
def test_native_read_only_gate_precedes_archive_and_sidecar_replay(tmp_path, monkeypatch, operation):
    from test_dream_procedural_palace import installed_palace

    with installed_palace(str(tmp_path)) as server:
        writer = dream_palace.MempalaceWriter()
        monkeypatch.setattr(server, "_READ_ONLY", True)
        with pytest.raises(RuntimeError, match="refused"):
            if operation == "archive":
                dream_palace.Archiver(str(tmp_path), writer=writer).archive_then_delete(
                    {"id": "chunk"})
            else:
                writer.restore_archive(archived())
        assert not (tmp_path / "dream-archive.jsonl").exists()
        assert not (tmp_path / "drawer_revisions.jsonl").exists()


def _hold_native_writer(path, ready, release):
    from mempalace.palace import mine_palace_lock

    with mine_palace_lock(path):
        ready.set()
        if not release.wait(60):
            raise TimeoutError("test writer was not released")


@pytest.mark.parametrize("operation", ["archive", "restore"])
def test_native_peer_writer_gate_precedes_archive_and_sidecar_replay(tmp_path, monkeypatch, operation):
    from test_dream_procedural_palace import installed_palace

    with installed_palace(str(tmp_path)) as server:
        writer = dream_palace.MempalaceWriter()
        if hasattr(server, "_MCP_WRITER_CALL_WAIT_SECONDS"):
            monkeypatch.setattr(server, "_MCP_WRITER_CALL_WAIT_SECONDS", 0.01)
        context = multiprocessing.get_context("spawn")
        ready, release = context.Event(), context.Event()
        peer = context.Process(target=_hold_native_writer, args=(str(tmp_path), ready, release))
        peer.start()
        try:
            assert ready.wait(15), "native peer did not acquire the writer lease"
            with pytest.raises(RuntimeError, match="refused"):
                if operation == "archive":
                    dream_palace.Archiver(str(tmp_path), writer=writer).archive_then_delete(
                        {"id": "chunk"})
                else:
                    writer.restore_archive(archived())
            assert not (tmp_path / "dream-archive.jsonl").exists()
            assert not (tmp_path / "drawer_revisions.jsonl").exists()
        finally:
            release.set()
            peer.join(10)
            if peer.is_alive():
                peer.terminate()
                peer.join(5)
        assert peer.exitcode == 0


@pytest.mark.parametrize("operation", ["archive", "restore"])
def test_raw_native_stored_text_is_not_mistaken_for_decoded_source(tmp_path, operation):
    record = archived()
    record["rows"][0]["metadata"]["_mempalace_escaped"] = 1
    record["rows"][0]["document"] = "\x01mpesc:encoded\\0text"
    if operation == "restore":
        legacy = deepcopy(record)
        legacy.pop("revision_history")
        for selected in (record, legacy):
            report = dream_restore.restore([selected], object(), dry_run=True)
            assert report["errors"]
            assert report["skipped"] == 0
    else:
        collection = DrawerCollection({"chunk": {
            "id": "chunk", "text": record["rows"][0]["document"],
            "metadata": record["rows"][0]["metadata"], "embedding": [1.0, 0.0],
        }})
        deleted = []
        with pytest.raises(ValueError, match="encoded|stored"):
            dream_palace.Archiver(str(tmp_path), collection=collection,
                                  writer=SimpleNamespace(delete_drawer=deleted.append)
                                  ).archive_then_delete({"id": "logical", "member_ids": ["chunk"]})
        assert deleted == []
        assert not (tmp_path / "dream-archive.jsonl").exists()


@pytest.mark.parametrize("task", ["merge", "prune"])
def test_hub_destructive_cli_refuses_before_writer_or_merged_add(tmp_path, monkeypatch, task):
    import dream_adopt

    decisions = tmp_path / "decisions.json"
    decisions.write_text(json.dumps({"task": task, "items": []}))
    monkeypatch.setattr(dream_adopt, f"_preflight_{task}_decisions",
                        lambda path, values: (values, []))

    def forbidden_writer(**kwargs):
        raise AssertionError("hub refusal must precede writer construction or add")

    monkeypatch.setattr(dream_palace, "MempalaceWriter", forbidden_writer)
    with pytest.raises(SystemExit) as result:
        dream_adopt.main(["--palace", str(tmp_path), "--decisions", str(decisions), "--mcp-hub"])
    assert result.value.code == 2


@pytest.mark.parametrize("parent_key", ["parent_drawer_id", "parent_entry_id"])
def test_restore_refuses_surviving_native_logical_identity(tmp_path, monkeypatch, parent_key):
    from mempalace.backends.base import EmbedderIdentity
    from mempalace.backends.sqlite_exact import SQLiteExactBackend
    import mempalace.palace

    backend = SQLiteExactBackend()
    collection = backend.get_or_create_collection(str(tmp_path), "drawers")
    collection.set_embedder_identity(EmbedderIdentity("fixture-model"))
    collection.add(ids=["survivor"], documents=["retained"],
                   metadatas=[{parent_key: "logical"}], embeddings=[[1.0, 0.0]])
    monkeypatch.setattr(mempalace.palace, "get_collection", lambda path: collection)
    writer = dream_palace.MempalaceWriter.__new__(dream_palace.MempalaceWriter)
    writer._use_hub, writer.palace_path = False, str(tmp_path)
    monkeypatch.setattr(writer, "mutation", lambda *args, **kwargs: nullcontext())
    record = archived()
    record["revision_history"]["records"] = []
    try:
        with pytest.raises(ValueError, match="logical.*exist"):
            writer.restore_archive(record)
        assert collection.get(ids=["survivor", "chunk"])["ids"] == ["survivor"]
        assert not (tmp_path / "drawer_revisions.jsonl").exists()
    finally:
        backend.close()


def test_restored_history_preserves_captured_order_around_surviving_revisions():
    first, middle, last = (revision() for _ in range(3))
    for row, identity in zip((first, middle, last), ("first", "middle", "last")):
        row["revision_id"] = identity
    unrelated = revision("unrelated")
    current = [unrelated, first, last]
    captured = [first, middle, last]
    merged = dream_revisions.merge_revisions(current, captured)
    assert merged == [unrelated, first, middle, last]
    assert current == [unrelated, first, last]
    with pytest.raises(ValueError, match="order"):
        dream_revisions.merge_revisions([last, first], captured)


def test_protected_historical_material_refuses_before_native_delete(tmp_path):
    prior = revision("chunk")
    prior["metadata"] = {"kind": "procedural_event"}
    (tmp_path / "drawer_revisions.jsonl").write_text(json.dumps(prior) + "\n")
    collection = DrawerCollection({"chunk": {
        "id": "chunk", "text": "ordinary current text", "metadata": {}, "embedding": [1.0],
    }})
    deleted = []
    with pytest.raises(ValueError, match="protected|procedural"):
        dream_palace.Archiver(str(tmp_path), collection=collection,
                              writer=SimpleNamespace(delete_drawer=deleted.append)
                              ).archive_then_delete({"id": "chunk"})
    assert deleted == []
    assert not (tmp_path / "dream-archive.jsonl").exists()


def test_native_restore_refreshes_taxonomy_and_search_without_replaying_closets(tmp_path, monkeypatch):
    import mempalace.palace as native_palace
    from mempalace.backends.sqlite_exact import SQLiteExactCollection
    from mempalace.palace import get_closets_collection
    from test_dream_procedural_palace import installed_palace

    path = str(tmp_path)
    with installed_palace(path) as server:
        writer = dream_palace.MempalaceWriter()
        drawer_id = writer.add_drawer("w", "r", "Restorable quasar observation.")["drawer_id"]
        with writer.mutation():
            collection = server._get_collection()
            row = collection.get(ids=[drawer_id], include=["metadatas", "embeddings"])
            metadata = {**row["metadatas"][0], "source_file": "notes"}
            collection.update(ids=[drawer_id], metadatas=[metadata])
            closets = get_closets_collection(path, create=True)
            closets.add(
                ids=["derived-closet"], documents=["Derived quasar pointer."],
                metadatas=[{"source_file": "notes", "wing": "w", "room": "r"}],
                embeddings=[list(row["embeddings"][0])])
        dream_palace.Archiver(path, writer=writer).archive_then_delete({
            "id": drawer_id, "member_ids": [drawer_id], "wing": "w", "room": "r",
        })
        record = json.loads((tmp_path / "dream-archive.jsonl").read_text())
        expected_closets = [] if hasattr(native_palace, "drawers_removed") else ["derived-closet"]
        assert get_closets_collection(path, create=False).get(ids=["derived-closet"])["ids"] == expected_closets
        with writer.mutation():
            assert server.tool_list_wings() == {"wings": {}}
            owner = server._MCP_WRITER_LOCK_CM
            collection = server._get_collection()
            add = SQLiteExactCollection.add
            observed = []

            def read_then_add(target, **kwargs):
                # A reader can populate taxonomy after admission but before commit.
                observed.append(server.tool_list_wings())
                return add(target, **kwargs)

            with monkeypatch.context() as reads:
                reads.setattr(SQLiteExactCollection, "add", read_then_add)
                writer.restore_archive(record)
            assert observed == [{"wings": {}}]
            assert server.tool_list_wings() == {"wings": {"w": 1}}
            collection = server._get_collection()
            hits = collection.lexical_search(query="quasar").hits
            assert drawer_id in [hit.id for hit in hits]
            assert server._MCP_WRITER_LOCK_CM is owner
            assert get_closets_collection(path, create=False).get(ids=["derived-closet"])["ids"] == expected_closets


def test_native_archive_records_actual_stored_embedder_identity(tmp_path):
    from test_dream_procedural_palace import installed_palace

    path = str(tmp_path)
    with installed_palace(path) as server:
        writer = dream_palace.MempalaceWriter()
        drawer_id = writer.add_drawer("w", "r", "Model identity observation.")["drawer_id"]
        with writer.mutation():
            identity = server._get_collection().get_stored_embedder_identity()
            assert identity is not None
            dream_palace.Archiver(path, writer=writer).archive_then_delete({"id": drawer_id})
        record = json.loads((tmp_path / "dream-archive.jsonl").read_text())
        assert record["embedder_identity"] == {
            "schema": 1, "model_name": identity.model_name, "dimension": identity.dimension,
        }


@pytest.mark.parametrize("change", ["foreign-source", "unknown-source", "foreign-target", "unknown-target"])
def test_native_physical_restore_refuses_untrusted_vector_identity_before_writes(tmp_path, change):
    from mempalace.backends.base import EmbedderIdentity
    from test_dream_procedural_palace import installed_palace

    path = str(tmp_path)
    with installed_palace(path) as server:
        writer = dream_palace.MempalaceWriter()
        drawer_id = writer.add_drawer("w", "r", "Prior identity observation.")["drawer_id"]
        with writer.mutation("mempalace_update_drawer"):
            assert server.tool_update_drawer(
                drawer_id=drawer_id, content="Current identity observation.")["success"]
            identity = server._get_collection().get_stored_embedder_identity()
            dream_palace.Archiver(path, writer=writer).archive_then_delete({"id": drawer_id})
            record = json.loads((tmp_path / "dream-archive.jsonl").read_text())
            record.setdefault("embedder_identity", {
                "schema": 1, "model_name": identity.model_name, "dimension": identity.dimension,
            })
            if change == "foreign-source":
                record["embedder_identity"]["model_name"] = "foreign-model-same-dimension"
            elif change == "unknown-source":
                record.pop("embedder_identity")
            elif change == "foreign-target":
                server._get_collection().set_embedder_identity(
                    EmbedderIdentity("foreign-model-same-dimension", identity.dimension))
            else:
                inner = server._get_collection()._inner
                with inner._cursor(write=True) as cursor:
                    cursor.execute("DELETE FROM meta WHERE key = ?", (inner._embedder_meta_key(),))
            history = tmp_path / "drawer_revisions.jsonl"
            before = history.read_bytes() if history.exists() else None
            with pytest.raises((ValueError, RuntimeError), match="embedder|embedding|identity"):
                writer.restore_archive(record)
            assert not server._get_collection().get(ids=[drawer_id])["ids"]
            assert (history.read_bytes() if history.exists() else None) == before


def test_unknown_native_archive_identity_refuses_before_delete(tmp_path):
    from test_dream_procedural_palace import installed_palace

    path = str(tmp_path)
    with installed_palace(path) as server:
        writer = dream_palace.MempalaceWriter()
        drawer_id = writer.add_drawer("w", "r", "Unrecorded model observation.")["drawer_id"]
        with writer.mutation():
            inner = server._get_collection()._inner
            with inner._cursor(write=True) as cursor:
                cursor.execute("DELETE FROM meta WHERE key = ?", (inner._embedder_meta_key(),))
            with pytest.raises((ValueError, RuntimeError), match="embedder|embedding|identity"):
                dream_palace.Archiver(path, writer=writer).archive_then_delete({"id": drawer_id})
            assert server._get_collection().get(ids=[drawer_id])["ids"] == [drawer_id]
        assert not (tmp_path / "dream-archive.jsonl").exists()


def test_native_physical_restore_preserves_legacy_metadata_without_initializing_fields(tmp_path):
    from test_dream_procedural_palace import installed_palace

    path = str(tmp_path)
    with installed_palace(path) as server:
        writer = dream_palace.MempalaceWriter()
        seed = writer.add_drawer("w", "r", "Seed vector observation.")["drawer_id"]
        with writer.mutation():
            collection = server._get_collection()
            vectors = collection.get(ids=[seed], include=["embeddings"])["embeddings"]
            metadata = {"wing": "w", "room": "r", "filed_at": "2020-01-02T03:04:05+00:00"}
            # A pre-initialization row must be seeded beneath the modern write wrapper.
            collection._inner.add(
                ids=["legacy-row"], documents=["Legacy quasar observation."],
                metadatas=[metadata], embeddings=vectors)
            assert collection.get(ids=["legacy-row"], include=["metadatas"])["metadatas"] == [metadata]
            dream_palace.Archiver(path, writer=writer).archive_then_delete({"id": "legacy-row"})
            record = json.loads((tmp_path / "dream-archive.jsonl").read_text())
            writer.restore_archive(record)
            restored = server._get_collection().get(
                ids=["legacy-row"], include=["metadatas", "embeddings"])
            assert restored["metadatas"] == [metadata]
            assert list(map(list, restored["embeddings"])) == list(map(list, vectors))
            assert "legacy-row" in [
                hit.id for hit in server._get_collection().lexical_search(query="quasar").hits]


@pytest.mark.parametrize("legacy_metadata", [False, True])
def test_native_chroma_replay_keeps_encoding_or_refuses_metadata_transformation(
    tmp_path, monkeypatch, legacy_metadata,
):
    from mempalace.backends.base import EmbedderIdentity
    from mempalace.backends.chroma import ChromaBackend
    import mempalace.palace

    backend = ChromaBackend()
    collection = backend.get_or_create_collection(str(tmp_path), "drawers")
    collection.set_embedder_identity(EmbedderIdentity("fixture-model"))
    monkeypatch.setattr(mempalace.palace, "get_collection", lambda path: collection)
    writer = dream_palace.MempalaceWriter.__new__(dream_palace.MempalaceWriter)
    writer._use_hub, writer.palace_path = False, str(tmp_path)
    writer._server = SimpleNamespace(_invalidate_overview_caches=lambda: None)
    monkeypatch.setattr(writer, "mutation", lambda *args, **kwargs: nullcontext())
    record = archived()
    record["rows"][0]["metadata"]["filed_at"] = "2020-01-02T03:04:05+00:00"
    if not legacy_metadata:
        record["rows"][0]["metadata"]["last_modified"] = "2020-01-02T03:04:05+00:00"
    try:
        import mempalace.revisions
    except ImportError:
        record["revision_history"]["records"] = []
        record["rows"][0]["document"] = "legacy current café\n"
    metadata = record["rows"][0]["metadata"]
    try:
        if collection._sanitize_metadatas_for_chromadb([dict(metadata)]) == [metadata]:
            writer.restore_archive(record)
            restored = collection.get(ids=["chunk"], include=["documents", "metadatas"])
            assert restored["documents"] == [record["rows"][0]["document"]]
            assert restored["metadatas"] == [metadata]
        else:
            with pytest.raises(ValueError, match="metadata"):
                writer.restore_archive(record)
            assert not collection.get(ids=["chunk"])["ids"]
            assert not (tmp_path / "drawer_revisions.jsonl").exists()
            collection._collection.add(
                ids=["chunk"], documents=["Legacy source."], metadatas=[metadata],
                embeddings=[[1.0, 0.0]])
            deleted = []
            with pytest.raises(ValueError, match="metadata"):
                dream_palace.Archiver(
                    str(tmp_path), collection=collection,
                    writer=SimpleNamespace(delete_drawer=deleted.append),
                ).archive_then_delete({"id": "chunk"})
            assert deleted == []
            assert not (tmp_path / "dream-archive.jsonl").exists()
    finally:
        backend.close_palace(str(tmp_path))
