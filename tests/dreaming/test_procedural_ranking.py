"""Search supplies a score, never the rule, its eligibility or its evidence."""

import pytest

from dream_hub import HubResult
from dream_metadata import canonical_json
from dream_procedural import Policy, event_to_data, project_rules
from dream_procedural_guidance import validate_guidance
from dream_procedural_palace import GuidanceLimits, get_task_guidance, read_events
from dream_procedural_store import HubStore, StorageIntegrity, StoreUnavailable
from fake_hub import fake_hub
from test_dream_procedural import NOW, definition, parsed
from test_dream_procedure import guidance_events


def seed(hub, events, *, chunked=False):
    for event in events:
        key = event.event_id
        body = canonical_json(event_to_data(event))
        if chunked and event.event_kind == "proposal":
            for i, text in enumerate((body[:80], body[80:])):
                hub.seed(f"{key}-{i}", text, added_by="dream-procedure",
                         parent_drawer_id=key, chunk_index=i, total_chunks=2)
        else:
            hub.seed(key, body, added_by="dream-procedure")
    return events[0].event_id


def hit(hub, key, similarity, **extra):
    text, meta = hub.rows[key]
    return {"drawer_id": meta.get("parent_drawer_id", key), "text": text,
            "wing": "project", "room": "procedural", "similarity": similarity, **extra}


def guidance(hub, hits, *, policy=Policy(), **response):
    store = HubStore(hub)
    projection = project_rules(read_events(store, "project"), as_of=NOW, policy=policy)
    hub.responses["mempalace_search"].append(HubResult(True, {"results": hits, **response}, False))
    return get_task_guidance(projection, task=" 語" + "x" * 280, repository="owner/repo",
                             store=store, wing="project", policy=policy,
                             limits=GuidanceLimits(), as_of=NOW)


def test_scoped_vector_search_unknown_identity_raw_scores_not_search_order(fake_hub):
    a = seed(fake_hub, guidance_events())
    b = seed(fake_hub, guidance_events(definition(statement="Another rule."), 20))
    result = guidance(fake_hub, [hit(fake_hub, a, .2, salience={"access_count": 2000}),
                                 hit(fake_hub, b, .7, effective_distance=1.4)])
    searches = [args for tool, args in fake_hub.calls if tool == "mempalace_search"]
    assert searches == [{"wing": "project", "room": "procedural", "query": "語" + "x" * 249,
                         "limit": 100, "candidate_strategy": "vector"}]
    data = validate_guidance(result.serialized.encode(), "owner/repo")
    assert data["ranking_strategy"] == "embedder"
    assert data["embedder_fingerprint"] is None
    assert [r["relevance"] for r in data["rules"]] == [.7, .2]
    assert data["rules"][0]["statement"] == "Another rule."


def test_only_independently_eligible_proposals_can_match(fake_hub):
    good = guidance_events()
    a = seed(fake_hub, good)
    retired = guidance_events(definition(statement="Retired."), 20)
    retired.append(parsed("review", 30, rule=definition(statement="Retired."), verdict="retire",
                          parent_review_ids=[retired[1].event_id]))
    b = seed(fake_hub, retired)
    c = seed(fake_hub, guidance_events(definition(statement="Candidate."), 40, 0))
    d = seed(fake_hub, guidance_events(definition(scope={"kind": "repository", "key": "owner/other"}), 50))
    hits = [hit(fake_hub, key, 1, also_in=[a]) for key in [b, c, d, good[1].event_id]]
    assert guidance(fake_hub, hits).data["item_count"] == 0
    result = guidance(fake_hub, hits + [hit(fake_hub, a, .5)])
    assert [(r["rule_id"], r["relevance"]) for r in result.data["rules"]] == [(good[0].rule_id, .5)]


def test_exact_chunk_match_and_best_raw_score(fake_hub):
    key = seed(fake_hub, guidance_events(), chunked=True)
    hits = [hit(fake_hub, key + "-1", .7), hit(fake_hub, key + "-0", .4)]
    assert [r["relevance"] for r in guidance(fake_hub, hits).data["rules"]] == [.7]
    with pytest.raises(StorageIntegrity):
        guidance(fake_hub, [dict(hits[0], text=hits[0]["text"][:20])])


@pytest.mark.parametrize("change", [{"room": "other"}, {"wing": "other"}, {"text": "changed"},
                                     {"similarity": True}, {"similarity": float("nan")},
                                     {"similarity": 1.1}, {"similarity": None}])
def test_invalid_search_hit_refuses_guidance(fake_hub, change):
    key = seed(fake_hub, guidance_events())
    with pytest.raises(StorageIntegrity):
        guidance(fake_hub, [dict(hit(fake_hub, key, .5), **change)])


def test_vector_disabled_is_not_successful_embedding_or_no_rules(fake_hub):
    seed(fake_hub, guidance_events())
    with pytest.raises(StoreUnavailable):
        guidance(fake_hub, [], vector_disabled=True)


def test_reported_search_embedder_without_explicit_fingerprint(fake_hub):
    key = seed(fake_hub, guidance_events())
    result = guidance(fake_hub, [hit(fake_hub, key, .3)], policy=Policy(min_similarity={"custom": .4}),
                      embedder="custom")
    assert result.data["embedder_fingerprint"] == "custom"
    assert result.data["item_count"] == 0


def test_disabled_or_unavailable_ranking_does_not_affect_ineligible_tasks(fake_hub):
    seed(fake_hub, guidance_events(count=0))
    result = guidance(fake_hub, [], vector_disabled=True)
    assert result.data["status"] == "no_eligible_rules"
    assert all(tool != "mempalace_search" for tool, _ in fake_hub.calls)


def test_search_cannot_substitute_another_event_with_the_same_locator(fake_hub):
    key = seed(fake_hub, guidance_events())
    other = guidance_events(definition(statement="Other advice."), 20)[0]
    changed = canonical_json(event_to_data(other))
    fake_hub.responses["mempalace_get_drawers"].extend([
        lambda *_: None, lambda hub, _: hub.seed(key, changed, added_by="dream-procedure")])
    with pytest.raises(StorageIntegrity):
        guidance(fake_hub, [dict(hit(fake_hub, key, .9), text=changed)])


@pytest.mark.parametrize("model, score, count", [
    ("all-MiniLM-L6-v2", .25, 1), ("all-MiniLM-L6-v2", .249, 0),
    ("fake-embed", .5, 0), ("uncalibrated", .2, 1)])
def test_only_disclosed_calibrated_model_applies_threshold(fake_hub, model, score, count):
    key = seed(fake_hub, guidance_events())
    policy = Policy(min_similarity={"all-MiniLM-L6-v2": .25, "fake-embed": .6})
    result = guidance(fake_hub, [hit(fake_hub, key, score)], policy=policy, embedder_fingerprint=model)
    data = validate_guidance(result.serialized.encode(), "owner/repo")
    assert data["embedder_fingerprint"] == model
    assert data["item_count"] == count


@pytest.mark.parametrize("changes", [{"ranking_strategy": "other", "embedder_fingerprint": None},
                                      {"ranking_strategy": "embedder", "embedder_fingerprint": 1},
                                      {"ranking_strategy": "embedder"}, {"embedder_fingerprint": None}])
def test_ranking_metadata_is_all_or_nothing(changes):
    from delivery_fixtures import case
    packet = case()[0]["guidance"]
    with pytest.raises(ValueError):
        validate_guidance((canonical_json({**packet, **changes}) + "\n").encode(), "owner/repo")


def test_ranked_transport_rejects_impossible_similarity():
    from delivery_fixtures import case
    packet = case()[0]["guidance"]
    packet.update(ranking_strategy="embedder", embedder_fingerprint=None)
    packet["rules"][0]["relevance"] = 2.
    with pytest.raises(ValueError):
        validate_guidance((canonical_json(packet) + "\n").encode(), "owner/repo")
