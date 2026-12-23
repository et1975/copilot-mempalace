"""Exercise the installed forwarder's JSON-RPC decoding without a live hub."""

import json
from types import SimpleNamespace

import pytest
from mempalace import config, hub_client

import dream_hub


def test_palace_path_env_then_config(monkeypatch):
    monkeypatch.setattr(config, "MempalaceConfig", lambda: SimpleNamespace(palace_path="/configured"))
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", "/override")
    assert dream_hub.palace_path() == "/override"
    monkeypatch.delenv("MEMPALACE_PALACE_PATH")
    assert dream_hub.palace_path() == "/configured"


@pytest.mark.parametrize(("response", "expected"), [
    (None, (False, None, False)),
    ({"result": {"content": []}}, (True, None, True)),
    ({"result": {"content": [{"text": json.dumps({"backend": "chroma"})}]}},
     (True, {"backend": "chroma"}, False)),
    ({"error": {"message": "refused"}}, (True, {"success": False, "error": "refused"}, False)),
])
def test_hub_call_maps_three_outcomes(monkeypatch, response, expected):
    def call_tool(name, arguments, *, timeout):
        assert (name, arguments, timeout) == ("mempalace_status", {}, 1.25)
        return response

    def discover(path):
        assert path == "/selected"
        if response is not None:
            return SimpleNamespace(read_only=False, healthy=lambda: True, call_tool=call_tool)

    monkeypatch.setattr(hub_client.HubClient, "discover", discover)
    result = dream_hub.hub_call("mempalace_status", {}, palace="/selected", timeout=1.25)
    assert (result.handled, result.value, result.unknown_outcome) == expected
