"""Project wing resolution against the installed MemPalace derivation."""

from pathlib import Path
import subprocess

from mempalace.hooks_cli import _linked_worktree_project
from mempalace.knowledge_graph import KnowledgeGraph
import pytest

from dream_hub import HubResult
from dream_wing import main_worktree_dir, record_alias_fact, resolve_wing
from fake_hub import fake_hub


REMOTE = "et1975/copilot-mempalace"


@pytest.fixture
def checkout(tmp_path):
    root = tmp_path / "cm2"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root


@pytest.mark.parametrize("kind", ["linked", "normal", "home"])
def test_matches_mempalace_linked_worktree_project(checkout, kind):
    cwd = checkout
    if kind == "linked":
        subprocess.run([
            "git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
            "commit", "--allow-empty", "-qm", "fixture", "--no-gpg-sign",
        ], cwd=checkout, check=True)
        linked = checkout.parent / "feature-branch"
        subprocess.run(["git", "worktree", "add", "-q", "--detach", str(linked)],
                       cwd=checkout, check=True)
        cwd = linked / "src"
        cwd.mkdir()
    elif kind == "home":
        cwd = Path.home()
    expected = checkout if kind == "linked" else None
    assert _linked_worktree_project(str(cwd)) == (str(expected) if expected else None)
    assert main_worktree_dir(cwd) == expected
    if kind == "linked":
        res = resolve_wing(cwd, known_wings=[], override=None, remote_repo=None)
        assert (res.wing, res.status) == ("cm2", "proposed")


def test_legacy_hyphen_wing_reused(tmp_path):
    root = tmp_path / "copilot-mempalace"
    root.mkdir()
    res = resolve_wing(root, known_wings={"copilot-mempalace"}, override=None, remote_repo=None)
    assert (res.wing, res.status) == ("copilot_mempalace", "existing")


def test_renamed_clone_matches_remote(checkout):
    names = iter(["copilot-mempalace", "copilot_mempalace", "unrelated"])
    res = resolve_wing(checkout, known_wings=names, override=None, remote_repo=REMOTE)
    assert (res.wing, res.status) == ("copilot_mempalace", "existing")
    assert res.candidates == ["copilot_mempalace", "cm2"]


@pytest.mark.parametrize(("override", "expected"), [(None, "yaml_wing"), ("Pinned-Wing", "pinned_wing")])
def test_yaml_override_wins(checkout, override, expected):
    (checkout / "mempalace.yaml").write_text("wing: yaml-wing\n", encoding="utf-8")
    child = checkout / "src"
    child.mkdir()
    res = resolve_wing(child, known_wings=["cm2", "copilot-mempalace"],
                       override=override, remote_repo=REMOTE)
    assert (res.wing, res.status) == (expected, "explicit")


def test_two_distinct_matches_ambiguous(checkout):
    names = iter(["cm2", "copilot-mempalace"])
    res = resolve_wing(checkout, known_wings=names, override=None, remote_repo=REMOTE)
    assert (res.wing, res.status) == (None, "ambiguous")


def test_no_match_proposes_dir_slug(tmp_path):
    root = tmp_path / "My-Clone"
    child = root / "src"
    child.mkdir(parents=True)
    (root / ".git").mkdir()
    res = resolve_wing(child, known_wings=["other"], override=None, remote_repo=REMOTE)
    assert (res.wing, res.status) == ("my_clone", "proposed")


def test_cursor_alias_matched_before_filtering(checkout):
    res = resolve_wing(checkout, known_wings=["repo_name"], override=None,
                       remote_repo="owner/repo.name")
    assert (res.wing, res.status) == ("repo_name", "existing")


def kg_query(active):
    return HubResult(True, {
        "active_facts": active, "historical_facts": [], "future_facts": [],
        "facts": active, "count": len(active),
    }, False)


@pytest.mark.parametrize(("known", "wing"), [
    ([], "cm2"), (["cm2"], "cm2"), (["copilot-mempalace"], "copilot_mempalace"),
])
def test_alias_fact_written_only_when_names_differ(checkout, known, wing):
    res = resolve_wing(checkout, known_wings=known, override=None, remote_repo=REMOTE)
    calls = []

    def call(tool, args):
        calls.append((tool, args))
        if tool == "mempalace_kg_query":
            return kg_query([
                {"subject": wing, "predicate": "has_remote", "object": "other/repo"},
                {"subject": "other", "predicate": "has_remote", "object": REMOTE},
                {"subject": wing, "predicate": "related_to", "object": REMOTE},
            ])
        return HubResult(True, {"success": True, "triple_id": 1}, False)

    assert record_alias_fact(res, REMOTE, call=call) == "written"
    query, write = calls
    assert query == ("mempalace_kg_query", {"entity": wing})
    assert write[0] == "mempalace_kg_add"
    assert write[1]["subject"] == wing
    assert write[1]["predicate"] == "has_remote"
    assert write[1]["object"] == REMOTE
    assert "observed" in write[1]["source_file"]


def test_alias_fact_dedup_exists(checkout, fake_hub, monkeypatch):
    res = resolve_wing(checkout, known_wings=[], override=None, remote_repo=REMOTE)
    tools = {
        "mempalace_kg_query": fake_hub.server.tool_kg_query,
        "mempalace_kg_add": fake_hub.server.tool_kg_add,
    }

    def call(tool, args):
        return HubResult(True, tools[tool](**args), False)

    with KnowledgeGraph.empty() as kg:
        monkeypatch.setattr(fake_hub.server, "_call_kg", lambda fn, **kwargs: fn(kg))
        assert record_alias_fact(res, REMOTE, call=call) == "written"
        assert record_alias_fact(res, REMOTE, call=call) == "exists"
        fact, = kg.query_entity("cm2")
        assert (fact["predicate"], fact["object"]) == ("has_remote", REMOTE)


@pytest.mark.parametrize(("known", "override", "remote"), [
    ([], None, None),
    ([], None, "https://github.com/owner/not-a-repo-key"),
    ([], None, "owner/CM2"),
    ([], "explicit", REMOTE),
    (["cm2", "copilot-mempalace"], None, REMOTE),
])
def test_alias_fact_skipped_without_remote_or_distinct_inferred_names(checkout, known, override, remote):
    res = resolve_wing(checkout, known_wings=known, override=override, remote_repo=remote)

    def no_call(tool, args):
        pytest.fail(f"unexpected alias call: {tool}")

    assert record_alias_fact(res, remote, call=no_call) == "skipped"


@pytest.mark.parametrize("reply", [
    HubResult(False, None, False), HubResult(True, None, True),
    HubResult(True, {"error": "refused", "active_facts": []}, False),
    HubResult(True, {"active_facts": [{}]}, False),
])
def test_alias_fact_skips_write_if_query_unreliable(checkout, reply):
    res = resolve_wing(checkout, known_wings=[], override=None, remote_repo=REMOTE)

    def call(tool, args):
        assert tool == "mempalace_kg_query"
        return reply

    assert record_alias_fact(res, REMOTE, call=call) == "skipped"


def test_alias_fact_unknown_write_outcome_is_not_success_or_retried(checkout):
    res = resolve_wing(checkout, known_wings=[], override=None, remote_repo=REMOTE)
    replies = iter([kg_query([]), HubResult(True, None, True)])
    assert record_alias_fact(res, REMOTE, call=lambda *_: next(replies)) == "skipped"
