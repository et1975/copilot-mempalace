"""Age affects advice confidence, not evidence credit or eligibility."""
from dataclasses import replace
from datetime import timedelta

import pytest

from dream_metadata import canonical_json
from dream_procedural import Policy, confidence_band, event_to_data, parse_event, project_rules
from dream_procedural_guidance import validate_guidance
from dream_procedural_palace import (GuidanceLimits, append_event, get_task_guidance, read_events,
                                     revalidate_sources)
from dream_procedural_store import HubStore, StorageIntegrity, event_history
from fake_hub import FixedSearch, fake_hub
from test_dream_procedural import NOW, definition, event_data, resign, sha, stamp
from test_dream_procedural_palace import sanctioned_writer
from test_dream_procedural_validate import GroundedFixture
from test_procedural_replay import deliver
from test_procedural_verdicts import adoption_data, proposal_data, verdict_data


def history(hub, *, age=timedelta(), helpful=3, human=True, review=True, extras=()):
    then = NOW - age
    events = [event_data(at=then)]
    if review:
        approval = event_data("review", 2, at=then)
        if human:
            approval["actor_kind"] = "human"
        events.append(resign(approval))
    events.extend(event_data("outcome", n) for n in range(10, 10 + helpful))
    events.extend(extras)
    for event in events:
        hub.seed(event["event_id"], canonical_json(event), added_by="dream-procedure",
                 filed_at=event["recorded_at"])
    return events


def projection(hub, policy=Policy()):
    return project_rules(read_events(HubStore(hub), "project"), as_of=NOW, policy=policy)


def confidence(rule, policy=Policy()):
    return confidence_band(rule, as_of=NOW, policy=policy)


def test_item_has_band_and_reasons(fake_hub):
    history(fake_hub, age=timedelta(days=40))
    _, packet, _ = deliver(read_events(HubStore(fake_hub), "project"), NOW)
    data = validate_guidance(packet.serialized.encode(), "owner/repo")
    assert data["rules"][0]["confidence"] == {
        "band": "low", "reasons": ["review older than 30 days"]}
    assert data["low_confidence_omitted_count"] == 0


def advice(base, days, *, helpful=3, **fields):
    rule = definition(**fields)
    then = NOW - timedelta(days=days)
    review = event_data("review", base + 1, at=then, rule=rule)
    review["actor_kind"] = "human"
    records = [event_data(number=base, at=then, rule=rule), resign(review)]
    records.extend(event_data("outcome", base + n + 2, rule=rule) for n in range(helpful))
    return [parse_event(e, filed_at=then if n < 2 else NOW, authored_at_source="filed_at")
            for n, e in enumerate(records)]


def presented(events, scores, **limits):
    return get_task_guidance(project_rules(events, as_of=NOW, policy=Policy()),
        task="Fix defect", repository="owner/repo", store=FixedSearch(scores),
        wing="project", as_of=NOW, limits=GuidanceLimits(**limits))


def test_item_has_band_after_relevance_before_score():
    low = advice(1, 40, statement="First by relevance.")
    medium = advice(20, 15, helpful=4, statement="Higher score.")
    high = advice(40, 3, statement="Fresher.")
    scores = {group[0].rule_id: .8 for group in (medium, high)}
    data = presented(low + medium + high, scores).data
    assert [r["statement"] for r in data["rules"]] == [
        "First by relevance.", "Fresher.", "Higher score."]
    assert [r["confidence"]["band"] for r in data["rules"]] == ["low", "high", "medium"]


def test_budget_drops_low_first_and_counts():
    low = advice(1, 40, statement="Top match.")
    low += advice(10, 35, statement="Second match.", rule_type="anti_pattern")
    high = advice(20, 2, statement="More recent.", rule_type="anti_pattern")
    excluded = advice(30, 40, helpful=0, statement="Excluded candidate.")
    data = presented(low + high + excluded, {high[0].rule_id: .6}, max_items=1).data
    assert [r["statement"] for r in data["anti_patterns"]] == ["More recent."]
    assert data["item_count"] == 1 and data["omitted_count"] == 3
    assert data["low_confidence_omitted_count"] == 2


@pytest.mark.parametrize("limit", ["max_chars", "max_bytes"])
def test_conditions_never_truncated(limit):
    exception = '保留 "all"\\exceptions' * 12
    when = "Only on original evidence."
    high = advice(1, 1, applies_when=when, exceptions=[exception])
    low = advice(10, 40, statement="High relevance, old review.")
    scores = {high[0].rule_id: .5}
    wire = presented(high + low, scores).serialized
    size = len(wire if limit == "max_chars" else wire.encode())
    assert presented(high + low, scores, **{limit: size}).serialized == wire
    result = presented(high + low, scores, **{limit: size - 1})
    item, = validate_guidance(result.serialized.encode(), "owner/repo")["rules"]
    assert (item["applies_when"], item["exceptions"]) == (when, [exception])
    assert result.data["low_confidence_omitted_count"] == 1


@pytest.mark.parametrize("limits", [{}, {"max_bytes": 12000}])
def test_budget_drops_low_before_default_utf8_ceiling(limits):
    high = advice(1, 1, statement="甲" * 800, applies_when="乙" * 800)
    low = advice(10, 40, statement="丙" * 800, applies_when="丁" * 800)
    result = presented(high + low, {high[0].rule_id: .5}, **limits)
    assert len(result.serialized.encode()) <= 8192
    assert [item["statement"] for item in result.data["rules"]] == ["甲" * 800]
    assert result.data["low_confidence_omitted_count"] == 1


@pytest.mark.parametrize("days, seconds, expected", [
    (3, 0, "high"), (7, 0, "high"), (7, 1, "medium"),
    (30, 0, "medium"), (30, 1, "low"), (40, 0, "low"), (100, 0, "low"),
])
def test_established_advice_returned_across_age_boundaries(fake_hub, days, seconds, expected):
    events = history(fake_hub, age=timedelta(days=days, seconds=seconds))
    projected, packet, ids = deliver(read_events(HubStore(fake_hub), "project"), NOW)
    assert ids == [events[0]["rule_id"]]
    assert packet.data["policy_version"] == "procedural-v2"
    assert confidence(projected.rules[0]).band == expected
    assert projected.rules[0].score.helpful_sessions == 3


def test_band_uses_policy_windows(fake_hub):
    history(fake_hub, age=timedelta(days=4))
    rule, = projection(fake_hub).rules
    assert confidence(rule, Policy(band_high_days=2, band_low_days=3)).band == "low"
    assert confidence(rule, Policy(band_high_days=2, band_low_days=5)).band == "medium"


@pytest.mark.parametrize("review", [False, True])
def test_never_reviewed_low_including_agent_only(fake_hub, review):
    history(fake_hub, review=review, human=False)
    rule, = projection(fake_hub).rules
    assert rule.eligible is review
    result = confidence(rule)
    assert result.band == "low" and "never reviewed" in result.reasons


def test_candidate_never_high_or_automatic(fake_hub):
    history(fake_hub, helpful=2)
    events = read_events(HubStore(fake_hub), "project")
    projected, _, ids = deliver(events, NOW)
    assert not ids and confidence(projected.rules[0]).band == "medium"
    assert deliver(events, NOW, trials=True)[2] == [events[0].rule_id]


@pytest.mark.parametrize("verdict", ["weakened", "needs_review"])
def test_latest_adverse_verdict_caps_low_without_suppressing(fake_hub, verdict):
    history(fake_hub, extras=[verdict_data(verdict)])
    rule, = projection(fake_hub).rules
    assert rule.eligible and confidence(rule).band == "low"
    assert rule.score.helpful_sessions == 3


def test_holds_refreshes_by_filing_not_recording_and_adds_no_credit(fake_hub):
    verdict = verdict_data(at=NOW - timedelta(days=32))
    history(fake_hub, age=timedelta(days=40), extras=[verdict])
    before, = projection(fake_hub).rules
    assert confidence(before).band == "low"
    fake_hub.rows[verdict["event_id"]][1]["filed_at"] = stamp()
    after, = projection(fake_hub).rules
    assert confidence(after).band == "high"
    assert (after.review_heads, after.maturity, after.score) == (
        before.review_heads, before.maturity, before.score)


def duplicate_projections(hub, event, copy_id, **metadata):
    hub.seed(copy_id, canonical_json(event), added_by="dream-procedure", **metadata)
    rows = HubStore(hub).list_room("project", "procedural")
    for order in (rows, reversed(rows)):
        history = event_history(order)
        assert len(history.retained) == len(history.events) + 1
        for events in (history.events, history.retained, reversed(history.retained)):
            yield project_rules(events, as_of=NOW, policy=Policy())


@pytest.mark.parametrize("copy_id", ["!", "z"])
def test_refiling_identical_holds_cannot_refresh_confidence(fake_hub, copy_id):
    holds = verdict_data(at=NOW - timedelta(days=35))
    history(fake_hub, age=timedelta(days=40), extras=[holds])
    for result in duplicate_projections(fake_hub, holds, copy_id, filed_at=stamp()):
        rule, = result.rules
        assert rule.eligible and confidence(rule).band == "low"
    retry = HubStore(fake_hub).append("project", "procedural", canonical_json(holds), {})
    assert not retry.created and retry.drawer_id == holds["event_id"]


def test_refiling_losing_creation_does_not_change_winner(fake_hub):
    for key, number, at in (("b", 1, NOW), ("z", 2, NOW), ("a", 2, NOW + timedelta(days=1))):
        fake_hub.seed(key, canonical_json(event_data(number=number)), added_by="dream-procedure",
                      filed_at=stamp(at))
    records = event_history(HubStore(fake_hub).list_room("project", "procedural"))
    assert [e.drawer_id for e in records.events] == ["b"]
    assert records.duplicate_create == ("z",)
    assert len(records.retained) == 3


@pytest.mark.parametrize("index", [1, 2])
def test_duplicate_cannot_hide_invalid_review_or_outcome_date(fake_hub, index):
    event = history(fake_hub)[index]
    early = stamp(NOW - timedelta(minutes=6))
    for result in duplicate_projections(fake_hub, event, "z", filed_at=early):
        assert [e.code for e in result.errors] == ["future_event"]
        assert not result.rules[0].eligible
    with pytest.raises(StorageIntegrity, match="future_event"):
        HubStore(fake_hub).append("project", "procedural", canonical_json(event), {})
    with pytest.raises(StorageIntegrity, match="future_event"):
        append_event(HubStore(fake_hub), "project", parse_event(event), clock=lambda: NOW)


@pytest.mark.parametrize("invalid_id", ["!", "z"])
def test_unrelated_invalid_filing_blocks_new_writes_but_not_exact_retries(fake_hub, invalid_id):
    proposal, review, *_ = history(fake_hub)
    fake_hub.seed(invalid_id, canonical_json(review), added_by="dream-procedure",
                  filed_at=stamp(NOW - timedelta(minutes=6)))
    store = HubStore(fake_hub)
    fresh = event_data("outcome", 77)
    with pytest.raises(StorageIntegrity, match="future_event"):
        store.append("project", "procedural", canonical_json(fresh), {})
    with pytest.raises(ValueError, match="invalid current projection"):
        append_event(store, "project", parse_event(fresh), clock=lambda: NOW)
    retry = append_event(store, "project", parse_event(proposal), clock=lambda: NOW)
    assert retry.status == "already_exists"
    assert not store.append("project", "procedural", canonical_json(proposal), {}).created
    assert not any(tool == "mempalace_add_drawer" for tool, _ in fake_hub.calls)


@pytest.mark.parametrize("metadata", [{}, {"filed_at": stamp(), "authored_at_source": "unknown"}])
def test_unverified_duplicate_still_caps_confidence(fake_hub, metadata):
    event = history(fake_hub)[0]
    for result in duplicate_projections(fake_hub, event, "z", **metadata):
        rule, = result.rules
        assert rule.eligible and confidence(rule).band == "medium"
        assert "date_unverified" in confidence(rule).reasons


def test_s1_clamps_validation_to_filing_within_skew_without_changing_digest(fake_hub):
    events = history(fake_hub, age=timedelta(days=7))
    review = events[1]
    meta = fake_hub.rows[review["event_id"]][1]
    meta["filed_at"] = stamp(NOW - timedelta(days=7, minutes=4))
    result = projection(fake_hub)
    rule, = result.rules
    assert not result.errors and rule.eligible
    assert confidence(rule).band == "medium"
    assert event_to_data(rule.events[1]) == review
    assert projection(fake_hub, Policy(future_skew_s=180)).errors[0].code == "future_event"
    meta["filed_at"] = stamp(NOW - timedelta(days=7, minutes=6))
    result = projection(fake_hub)
    assert result.errors[0].code == "future_event"
    assert not result.rules[0].eligible


def test_late_filing_cannot_refresh_backdated_packet(fake_hub):
    events = history(fake_hub)
    review = events[1]
    payload = review["payload"]
    payload["validation_packet"]["validated_at"] = stamp(NOW - timedelta(days=40))
    payload["validation_digest"] = sha(payload["validation_packet"])
    fake_hub.seed(review["event_id"], canonical_json(resign(review)),
                  added_by="dream-procedure", filed_at=stamp())
    assert confidence(projection(fake_hub).rules[0]).band == "low"


def test_future_dated_human_adoption_cannot_consume_pending_proposal():
    request = parse_event(proposal_data(), drawer_id="drawer-request")
    approval = parse_event(adoption_data(), filed_at=NOW - timedelta(minutes=6))
    result = project_rules([parse_event(event_data()), request, approval], as_of=NOW, policy=Policy())
    rule, = result.rules
    assert result.errors[0].code == "future_event"
    assert rule.pending_proposals and not rule.review_heads
    assert "retired" not in rule.suppression_reasons


def test_storage_clocks_are_not_identity_but_conflicting_views_of_one_drawer_fail():
    event = parse_event(event_data(), drawer_id="d")
    dated = replace(event, filed_at=NOW, authored_at_source="filed_at")
    assert event == dated
    with pytest.raises(ValueError, match="ambiguous event drawer_id"):
        project_rules([dated, event], as_of=NOW, policy=Policy())


def test_s4_observation_after_filing_is_invalid_and_cannot_score(fake_hub):
    outcome = history(fake_hub)[-1]
    fake_hub.rows[outcome["event_id"]][1]["filed_at"] = stamp(NOW - timedelta(seconds=1))
    result = projection(fake_hub)
    assert result.errors[0].code == "future_event"
    assert result.errors[0].event_ids == (outcome["event_id"],)
    assert not result.rules[0].eligible and result.rules[0].score.helpful_sessions == 2


@pytest.mark.parametrize("index, change", [
    (0, {"authored_at_source": "unknown"}), (1, {"filed_at": None}),
    (2, {"filed_at": "unknown"}), (3, {"authored_at_source": "unknown"}),
])
def test_s5_date_unverified_caps_medium_for_any_input(fake_hub, index, change):
    events = history(fake_hub)
    fake_hub.rows[events[index]["event_id"]][1].update(change)
    rule, = projection(fake_hub).rules
    result = confidence(rule)
    assert rule.eligible and result.band == "medium" and "date_unverified" in result.reasons


def test_salience_ignored(fake_hub):
    history(fake_hub, age=timedelta(days=40))
    before, = projection(fake_hub).rules
    for _, meta in fake_hub.rows.values():
        meta.update(access_count=9999, last_activated=stamp(), salience=1.0)
    after, = projection(fake_hub).rules
    assert confidence(after) == confidence(before)
    assert after.score == before.score


@pytest.mark.parametrize("age, band", [(0, "low"), (30, "low"), (31, "medium")])
def test_net_negative_recent_outcomes_low_harm_always_withheld(fake_hub, age, band):
    harm = event_data("outcome", 5, outcome="harmful", at=NOW - timedelta(days=age))
    history(fake_hub, extras=[harm])
    rule, = projection(fake_hub).rules
    assert not rule.eligible and "unresolved_harm" in rule.suppression_reasons
    assert confidence(rule).band == band


def test_positive_score_does_not_clear_unresolved_harm(fake_hub):
    history(fake_hub, helpful=8, extras=[event_data("outcome", 5, outcome="harmful")])
    projected, _, ids = deliver(read_events(HubStore(fake_hub), "project"), NOW, trials=True)
    rule, = projected.rules
    assert rule.maturity == "established" and rule.score.effective_score == 4
    assert not ids and confidence(rule).band == "medium"


class OldReviewTests(GroundedFixture):
    def test_append_cannot_report_success_if_hub_filing_disproves_validation_time(self):
        self.publish(self.proposal())
        writer = sanctioned_writer(self.path, self.collection)
        add = self.collection.add

        def backdated(*args, **kwargs):
            result = add(*args, **kwargs)
            self.collection.rows[result["drawer_id"]]["metadata"]["filed_at"] = stamp(
                NOW - timedelta(minutes=6))
            return result

        self.collection.add = backdated
        for _ in range(2):
            with pytest.raises(StorageIntegrity, match="future_event"):
                append_event(self.path, "w", self.review(), session_store=self.store,
                             writer=writer, clock=lambda: NOW)
        assert len(read_events(self.path, "w")) == 2

    def test_append_review_packet_older_than_90d_accepted_and_revalidated(self):
        self.publish(self.proposal())
        later = NOW + timedelta(days=100)
        result = append_event(self.path, "w", self.review(), session_store=self.store,
                              writer=sanctioned_writer(self.path, self.collection), clock=lambda: later)
        assert result.status == "appended"
        checked, errors = revalidate_sources(result.projection, evidence_reader=self.published_reader(),
                                             as_of=later)
        assert not errors and checked.rules[0].eligible
