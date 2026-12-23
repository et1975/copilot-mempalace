"""Scriptable hub boundary using the installed list/get/add tools over in-memory rows."""

from collections import defaultdict, deque
from copy import deepcopy
import os
import sys

import pytest

from dream_hub import HubResult


def _matches(metadata, where):
    if not where:
        return True
    if "$and" in where:
        return all(_matches(metadata, clause) for clause in where["$and"])
    if "$or" in where:
        return any(_matches(metadata, clause) for clause in where["$or"])
    key, value = next(iter(where.items()))
    if isinstance(value, dict):
        return metadata.get(key) in value["$in"]
    return metadata.get(key) == value


class FakeHub:
    def __init__(self, server):
        self.server = server
        self.rows = {}
        self.calls = []
        self.responses = defaultdict(deque)
        self.status = {"backend": "chroma", "total_drawers": 0}

    def seed(self, drawer_id, body, *, wing="project", room="procedural", **metadata):
        self.rows[drawer_id] = (body, {"wing": wing, "room": room, **metadata})

    def upsert(self, *, ids, documents, metadatas):
        for key, body, meta in zip(ids, documents, metadatas, strict=True):
            self.seed(key, body, **meta)

    def interleave(self, write):
        """Run a second writer after the next preflight, just before its add."""
        self.responses["mempalace_add_drawer"].append(lambda *_: write())

    def get(self, *, ids=None, where=None, include=None, limit=None, offset=0):
        selected = [key for key, (_, meta) in self.rows.items()
                    if (ids is None or key in ids) and _matches(meta, where)]
        selected = selected[offset:][:limit]
        return {"ids": selected, "documents": [self.rows[key][0] for key in selected],
                "metadatas": [deepcopy(self.rows[key][1]) for key in selected]}

    def __call__(self, tool, args):
        self.calls.append((tool, deepcopy(args)))
        script = self.responses[tool]
        if script:
            reply = script.popleft()
            if isinstance(reply, HubResult):
                return reply
            reply(self, args)
        if tool == "mempalace_status":
            value = self.status
        elif tool == "mempalace_list_drawers":
            value = self.server.tool_list_drawers(**args)
        elif tool == "mempalace_get_drawers":
            value = self.server.tool_get_drawers(**args)
        elif tool == "mempalace_add_drawer":
            value = self.server.tool_add_drawer(**args)
        else:
            raise AssertionError(f"unexpected hub tool: {tool}")
        return HubResult(True, value, False)


@pytest.fixture
def fake_hub(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_path / "palace"))
    monkeypatch.setattr(sys, "argv", ["fake-hub"])
    # The server's import-time stdio protection is for a standalone MCP process.
    stdout, fd = sys.stdout, os.dup(1)
    try:
        from mempalace import mcp_server
    finally:
        os.dup2(fd, 1)
        os.close(fd)
        sys.stdout = stdout
    hub = FakeHub(mcp_server)
    monkeypatch.setattr(mcp_server, "_get_collection", lambda create=False: hub)
    monkeypatch.setattr(mcp_server, "_wal_log", lambda *_: None)
    monkeypatch.setattr(mcp_server, "_wal_result", lambda *_: None)
    monkeypatch.setattr(mcp_server, "_invalidate_overview_caches", lambda: None)
    monkeypatch.setattr(mcp_server, "_is_chroma_backend", lambda: False)
    monkeypatch.setattr(mcp_server, "_palace_known_wings",
                        lambda: {meta["wing"] for _, meta in hub.rows.values()})
    return hub
