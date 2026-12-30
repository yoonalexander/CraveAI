"""Tests for Track 4: Expanded blind evaluation suite and P5-01 offline shadow harness."""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path

from scripts.evaluate_p501_shadow import EXPANDED_BLIND_PATH, evaluate_shadow

EXPECTED_SLICES = {
    "exact_dish",
    "morphological",
    "multilingual_alias",
    "ingredient_budget",
    "negative_exclusion",
    "multi_turn_session",
    "stale_expired",
    "provider_outage",
}


def test_p501_expanded_blind_cases_schema_and_balance():
    spec = json.loads(EXPANDED_BLIND_PATH.read_text(encoding="utf-8"))
    cases = spec["cases"]
    assert len(cases) == 40

    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids)), "Duplicate case IDs found"

    splits = Counter(c["split"] for c in cases)
    assert splits == {"dev": 20, "sealed": 20}

    slices = Counter(c["slice"] for c in cases)
    assert set(slices) == EXPECTED_SLICES
    assert all(count == 5 for count in slices.values())

    for case in cases:
        assert case["split"] in {"dev", "sealed"}
        assert isinstance(case["center"], list) and len(case["center"]) == 2
        assert isinstance(case["terms"], list) and len(case["terms"]) >= 1
        for citation in case["expected"]:
            assert {"branch_id", "dish_name", "source_url"} <= set(citation)
        if case["slice"] in {"negative_exclusion", "stale_expired"}:
            assert case["expected"] == []


def test_p501_shadow_and_expanded_blind_evaluation():
    report = evaluate_shadow()

    blind = report["expanded_blind_suite"]
    assert blind["total"] == 40
    assert blind["passed"] == 40, (
        f"Failed cases: {[c for c in blind['cases'] if not c['passed']]}"
    )
    assert blind["false_positives"] == 0
    assert blind["citation_mismatches"] == 0

    for split_name in ("dev", "sealed"):
        split_stats = blind["by_split"][split_name]
        assert split_stats == {
            "passed": 20,
            "total": 20,
            "false_positives": 0,
            "citation_mismatches": 0,
        }

    for slice_name in EXPECTED_SLICES:
        slice_stats = blind["by_slice"][slice_name]
        assert slice_stats["passed"] == 5
        assert slice_stats["total"] == 5
        assert slice_stats["false_positives"] == 0
        assert slice_stats["citation_mismatches"] == 0

    shadow = report["shadow_replay"]
    assert shadow["total_cases"] == 34

    arms = shadow["arms"]
    merged = arms["always_merged"]
    assert merged["places_replays"] == 34
    assert merged["places_calls_saved"] == 0
    assert merged["queries_with_verified_venues_displaced"] == []
    assert merged["recall_delta"] == 0

    diversity = shadow["diversity"]
    assert diversity["duplicate_venue_cards"] == 0
    assert diversity["unique_venues_returned"] > 0
    assert diversity["unique_dishes_returned"] > 0

    for n in (1, 2, 3):
        arm = arms[f"adaptive_bypass_min_{n}"]
        assert arm["places_replays"] + arm["places_calls_saved"] == merged["places_replays"]
        displaced = arm["queries_with_verified_venues_displaced"]
        assert arm["safe_to_enable"] == ((not displaced) and (arm["places_calls_saved"] > 0))
