from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.services import evidence_ranker
from backend.services.recommendation_models import (
    AssessmentBatch,
    CandidateAssessment,
    CravingIntent,
)


FIXTURE = json.loads(
    (Path(__file__).resolve().parents[1] / "evaluation" / "p101_evidence.json").read_text(
        encoding="utf-8"
    )
)

CASES = {case["id"]: case for case in FIXTURE["cases"]}


def _classified_claims(assessment, item_ids, constraint_ids):
    stances = {
        (item_id, constraint_id): set()
        for item_id in item_ids
        for constraint_id in constraint_ids
    }
    for link in assessment.links:
        for constraint_id in link.constraint_ids:
            stances[link.evidence_id, constraint_id].add(link.stance)

    labels = {
        frozenset(): "unknown",
        frozenset({"supports"}): "supported",
        frozenset({"violates"}): "violated",
        frozenset({"supports", "violates"}): "conflicting",
    }
    return {
        item_id: {
            constraint_id: labels[frozenset(stances[item_id, constraint_id])]
            for constraint_id in constraint_ids
        }
        for item_id in item_ids
    }


def _displayed_items(result, candidate):
    recommendations = result["recommendations"]
    if recommendations == []:
        return []

    assert len(recommendations) == 1
    card = recommendations[0]
    assert card["place_id"] == candidate["place_id"]
    item_ids = {
        (item["kind"], item["label"], item["source_url"]): item["id"]
        for item in candidate["evidence"]
    }
    displayed_items = [
        item_ids[item["type"], item["label"], item["source_url"]] for item in card["evidence"]
    ]
    assert card["matching_dishes"] == [item["label"] for item in card["evidence"]]
    assert displayed_items
    return displayed_items


def _inputs(case):
    intent = CravingIntent.model_validate(
        {**FIXTURE["intents"][case["intent"]], "candidate_dishes": [], "search_queries": []}
    )
    place_id = case["id"]
    candidate = {
        "place_id": place_id,
        "name": "Fixture Kitchen",
        "rating": 4.5,
        "evidence": [
            {
                **item,
                "kind": "official_menu",
                "source_url": f"https://fixture.invalid/menu/{item['id']}",
                "quality": 1.0,
            }
            for item in case["items"]
        ],
    }
    return intent, candidate


def _assess(intent, candidate, monkeypatch, semantic_response=None):
    settings = SimpleNamespace(
        LLM_PROVIDER="openai",
        OPENAI_API_KEY="" if semantic_response is None else "offline-fixture",
        CHAT_RANKING_TIMEOUT_SECONDS=10,
    )
    monkeypatch.setattr(evidence_ranker, "get_settings", lambda: settings)
    parse = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(parsed=semantic_response))]
        )
    )
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(parse=parse)))
    monkeypatch.setattr(evidence_ranker, "AsyncOpenAI", lambda **_options: client)
    assessments = asyncio.run(evidence_ranker.assess_candidate_evidence(intent, [candidate]))
    if semantic_response is None:
        parse.assert_not_awaited()
    else:
        parse.assert_awaited_once()
        assert parse.call_args.kwargs["response_format"] is AssessmentBatch
    assert [assessment.place_id for assessment in assessments] == [candidate["place_id"]]
    return assessments


@pytest.mark.parametrize("path", ["lexical", "semantic"])
@pytest.mark.parametrize("case_id", CASES)
def test_dish_evidence_against_independent_claims(case_id, path, monkeypatch):
    assert FIXTURE["version"] == 1
    case = CASES[case_id]
    intent, candidate = _inputs(case)
    semantic_response = None
    if path == "semantic":
        semantic_response = AssessmentBatch.model_validate(
            {"candidates": [{"place_id": case_id, "links": case["assessment_links"]}]}
        )
    assessments = _assess(intent, candidate, monkeypatch, semantic_response)

    expected_claims = case["expected_claims"]
    constraint_ids = [constraint.id for constraint in intent.constraints]
    item_ids = [item["id"] for item in case["items"]]
    actual_claims = _classified_claims(assessments[0], item_ids, constraint_ids)
    # A conflict can be represented as a violation for gate purposes.
    accepted_claims = {
        item_id: {
            constraint_id: (
                "violated"
                if label == "conflicting" and actual_claims[item_id][constraint_id] == "violated"
                else label
            )
            for constraint_id, label in claims.items()
        }
        for item_id, claims in expected_claims.items()
    }
    assert actual_claims == accepted_claims
    assert case["expected_displayed_items"] == [
        item_id
        for item_id, claims in expected_claims.items()
        if all(claims[constraint_id] == "supported" for constraint_id in constraint_ids)
    ]

    result = evidence_ranker.rank_evidence_candidates(intent, [candidate], assessments)
    displayed_items = _displayed_items(result, candidate)
    assert displayed_items == case["expected_displayed_items"]
    if any(constraint.polarity == "exclude" for constraint in intent.constraints):
        assert "cross-contact" in result["reply"]

    if displayed_items:
        included_values = [
            constraint.value
            for constraint in intent.constraints
            if constraint.polarity == "include"
        ]
        assert result["recommendations"][0]["matched_preferences"] == included_values


@pytest.mark.parametrize("path", ["ranker", "semantic"])
@pytest.mark.parametrize(
    ("case_id", "claimed_ids"),
    [
        pytest.param("peanut_unknown", ["soup", "peanut"], id="claims-unknown-absence"),
        pytest.param("pork_present", ["soup"], id="omits-known-presence"),
        pytest.param("pork_conflicting", ["soup", "pork"], id="omits-conflicting-presence"),
    ],
)
def test_exclusion_gate_checks_published_item(case_id, claimed_ids, path, monkeypatch):
    case = CASES[case_id]
    intent, candidate = _inputs(case)
    assessment = CandidateAssessment.model_validate(
        {
            "place_id": case_id,
            "links": [
                {
                    "evidence_id": case["items"][0]["id"],
                    "constraint_ids": claimed_ids,
                    "stance": "supports",
                }
            ],
        }
    )
    assessments = (
        _assess(intent, candidate, monkeypatch, AssessmentBatch(candidates=[assessment]))
        if path == "semantic"
        else [assessment]
    )

    result = evidence_ranker.rank_evidence_candidates(intent, [candidate], assessments)

    assert result["recommendations"] == []
