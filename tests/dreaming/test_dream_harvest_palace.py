import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import dream_harvest as dh
import dream_adopt
import dream_hub
import dream_palace
import pytest
from fake_hub import fake_hub


def test_inspection_server_keeps_interpreter_library_path(tmp_path, monkeypatch):
    from dream_procedural_store import inspection_store

    libraries = os.pathsep.join(filter(None, (os.getenv("LD_LIBRARY_PATH"), str(tmp_path / "lib"))))
    monkeypatch.setenv("LD_LIBRARY_PATH", libraries)
    with mock.patch.object(subprocess, "Popen", side_effect=OSError("launch stopped")) as launch:
        with pytest.raises(OSError, match="launch stopped"):
            with inspection_store(tmp_path / "snapshot", "sqlite_exact", "minilm"):
                pytest.fail("unexpected launch")
    assert launch.call_args.kwargs["env"].get("LD_LIBRARY_PATH") == libraries


def test_exclusive_adoption_finishes_inspection_before_mutation(tmp_path, monkeypatch):
    from dream_lib import ProtectionUnavailable
    from dream_procedural_palace import live_protected_drawer_ids
    from test_dream_procedural_palace import installed_palace

    path = str(tmp_path)
    with installed_palace(path):
        writer = dream_palace.MempalaceWriter()
        held = writer.add_drawer("w", "procedural-drafts", "retained draft")["drawer_id"]
        ordinary = writer.add_drawer("w", "notes", "ordinary text")["drawer_id"]
    with installed_palace(path) as server:
        processes = []
        popen = subprocess.Popen

        def launch(*args, **kwargs):
            child = popen(*args, **kwargs)
            processes.append(child)
            return child

        monkeypatch.setattr(subprocess, "Popen", launch)
        with dream_palace.exclusive_adoption(path):
            child, = processes
            # Simulate expiry of the private server's lifetime watchdog.
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            assert held in live_protected_drawer_ids(path)
            writer = dream_palace.MempalaceWriter()
            writer.delete_drawer(ordinary)
            with pytest.raises(ValueError, match="protected"):
                writer.delete_drawer(held)
            with mock.patch.object(server, "_MCP_WRITER_LOCK_CM", object()):
                with pytest.raises(ProtectionUnavailable):
                    live_protected_drawer_ids(path)
        later = writer.add_drawer("w", "procedural-drafts", "later draft")["drawer_id"]
        assert live_protected_drawer_ids(path) == {held, later}


@pytest.mark.parametrize("task", ["merge", "prune"])
@pytest.mark.parametrize("backend", ["sqlite_exact", "chroma"])
@pytest.mark.parametrize("explicit", [False, True], ids=["original-cli", "offline"])
def test_exclusive_adoption_uses_private_hub_without_losing_archive(tmp_path, task, backend, explicit, monkeypatch):
    from test_dream_procedural_palace import installed_palace
    from test_dream_procedural import event_data
    from dream_metadata import canonical_json, content_hash
    path = tmp_path / "palace"
    path.mkdir()
    home = tmp_path / "operator"
    cache = home / ".cache/chroma/onnx_models/all-MiniLM-L6-v2"
    cache.parent.mkdir(parents=True)
    cache.symlink_to(os.environ["DREAMING_TEST_MODEL_CACHE"], target_is_directory=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(path))
    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", backend)
    monkeypatch.setenv("MEMPALACE_BACKEND", backend)
    monkeypatch.setenv("MEMPALACE_EMBEDDING_MODEL", "minilm")
    monkeypatch.setenv("MEMPALACE_MCP_READ_ONLY", "0")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("ANONYMIZED_TELEMETRY", "False")
    with installed_palace(str(path), backend=backend) as server:
        ok, reason = server._acquire_mcp_writer_lock()
        assert ok, reason
        owner = server._MCP_WRITER_LOCK_CM
        original = server.tool_add_drawer("w", "notes", "original lineage")["drawer_id"]
        event = event_data(origin_drawer_ids=[original])
        stored = server.tool_add_drawer("w", "procedural", canonical_json(event), added_by="dream-procedure")
        assert stored["success"], stored
        texts = ["alpha original", "beta original"] if task == "merge" else ["prune original"]
        if task == "prune":
            assert server.tool_add_drawer("w", "notes", "retained topic peer")["success"]
        members = []
        for text in texts:
            stored = server.tool_add_drawer("w", "notes", text)
            assert stored["success"], stored
            members.append({"wing": "w", "room": "notes", "id": stored["drawer_id"],
                            "text": text, "content_hash": content_hash(text)})
        item = {**members[0], "members": members, "decision": {"action": task, "text": "merged result"}}
        decisions = tmp_path / "decisions.json"
        params = {"age_floor_days": 0, "v_min": 1.} if task == "prune" else {}
        decisions.write_text(json.dumps({"task": task, "items": [item], "params": params}))
        archive = tmp_path / "archive.jsonl"
        command = [sys.executable, dream_adopt.__file__, "--palace", str(path),
                   "--decisions", str(decisions), "--archive-file", str(archive), "--offline"]
        online = subprocess.run(command[:-1], text=True, capture_output=True, timeout=60)
        assert online.returncode == 3, online.stdout + online.stderr
        assert "--offline" in online.stderr
        assert not archive.exists()
        refused = subprocess.run(command, text=True, capture_output=True, timeout=60)
        assert refused.returncode == 3, refused.stdout + refused.stderr
        assert "protection_unavailable" in refused.stderr
        assert server._MCP_WRITER_LOCK_CM is owner
        assert not archive.exists()
        for member in members:
            assert server.tool_get_drawer(member["id"])["content"] == member["text"]
    if not explicit:
        command = command[:-1]
    guarded = {"id": original, "wing": "w", "room": "notes", "content_hash": content_hash("original lineage")}
    decisions.write_text(json.dumps({"task": task, "items": [
        {**guarded, "members": [guarded], "decision": {"action": task, "text": "not authorized"}}]}))
    blocked = subprocess.run(command, text=True, capture_output=True, timeout=60)
    assert blocked.returncode == 1, blocked.stdout + blocked.stderr
    assert "procedural evidence/event drawer" in blocked.stderr
    assert not archive.exists()
    decisions.write_text(json.dumps({"task": task, "items": [item], "params": params}))
    result = subprocess.run(command + ["--verify"], text=True, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "verify:" in result.stderr
    assert not list(home.glob(".dream-maintenance-*"))
    with installed_palace(str(path), backend=backend) as server:
        assert server.tool_get_drawer(original)["content"] == "original lineage"
        entry = json.loads(archive.read_text())
        assert entry["reason"] == task
        assert [row["document"] for row in entry["rows"]] == texts
        assert all(row["embedding"] for row in entry["rows"])
        assert entry["member_ids"] == [member["id"] for member in members]
        for member in members:
            assert "not found" in server.tool_get_drawer(member["id"])["error"]
        if task == "merge":
            merged = server.tool_get_drawer(entry["id"])
            assert merged["content"].startswith("merged result\n\n<!--dreaming-meta:")
            assert merged["metadata"]["added_by"] == "dreaming"
            assert all(member["id"] in merged["content"] for member in members)


@pytest.mark.parametrize("task", ["merge", "prune"])
def test_verify_reharvest_propagates_blocked(tmp_path, monkeypatch, capsys, task):
    from fake_hub import empty_inventory
    monkeypatch.setattr(dream_hub, "hub_call", empty_inventory)
    monkeypatch.setattr(dream_palace, "exclusive_adoption", lambda path: contextlib.nullcontext())
    def blocked(argv):
        Path(argv[argv.index("--out") + 1]).write_text(json.dumps(
            {"status": "blocked", "reason": "protection_unavailable", "items": []}))
        return 3
    monkeypatch.setattr(dh, "main", blocked)
    monkeypatch.setattr(dream_palace, "MempalaceWriter", mock.Mock())
    decisions = tmp_path / "work.json"
    decisions.write_text(json.dumps({"task": task, "items": []}))
    assert dream_adopt.main(["--palace", str(tmp_path), "--decisions", str(decisions),
                            "--verify", "--strict"]) == 3
    err = capsys.readouterr().err
    assert "protection_unavailable" in err and "0 residual" not in err


@pytest.mark.parametrize("damage", ["header", "frame"])
def test_offline_adoption_refuses_damaged_chroma_snapshot_before_archive(tmp_path, damage):
    import chromadb
    import sqlite3
    from chromadb.config import Settings
    from test_dream_procedural_palace import installed_palace
    path = tmp_path / "palace"
    with installed_palace(str(path), backend="chroma"):
        with chromadb.PersistentClient(path=str(path), settings=Settings(anonymized_telemetry=False)) as client:
            client.create_collection("mempalace_drawers", embedding_function=None)
        wal = path / "chroma.sqlite3-wal"
        corrupt = b"not-a-valid-wal-header".ljust(32, b"\0")
        if damage == "frame":
            fixture = tmp_path / "fixture.sqlite3"
            with contextlib.closing(sqlite3.connect(fixture)) as connection:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("CREATE TABLE fixture(value)")
                connection.commit()
                frames = Path(str(fixture) + "-wal").read_bytes()
            assert len(frames) > 32 + 24
            corrupt = frames[:-1] + bytes([frames[-1] ^ 1])
        wal.write_bytes(corrupt)
        (path / "chroma.sqlite3-shm").write_bytes(b"\0" * 32768)
        decisions = tmp_path / "decisions.json"
        decisions.write_text(json.dumps({"task": "prune", "items": []}))
        result = subprocess.run([sys.executable, dream_adopt.__file__, "--palace", str(path),
            "--decisions", str(decisions), "--offline"], capture_output=True, text=True, timeout=60)
        assert result.returncode == 3, result.stderr
        assert "WAL" in result.stderr
        assert wal.read_bytes() == corrupt
        assert not (path / "dream-archive.jsonl").exists()


def test_offline_adoption_cannot_borrow_an_existing_server_lease(tmp_path):
    from test_dream_procedural_palace import installed_palace
    from dream_lib import ProtectionUnavailable
    with installed_palace(str(tmp_path)) as server:
        ok, reason = server._acquire_mcp_writer_lock()
        assert ok, reason
        owner = server._MCP_WRITER_LOCK_CM
        assert server.tool_add_drawer("w", "notes", "live")["success"]
        with pytest.raises(ProtectionUnavailable, match="existing writer"):
            with dream_palace.exclusive_adoption(str(tmp_path)):
                pytest.fail("maintenance must not share an active writer")
        assert server._MCP_WRITER_LOCK_CM is owner


@pytest.mark.parametrize("task", ["merge", "prune"])
def test_harvest_blocked_when_protection_unavailable(tmp_path, monkeypatch, task):
    monkeypatch.setattr(dream_hub, "hub_call", lambda *a, **kw: dream_hub.HubResult(False, None, False))
    monkeypatch.setattr(dream_palace, "load_logical_drawers", lambda *a, **kw: [{"id": "unsafe"}])
    out = tmp_path / "worklist.json"
    out.write_text('{"items":[{"id":"old"}]}')
    assert dh.main(["--palace", str(tmp_path), "--task", task, "--out", str(out)]) == 3
    blocked = json.loads(out.read_text())
    assert blocked["items"] == []
    assert blocked["status"] == "blocked"
    assert blocked["reason"] == "protection_unavailable"


@pytest.mark.parametrize("task", ["merge", "prune"])
@pytest.mark.parametrize("reason,status", [("native_scan_failed", 2), ("protection_unavailable", 3)])
@pytest.mark.parametrize("flags", [["--dry-run"], ["--offline"], ["--offline", "--verify", "--strict"]])
def test_blocked_worklist_never_dispatches(tmp_path, monkeypatch, capsys, task, reason, status, flags):
    decisions = tmp_path / "work.json"
    decisions.write_text(json.dumps({"status": "blocked", "reason": reason, "task": task, "items": []}))
    monkeypatch.setattr(dream_palace, "exclusive_adoption", lambda _: pytest.fail("opened lease"))
    monkeypatch.setattr(dream_adopt, "_apply", lambda *a: pytest.fail("dispatched blocked worklist"))
    assert dream_adopt.main(["--palace", str(tmp_path), "--decisions", str(decisions), *flags]) == status
    err = capsys.readouterr().err
    assert reason in err and "0 residual" not in err


@pytest.mark.parametrize("task", ["merge", "prune"])
def test_adopt_refuses_whole_batch_when_protection_unavailable(tmp_path, fake_hub, monkeypatch, capsys, task):
    monkeypatch.setattr(dream_hub, "hub_call", lambda tool, args, **kw: fake_hub(tool, args))
    monkeypatch.setattr(dream_palace, "exclusive_adoption", lambda path: contextlib.nullcontext())
    fake_hub.responses["mempalace_list_drawers"].append(dream_hub.HubResult(False, None, False))
    monkeypatch.setattr(dream_palace, "MempalaceWriter", lambda: pytest.fail("opened writer"))
    decisions = tmp_path / "decisions.json"
    decisions.write_text(json.dumps({"items": [{"id": key, "decision": {"action": task}}
                                               for key in ("one", "two")]}))
    assert dream_adopt.main(["--palace", str(tmp_path), "--task", task, "--decisions", str(decisions)]) == 3
    assert "protection_unavailable" in capsys.readouterr().err
    assert not fake_hub.rows and [name for name, _ in fake_hub.calls] == ["mempalace_list_drawers"]


def test_palace_delete_refused_when_protection_unavailable(tmp_path, monkeypatch):
    from dream_procedural_palace import ProtectionUnavailable
    from test_dream_procedural_palace import DrawerCollection, sanctioned_writer
    monkeypatch.setattr(dream_hub, "hub_call", lambda *a, **kw: dream_hub.HubResult(False, None, False))
    collection = DrawerCollection()
    key = collection.add("w", "diary", "evidence")["drawer_id"]
    with pytest.raises(ProtectionUnavailable):
        sanctioned_writer(str(tmp_path), collection).delete_drawer(key)
    assert key in collection.rows


@pytest.mark.parametrize("task", ["merge", "prune"])
def test_lost_protection_during_archive_stops_remaining_batch(task):
    from dream_procedural_palace import ProtectionUnavailable
    archiver = mock.Mock()
    archiver.archive_then_delete.side_effect = ProtectionUnavailable("hub unavailable")
    writer = mock.Mock()
    writer.add_drawer.return_value = {"drawer_id": "merged"}
    batch = [{"id": key, "action": task, "text": "new", "supersedes": [key],
              "wing": "w", "room": "diary"} for key in ("one", "two")]
    with pytest.raises(ProtectionUnavailable):
        if task == "merge":
            dream_adopt.apply_merge_decisions(batch, writer, archiver)
        else:
            dream_adopt.apply_prune_decisions(batch, archiver)
    assert archiver.archive_then_delete.call_count == 1
    assert writer.add_drawer.call_count == (1 if task == "merge" else 0)


class TestDefaultPalace(unittest.TestCase):
    def test_default_palace_reads_mempalace_config_env(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("DREAMING_TEST_TMPDIR")) as td:
            config_path = os.path.join(td, "config.json")
            with open(config_path, "w", encoding="utf-8") as fh:
                json.dump({"palace_path": "~/palace-from-config"}, fh)

            with mock.patch.dict(os.environ, {"MEMPALACE_CONFIG": config_path}):
                self.assertEqual(dh._default_palace(), os.path.expanduser("~/palace-from-config"))

    def test_default_palace_returns_none_without_palace_path(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("DREAMING_TEST_TMPDIR")) as td:
            config_path = os.path.join(td, "config.json")
            with open(config_path, "w", encoding="utf-8") as fh:
                json.dump({"collection_name": "mempalace_drawers"}, fh)

            with mock.patch.dict(os.environ, {"MEMPALACE_CONFIG": config_path}):
                self.assertIsNone(dh._default_palace())

    def test_default_palace_returns_none_for_missing_config(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("DREAMING_TEST_TMPDIR")) as td:
            missing_config = os.path.join(td, "missing.json")

            with mock.patch.dict(os.environ, {"MEMPALACE_CONFIG": missing_config}):
                self.assertIsNone(dh._default_palace())

    def test_main_errors_cleanly_when_no_palace_can_be_resolved(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("DREAMING_TEST_TMPDIR")) as td:
            missing_config = os.path.join(td, "missing.json")
            stderr = io.StringIO()

            with mock.patch.dict(os.environ, {"MEMPALACE_CONFIG": missing_config}):
                with contextlib.redirect_stderr(stderr):
                    try:
                        rc = dh.main([])
                    except SystemExit as ex:
                        rc = ex.code

            self.assertNotEqual(rc, 0)
            self.assertIn("no --palace given", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
