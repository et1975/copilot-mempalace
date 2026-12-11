"""Installed release contracts, exercised against disposable SQLite storage."""

import importlib
import os
import sys

import pytest

from mempalace_tasks.palace import PalaceClient, PalaceError


@pytest.fixture
def release_runtime(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    palace = tmp_path / "palace"
    palace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(palace))
    monkeypatch.setenv("MEMPAL_PALACE_PATH", str(palace))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    # MCP installs process-wide stdio protection even when imported as a library.
    stdout = sys.stdout
    descriptor = os.dup(1)
    try:
        server = importlib.import_module("mempalace.mcp_server")
    finally:
        sys.stdout = stdout
        os.dup2(descriptor, 1)
        os.close(descriptor)
    from mempalace.logstream import Logstream

    log = Logstream(db_path=str(palace / "logstream.sqlite3"))
    monkeypatch.setattr(server, "_call_logstream", lambda operation: operation(log))
    try:
        yield server
    finally:
        log.close()


def append(server, author, text):
    result = server.tool_event_append(
        type="fixture.release", stream="release/contract", room="tests",
        from_agent=author, body=text,
    )
    assert result["success"], result
    return result["event"]


def event_ids(result):
    assert result["count"] == len(result["events"])
    return [event["id"] for event in result["events"]]


def test_installed_cursor_defaults_use_append_order_not_clock_or_id(
    release_runtime, monkeypatch,
):
    import mempalace.logstream as logstream

    server = release_runtime
    with monkeypatch.context() as clock:
        clock.setattr(logstream, "_utc_now_iso", lambda: "2026-12-10T12:00:00Z")
        clock.setattr(logstream, "_new_id", lambda prefix: prefix + "_z_first")
        first = append(server, "writer-a", "first café\r\n")
    with monkeypatch.context() as clock:
        clock.setattr(logstream, "_utc_now_iso", lambda: "2026-12-09T12:00:00Z")
        clock.setattr(logstream, "_new_id", lambda prefix: prefix + "_a_late")
        second = append(server, "writer-b", "late peer\n")

    filters = {"stream": "release/contract", "preview": False}
    assert event_ids(server.tool_event_list(**filters)) == [second["id"], first["id"]]
    assert event_ids(server.tool_event_list(**filters, order="asc")) == [
        first["id"], second["id"],
    ]
    assert event_ids(server.tool_event_list(
        **filters, since_event_id=first["id"],
    )) == [second["id"]]
    assert event_ids(server.tool_event_list(
        **filters, before_event_id=second["id"], order="desc",
    )) == [first["id"]]
    assert server.tool_event_list(**filters, order="asc")["events"][0]["body"] == (
        "first café\r\n"
    )


def test_installed_writer_filters_but_from_agent_only_identifies_caller(release_runtime):
    server = release_runtime
    first = append(server, "writer-a", "request")
    second = append(server, "writer-b", "reply")
    filters = {"stream": "release/contract"}

    assert set(event_ids(server.tool_event_list(
        **filters, from_agent="reader-not-a-writer",
    ))) == {first["id"], second["id"]}
    assert event_ids(server.tool_event_list(
        **filters, from_agent="reader-not-a-writer", writer="writer-b",
    )) == [second["id"]]


def test_task_adapter_negotiates_installed_schema_and_rejects_unknown_required_filter(
    release_runtime,
):
    from copy import deepcopy

    tools = {
        name: {"inputSchema": deepcopy(tool["input_schema"]),
               "description": tool["description"]}
        for name, tool in release_runtime.TOOLS.items()
        if name in ("mempalace_event_list", "mempalace_event_append")
    }
    client = PalaceClient(
        "http://127.0.0.1:1/mcp",
        "mptask/11111111-1111-1111-1111-111111111111",
    )
    assert client._negotiate(tools) == "mempalace-ordered-v1"
    schema = tools["mempalace_event_list"]["inputSchema"]
    schema["required"] = [*schema.get("required", []), "writer"]
    with pytest.raises(PalaceError) as failure:
        client._negotiate(tools)
    assert failure.value.code == "unsupported_schema"
