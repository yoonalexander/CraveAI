"""Unit and pipeline tests for P1-03 session-scoped constraints."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from backend.routers.chat import ContextMessage, _contextual_query, _personalized_query
from backend.services import (
    craving_intent,
    evidence_ranker,
    menu_evidence,
    rag_pipeline,
    restaurant_retrieval,
)
from backend.services.dish_budget import (
    parse_dish_budget,
    parse_dish_channel,
    parse_dish_portions,
)
from backend.services.recommendation_models import CravingIntent, EvidenceItem, PublishedMenuPrice
from backend.services.session_constraints import (
    DistanceConstraint,
    SessionConstraints,
    distance_meters,
    extract_user_turns,
    filter_candidates_by_area,
    intersect_location_with_distance,
    parse_distance_constraint,
    resolve_session_constraints,
)


@pytest.mark.parametrize(
    "text",
    [
        "Something within 3 kilometres.",
        "Something within 3 kilometers.",
        "Something within 3 km.",
        "Less than 1500 metres away",
        "Under 500 m",
        "Up to 2 miles",
        "Within 4 blocks",
        "Under 100 ft",
        "At most 200 feet",
        "Within 50 yards",
        "Ready in under 15 min",
        "Wait less than 20 minutes",
        "Under 2 hrs",
        "Within 1 hour",
        "Under 30 sec",
        "Within 2 days",
        "Less than 3 weeks",
        "Table for up to 4 people",
        "Under 6 persons",
        "Up to 8 guests",
        "Under 21 years",
        "Up to 15%",
        "Under 12 inch pizza",
        "At most 6 pieces",
        "No more than 10 pcs",
        "3 km or less",
        "15 minutes max",
        "2 miles at most",
    ],
)
def test_non_currency_units_are_not_parsed_as_budget(text):
    assert parse_dish_budget(text) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Soup within CA$3.", (300, True, True)),
        ("Beef burger under $15", (1500, False, True)),
        ("Make that at most CA$27.", (2700, True, True)),
        ("Make that under CA$27.", (2700, False, True)),
        ("Ramen under US$10", (1000, False, False)),
        ("Something within 3 km and soup under $10", (1000, False, True)),
    ],
)
def test_currency_budgets_still_parse_accurately(text, expected):
    budget = parse_dish_budget(text)
    assert budget is not None
    assert (budget.cents, budget.inclusive, budget.supported_currency) == expected


def test_portion_and_channel_helpers():
    assert parse_dish_portions("twelve inch deep-fried veggie pizza") == (
        "12 inch",
        "deep fried",
        "vegetable",
    )
    assert parse_dish_channel("for takeout please") == "pickup"
    assert parse_dish_channel("make it delivery") == "delivery"
    assert parse_dish_channel("dine-in only") == "dine_in"
    assert parse_dish_channel("no preference") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("within 3 kilometres", DistanceConstraint(3000, True)),
        ("within 3 km", DistanceConstraint(3000, True)),
        ("under 2.5 km", DistanceConstraint(2500, False)),
        ("less than 1500 metres", DistanceConstraint(1500, False)),
        ("up to 500 m", DistanceConstraint(500, True)),
        ("at most 2 miles", DistanceConstraint(3219, True)),
        ("3 km or less", DistanceConstraint(3000, True)),
        ("3 km or under", DistanceConstraint(3000, False)),
        ("3 km max", DistanceConstraint(3000, True)),
        ("3 km radius", DistanceConstraint(3000, True)),
        ("within 0 km", None),
        ("within -2 km", None),
        ("soup under $15", None),
    ],
)
def test_parse_distance_constraint(text, expected):
    assert parse_distance_constraint(text) == expected


def test_extract_user_turns_ignores_assistant_summary_and_personalization():
    context = [
        ContextMessage(role="user", content="Large pizza under $20 for delivery", place_ids=["p1", "p2"]),
        ContextMessage(role="assistant", content="Try somewhere under $10 within 1 km.", place_ids=["p1"]),
        ContextMessage(role="user", content="Make it takeout"),
    ]
    contextual = _contextual_query(context, "Closer to me", summary="Previous user wanted tacos under $5.")
    personalized = _personalized_query(
        contextual,
        {"disliked_foods": ["under $1 within 500 m"]},
        ["saved-1"],
    )

    assert extract_user_turns(personalized, latest_query="Closer to me") == [
        "Large pizza under $20 for delivery",
        "Make it takeout",
        "Closer to me",
    ]
    assert extract_user_turns(personalized) == [
        "Large pizza under $20 for delivery",
        "Make it takeout",
        "Closer to me",
    ]
    assert extract_user_turns("Plain single request") == ["Plain single request"]


def test_resolve_session_constraints_lifecycle():
    # Carry-over and partial updates (portion and channel) without repeating amount
    state = resolve_session_constraints([
        "Large pizza under $20 for delivery",
        "Closer to me",
        "Actually takeout",
        "Make it medium",
    ])
    assert state.budget is not None
    assert state.budget.cents == 2000
    assert state.budget.inclusive is False
    assert state.budget.portion == ("medium",)
    assert state.budget.channel == "pickup"

    # Cap replacement preserves existing portion and channel when omitted
    replaced = resolve_session_constraints([
        "Large pizza under $20 for delivery",
        "Make that at most CA$27.",
    ])
    assert replaced.budget is not None
    assert (replaced.budget.cents, replaced.budget.inclusive) == (2700, True)
    assert replaced.budget.portion == ("large",)
    assert replaced.budget.channel == "delivery"

    # Channel clear
    channel_cleared = resolve_session_constraints([
        "Pizza under $20 for delivery",
        "dine in or takeout",
    ])
    assert channel_cleared.budget is not None
    assert channel_cleared.budget.cents == 2000
    assert channel_cleared.budget.channel is None

    # Budget and distance clears
    budget_cleared = resolve_session_constraints([
        "Soup under $15 within 2 km",
        "No price limit",
    ])
    assert budget_cleared.budget is None
    assert budget_cleared.distance == DistanceConstraint(2000, True)

    dist_cleared = resolve_session_constraints([
        "Soup under $15 within 2 km",
        "Any distance",
    ])
    assert dist_cleared.budget is not None
    assert dist_cleared.distance is None

    # Full reset clears prior constraints before applying new ones in the same turn
    reset = resolve_session_constraints([
        "Large pizza under $20 within 1 km",
        "Start over. Beef burger under $30.",
    ])
    assert reset.distance is None
    assert reset.budget is not None
    assert (reset.budget.cents, reset.budget.inclusive, reset.budget.portion) == (3000, False, ())

    # Nothing set
    assert resolve_session_constraints([]) == SessionConstraints()


def test_intersect_location_and_filter_candidates_by_area():
    location = {
        "lat": 43.65,
        "lng": -79.38,
        "radius": 5000,
        "bounds": {"south": 43.60, "north": 43.70, "west": -79.45, "east": -79.30},
    }
    distance = DistanceConstraint(meters=2000, inclusive=True)
    effective = intersect_location_with_distance(location, distance)

    assert location["radius"] == 5000  # caller dict not mutated
    assert effective["radius"] == 2000
    assert effective["bounds"]["north"] < location["bounds"]["north"]
    assert effective["bounds"]["south"] > location["bounds"]["south"]

    # Non-overlapping bounds leaves caller bounds intact (final filter rejects outside)
    far_location = {
        "lat": 43.65,
        "lng": -79.38,
        "radius": 5000,
        "bounds": {"south": 44.0, "north": 44.1, "west": -79.45, "east": -79.30},
    }
    assert intersect_location_with_distance(far_location, distance)["bounds"] == far_location["bounds"]

    near = {"place_id": "near", "lat": 43.66, "lng": -79.38}  # ~1112 m
    far = {"place_id": "far", "lat": 43.685, "lng": -79.38}  # ~3892 m
    no_coords = {"place_id": "no-coords"}

    assert distance_meters(43.65, -79.38, 43.66, -79.38) == pytest.approx(1111.95)
    assert [c["place_id"] for c in filter_candidates_by_area([near, far, no_coords], location, distance)] == ["near"]
    assert [c["place_id"] for c in filter_candidates_by_area([near, far], location, None)] == ["near", "far"]

    # Exact inclusive vs strict boundary without floating-point drift (1.0 deg lat == 111_195 m)
    exact_center = {"lat": 44.0, "lng": -79.38}
    exact_boundary = {"place_id": "boundary", "lat": 45.0, "lng": -79.38}
    assert filter_candidates_by_area([exact_boundary], exact_center, DistanceConstraint(111_195, True)) == [exact_boundary]
    assert filter_candidates_by_area([exact_boundary], exact_center, DistanceConstraint(111_195, False)) == []

    # Typed radius larger than map radius (no bounds) still enforces map radius
    small_map = {"lat": 43.65, "lng": -79.38, "radius": 2000}
    wider_typed = DistanceConstraint(meters=5000, inclusive=True)
    assert intersect_location_with_distance(small_map, wider_typed)["radius"] == 2000
    assert [c["place_id"] for c in filter_candidates_by_area([near, far], small_map, wider_typed)] == ["near"]


def test_session_constraints_feature_flag_rollback(monkeypatch):
    captured_budgets = []
    context = [ContextMessage(role="user", content="Beef burger under $15")]
    contextual = _contextual_query(context, "Closer to me")

    async def mock_completion(*, messages, response_format, **_options):
        assert response_format is CravingIntent
        intent = CravingIntent(
            summary="beef burger",
            constraints=[{
                "id": "c1", "dimension": "dish_type", "value": "beef burger",
                "polarity": "include", "strength": "strong",
            }],
            search_queries=[{"text": "beef burger", "constraint_ids": ["c1"]}],
            candidate_dishes=[],
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=intent))])

    async def mock_places(request):
        return httpx.Response(200, json={"places": [{
            "id": "fixture-burger",
            "displayName": {"text": "Fixture Burger"},
            "location": {"latitude": 43.655, "longitude": -79.38},
            "rating": 4.5,
            "websiteUri": "https://burger.example/menu",
            "businessStatus": "OPERATIONAL",
        }]})

    async def mock_menu(_client, url):
        item = json.dumps({"@type": "MenuItem", "name": "Beef Burger"})
        return url, f'<script type="application/ld+json">{item}</script>'

    async def frozen_catalog(_intent, _lat, _lng, _radius, _bounds, budget):
        captured_budgets.append(budget)
        return [{
            "place_id": "fixture-burger",
            "name": "Fixture Burger",
            "lat": 43.655,
            "lng": -79.38,
            "evidence": [EvidenceItem(
                id="pending", kind="official_menu", quality=1, label="Beef Burger",
                source_url="https://burger.example/menu", price_channel="published_menu",
                prices=[PublishedMenuPrice(amount_cents=2700, currency="CAD")],
            ).model_dump()],
        }]

    original_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: original_client(
        transport=httpx.MockTransport(mock_places), **options,
    ))
    monkeypatch.setattr(craving_intent, "AsyncOpenAI", lambda **_o: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(parse=mock_completion))
    ))
    monkeypatch.setattr(craving_intent, "get_settings", lambda: SimpleNamespace(
        OPENAI_API_KEY="offline-fixture", CHAT_RANKING_TIMEOUT_SECONDS=5,
    ))
    monkeypatch.setattr(restaurant_retrieval, "get_settings", lambda: SimpleNamespace(GOOGLE_API_KEY="offline-fixture"))
    monkeypatch.setattr(evidence_ranker, "get_settings", lambda: SimpleNamespace(OPENAI_API_KEY=""))
    monkeypatch.setattr(menu_evidence, "_safe_fetch_html", mock_menu)
    monkeypatch.setattr(rag_pipeline, "find_chat_catalog_candidates", frozen_catalog)
    monkeypatch.setattr(rag_pipeline, "get_settings", lambda: SimpleNamespace(
        CHAT_CATALOG_PILOT_ENABLED=True,
        SESSION_CONSTRAINTS_ENABLED=False,
    ))

    result = asyncio.run(rag_pipeline.generate_recommendations(
        contextual,
        {"lat": 43.65, "lng": -79.38, "radius": 5000},
        latest_query="Closer to me",
    ))

    assert captured_budgets == [None]
    assert [item["place_id"] for item in result["recommendations"]] == ["fixture-burger"]
