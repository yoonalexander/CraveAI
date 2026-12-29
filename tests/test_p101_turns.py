"""Offline recommendation replays for typed distance and session budgets."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from backend.routers.chat import ContextMessage, _contextual_query
from backend.services import craving_intent, evidence_ranker, menu_evidence, rag_pipeline, restaurant_retrieval
from backend.services.recommendation_models import CravingIntent, EvidenceItem, PublishedMenuPrice


FIXTURE = json.loads(
    (Path(__file__).resolve().parents[1] / "evaluation" / "p101_turns.json").read_text(encoding="utf-8")
)
BRANCHES = FIXTURE["branches"]


class PhaseZeroMismatch(AssertionError):
    """Only the recorded failure signature is eligible for an expected failure."""


CASES = [
    pytest.param(
        case,
        id=case["id"],
        marks=pytest.mark.xfail(strict=True, raises=PhaseZeroMismatch, reason=case["id"])
        if "phase_0" in case else (),
    )
    for case in FIXTURE["cases"]
]


def _provider_result(branch_id):
    branch = BRANCHES[branch_id]
    return {
        "id": branch_id,
        "displayName": {"text": branch["name"]},
        "location": {"latitude": branch["lat"], "longitude": branch["lng"]},
        "rating": 4.5,
        "websiteUri": branch["source_url"],
        "businessStatus": "OPERATIONAL",
    }


def _catalog_result(branch_id):
    branch = BRANCHES[branch_id]
    return {
        "place_id": branch_id,
        "name": branch["name"],
        "lat": branch["lat"],
        "lng": branch["lng"],
        "evidence": [EvidenceItem(
            id="pending", kind="official_menu", quality=1, label=branch["dish"],
            source_url=branch["source_url"], price_channel="published_menu",
            prices=[PublishedMenuPrice(amount_cents=branch["price_cents"], currency=branch["currency"])],
        ).model_dump()],
    }


@pytest.mark.parametrize("case", CASES)
def test_recommendation_turn_constraints(monkeypatch, case):
    assert FIXTURE["version"] == 1
    if "required_radius_metres" in case:
        # Validate the labels independently of the observed recommendations.
        # All fixture branches lie on the same meridian as the search center.
        center = FIXTURE["location"]
        in_range = []
        for branch_id in case["provider_branches"]:
            branch = BRANCHES[branch_id]
            assert branch["lng"] == center["lng"]
            distance = abs(branch["lat"] - center["lat"]) * 111_195
            assert distance <= center["radius"]
            if distance <= case["required_radius_metres"]:
                in_range.append(branch_id)
        assert case["expected"]["branches"] == in_range

    menu_fetches = []
    requests = []
    model_inputs = []
    budgets = []
    stages = []
    context = [ContextMessage(role="user", content=line) for line in case["history"]]
    contextual_query = _contextual_query(context, case["latest"])

    async def mock_completion(*, messages, response_format, **_options):
        model_inputs.append(messages[-1]["content"])
        assert response_format is CravingIntent
        # The captured interpretation keeps the requested dish. The model omits
        # the cap, so price verification depends on the deterministic pipeline.
        intent = CravingIntent(
            summary=case["model_dish"],
            constraints=[{
                "id": "c1", "dimension": "dish_type", "value": case["model_dish"],
                "polarity": "include", "strength": "strong",
            }],
            search_queries=[{"text": case["model_dish"], "constraint_ids": ["c1"]}],
            candidate_dishes=[],
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=intent))])

    def mock_openai(**_options):
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(parse=mock_completion)))

    async def mock_places(request):
        requests.append((request.method, str(request.url)))
        assert request.method == "POST"
        assert str(request.url) == restaurant_retrieval.PLACES_TEXT_SEARCH_URL
        return httpx.Response(200, json={"places": [_provider_result(branch_id) for branch_id in case["provider_branches"]]})

    async def mock_menu(_client, url):
        branch_id = next(branch_id for branch_id, branch in BRANCHES.items() if branch["source_url"] == url)
        menu_fetches.append(branch_id)
        item = json.dumps({"@type": "MenuItem", "name": BRANCHES[branch_id]["dish"]})
        return url, f'<script type="application/ld+json">{item}</script>'

    async def frozen_catalog(_intent, _lat, _lng, _radius, _bounds, budget):
        budgets.append([budget.cents, budget.inclusive] if budget else None)
        # Return reviewed rows even when over budget, so the ranker's independent
        # final price gate must reject them rather than relying on retrieval.
        return [_catalog_result(branch_id) for branch_id in case.get("catalog_branches", [])]

    async def record_stage(stage, _message):
        stages.append(stage)

    original_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: original_client(
        transport=httpx.MockTransport(mock_places), **options,
    ))
    monkeypatch.setattr(craving_intent, "AsyncOpenAI", mock_openai)
    monkeypatch.setattr(craving_intent, "get_settings", lambda: SimpleNamespace(
        OPENAI_API_KEY="offline-fixture", CHAT_RANKING_TIMEOUT_SECONDS=5,
    ))
    monkeypatch.setattr(restaurant_retrieval, "get_settings", lambda: SimpleNamespace(GOOGLE_API_KEY="offline-fixture"))
    monkeypatch.setattr(evidence_ranker, "get_settings", lambda: SimpleNamespace(OPENAI_API_KEY=""))
    monkeypatch.setattr(menu_evidence, "_safe_fetch_html", mock_menu)
    monkeypatch.setattr(rag_pipeline, "get_settings", lambda: SimpleNamespace(CHAT_CATALOG_PILOT_ENABLED=True))
    monkeypatch.setattr(rag_pipeline, "find_chat_catalog_candidates", frozen_catalog)

    result = asyncio.run(rag_pipeline.generate_recommendations(
        contextual_query, FIXTURE["location"], latest_query=case["latest"], on_stage=record_stage,
    ))

    assert model_inputs == [contextual_query]
    for previous_turn in case["history"]:
        assert f"USER: {previous_turn}\n" in model_inputs[0]
    assert model_inputs[0].endswith(case["latest"])
    assert requests and all(request == ("POST", restaurant_retrieval.PLACES_TEXT_SEARCH_URL) for request in requests)
    assert result["places_requests"] == len(requests)
    assert result["catalog_candidates"] == len(case.get("catalog_branches", []))
    assert stages == ["understanding", "retrieval", "evidence", "assessment", "ranking"]
    assert "the evidence search failed" not in result["reply"] and "the search timed out" not in result["reply"]
    assert [(item["dimension"], item["value"]) for item in result["intent"]["constraints"]
            if item["dimension"] != "price"] == [("dish_type", case["model_dish"])]
    budget, = budgets

    for recommendation in result["recommendations"]:
        branch = BRANCHES[recommendation["place_id"]]
        assert recommendation["matching_dishes"] == [branch["dish"]]
        assert (recommendation["lat"], recommendation["lng"]) == (branch["lat"], branch["lng"])
        assert {item["source_url"] for item in recommendation["evidence"] if item["type"] == "official_menu"} == {
            branch["source_url"],
        }
        if budget:
            assert f"CA${branch['price_cents'] / 100:.2f}" in recommendation["reason"]

    observed = {
        "budget": budget,
        "branches": [item["place_id"] for item in result["recommendations"]],
        "menu_fetches": sorted(menu_fetches),
    }
    expected = case["expected"]
    actual = {key: observed[key] for key in expected}
    if actual != expected and observed == case.get("phase_0"):
        raise PhaseZeroMismatch(f"{case['id']} reproduced {observed}")

    assert actual == expected
