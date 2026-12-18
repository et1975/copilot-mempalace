from copy import deepcopy
from io import BytesIO, TextIOWrapper
from types import SimpleNamespace

import pytest

from mempalace_tasks import cli
from mempalace_tasks.client import TaskClientError


@pytest.fixture
def capture(monkeypatch):
    class Service:
        def call_tool(self, name, arguments):
            assert name == "mptask_graph"
            assert arguments["goal_id"] == "goal"
            page = arguments.get("cursor")
            assert page in (None, "next")
            result = self.pages[page]
            if isinstance(result, Exception):
                raise result
            return deepcopy(result)

    service = Service()
    common = {"goal_id": "goal", "snapshot_id": "capture", "node_count": 2, "edge_count": 1,
              "last_verified_at": "2026-09-23T00:00:00Z"}
    service.pages = {
        None: {**common, "fresh": True, "reason": None, "next_cursor": "next",
               "nodes": [{"id": "goal", "status": "open", "title": "Release"}], "edges": []},
        "next": {**common, "fresh": False, "reason": "pinned_snapshot", "next_cursor": None,
                 "nodes": [{"id": 'child"[]', "status": "closed",
                            "title": 'Café "A" & # [x] | <y> \\\n\x1b[31m'}],
                 "edges": [{"source": "goal", "target": 'child"[]', "edge_type": "parent_child"}]},
    }
    monkeypatch.setattr(cli, "load_config", lambda *args, **kwargs: object())
    monkeypatch.setattr(cli, "connect", lambda config, *, timeout: SimpleNamespace(
        url="http://127.0.0.1/mcp", token="placeholder"))
    monkeypatch.setattr(cli, "TaskServiceClient", lambda *args, **kwargs: service)
    return service


@pytest.mark.parametrize(("options", "expected"), [
    ([], ("Goal: Release (goal)", "CURRENT", 'goal --parent_child--> child"[]', r"\x1b")),
    (["--ti", "1s"], ('goal --parent_child--> child"[]',)),
    (["--format", "dot"], ('digraph goal {', 'n0 -> n1 [label="parent_child"];',
                           r'Café \"A\"', r"\u001b")),
    (["--format", "mermaid"], ("flowchart TD", 'n0 -->|parent_child| n1',
                               "Café #quot;A#quot; #38; #35; #91;x#93; #124; #60;y#62;",
                               "<br/>#27;")),
])
def test_graph_cli_renders_both_pages_as_one_capture(capture, capsys, options, expected):
    assert cli.main(["graph", "--goal", "goal", *options]) == 0
    result = capsys.readouterr()
    assert result.err == ""
    for fragment in expected:
        assert fragment in result.out
    assert "pinned_snapshot" not in result.out
    assert "\x1b" not in result.out


def test_graph_cli_can_show_titles_and_ids_at_both_ends_of_text_edges(capture, capsys):
    assert cli.main(["graph", "--goal", "goal", "--show-titles"]) == 0
    result = capsys.readouterr()
    _, edges = result.out.split("\nEdges:\n", 1)
    assert edges.splitlines() == [
        r'  Release [goal] --parent_child--> Café "A" & # [x] | <y> \\n\x1b[31m [child"[]]'
    ]
    assert result.err == ""


@pytest.mark.parametrize("format_name", ["dot", "mermaid"])
def test_graph_export_preserves_unicode_when_stdout_encoding_is_not_utf8(capture, monkeypatch, format_name):
    with TextIOWrapper(BytesIO(), encoding="ascii") as output:
        monkeypatch.setattr(cli.sys, "stdout", output)
        assert cli.main(["graph", "--goal", "goal", "--format", format_name]) == 0
        assert "Café" in output.buffer.getvalue().decode("utf-8")


@pytest.mark.parametrize("failure", ["expired", "empty_page", "different_capture", "unknown_endpoint"])
def test_graph_cli_emits_no_partial_output(capture, capsys, failure):
    page = capture.pages["next"]
    if failure == "expired":
        capture.pages["next"] = TaskClientError("snapshot_expired", "Expired")
    elif failure == "empty_page":
        page["nodes"] = []
    elif failure == "different_capture":
        page["snapshot_id"] = "different"
    else:
        page["edges"][0]["source"] = "outside"
    assert cli.main(["graph", "--goal", "goal", "--format", "dot"]) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err.startswith("snapshot_expired:" if failure == "expired" else "invalid_response:")


@pytest.mark.parametrize("args", [[], ["--goal", "goal", "--format", "svg"]])
def test_graph_cli_rejects_bad_args_before_loading_config(monkeypatch, args):
    def unexpected_config(*args, **kwargs):
        pytest.fail("Graph argument validation must precede config lookup")

    monkeypatch.setattr(cli, "load_config", unexpected_config)
    assert cli.main(["graph", *args]) == 2
