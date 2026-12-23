import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

import dream_harvest as dh
import dream_adopt
import dream_hub
import dream_palace
import pytest
from fake_hub import fake_hub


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
def test_adopt_refuses_whole_batch_when_protection_unavailable(tmp_path, fake_hub, monkeypatch, capsys, task):
    monkeypatch.setattr(dream_hub, "hub_call", lambda tool, args, **kw: fake_hub(tool, args))
    fake_hub.responses["mempalace_list_drawers"].append(dream_hub.HubResult(False, None, False))
    monkeypatch.setattr(dream_palace, "MempalaceWriter", lambda: pytest.fail("opened writer"))
    decisions = tmp_path / "decisions.json"
    decisions.write_text(json.dumps({"items": [{"id": key, "decision": {"action": task}}
                                               for key in ("one", "two")]}))
    assert dream_adopt.main(["--palace", str(tmp_path), "--task", task, "--decisions", str(decisions)]) == 3
    assert "protection_unavailable" in capsys.readouterr().err
    assert not fake_hub.rows and all(name != "mempalace_add_drawer" for name, _ in fake_hub.calls)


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
