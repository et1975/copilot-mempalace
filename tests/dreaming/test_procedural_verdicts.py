"""Dream observations are not original evidence or human reviews."""
from datetime import timedelta

import pytest

from dream_procedural import Policy, event_evidence, event_to_data, parse_event, project_rules, to_data
from test_dream_procedural import NOW, definition, event_data, evidence, parsed, resign, sha, stamp


def project(*events):
    return project_rules([parsed(), *events], as_of=NOW, policy=Policy())


@pytest.mark.parametrize("kind", ["proposal", "review", "outcome"])
def test_legacy_event_replays_without_resigning(kind):
    original = event_data(kind, 2)
    replayed = project(parse_event(original)).rules[0].events[1]
    assert event_to_data(replayed) == original


def verdict_data(verdict="holds", number=3, at=NOW):
    data = event_data(number=number, at=at)
    data.update(schema_version=2, event_kind="dream_verdict", payload={
        "kind": "dream_verdict", "verdict": verdict, "dream_run_id": "run-1",
        "evidence_refs": ["original"], "observed_at": stamp(at), "origin": "dream"})
    return resign(data)


def test_dream_holds_not_a_review_head():
    from dream_procedural import DreamVerdictPayload

    observation = parse_event(verdict_data())
    assert isinstance(observation.payload, DreamVerdictPayload)
    rule = project(observation).rules[0]
    assert not rule.eligible
    assert rule.review_heads == ()
    assert rule.latest_validation is None
    assert "unapproved" in rule.suppression_reasons


def test_dream_holds_does_not_promote_maturity():
    approval = parsed("review", 2)
    rule = project(approval, parsed("outcome", 4), parsed("outcome", 5),
                   parse_event(verdict_data())).rules[0]
    assert rule.review_heads == (approval.event_id,)
    assert rule.maturity == "candidate"


def test_verdict_adds_no_support_or_outcome():
    observation = parse_event(verdict_data())
    assert event_evidence(observation) == ()
    assert project(observation).rules[0].score == project().rules[0].score
    for ref in ("original", observation.event_id):
        review = parsed("review", 2, acknowledged_evidence_ids=[ref])
        assert "missing_declared_evidence" in project(observation, review).rules[0].suppression_reasons


@pytest.mark.parametrize("changes", [
    {"origin": "human"}, {"verdict": "approve"}, {"kind": "review"},
    {"dream_run_id": ""}, {"evidence_refs": [" "]}, {"evidence_refs": []},
    {"observed_at": stamp(NOW + timedelta(seconds=1))}, {"approval_ref": "drawer"},
])
def test_verdict_requires_grounded_dream_observation(changes):
    raw = verdict_data()
    raw["payload"].update(changes)
    with pytest.raises(ValueError):
        parse_event(resign(raw))


def test_version_and_actor_are_bound_to_dream_kind():
    for changes in ({"schema_version": 1}, {"actor_kind": "human"}):
        with pytest.raises(ValueError):
            parse_event(resign({**verdict_data(), **changes}))


def test_needs_review_listed_and_caps_low():
    observation = parse_event(verdict_data("needs_review"))
    status = project(parsed("review", 2), observation)
    assert status.needs_review == (observation.rule_id,)
    assert status.rules[0].confidence_cap == "low"
    assert status.rules[0].eligible


@pytest.mark.parametrize(("verdict", "cap"), [("weakened", "low"), ("holds", None)])
def test_latest_dream_overrides_earlier_review_flag_in_any_listing_order(verdict, cap):
    earlier = parse_event(verdict_data("needs_review", 4, NOW - timedelta(days=1)))
    later = parse_event(verdict_data(verdict))
    status = project(later, earlier)
    assert status == project(earlier, later)
    assert status.needs_review == ()
    assert status.rules[0].confidence_cap == cap


def test_simultaneous_dreams_break_ties_by_drawer_not_event_id():
    earlier = parse_event(verdict_data("holds", 4), drawer_id="drawer-a")
    later = parse_event(verdict_data("needs_review"), drawer_id="drawer-b")
    assert project(later, earlier).needs_review == (later.rule_id,)


def proposal_data(**changes):
    data = event_data(number=3)
    data.update(schema_version=2, event_kind="dream_proposal", payload={
        "kind": "dream_proposal", "action": "retire", "replacement_rule_id": None,
        "reason": "The platform has changed.", "dream_run_id": "run-1",
        "status": "pending_approval", **changes})
    return resign(data)


def test_dream_retire_pending_until_human_review():
    from dream_procedural import DreamProposalPayload

    raw = proposal_data()
    proposal = parse_event(raw, drawer_id="drawer-request")
    assert isinstance(proposal.payload, DreamProposalPayload)
    assert event_to_data(proposal) == raw
    assert not event_evidence(proposal)
    approval = parsed("review", 2)
    rule = project(proposal, approval).rules[0]
    assert rule.eligible
    assert rule.review_heads == (approval.event_id,)
    assert to_data(rule)["pending_proposals"] == [
        {"drawer_id": "drawer-request", "event_id": proposal.event_id}]


def test_maturity_suggestion_never_changes_score_or_maturity():
    proposal = parse_event(proposal_data(action="maturity"))
    rule = project(proposal).rules[0]
    assert rule.pending_proposals[0].event_id == proposal.event_id
    assert rule.maturity == "candidate"
    assert rule.score == project().rules[0].score


@pytest.mark.parametrize("changes", [
    {"status": "approved"}, {"action": "approve"}, {"action": "replace"},
    {"reason": " "}, {"replacement_rule_id": "proc:" + "a" * 64},
])
def test_proposal_cannot_supply_approval_or_inconsistent_replacement(changes):
    with pytest.raises(ValueError):
        parse_event(proposal_data(**changes))


def adoption_data(*, actor="human", **changes):
    data = event_data("review", 4, **{"verdict": "retire", "approval_ref": "drawer-request",
                                      **changes})
    return resign({**data, "schema_version": 2, "actor_kind": actor})


def test_human_review_citing_proposal_retires():
    proposal = parse_event(proposal_data(), drawer_id="drawer-request")
    approval = parsed("review", 2)
    raw = adoption_data(parent_review_ids=[approval.event_id])
    adoption = parse_event(raw)
    assert event_to_data(adoption) == raw
    rule = project(adoption, approval, proposal).rules[0]
    assert rule.review_heads == (adoption.event_id,)
    assert "retired" in rule.suppression_reasons
    assert not rule.pending_proposals


def test_replacement_must_match_human_review_target():
    replacement = parsed("proposal", 10, rule=definition(statement="Test the new platform."))
    proposal = parse_event(proposal_data(action="replace", replacement_rule_id=replacement.rule_id),
                           drawer_id="drawer-request")
    pending = project(proposal, replacement)
    assert all("replaced" not in rule.suppression_reasons for rule in pending.rules)
    review = parse_event(adoption_data(verdict="replace", replacement_rule_id=replacement.rule_id))
    result = project(proposal, replacement, review)
    original = next(rule for rule in result.rules if rule.rule_id == proposal.rule_id)
    assert "replaced" in original.suppression_reasons
    assert not original.pending_proposals
    wrong = parse_event(adoption_data(verdict="replace", replacement_rule_id="proc:" + "f" * 64))
    with pytest.raises(ValueError, match="approval_ref"):
        project(proposal, replacement, wrong)


@pytest.mark.parametrize("options", [
    {"actor": "agent"}, {"approval_ref": None}, {"approval_ref": ""},
    {"verdict": "approve"}, {"verdict": "hold"},
])
def test_adoption_requires_human_terminal_review(options):
    with pytest.raises(ValueError):
        parse_event(adoption_data(**options))


def test_approval_ref_must_resolve_an_existing_same_rule_prior_matching_proposal():
    proposal = parse_event(proposal_data(), drawer_id="drawer-request")
    for changes in ({"approval_ref": proposal.event_id}, {"approval_ref": "drawer-unknown"},
                    {"rule": definition(statement="Other rule.")},
                    {"at": NOW - timedelta(days=1)},
                    {"verdict": "replace", "replacement_rule_id": "proc:" + "b" * 64}):
        review = parse_event(adoption_data(**changes))
        with pytest.raises(ValueError, match="approval_ref"):
            project(proposal, review)


def test_uncited_terminal_review_cannot_adopt_a_pending_dream_proposal():
    proposal = parse_event(proposal_data(), drawer_id="drawer-request")
    retirement = parsed("review", 4, verdict="retire")
    assert "retired" in project(retirement).rules[0].suppression_reasons
    with pytest.raises(ValueError, match="approval_ref"):
        project(proposal, retirement)


def test_approval_locator_must_be_unambiguous_and_not_supplied_by_payload():
    with pytest.raises(ValueError):
        parse_event(proposal_data(drawer_id="drawer-request"))
    proposal = parse_event(proposal_data(), drawer_id="drawer-request")
    observation = parse_event(verdict_data(number=5), drawer_id="drawer-request")
    with pytest.raises(ValueError, match="drawer_id"):
        project(proposal, observation, parse_event(adoption_data()))


@pytest.mark.parametrize("dream", [verdict_data, proposal_data])
@pytest.mark.parametrize("path", ["proposal", "packet", "disposition", "outcome"])
def test_dream_drawer_cannot_be_reused_as_original_evidence(dream, path):
    generated = parse_event(dream(), drawer_id="drawer-dream")
    source = evidence("drawer-dream", session_id="session-5")
    if path == "packet":
        raw = event_data("review", 5)
        packet = raw["payload"]["validation_packet"]
        packet["evidence"] = [source]
        raw["payload"]["validation_digest"] = sha(packet)
        event = parse_event(resign(raw))
    elif path == "disposition":
        event = parsed("review", 5, dispositions=[{
            "evidence_id": "source", "disposition": "supports",
            "reason": "Apparent confirmation", "evidence": [source]}])
    else:
        event = parsed(path, 5, evidence=[source])
    with pytest.raises(ValueError, match="dream drawer"):
        project(event, generated)


def test_dream_evidence_isolation_spans_rules_and_duplicate_verdict_drawers():
    another = definition(statement="Different rule.")
    outcome = parsed("outcome", 5, rule=another, evidence=[evidence("drawer-b", session_id="session-5")])
    verdicts = [parse_event(verdict_data(), drawer_id=name) for name in ("drawer-a", "drawer-b")]
    with pytest.raises(ValueError, match="dream drawer"):
        project(*verdicts, outcome)


@pytest.mark.parametrize("kind", ["proposal", "review", "outcome"])
def test_legacy_duplicate_replay_across_drawers_is_digest_based(kind):
    raw = event_data(kind, 2)
    first = parse_event(raw, drawer_id="drawer-a")
    second = parse_event(raw, drawer_id="drawer-b")
    result = project(second, first)
    assert result == project(first, second)
    assert result.duplicate_count == 1
    assert result.rules == project(first).rules


def test_conflicting_legacy_review_digests_remain_deterministic():
    first = parsed("review", 2)
    second = parsed("review", 2, verdict="retire")
    assert project(first, second).errors[0].code == "event_id_conflict"
    assert project(first, second) == project(second, first)


def test_one_drawer_cannot_supply_two_distinct_review_heads():
    first = parse_event(event_data("review", 2), drawer_id="drawer-review")
    other = parse_event(event_data("review", 3), drawer_id="drawer-review")
    assert project(first, first).duplicate_count == 1
    with pytest.raises(ValueError, match="drawer_id"):
        project(first, other)


def test_future_human_retirement_does_not_consume_dream_proposal_or_review_head():
    proposal = parse_event(proposal_data(), drawer_id="drawer-request")
    approval = parsed("review", 2)
    retirement = parse_event(adoption_data(at=NOW + timedelta(seconds=1),
                                           parent_review_ids=[approval.event_id]))
    result = project(retirement, approval, proposal)
    state = result.rules[0]
    assert result.errors[0].code == "future_event"
    assert state.pending_proposals == project(proposal).rules[0].pending_proposals
    assert state.review_heads == (approval.event_id,)
    assert "retired" not in state.suppression_reasons


def test_future_human_replacement_creates_no_replacement_edge():
    target = "proc:" + "b" * 64
    proposal = parse_event(proposal_data(action="replace", replacement_rule_id=target),
                           drawer_id="drawer-request")
    change = parse_event(adoption_data(at=NOW + timedelta(seconds=1), verdict="replace",
                                       replacement_rule_id=target))
    state = project(change, proposal).rules[0]
    assert state.pending_proposals == project(proposal).rules[0].pending_proposals
    assert "replaced" not in state.suppression_reasons
    assert "missing_replacement" not in state.suppression_reasons
