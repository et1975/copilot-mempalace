"""Project wing resolution against the installed MemPalace derivation."""

from pathlib import Path
import subprocess

from mempalace.hooks_cli import _linked_worktree_project
from mempalace.knowledge_graph import KnowledgeGraph
import pytest

from dream_hub import HubResult
from dream_procedural_store import StoreUnavailable
from dream_wing import main_worktree_dir, record_alias_fact, resolve_wing
from fake_hub import fake_hub


REMOTE = "et1975/copilot-mempalace"


def no_aliases(tool, args):
    assert tool == "mempalace_kg_query"
    return kg_query([])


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
    res = resolve_wing(checkout, known_wings=names, override=None, remote_repo=REMOTE, call=no_aliases)
    assert (res.wing, res.status) == ("copilot_mempalace", "existing")
    assert res.candidates == ["copilot_mempalace", "cm2"]


@pytest.mark.parametrize(("override", "expected"), [(None, "yaml_wing"), ("Pinned-Wing", "pinned_wing")])
def test_yaml_override_wins(checkout, override, expected):
    (checkout / "mempalace.yaml").write_text("wing: yaml-wing\n", encoding="utf-8")
    child = checkout / "src"
    child.mkdir()
    res = resolve_wing(child, known_wings=["cm2", "copilot-mempalace"],
                       override=override, remote_repo=REMOTE, call=no_aliases)
    assert (res.wing, res.status) == (expected, "explicit")


def test_two_distinct_matches_ambiguous(checkout):
    names = iter(["cm2", "copilot-mempalace"])
    res = resolve_wing(checkout, known_wings=names, override=None, remote_repo=REMOTE, call=no_aliases)
    assert (res.wing, res.status) == (None, "ambiguous")


def test_no_match_proposes_dir_slug(tmp_path):
    root = tmp_path / "My-Clone"
    child = root / "src"
    child.mkdir(parents=True)
    (root / ".git").mkdir()
    res = resolve_wing(child, known_wings=["other"], override=None, remote_repo=REMOTE, call=no_aliases)
    assert (res.wing, res.status) == ("my_clone", "proposed")


def test_cursor_alias_matched_before_filtering(checkout):
    res = resolve_wing(checkout, known_wings=["repo_name"], override=None,
                       remote_repo="owner/repo.name", call=no_aliases)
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
    res = resolve_wing(checkout, known_wings=known, override=None, remote_repo=REMOTE, call=no_aliases)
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
    *queries, write = calls
    assert queries[0] == ("mempalace_kg_query", {"entity": wing})
    if wing == "copilot_mempalace":
        assert ("mempalace_kg_query", {"entity": "copilot-mempalace"}) in queries
    assert write[0] == "mempalace_kg_add"
    assert write[1]["subject"] == wing
    assert write[1]["predicate"] == "has_remote"
    assert write[1]["object"] == REMOTE
    assert "observed" in write[1]["source_file"]


@pytest.fixture
def kg_call(fake_hub, monkeypatch):
    tools = {
        "mempalace_kg_query": fake_hub.server.tool_kg_query,
        "mempalace_kg_add": fake_hub.server.tool_kg_add,
    }

    def call(tool, args):
        return HubResult(True, tools[tool](**args), False)

    with KnowledgeGraph.empty() as kg:
        monkeypatch.setattr(fake_hub.server, "_call_kg", lambda fn, **kwargs: fn(kg))
        yield call


def test_alias_fact_dedup_exists(checkout, kg_call):
    res = resolve_wing(checkout, known_wings=[], override=None, remote_repo=REMOTE, call=kg_call)
    assert record_alias_fact(res, REMOTE, call=kg_call) == "written"
    assert record_alias_fact(res, REMOTE, call=kg_call) == "exists"
    fact, = kg_call("mempalace_kg_query", {"entity": "cm2"}).value["active_facts"]
    assert (fact["predicate"], fact["object"]) == ("has_remote", REMOTE)


def test_active_alias_deduplicates_mixed_case_repository(checkout, kg_call):
    kg_call("mempalace_kg_add", {"subject": "cm2", "predicate": "has_remote",
                                "object": "Et1975/Copilot-MemPalace"})
    res = resolve_wing(checkout, known_wings=[], override=None, remote_repo=REMOTE, call=kg_call)
    assert record_alias_fact(res, REMOTE.upper(), call=kg_call) == "exists"


def test_alias_write_rejects_same_leaf_different_owner(checkout):
    res = resolve_wing(checkout, known_wings=[], override=None, remote_repo="alice/project",
                       call=no_aliases)
    assert record_alias_fact(res, "bob/project", call=lambda *_: pytest.fail("wrong owner")) == "skipped"


def test_alias_write_refuses_conflicting_active_owner(checkout, kg_call):
    kg_call("mempalace_kg_add", {"subject": "cm2", "predicate": "has_remote", "object": "alice/project"})
    res = resolve_wing(checkout, known_wings=["cm2"], override=None, remote_repo="bob/project",
                       call=kg_call)
    assert record_alias_fact(res, "bob/project", call=kg_call) == "skipped"
    fact, = kg_call("mempalace_kg_query", {"entity": "cm2"}).value["active_facts"]
    assert fact["object"] == "alice/project"


@pytest.mark.parametrize(("legacy", "known", "observed", "expected"), [
    ("team-wing", [], "alice/project", "exists"),
    ("team wing", [], "alice/project", "exists"),
    ("team-wing", ["team_wing"], "bob/project", "skipped"),
    ("team wing", ["team wing"], "bob/project", "skipped"),
])
def test_resolve_then_record_checks_legacy_subject_even_with_exact_entity(
    tmp_path, kg_call, legacy, known, observed, expected,
):
    root = tmp_path / "team_wing"
    root.mkdir()
    kg_call("mempalace_kg_add", {"subject": legacy, "predicate": "has_remote",
                                "object": "alice/project"})
    kg_call("mempalace_kg_add", {"subject": "team_wing", "predicate": "related_to",
                                "object": "other"})
    res = resolve_wing(root, known_wings=known, override=None, remote_repo=observed, call=kg_call)
    assert (res.wing, res.status) == ("team_wing", "existing")
    assert record_alias_fact(res, observed, call=kg_call) == expected
    fact, = kg_call("mempalace_kg_query", {"entity": "team_wing"}).value["active_facts"]
    assert fact["predicate"] == "related_to"


def test_second_renamed_clone_reuses_observed_alias(checkout, kg_call):
    first = resolve_wing(checkout, known_wings=[], override=None, remote_repo=REMOTE, call=kg_call)
    assert record_alias_fact(first, REMOTE, call=kg_call) == "written"
    second = checkout.parent / "cm3"
    second.mkdir()
    res = resolve_wing(second, known_wings=["cm2"], override=None,
                       remote_repo=REMOTE.upper(), call=kg_call)
    assert (res.wing, res.status) == ("cm2", "existing")
    assert record_alias_fact(res, REMOTE, call=kg_call) == "exists"


@pytest.mark.parametrize(("mapped", "known"), [(["cm1", "cm3"], []), (["cm1"], ["cm2"])])
def test_conflicting_reverse_aliases_abstain(checkout, kg_call, mapped, known):
    for wing in mapped:
        kg_call("mempalace_kg_add", {"subject": wing, "predicate": "has_remote", "object": REMOTE})
    res = resolve_wing(checkout, known_wings=known, override=None, remote_repo=REMOTE, call=kg_call)
    assert (res.wing, res.status) == (None, "ambiguous")


def test_reverse_alias_filters_active_exact_repository_and_predicate(checkout):
    def lookup(tool, args):
        assert (tool, args) == ("mempalace_kg_query", {"entity": REMOTE, "direction": "incoming"})
        return kg_query([
            {"subject": "team-wing", "predicate": "has_remote", "object": REMOTE.upper()},
            {"subject": "unrelated", "predicate": "has_remote", "object": "other/copilot-mempalace"},
            {"subject": "unrelated", "predicate": "links_to", "object": REMOTE},
        ])

    res = resolve_wing(checkout, known_wings=[], override=None, remote_repo=REMOTE, call=lookup)
    assert (res.wing, res.status) == ("team_wing", "existing")


def test_unavailable_reverse_lookup_does_not_propose_a_new_wing(checkout):
    with pytest.raises(StoreUnavailable):
        resolve_wing(checkout, known_wings=[], override=None, remote_repo=REMOTE,
                     call=lambda *_: HubResult(False, None, False))


@pytest.mark.parametrize(("known", "override", "remote"), [
    ([], None, None),
    ([], None, "https://github.com/owner/not-a-repo-key"),
    ([], None, "owner/CM2"),
    ([], "explicit", REMOTE),
    (["cm2", "copilot-mempalace"], None, REMOTE),
])
def test_alias_fact_skipped_without_remote_or_distinct_inferred_names(checkout, known, override, remote):
    res = resolve_wing(checkout, known_wings=known, override=override, remote_repo=remote,
                       call=no_aliases)

    def no_call(tool, args):
        pytest.fail(f"unexpected alias call: {tool}")

    assert record_alias_fact(res, remote, call=no_call) == "skipped"


@pytest.mark.parametrize("reply", [
    HubResult(False, None, False), HubResult(True, None, True),
    HubResult(True, {"error": "refused", "active_facts": []}, False),
    HubResult(True, {"active_facts": [{}]}, False),
])
def test_alias_fact_skips_write_if_query_unreliable(checkout, reply):
    res = resolve_wing(checkout, known_wings=[], override=None, remote_repo=REMOTE, call=no_aliases)

    def call(tool, args):
        assert tool == "mempalace_kg_query"
        return reply

    assert record_alias_fact(res, REMOTE, call=call) == "skipped"


def test_alias_fact_unknown_write_outcome_is_not_success_or_retried(checkout):
    res = resolve_wing(checkout, known_wings=[], override=None, remote_repo=REMOTE, call=no_aliases)
    replies = iter([kg_query([]), HubResult(True, None, True)])
    assert record_alias_fact(res, REMOTE, call=lambda *_: next(replies)) == "skipped"
