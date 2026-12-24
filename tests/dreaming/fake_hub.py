"""Scriptable hub boundary using the installed list/get/add tools over in-memory rows."""

from collections import defaultdict, deque
from copy import deepcopy
from contextlib import contextmanager
import os
import sys
from threading import RLock, Thread
from unittest.mock import patch

import pytest

from dream_hub import HubResult
from dream_procedural_store import HubStore, SearchScores


class FixedSearch:
    """Deterministic search boundary for isolated projection/replay tests."""

    def __init__(self, scores=None):
        self.scores = scores or {}
        self.seen = []

    def search(self, wing, room, query, events):
        self.seen.extend(events)
        return SearchScores({e.rule_id: self.scores.get(e.rule_id, 1.) for e in events}, None)


def _server():
    stdout, fd = sys.stdout, os.dup(1)
    try:
        with patch.object(sys, "argv", ["fake-hub"]):
            from mempalace import mcp_server
    finally:
        os.dup2(fd, 1)
        os.close(fd)
        sys.stdout = stdout
    return mcp_server


_dispatch_lock = RLock()


def empty_inventory(tool, args, *, palace):
    assert tool == "mempalace_list_drawers" and palace
    return HubResult(True, {"drawers": [], "total": 0, "count": 0, "offset": args["offset"],
                            "limit": args["limit"]}, False)


class CollectionHub(HubStore):
    """Exercise the installed hub handlers over fault-injectable legacy rows."""

    def __init__(self, path, collection, writer):
        super().__init__(self.dispatch, palace_path=os.path.realpath(path))
        self.collection = collection
        self.writer = writer
        self._tools = writer._tools
        self.add_drawer = writer.add_drawer
        self.delete_drawer = writer.delete_drawer
        self.mutation = writer.mutation
        self.server = _server()
        self.calls = []

    def dispatch(self, tool, args, *, palace=None):
        assert palace is None or os.path.realpath(palace) == self.palace_path
        self.calls.append((tool, args))
        with _dispatch_lock:
            if tool == "mempalace_add_drawer":
                try:
                    value = self.add_drawer(**args)
                except RuntimeError as exc:
                    value = {"success": False, "error": str(exc)}
            elif tool == "mempalace_search":
                value = self.collection.search(**args)
            elif tool == "mempalace_find_duplicates":
                from mempalace.duplicate_clusters import find_duplicate_clusters
                value = find_duplicate_clusters(self.collection, **args)
            elif tool == "mempalace_status":
                value = {"backend": "sqlite_exact", "total_drawers": len(self.collection.rows)}
            else:
                with patch.object(self.server, "_get_collection", lambda **kw: self.collection), \
                     patch.object(self.server, "_is_chroma_backend", lambda: False), \
                     patch.object(self.server, "_palace_known_wings", lambda: {args.get("wing")}):
                    value = {"mempalace_list_drawers": self.server.tool_list_drawers,
                             "mempalace_get_drawers": self.server.tool_get_drawers}[tool](**args)
            return HubResult(True, value, False)


@contextmanager
def installed_hub(path, server):
    """Expose the isolated installed server to real child processes on loopback."""
    import dream_hub
    from mempalace import server_registry
    def dispatch(tool, args, *, palace):
        assert os.path.realpath(palace) == os.path.realpath(path)
        if tool == "mempalace_add_drawer":
            import dream_palace
            try:
                with dream_palace.MempalaceWriter().mutation():
                    return HubResult(True, server.TOOLS[tool]["handler"](**args), False)
            except RuntimeError as exc:
                return HubResult(True, {"success": False, "error": str(exc)}, False)
        return HubResult(True, server.TOOLS[tool]["handler"](**args), False)

    with server._build_http_server("127.0.0.1", 0) as httpd, patch.object(dream_hub, "hub_call", dispatch):
        # Match the 3.13 hub's listener registration; 3.12 has no listener key.
        registration = {}
        if hasattr(server_registry, "new_listener_key"):
            httpd.listener_key = server_registry.new_listener_key()
            registration["listener_key"] = httpd.listener_key
        server_registry.write_serverinfo(path, host="127.0.0.1", port=httpd.server_port,
                                         scheme="http", read_only=False, **registration)
        thread = Thread(target=httpd.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        try:
            yield
        finally:
            httpd.shutdown()
            thread.join(timeout=5)
            server_registry.clear_serverinfo(path)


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
    mcp_server = _server()
    hub = FakeHub(mcp_server)
    monkeypatch.setattr(mcp_server, "_get_collection", lambda create=False: hub)
    monkeypatch.setattr(mcp_server, "_wal_log", lambda *_: None)
    monkeypatch.setattr(mcp_server, "_wal_result", lambda *_: None)
    monkeypatch.setattr(mcp_server, "_invalidate_overview_caches", lambda: None)
    monkeypatch.setattr(mcp_server, "_is_chroma_backend", lambda: False)
    monkeypatch.setattr(mcp_server, "_palace_known_wings",
                        lambda: {meta["wing"] for _, meta in hub.rows.values()})
    return hub
