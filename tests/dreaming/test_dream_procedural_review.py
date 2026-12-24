"""Exercise off-hours review through the hub and the existing event admission path."""
from copy import deepcopy
from datetime import timedelta
import json
import sqlite3
from uuid import NAMESPACE_URL, uuid5

import pytest

import dream_adopt
import dream_harvest
import dream_hub
import dream_survey
from dream_procedural import Policy, confidence_band, event_to_data, parse_event, project_rules
from dream_procedural_palace import append_event, read_events
from test_dream_procedural import NOW, definition, event_data, evidence, resign, sha, stamp
from test_dream_procedural_palace import (
    DrawerCollection, proposal, review_event, sanctioned_writer, seed_sessions, seed_source, source_refs,
)


LATER = NOW + timedelta(days=8)
TASK = "procedural-review"


@pytest.fixture
def palace(tmp_path, monkeypatch):
    path = str(tmp_path)
    collection = DrawerCollection()
    seed_source(collection)
    hub = sanctioned_writer(path, collection)
    hub.at = NOW
    hub.facts = []

    def call(tool, args, *, palace=path):
        assert palace == path
        if tool == "mempalace_kg_query":
            assert args["entity"] == "parser"
            return dream_hub.HubResult(True, {"facts": hub.facts}, False)
        result = hub.dispatch(tool, args)
        if tool == "mempalace_add_drawer":
            collection.rows[result.value["drawer_id"]]["metadata"]["filed_at"] = stamp(hub.at)
        return result

    hub.call = call
    monkeypatch.setattr(dream_hub, "hub_call", call)
    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **kw: pytest.fail("local read"))
    monkeypatch.setenv("MEMPALACE_PALACE_PATH", path)
    append_event(hub, "w", proposal(), session_store=seed_sessions(tmp_path), clock=lambda: NOW)
    approval = resign(dict(event_to_data(review_event()), actor_kind="human"))
    append_event(hub, "w", parse_event(approval), clock=lambda: NOW)
    hub.calls.clear()
    hub.at = LATER
    return hub


def harvest(hub, at=LATER):
    from dream_procedural_review import harvest_review
    return harvest_review(hub, "w", as_of=at)


def decide(item, action="holds", **changes):
    return dict(item, decision={"action": action, "reason": "Checked the original regression.",
                               "evidence_refs": ["source"], **changes})


def adopt(hub, item):
    from dream_procedural_review import adopt_review
    return adopt_review(hub, [item], clock=lambda: hub.at)


def rule(hub):
    return project_rules(read_events(hub, "w"), as_of=hub.at, policy=Policy()).rules[0]


def outcome(hub, number, polarity="helpful", at=NOW):
    ref = source_refs()[number - 3]
    data = event_data("outcome", number, at=at, observed_at=stamp(), outcome=polarity,
                      source_session_id=ref["session_id"], evidence=[ref])
    append_event(hub, "w", parse_event(data), clock=lambda: hub.at)


def test_harvest_triggers_after_7d(palace):
    assert harvest(palace, NOW + timedelta(days=7)) == []
    item, = harvest(palace, NOW + timedelta(days=7, seconds=1))
    assert item["definition"] == definition()
    assert item["reasons"] == ["age"]
    assert {ref["source_id"] for ref in item["evidence"]} == {"source", "source-1", "source-2"}
    assert all(ref["captured_at"] == ref["observed_at"] == stamp() for ref in item["evidence"])
    assert not any(tool == "mempalace_add_drawer" for tool, _ in palace.calls)


def test_concurrent_decisions_do_not_conflict_in_history(palace):
    from dream_procedural_review import _event

    item, = harvest(palace)
    decisions = [decide(item), decide(item, "weakened"), decide(item, reason="Verified again.")]
    events = [_event(decision) for decision in decisions]
    projection = project_rules([*read_events(palace, "w"), *events], as_of=LATER, policy=Policy())
    assert not projection.errors
    assert len(projection.rules[0].events) == 5


def test_identical_legacy_adjudication_remains_replayable(palace):
    from dream_procedural_review import _event, adopt_review

    item, = harvest(palace)
    decision = decide(item)
    legacy_id = str(uuid5(NAMESPACE_URL, sha(item)))
    raw = dict(event_to_data(_event(decision)), event_id=legacy_id, session_id=f"dream:{legacy_id}")
    append_event(palace, "w", parse_event(resign(raw)), clock=lambda: LATER)
    assert adopt_review(palace, [decision], clock=lambda: LATER, dry_run=True) == []
    result, = adopt(palace, decision)
    assert (result.status, result.event_id) == ("already_exists", legacy_id)
    with pytest.raises(ValueError):
        adopt(palace, decide(item, "weakened"))


def test_holds_refreshes_band_high(palace, tmp_path):
    for number in (3, 4, 5):
        outcome(palace, number)
    # Eight days of decay puts three observations below the established threshold.
    session = "44444444-4444-4444-8444-444444444444"
    text = f"SESSION_ID: {session}\nOBSERVED_AT: {stamp()}\nFourth original observation."
    palace.collection.rows["fourth"] = {"id": "fourth", "text": text,
                                        "metadata": {"wing": "w", "room": "diary"}}
    sessions = tmp_path / "original-sessions.db"
    with sqlite3.connect(sessions) as conn:
        conn.execute("INSERT INTO sessions VALUES (?, 'owner/repo')", (session,))
    data = event_data("outcome", 6, source_session_id=session, evidence=[evidence("fourth", session, text)])
    append_event(palace, "w", parse_event(data), session_store=str(sessions), clock=lambda: LATER)
    before = rule(palace)
    assert before.maturity == "established"
    assert confidence_band(before, as_of=LATER, policy=Policy()).band == "medium"
    item, = harvest(palace)
    decision = decide(item)
    result, = adopt(palace, decision)
    assert result.status == "appended"
    after = rule(palace)
    assert confidence_band(after, as_of=LATER, policy=Policy()).band == "high"
    assert (before.review_heads, before.score, before.maturity) == (
        after.review_heads, after.score, after.maturity)
    assert after.events[-1].payload.evidence_refs == ("source",)
    assert adopt(palace, decision)[0].status == "already_exists"
    assert len(rule(palace).events) == len(before.events) + 1


@pytest.mark.parametrize("action", ["retire", "maturity"])
def test_retire_written_as_pending_proposal(palace, action):
    item, = harvest(palace)
    before = rule(palace)
    adopt(palace, decide(item, action))
    after = rule(palace)
    locator, = after.pending_proposals
    pending, = [e for e in after.events if e.drawer_id == locator.drawer_id]
    assert pending.payload.status == "pending_approval" and pending.payload.action == action
    assert "source" in pending.payload.reason
    assert after.eligible and after.review_heads == before.review_heads
    assert before.maturity == after.maturity and after.latest_dream_verdict is None


def test_replace_requires_a_distinct_enrolled_target_and_never_replaces(palace):
    other = parse_event(event_data(number=7, rule=definition(statement="Use a narrow reproducer."),
                                   origin_drawer_ids=[], evidence=source_refs()))
    item, = harvest(palace)
    for target in (other.rule_id, item["rule_id"]):
        with pytest.raises(ValueError):
            adopt(palace, decide(item, "replace", replacement_rule_id=target))
    append_event(palace, "w", other, clock=lambda: palace.at)
    current = next(i for i in harvest(palace) if i["rule_id"] == item["rule_id"])
    result, = adopt(palace, decide(current, "replace", replacement_rule_id=other.rule_id))
    old, = [r for r in result.projection.rules if r.rule_id == item["rule_id"]]
    assert old.eligible and old.pending_proposals[0].event_id == result.event_id
    assert next(e for e in old.events if e.event_id == result.event_id).payload.replacement_rule_id == other.rule_id


@pytest.mark.parametrize("change", ["target_source", "target_history"])
def test_pending_replacement_requires_current_target_support_and_history(palace, tmp_path, change):
    item, = harvest(palace)
    target = definition(statement="Use a narrow reproducer.")
    refs = source_refs()
    text = refs[0]["quote"] + " A narrower test worked."
    refs[0] = evidence("other-source", refs[0]["session_id"], text)
    palace.collection.rows["other-source"] = {"id": "other-source", "text": text,
                                              "metadata": {"wing": "w", "room": "diary"}}
    other = parse_event(event_data(number=7, rule=target, origin_drawer_ids=[], evidence=refs))
    append_event(palace, "w", other, session_store=str(tmp_path / "original-sessions.db"),
                 clock=lambda: palace.at)
    original = palace.call

    def interleave(tool, args):
        if tool == "mempalace_search":
            palace.call = original
            if change == "target_source":
                palace.collection.rows["other-source"]["text"] += " edited"
            else:
                adverse = event_data("outcome", 8, at=LATER, rule=target, observed_at=stamp(),
                                     outcome="harmful", source_session_id=refs[0]["session_id"],
                                     evidence=[refs[0]])
                append_event(palace, "w", parse_event(adverse), clock=lambda: palace.at)
        return original(tool, args)

    palace.call = interleave
    with pytest.raises(ValueError):
        adopt(palace, decide(item, "replace", replacement_rule_id=other.rule_id))
    assert not any(e.event_kind == "dream_proposal" for e in read_events(palace, "w"))


def test_human_retirement_no_longer_surveyed(palace):
    head, = rule(palace).review_heads
    terminal = review_event(8, verdict="retire", parent_review_ids=[head])
    human = parse_event(resign(dict(event_to_data(terminal), actor_kind="human")))
    append_event(palace, "w", human, clock=lambda: palace.at)
    assert harvest(palace) == []


@pytest.mark.parametrize("action", ["weakened", "needs_review"])
def test_negative_verdict_only_caps_confidence(palace, action):
    item, = harvest(palace)
    adopt(palace, decide(item, action))
    after = rule(palace)
    assert after.latest_dream_verdict == action and after.confidence_cap == "low"
    assert after.eligible and len(after.events) == 3


def test_verify_residual_empty_after_holds(palace):
    changed = NOW + timedelta(days=1)
    palace.collection.rows["source"]["metadata"]["last_modified"] = stamp(changed)
    item, = harvest(palace, changed)
    assert item["reasons"] == ["modified"]
    palace.at = changed
    adopt(palace, decide(item))
    assert harvest(palace, changed) == []
    palace.collection.rows["source"]["metadata"]["last_modified"] = stamp(LATER)
    assert harvest(palace)[0]["reasons"] == ["modified"]


def test_adverse_is_preserved_and_holds_does_not_clear_harm(palace):
    palace.at = NOW + timedelta(hours=1)
    outcome(palace, 3, "harmful", palace.at)
    item, = harvest(palace, palace.at)
    assert item["reasons"] == ["adverse"]
    assert item["adverse_outcomes"][0]["payload"]["outcome"] == "harmful"
    adopt(palace, decide(item))
    assert "unresolved_harm" in rule(palace).suppression_reasons
    assert harvest(palace, palace.at) == []


def test_only_new_original_contrasts_are_context_not_support(palace):
    at = NOW + timedelta(hours=1)
    for key, room, when in [("draft", "procedural-drafts", at), ("old", "diary", NOW),
                            ("new", "diary", at)]:
        palace.collection.rows[key] = {"id": key, "text": "A focused test missed the problem",
            "metadata": {"wing": "w", "room": room, "filed_at": stamp(when)}}
    item, = harvest(palace, at)
    assert item["reasons"] == ["contrast"]
    assert [hit["drawer_id"] for hit in item["contrast_hits"]] == ["new"]
    assert not any(ref["source_id"] in {"draft", "new"} for ref in item["evidence"])
    with pytest.raises(ValueError):
        adopt(palace, decide(item, evidence_refs=["new"]))
    palace.collection.rows["new"]["text"] = "Changed"
    with pytest.raises(ValueError):
        adopt(palace, decide(item))


@pytest.mark.parametrize("valid_to, boundary", [
    ("2026-09-24", NOW + timedelta(days=2) - timedelta(seconds=1)),
    ("2026-09-24T12:00:00Z", NOW + timedelta(days=1, hours=12)),
])
def test_only_referenced_invalidated_kg_fact_triggers(palace, valid_to, boundary):
    fact = {"subject": "parser", "predicate": "uses", "object": "v1"}
    palace.collection.rows["source"]["metadata"]["kg_refs"] = [fact]
    palace.facts = [dict(fact, object="v2", valid_to=valid_to), dict(fact, valid_to=None)]
    at = boundary + timedelta(seconds=1)
    assert harvest(palace, at) == []
    palace.facts[-1]["valid_to"] = valid_to
    for instant in (NOW, boundary):
        assert palace.server._fact_interval_bucket(palace.facts[-1], stamp(instant)) == "active"
        assert harvest(palace, instant) == []
    assert palace.server._fact_interval_bucket(palace.facts[-1], stamp(at)) == "historical"
    item, = harvest(palace, at)
    assert item["reasons"] == ["kg_ended"]
    assert item["ended_facts"] == [palace.facts[-1]]
    palace.at = at
    adopt(palace, decide(item))
    assert harvest(palace, at) == []


def test_fact_expires_between_harvest_and_adoption(palace):
    fact = {"subject": "parser", "predicate": "uses", "object": "v1"}
    palace.collection.rows["source"]["metadata"]["kg_refs"] = [fact]
    palace.facts = [dict(fact, valid_to=stamp(LATER))]
    item, = harvest(palace)
    palace.at = LATER + timedelta(seconds=1)
    with pytest.raises(ValueError):
        adopt(palace, decide(item))
    assert not any(tool == "mempalace_add_drawer" for tool, _ in palace.calls)


def test_hash_drift_is_reviewable_but_cannot_refresh_confidence(palace):
    item, = harvest(palace)
    palace.collection.rows["source-1"]["text"] += " edit"
    with pytest.raises(ValueError):
        adopt(palace, decide(item))
    drift, = harvest(palace, NOW + timedelta(hours=1))
    assert "hash_drift" in drift["reasons"]
    with pytest.raises(ValueError):
        adopt(palace, decide(drift))
    assert len(rule(palace).events) == 2


@pytest.mark.parametrize("changes", [
    {"action": "approve"}, {"action": "outcome"}, {"evidence_refs": []},
    {"evidence_refs": ["fake"]}, {"approval_ref": "invented"}, {"action": "replace"},
])
def test_decisions_cannot_inject_authority_or_fabricate_grounding(palace, changes):
    item, = harvest(palace)
    with pytest.raises(ValueError):
        adopt(palace, decide(item, **changes))
    assert not any(tool == "mempalace_add_drawer" for tool, _ in palace.calls)


def test_reject_changed_history_and_worklist(palace):
    item, = harvest(palace)
    altered = deepcopy(item)
    altered["definition"]["statement"] = "Do something else"
    with pytest.raises(ValueError):
        adopt(palace, decide(altered))
    outcome(palace, 3, "harmful", LATER)
    with pytest.raises(ValueError):
        adopt(palace, decide(item))
    assert rule(palace).latest_dream_verdict is None


def test_reject_review_backdated_before_age_trigger(palace):
    item, = harvest(palace)
    with pytest.raises(ValueError):
        adopt(palace, decide(dict(item, as_of=stamp())))
    assert len(rule(palace).events) == 2


def test_recheck_history_after_evidence_reads(palace):
    item, = harvest(palace)
    original = palace.call

    def interleave(tool, args):
        if tool == "mempalace_search":
            palace.call = original
            outcome(palace, 3, "harmful", LATER)
        return original(tool, args)

    palace.call = interleave
    with pytest.raises(ValueError):
        adopt(palace, decide(item))
    assert "unresolved_harm" in rule(palace).suppression_reasons
    assert rule(palace).latest_dream_verdict is None


@pytest.mark.parametrize("action", ["holds", "weakened", "needs_review", "retire", "maturity", "replace"])
def test_rechecks_cited_sources_after_contrast_search(palace, action):
    item, = harvest(palace)
    changes = {}
    if action == "replace":
        other = parse_event(event_data(number=7, rule=definition(statement="Use a narrow reproducer."),
                                       origin_drawer_ids=[], evidence=source_refs()))
        append_event(palace, "w", other, clock=lambda: palace.at)
        changes["replacement_rule_id"] = other.rule_id
    original = palace.call

    def interleave(tool, args):
        if tool == "mempalace_search":
            palace.collection.rows["source-1"]["text"] += " updated"
        return original(tool, args)

    palace.call = interleave
    with pytest.raises(ValueError):
        adopt(palace, decide(item, action, evidence_refs=["source", "source-1"], **changes))
    assert not any(e.event_kind.startswith("dream_") for e in read_events(palace, "w"))


def test_tampered_evidence_does_not_reach_append(palace):
    item, = harvest(palace)
    item["evidence"] = [None]
    with pytest.raises(ValueError):
        adopt(palace, decide(item))
    assert not any(tool == "mempalace_add_drawer" for tool, _ in palace.calls)


def test_survey_ignores_nonprocedural_wings_with_legacy_names(palace, tmp_path, monkeypatch):
    palace.collection.rows["old"] = {"id": "old", "text": "legacy",
                                     "metadata": {"wing": "archive.legacy", "room": "diary"}}
    monkeypatch.setattr("dream_procedural_review.now", lambda: LATER)
    report = dream_survey.survey(str(tmp_path), tasks=[TASK])
    assert report["tasks"][TASK]["by_wing"] == {"w": 1}
    assert report["wings"] == ["w"]


def test_same_instant_new_harm_is_not_hidden_by_holds_clock(palace):
    item, = harvest(palace)
    adopt(palace, decide(item))
    outcome(palace, 3, "harmful", LATER)
    changed, = harvest(palace)
    assert changed["reasons"] == ["adverse"]


def test_modified_after_capture_including_before_later_human_review(palace):
    changed = NOW + timedelta(days=1)
    palace.collection.rows["source"]["metadata"]["last_modified"] = stamp(changed)
    head, = rule(palace).review_heads
    later = event_to_data(review_event(8, parent_review_ids=[head]))
    later["recorded_at"] = stamp(changed)
    later["payload"]["validation_packet"]["validated_at"] = stamp(changed)
    later["payload"]["validation_digest"] = sha(later["payload"]["validation_packet"])
    append_event(palace, "w", parse_event(resign(dict(later, actor_kind="human"))), clock=lambda: LATER)
    item, = harvest(palace, LATER)
    assert item["reasons"] == ["modified"]
    adopt(palace, decide(item))
    assert harvest(palace) == []


def test_survey_lists_procedural_review_readonly(palace, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dream_survey.dream_palace, "list_wings", lambda *_: pytest.fail("local wings"))
    before = deepcopy(palace.collection.rows)
    assert TASK in dream_survey.DEFAULT_TASKS
    monkeypatch.setattr("dream_procedural_review.now", lambda: palace.at)
    report = dream_survey.survey(str(tmp_path), tasks=[TASK], worklists_dir=str(tmp_path))
    assert report["tasks"][TASK]["by_wing"] == {"w": 1}
    path = tmp_path / f"{TASK}.w.json"
    work = json.loads(path.read_text())
    args = ["--palace", str(tmp_path), "--decisions", str(path), "--verify", "--strict"]
    assert dream_adopt.main(args) == 1
    work["items"][0] = decide(work["items"][0])
    path.write_text(json.dumps(work))
    assert dream_adopt.main(args + ["--dry-run"]) == 0
    assert palace.collection.rows == before
    assert not any(tool == "mempalace_add_drawer" for tool, _ in palace.calls)
    assert dream_adopt.main(args) == 0
    assert "verify: 0 residual procedural-review" in capsys.readouterr().err
    committed = deepcopy(palace.collection.rows)
    assert dream_adopt.main(args + ["--dry-run"]) == 0
    assert palace.collection.rows == committed


def test_harvest_failure_not_empty_and_no_local_fallback(palace, tmp_path, monkeypatch):
    monkeypatch.setattr(dream_hub, "hub_call", lambda *_a, **_kw: dream_hub.HubResult(False, None, False))
    path = tmp_path / "unavailable.json"
    args = ["--palace", str(tmp_path), "--task", TASK, "--out", str(path)]
    assert dream_harvest.main(args) == 2
    assert dream_harvest.main(args + ["--wing", "w"]) != 0
    assert not path.exists()


def test_adopt_rejects_changed_scope_and_legacy_task_override(palace, tmp_path, monkeypatch):
    monkeypatch.setattr("dream_procedural_review.now", lambda: palace.at)
    path = tmp_path / "decisions.json"
    args = ["--palace", str(tmp_path)]
    assert dream_harvest.main(args + ["--task", TASK, "--wing", "w", "--out", str(path)]) == 0
    work = json.loads(path.read_text())
    work["items"][0] = decide(work["items"][0])
    args += ["--decisions", str(path)]
    path.write_text(json.dumps(work))
    assert dream_adopt.main(args + ["--task", "pattern"]) != 0
    work["scope"]["wing"] = "other"
    path.write_text(json.dumps(work))
    assert dream_adopt.main(args) != 0
    assert not any(tool == "mempalace_add_drawer" for tool, _ in palace.calls)
