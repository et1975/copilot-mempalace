"""Check the Copilot CLI schema for every shipped hook registration."""

import json
from pathlib import Path


HOOKS = Path(__file__).resolve().parents[2] / "hooks"


def test_registration_files_use_documented_schema():
    registrations = {}
    for path in HOOKS.glob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        if "hooks" in data:
            assert data.get("version") == 1, path.name
            registrations[path.name] = data["hooks"]

    assert registrations, "No hook registrations found"
    for name, hooks in registrations.items():
        for event, entries in hooks.items():
            for entry in entries:
                assert "timeoutSec" in entry, (name, event)
                assert "timeout" not in entry, (name, event)
