"""Precheck uses hub health and scoped eligibility, not a ranking query."""
import json
import subprocess
import sys
from unittest.mock import patch

import pytest

import dream_hub
import dream_palace
import dream_procedure
from dream_hub import HubResult
from dream_procedural import parse_event
from fake_hub import fake_hub
from test_dream_procedural import event_data
from test_dream_procedural_drafts import DraftFixture
from test_dream_procedural_palace import installed_palace


class PrecheckTests(DraftFixture):
    def test_precheck_reports_wing_and_has_rules(self):
        self.publish(self.proposal(), self.review())
        code, cold, error = self.run_command("precheck", "--cwd", self.tmp.name)
        self.assertEqual(code, 0, error)
        self.assertFalse(cold["has_rules"])  # candidate
        self.publish(*(parse_event(event_data("outcome", 10 + i,
            source_session_id=ref["session_id"], evidence=[ref])) for i, ref in enumerate(self.refs)))
        with patch.object(self.collection, "search", side_effect=AssertionError("ranking")):
            code, warm, error = self.run_command("precheck", "--cwd", self.tmp.name)
            self.assertEqual(code, 0, error)
            self.assertEqual((warm["wing"], warm["wing_status"], warm["health"]), ("w", "explicit", "ok"))
            self.assertTrue(warm["has_rules"])
            code, foreign, error = self.run_command("precheck", "--cwd", self.tmp.name,
                                                    "--repository", "another/repo")
            self.assertEqual(code, 0, error)
            self.assertFalse(foreign["has_rules"])


def test_precheck_writes_alias_fact_once(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    cwd = tmp_path / "local-checkout"
    cwd.mkdir()

    def command(*args):
        result = subprocess.run([sys.executable, dream_procedure.__file__, *args, "--cwd", str(cwd)],
                                text=True, capture_output=True, timeout=5, cwd=cwd)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    with installed_palace(str(palace)):
        writer = dream_palace.MempalaceWriter()
        with writer.mutation():
            writer.add_drawer("my-project", "diary", "Initialize a disposable project.")
        resolved = command("resolve-wing")
        assert (resolved["wing"], resolved["wing_status"]) == ("local_checkout", "proposed")
        first = command("precheck", "--repository", "owner/my-project")
        assert first["wing"] == "my_project" and first["wing_status"] == "existing"
        assert first["health"] == "ok" and first["has_rules"] is False
        assert first["palace"] == str(palace)
        assert first["alias_fact"] == "written"
        assert command("precheck", "--repository", "owner/my-project")["alias_fact"] == "exists"


@pytest.mark.parametrize("response, health, status", [
    ({"wings": {}}, "ok", "proposed"),
    ({"wings": {"project": 1, "checkout": 3}}, "ok", "ambiguous"),
    ({"partial": True, "wings": {}}, "hub_unavailable", None),
])
def test_precheck_never_calls_mempalace_search(fake_hub, tmp_path, monkeypatch, capsys,
                                              response, health, status):
    cwd = tmp_path / "checkout"
    cwd.mkdir()
    fake_hub.responses["mempalace_list_wings"].append(HubResult(True, response, False))
    fake_hub.responses["mempalace_kg_query"].extend(
        [HubResult(True, {"active_facts": []}, False)] * 4)
    fake_hub.responses["mempalace_kg_add"].append(HubResult(True, {"success": True}, False))

    def call(tool, args, *, palace):
        assert palace == str(tmp_path / "palace")
        return fake_hub(tool, args)

    monkeypatch.setattr(dream_hub, "hub_call", call)
    assert dream_procedure.main(["precheck", "--cwd", str(cwd), "--repository", "owner/project"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["health"] == health and data["wing_status"] == status
    assert data["has_rules"] is False
    assert not any(tool == "mempalace_search" for tool, _ in fake_hub.calls)
    if status != "proposed":
        assert data["wing"] is None
        assert not any(tool == "mempalace_kg_add" for tool, _ in fake_hub.calls)
