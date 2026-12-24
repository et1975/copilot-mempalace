"""Strict, storage-independent guidance transport validation for all consumers."""
from __future__ import annotations

from datetime import datetime
import math
import re

from dream_metadata import strict_json
from dream_procedural import load_policy, policy_version, repository_key, utc_datetime

CONFIDENCE_BANDS = ("high", "medium", "low")
MAX_GUIDANCE_BYTES = 8192


def presentation_order(relevance: float, band: str):
    return -relevance, CONFIDENCE_BANDS.index(band)


def validate_guidance(raw: bytes, repository: str, *, mode="established",
                      as_of: datetime | None = None, archived=False) -> dict:
    def require(condition, message):
        if not condition:
            raise ValueError(message)

    def text(value):
        return isinstance(value, str) and bool(value.strip())

    def natural(value):
        return type(value) is int and value >= 0

    require(isinstance(raw, bytes) and len(raw) <= MAX_GUIDANCE_BYTES, "guidance exceeds byte budget")
    serialized = raw.decode("utf-8")
    require(serialized.endswith("\n") and len(serialized) <= 6000,
            "guidance exceeds character budget or lacks serialized newline")
    data = strict_json(serialized)
    require(isinstance(data, dict), "invalid guidance fields")
    # Historical receipt verification checks the original bytes, never a migrated packet.
    legacy = archived and data.get("policy_version") == policy_version(1)
    fields = {"policy_version", "as_of", "repository", "status", "item_count", "omitted_count",
              "rules", "anti_patterns", "trials"}
    if not legacy:
        load_policy(data)
        fields.add("low_confidence_omitted_count")
    # Ranking provenance is a pair; never accept half of it.
    ranked = fields | {"ranking_strategy", "embedder_fingerprint"}
    require(data.keys() in (fields, ranked), "invalid guidance fields")
    if "ranking_strategy" in data:
        require(data["ranking_strategy"] == "embedder" and
                (data["embedder_fingerprint"] is None or text(data["embedder_fingerprint"])),
                "invalid guidance ranking provenance")
    require(repository_key(repository) == repository and data["repository"] == repository,
            "guidance repository scope mismatch")
    require(mode in {"established", "approved_candidate_trial"}, "invalid guidance mode")
    require(isinstance(data["as_of"], str), "invalid guidance time")
    generated_at = utc_datetime(data["as_of"])
    if as_of is not None:
        require(generated_at <= utc_datetime(as_of), "future guidance")
    require(data["status"] in ("ok", "no_rules", "no_eligible_rules"), "guidance status unavailable")
    require(all(isinstance(data[key], list) for key in ("rules", "anti_patterns", "trials")),
            "invalid guidance sections")
    require(mode != "established" or not data["trials"], "automatic candidate trials forbidden")
    items = data["rules"] + data["anti_patterns"] + data["trials"]
    require(natural(data["item_count"]) and data["item_count"] == len(items) <= 5
            and natural(data["omitted_count"]), "invalid combined guidance count")
    require((data["status"] == "ok") == bool(items), "inconsistent guidance status")
    ids = set()
    item_fields = {"rule_id", "rule_type", "statement", "applies_when", "exceptions", "maturity",
                   "effective_score", "relevance", "latest_validation", "evidence", "delivery"}
    if not legacy:
        omitted = data["low_confidence_omitted_count"]
        require(natural(omitted) and omitted <= data["omitted_count"]
                and (not omitted or data["status"] != "no_rules"), "invalid low-confidence omission count")
        item_fields.add("confidence")
    for section in ("rules", "anti_patterns", "trials"):
        previous = None
        for item in data[section]:
            require(isinstance(item, dict) and item.keys() == item_fields, "invalid guidance item fields")
            if not legacy:
                confidence = item["confidence"]
                require(isinstance(confidence, dict) and confidence.keys() == {"band", "reasons"}
                        and confidence["band"] in CONFIDENCE_BANDS
                        and isinstance(confidence["reasons"], list) and confidence["reasons"]
                        and all(text(reason) for reason in confidence["reasons"]),
                        "invalid guidance confidence")
            require(text(item["rule_id"]) and re.fullmatch(r"proc:[0-9a-f]{64}", item["rule_id"])
                    and item["rule_id"] not in ids, "invalid or duplicate guidance rule ID")
            ids.add(item["rule_id"])
            require(item["rule_type"] in {"rule", "anti_pattern"}
                    and (section == "trials" or
                         item["rule_type"] == ("rule" if section == "rules" else "anti_pattern")),
                    "guidance rule section mismatch")
            require(all(text(item[k]) for k in ("statement", "applies_when")),
                    "incomplete guidance rule")
            trial = section == "trials"
            require(item["maturity"] in ({"candidate"} if trial else {"established", "proven"})
                    and item["delivery"] == ("approved_candidate_trial" if trial else "guidance"),
                    "ineligible guidance mode")
            require(isinstance(item["exceptions"], list)
                    and all(isinstance(value, str) for value in item["exceptions"]),
                    "invalid rule exceptions")
            require(all(type(item[k]) in (int, float) and math.isfinite(item[k])
                        for k in ("effective_score", "relevance")), "invalid guidance scores")
            if "ranking_strategy" in data:
                require(-1 <= item["relevance"] <= 1, "invalid vector similarity")
            if not legacy:
                order = presentation_order(item["relevance"], item["confidence"]["band"])
                require(previous is None or previous <= order, "invalid guidance order")
                previous = order
            require(isinstance(item["latest_validation"], str)
                    and utc_datetime(item["latest_validation"]) <= generated_at,
                    "future or unavailable guidance validation")
            require(isinstance(item["evidence"], list) and 1 <= len(item["evidence"]) <= 3
                    and all(isinstance(ref, dict) and ref.keys() == {"source_kind", "source_id"}
                            and ref["source_kind"] in {"drawer", "session_turn"}
                            and text(ref["source_id"]) for ref in item["evidence"]),
                    "guidance evidence unavailable")
    return data
