"""Review pointers are generated metadata, not original observations."""
import json

import pytest

import dream_hub
from dream_metadata import (GeneratedTransportEvidence, content_hash, is_generated_observation,
                            reject_generated_transport, split_dream_metadata)
from dream_procedure import main
from dream_procedural_drafts import DraftPacket, write_draft
from dream_procedural_palace import live_protected_drawer_ids, read_events
from dream_procedural_store import HubStore, StorageIntegrity
from fake_hub import fake_hub


RULE = "proc:" + "a" * 64
PROMPT = "private sentinel: change the adapter"


def receipt(ids):
    return {"schema_version": 1, "repository": "owner/repo", "session_id": "session-one",
            "generation": 3, "task": PROMPT, "task_digest": content_hash(PROMPT),
            "delivered_rule_ids": ids, "guidance_as_of": "2026-09-26T20:00:00Z"}


def test_draft_written_to_drafts_room(fake_hub):
    store = HubStore(fake_hub)
    packet = DraftPacket.from_receipt(receipt([RULE]))
    key = write_draft(store, "existing_wing", packet)
    row, = store.list_room("existing_wing", "procedural-drafts")
    assert row.id == key
    body, meta = split_dream_metadata(row.as_drawer())
    assert meta["added_by"] == "dream-procedure-draft"
    assert meta["generated_summary"] is True
    data = json.loads(body)
    assert data["rule_ids"] == [RULE]
    assert data["session_ref"] == "session-one:3"
    assert 0 < len(data["task_summary"]) <= 500


def test_draft_not_counted_as_support(fake_hub):
    store = HubStore(fake_hub)
    key = write_draft(store, "project", DraftPacket.from_receipt(receipt([RULE])))
    assert live_protected_drawer_ids(store) == {key}
    assert read_events(store, "project") == []
    row = store.get(key)
    assert is_generated_observation(row.as_drawer())
    with pytest.raises(GeneratedTransportEvidence):
        reject_generated_transport("Copied draft: " + json.dumps(row.body))


def test_zero_items_no_draft(fake_hub):
    packet = DraftPacket.from_receipt(receipt([]))
    assert write_draft(HubStore(fake_hub), "project", packet) is None
    assert not fake_hub.calls


def test_draft_verifies_only_acknowledged_drawer(fake_hub):
    fake_hub.seed("older", "unrelated", wing="existing_wing", room="procedural-drafts")
    key = write_draft(HubStore(fake_hub), "Existing-Wing", DraftPacket.from_receipt(receipt([RULE])))
    assert [tool for tool, _ in fake_hub.calls] == ["mempalace_add_drawer", "mempalace_get_drawers"]
    assert fake_hub.calls[-1][1]["drawer_ids"] == [key]


@pytest.mark.parametrize("field", ["drawer_id", "wing", "room", "content", "added_by"])
def test_draft_rejects_mismatched_acknowledged_drawer(fake_hub, field):
    row = {"drawer_id": "claimed", "wing": "existing_wing", "room": "procedural-drafts",
           "content": "review only", "added_by": "dream-procedure-draft"}
    row[field] = "existing-wing" if field == "wing" else "different"
    row["metadata"] = {key: row[key] for key in ("wing", "room", "added_by")}
    fake_hub.responses["mempalace_add_drawer"].append(dream_hub.HubResult(
        True, {"success": True, "drawer_id": "claimed"}, False))
    fake_hub.responses["mempalace_get_drawers"].append(dream_hub.HubResult(
        True, {"results": [row], "count": 1, "errors": 0}, False))
    with pytest.raises(StorageIntegrity):
        HubStore(fake_hub).append("existing_wing", "procedural-drafts", "review only", {})


def test_rule_ids_cannot_carry_unreviewed_text(fake_hub):
    packet = DraftPacket("owner/repo", {RULE: PROMPT}, "session-one:3")
    with pytest.raises(ValueError):
        write_draft(HubStore(fake_hub), "project", packet)
    assert not fake_hub.calls


@pytest.fixture
def file_draft(fake_hub, tmp_path, monkeypatch, capsys):
    palace = tmp_path / "palace"
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(receipt([RULE])))

    def call(tool, args, *, palace):
        assert palace == str(tmp_path / "palace")
        return fake_hub(tool, args)

    monkeypatch.setattr(dream_hub, "hub_call", call)
    status = main(["draft", "--palace", str(palace), "--wing", "existing_wing",
                   "--repository", "owner/repo", "--input", str(path), "--file-in-palace"])
    out, err = capsys.readouterr()
    assert status == 0, err
    return json.loads(out)


def test_draft_has_no_prompt_text(file_draft, fake_hub):
    row = HubStore(fake_hub).get(file_draft["drawer_id"])
    assert PROMPT not in row.body
    assert content_hash(PROMPT) not in row.body
    assert PROMPT not in json.dumps(fake_hub.calls)
    assert PROMPT not in json.dumps(file_draft)


def test_receipts_not_written_to_palace(file_draft, fake_hub):
    assert file_draft["status"] == "filed"
    assert [(args["wing"], args["room"]) for tool, args in fake_hub.calls
            if tool == "mempalace_add_drawer"] == [("existing_wing", "procedural-drafts")]
