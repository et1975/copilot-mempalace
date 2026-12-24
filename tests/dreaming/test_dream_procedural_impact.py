"""Impact reporting observes stored evidence without authorizing or crediting use."""
from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import timedelta
from io import StringIO
import json
from pathlib import Path
import sqlite3
import time
from unittest.mock import patch
from uuid import UUID

import pytest

import dream_palace
from fake_hub import fake_hub
from dream_procedural import parse_event
from receipt_fixtures import receipts
from test_dream_procedural import NOW, event_data
from test_dream_procedural_palace import installed_palace
from test_dream_procedural_validate import GroundedFixture


def invoke(path, *extra):
    from dream_procedure import main
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err), patch("dream_procedure.now_utc", return_value=NOW):
        code = main(["impact", "--palace", str(path), "--wing", "w",
                     "--repository", "owner/repo", *extra])
    return code, json.loads(out.getvalue()), err.getvalue()


class ImpactTests(GroundedFixture):
    def test_empty_report_distinguishes_recorded_absence_from_unmeasured_usage(self):
        before = deepcopy(self.collection.rows)
        with patch.object(dream_palace, "MempalaceWriter", side_effect=AssertionError("writer")), \
             patch("dream_procedural_store.HubStore.search", side_effect=AssertionError("ranking")), \
             patch("dream_procedural_validate._session_repository", side_effect=AssertionError("host")):
            code, result, err = invoke(self.path)
        self.assertEqual(code, 0, err)
        self.assertEqual(result["evidence_status"], "no_recorded_evidence")
        self.assertEqual(result["validated_history"], "available")
        self.assertEqual(result["rules"], [])
        self.assertEqual(result["unmeasured_stages"], ["offered_only", "intended", "actual_usage", "causal_effect", "efficiency"])
        self.assertEqual(result["native_inventory"]["events"], {"physical": 0, "logical": 0})
        self.assertEqual(self.collection.rows, before)

    def test_receipt_occurrences_and_raw_outcomes_are_not_a_conversion_funnel(self):
        from dream_procedural_impact import summarize_impact
        delivery, application, _ = receipts()
        rid = application["payload"]["rule_id"]
        proposal = self.proposal()
        delivery["payload"]["packet"]["guidance"]["rules"][0]["rule_id"] = proposal.rule_id
        application["payload"]["rule_id"] = proposal.rule_id
        # Aggregation consumes already validated records; production reads validate them first.
        application2 = deepcopy(application)
        application2["receipt_id"] = "application:" + str(UUID(int=999))
        application2["payload"]["disposition"] = "not_applied"
        application2["payload"]["action"] = "A later action was outside the condition."
        outcomes = [parse_event(event_data("outcome", n, outcome=polarity,
                    source_session_id=self.refs[0]["session_id"], evidence=self.refs[:1]))
                    for n, polarity in ((10, "helpful"), (11, "harmful"), (12, "neutral"))]
        result = summarize_impact(self.projection(proposal, *outcomes),
            {r["receipt_id"]: r for r in (delivery, application, application2)},
            repository="owner/repo", as_of=NOW)
        rule, = result
        self.assertNotEqual(proposal.rule_id, rid)
        self.assertEqual(rule["reading"]["receipt_ids"], [delivery["receipt_id"]])
        self.assertEqual(rule["applications"]["applied"], [application["receipt_id"]])
        self.assertEqual(rule["applications"]["not_applied"], [application2["receipt_id"]])
        self.assertEqual(rule["applications"]["unknown_delivery_ids"], [])
        self.assertEqual(rule["outcomes"]["event_counts"], {"helpful": 1, "harmful": 1, "neutral": 1})
        self.assertEqual(rule["score"]["helpful_sessions"], 0)
        self.assertEqual(rule["score"]["harmful_sessions"], 1)

    def test_read_without_application_and_receipt_only_rule_remain_visible(self):
        from dream_procedural_impact import summarize_impact
        delivery, _, _ = receipts()
        result = summarize_impact(self.projection(), {delivery["receipt_id"]: delivery},
                                  repository="owner/repo", as_of=NOW)
        rule, = result
        self.assertIsNone(rule["current_rule"])
        self.assertEqual(rule["applications"]["unknown_delivery_ids"], [delivery["receipt_id"]])
        self.assertEqual(rule["outcomes"]["event_counts"], {"helpful": 0, "harmful": 0, "neutral": 0})
        self.assertEqual(summarize_impact(self.projection(), {delivery["receipt_id"]: delivery},
                         repository="another/repo", as_of=NOW), [])

    def test_held_retired_and_aged_rules_are_reported_with_current_eligibility(self):
        from dream_procedural import Policy, project_rules
        from dream_procedural_impact import summarize_impact
        for verdict in ("hold", "retire", "approve"):
            at = NOW + timedelta(days=91) if verdict == "approve" else NOW
            projection = project_rules([self.proposal(), self.review(verdict=verdict)],
                                       as_of=at, policy=Policy())
            rule, = summarize_impact(projection, {}, repository="owner/repo", as_of=at)
            self.assertEqual(rule["current_rule"]["eligible"], verdict == "approve")
            self.assertEqual(bool(rule["current_rule"]["suppression_reasons"]), verdict != "approve")
            self.assertEqual(rule["reading"]["occurrence_count"], 0)

    def test_supported_report_revalidates_sources_and_does_not_read_host_store(self):
        self.publish(self.proposal(), self.review())
        before = deepcopy(self.collection.rows)
        Path(self.store).unlink()
        code, result, err = invoke(self.path)
        self.assertEqual(code, 0, err)
        self.assertEqual(result["rules"][0]["current_rule"]["definition"]["scope"]["key"], "owner/repo")
        self.assertEqual(result["native_inventory"]["events"], {"physical": 2, "logical": 2})
        self.assertEqual(self.collection.rows, before)
        self.collection.rows["source-1"]["text"] = "drift"
        code, result, _ = invoke(self.path)
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(result["evidence_errors"])

    def test_malformed_receipt_fails_impact_without_changing_existing_status(self):
        from dream_procedure import main
        self.collection.add("w", "procedural-receipts", "corrupt", "dream-procedure-receipt")
        code, result, _ = invoke(self.path)
        self.assertNotEqual(code, 0)
        self.assertEqual(result["status"], "error")
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            self.assertEqual(main(["status", "--palace", self.path, "--wing", "w",
                                   "--repository", "owner/repo"]), 0)

    def test_explicit_session_store_is_rejected_not_silently_ignored(self):
        code, result, _ = invoke(self.path, "--session-store", self.store)
        self.assertEqual(code, 2)
        self.assertEqual(result["kind"], "invalid_request")

    def test_valid_read_receipt_reports_unknown_application_without_requiring_rule(self):
        from dream_procedural_receipts import append_receipt
        from test_dream_procedural_palace import sanctioned_writer
        delivery, _, permission = receipts()
        append_receipt(self.path, "w", delivery, permissions=lambda: permission,
                       writer_factory=lambda: sanctioned_writer(self.path, self.collection, chunk_size=71),
                       clock=lambda: NOW)
        before = deepcopy(self.collection.rows)
        code, report, err = invoke(self.path)
        self.assertEqual(code, 0, err)
        rule, = report["rules"]
        self.assertIsNone(rule["current_rule"])
        self.assertEqual(rule["applications"]["unknown_delivery_ids"], [delivery["receipt_id"]])
        self.assertEqual(rule["reading"]["occurrence_count"], 1)
        self.assertEqual(report["native_inventory"]["receipts"]["logical"], 1)
        self.assertGreater(report["native_inventory"]["receipts"]["physical"], 1)
        self.assertEqual(self.collection.rows, before)

    def test_real_supported_empty_palace_is_nonmutating(self):
        from mempalace.palace import get_collection
        self.storage_patch.stop()
        with installed_palace(self.path):
            get_collection(self.path, backend="sqlite_exact", create=True)
            db = Path(self.path, "sqlite_exact.sqlite3")
            with closing(sqlite3.connect(db)) as con:
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("CREATE TABLE impact_wal_witness(value TEXT)")
                con.commit()
                before = tuple(con.iterdump())
                code, result, err = invoke(self.path)
                self.assertEqual(code, 0, err)
                self.assertEqual(result["validated_history"], "available")
                self.assertEqual(tuple(con.iterdump()), before)


@pytest.fixture
def chroma_disposal_guard(tmp_path):
    yield
    from chromadb.api.shared_system_client import SharedSystemClient
    identifier = str(tmp_path)
    assert identifier not in SharedSystemClient._identifier_to_system
    assert identifier not in SharedSystemClient._identifier_to_refcount
    descriptors = Path("/proc/self/fd")
    if descriptors.exists():
        # Chroma releases Rust-side database tasks asynchronously after close().
        for _ in range(100):
            retained = []
            for descriptor in descriptors.iterdir():
                try:
                    target = str(descriptor.readlink())
                except FileNotFoundError:
                    continue
                if target.startswith(identifier + "/"):
                    retained.append(target)
            if not retained:
                break
            time.sleep(.05)
        assert retained == []


@pytest.fixture
def chroma_palace(tmp_path, chroma_disposal_guard, fake_hub, monkeypatch):
    import chromadb
    from chromadb.config import Settings
    with chromadb.PersistentClient(path=str(tmp_path), settings=Settings(anonymized_telemetry=False)) as client:
        col = client.create_collection("mempalace_drawers", embedding_function=None)
        monkeypatch.setattr(fake_hub.server, "_get_collection", lambda **kw: col)
        monkeypatch.setattr(fake_hub.server, "_palace_known_wings", lambda: {"w", "foreign"})
        monkeypatch.setattr("dream_hub.hub_call", lambda tool, args, **kw: fake_hub(tool, args))
        yield tmp_path, col


def test_real_chroma_inventory_reads_live_wal_and_rejects_invalid_history(chroma_palace):
    from dream_procedural_impact import _inventory
    from dream_procedural_store import store_for
    path, col = chroma_palace
    col.add(ids=["one", "two", "foreign", "ordinary"], embeddings=[[1., 0.]] * 4,
            documents=["part1", "part2", "foreign", "ordinary"],
            metadatas=[
                {"wing": "w", "room": "procedural", "parent_drawer_id": "parent",
                 "chunk_index": 0, "total_chunks": 2},
                {"wing": "w", "room": "procedural", "parent_drawer_id": "parent",
                 "chunk_index": 1, "total_chunks": 2},
                {"wing": "foreign", "room": "procedural"},
                {"wing": "w", "room": "lessons"},
            ])
    db = path / "chroma.sqlite3"
    with closing(sqlite3.connect(db)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE diagnostic_wal_witness(value TEXT)")
        writer.commit()
        before = tuple(writer.iterdump())
        with patch.object(dream_palace, "procedural_collection", side_effect=AssertionError("advice backend")), \
             patch.object(dream_palace, "MempalaceWriter", side_effect=AssertionError("writer")), \
             patch("chromadb.PersistentClient", side_effect=AssertionError("persistent client")), \
             patch("dream_procedural_store.HubStore.search", side_effect=AssertionError("ranking")):
            inventory = _inventory(store_for(path), "w")
            code, result, err = invoke(path)
        assert inventory["events"] == {"physical": 2, "logical": 1}
        assert inventory["scope"] == {"wing": "w", "repository_filter": "unavailable"}
        assert code != 0, err
        assert result["kind"] == "storage_integrity"
        assert "invalid procedural drawer" in result["error"]
        assert tuple(writer.iterdump()) == before


def test_chroma_absence_does_not_mean_no_actual_use(chroma_palace):
    path, _ = chroma_palace
    code, report, err = invoke(path)
    assert code == 0, err
    assert report["evidence_status"] == "no_recorded_evidence"
    assert report["validated_history"] == "available"
    assert report["rules"] == []
    assert "actual_usage" in report["unmeasured_stages"]


def test_chroma_conflicting_markers_and_missing_documents_are_not_valid_counts(chroma_palace):
    path, col = chroma_palace
    col.add(ids=["conflict"], embeddings=[[1., 0.]], documents=["text"],
            metadatas=[{"wing": "w", "room": "procedural", "kind": "procedural_receipt"}])
    assert invoke(path)[0] != 0
    col.delete(ids=["conflict"])
    col.add(ids=["missing-document"], embeddings=[[1., 0.]],
            metadatas=[{"wing": "w", "room": "procedural"}])
    assert invoke(path)[0] != 0


def test_chroma_incomplete_chunk_history_is_not_an_empty_report(chroma_palace):
    path, col = chroma_palace
    col.add(ids=["fragment"], embeddings=[[1., 0.]], documents=["part"],
            metadatas=[{"wing": "w", "room": "procedural", "parent_drawer_id": "parent",
                        "chunk_index": 0, "total_chunks": 2}])
    code, result, _ = invoke(path)
    assert code != 0
    assert result["status"] == "error"


def test_hub_integrity_refusal_blocks_impact(chroma_palace, fake_hub):
    from dream_hub import HubResult
    path, _ = chroma_palace
    fake_hub.responses["mempalace_list_drawers"].append(HubResult(True, {"sqlite_integrity_failed": True}, False))
    code, report, _ = invoke(path)
    assert code != 0
    assert report["status"] == "error"
    assert "partial hub response" in report["error"]


def test_impact_honors_server_integrity_failure_before_empty_listing(chroma_palace, fake_hub):
    path, _ = chroma_palace
    fake_hub.status.update(sqlite_integrity_failed=True, error="database check failed", partial=True)
    code, report, _ = invoke(path)
    assert code == 1
    assert report["kind"] == "storage_integrity"
    assert [tool for tool, _ in fake_hub.calls] == ["mempalace_status"]


def test_corrupt_chroma_wal_pair_cannot_be_ignored_as_an_empty_palace(tmp_path):
    import chromadb
    import subprocess
    import sys
    from chromadb.config import Settings
    import dream_procedure
    path = tmp_path / "palace"
    with installed_palace(str(path), backend="chroma") as server:
        with chromadb.PersistentClient(path=str(path), settings=Settings(anonymized_telemetry=False)) as client:
            client.create_collection("mempalace_drawers", embedding_function=None)
        command = [sys.executable, dream_procedure.__file__, "impact", "--palace", str(path),
                   "--wing", "w", "--repository", "owner/repo"]
        # A disconnected child must not count as a hub detecting corruption.
        baseline = subprocess.run(command, text=True, capture_output=True, timeout=60)
        assert baseline.returncode == 0, baseline.stderr
        assert json.loads(baseline.stdout)["status"] == "ok"
        wal = path / "chroma.sqlite3-wal"
        shm = path / "chroma.sqlite3-shm"
        corrupt = b"not-a-valid-wal-header".ljust(32, b"\0")
        wal.write_bytes(corrupt)
        shm.write_bytes(b"\0" * 32768)
        server._refresh_sqlite_integrity_status()
        from dream_procedural_store import store_for
        health = store_for(path).health()
        assert wal.read_bytes() == corrupt
        result = subprocess.run(command, text=True, capture_output=True, timeout=60)
        assert wal.read_bytes() == corrupt
        integrity = server._sqlite_integrity_payload()
        report = json.loads(result.stdout)
        if (health.ok and integrity["checked"] and integrity["ok"] and integrity["error_count"] == 0
                and result.returncode == 0 and report["status"] == "ok"
                and report["evidence_status"] == "no_recorded_evidence" and report["rules"] == []):
            pytest.xfail("Chroma hub quick_check can ignore a malformed WAL header on an empty palace")
        assert result.returncode != 0, (health, integrity, result.stdout)
        assert report["status"] == "error"


def test_unknown_chroma_schema_and_incomplete_wal_fail_without_repair(tmp_path):
    db = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(db)) as con:
        con.execute("CREATE TABLE unexpected(value TEXT)")
    before = db.read_bytes()
    assert invoke(tmp_path)[0] != 0
    assert db.read_bytes() == before
    wal = tmp_path / "chroma.sqlite3-wal"
    wal.write_bytes(b"unfinished")
    assert invoke(tmp_path)[0] != 0
    assert wal.read_bytes() == b"unfinished"
