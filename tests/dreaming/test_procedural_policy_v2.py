"""Policy v2 guidance is distinct from the durable event schema."""
import json

import pytest

from dream_procedural import Policy, to_data
from dream_procedural_guidance import validate_guidance


def packet_for(version):
    return {"policy_version": version, "as_of": "2026-09-23T00:00:00Z",
              "repository": "owner/repo", "status": "no_rules", "item_count": 0,
              "omitted_count": 0, "rules": [], "anti_patterns": [], "trials": []}


def test_guidance_pins_v2():
    packet = packet_for("procedural-v2")
    packet["low_confidence_omitted_count"] = 0
    raw = (json.dumps(packet) + "\n").encode()
    assert validate_guidance(raw, "owner/repo") == packet
    from dream_procedural import load_policy
    assert load_policy(packet) == Policy()


def test_v1_packet_rejected_unsupported_policy():
    from dream_procedural import load_policy
    packet = packet_for("procedural-v1")
    with pytest.raises(ValueError, match="unsupported procedural policy"):
        load_policy(packet)
    with pytest.raises(ValueError, match="unsupported procedural policy"):
        validate_guidance((json.dumps(packet) + "\n").encode(), "owner/repo")


def test_policy_version_is_v2():
    assert Policy().version == "procedural-v2"
    with pytest.raises(ValueError, match="unsupported procedural policy"):
        Policy(version="unknown")


def test_policy_v2_has_no_stale_days():
    assert "stale_days" not in to_data(Policy())


def test_policy_v2_field_defaults():
    policy = Policy()
    assert policy.band_high_days == 7
    assert policy.band_low_days == 30
    assert policy.future_skew_s == 300
    assert policy.min_similarity == {"all-MiniLM-L6-v2": 0.25}
    assert policy.outcome_half_life_days == 90


def test_thresholds_are_an_immutable_snapshot_and_serialize_for_explain():
    thresholds = {"a": 0.2, "b": 0.5}
    policy = Policy(min_similarity=thresholds)
    thresholds["a"] = 1
    with pytest.raises(TypeError):
        policy.min_similarity["b"] = 0
    assert {policy: "custom"}[Policy(min_similarity={"b": 0.5, "a": 0.2})] == "custom"
    assert json.loads(json.dumps(to_data(policy)))["min_similarity"] == {"a": 0.2, "b": 0.5}


@pytest.mark.parametrize("options", [
    {"band_high_days": 0}, {"band_low_days": 7}, {"band_high_days": 31},
    {"band_low_days": 8.5}, {"future_skew_s": -1}, {"future_skew_s": True},
    {"outcome_half_life_days": 0}, {"outcome_half_life_days": False},
])
def test_rejects_invalid_policy_intervals(options):
    with pytest.raises(ValueError, match="invalid policy"):
        Policy(**options)


@pytest.mark.parametrize("thresholds", [
    None, [("model", 0.5)], {" ": 0.5}, {1: 0.5}, {"model": True},
    {"model": "0.5"}, {"model": float("nan")}, {"model": -0.1}, {"model": 1.1},
])
def test_rejects_invalid_similarity_thresholds(thresholds):
    with pytest.raises(ValueError, match="min_similarity"):
        Policy(min_similarity=thresholds)
