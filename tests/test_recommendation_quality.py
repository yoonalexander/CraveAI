from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.services import evidence_ranker, rag_pipeline
from backend.services.craving_intent import fallback_intent, normalize_intent
from backend.services.evidence_ranker import rank_evidence_candidates, score_candidate
from backend.services.menu_evidence import (
    _parse_html,
    _select_relevant_blocks,
    _validate_public_url,
)
from backend.services.recommendation_models import (
    AssessmentBatch,
    CandidateAssessment,
    CravingIntent,
    EvidenceLink,
    SearchQuerySpec,
)
from backend.services import restaurant_retrieval
from backend.services.restaurant_retrieval import _merge_query_results
from backend.services.venue_constraints import candidate_matches_venue_constraints


def spicy_soup_intent(*, spicy_strength: str = "strong") -> CravingIntent:
    return CravingIntent.model_validate(
        {
            "summary": "Spicy soup",
            "constraints": [
                {
                    "id": "c1",
                    "dimension": "taste",
                    "value": "spicy",
                    "polarity": "include",
                    "strength": spicy_strength,
                },
                {
                    "id": "c2",
                    "dimension": "dish_type",
                    "value": "soup",
                    "polarity": "include",
                    "strength": "preferred",
                },
            ],
            "candidate_dishes": ["hot and sour soup", "spicy ramen", "tom yum"],
            "search_queries": [
                {"text": "spicy soup", "constraint_ids": ["c1", "c2"]}
            ],
        }
    )


def test_retrieval_never_returns_candidates_outside_confirmed_bounds(monkeypatch):
    intent = spicy_soup_intent()

    async def fake_fallback(_intent, _location, _places_count=None):
        return {
            "inside": {
                "place_id": "inside",
                "name": "Inside Soup",
                "lat": 43.7,
                "lng": -79.4,
                "rating": 4.5,
                "retrieval_score": 0.4,
                "evidence": [],
            },
            "outside": {
                "place_id": "outside",
                "name": "Outside Soup",
                "lat": 43.8,
                "lng": -79.4,
                "rating": 4.9,
                "retrieval_score": 0.9,
                "evidence": [],
            },
        }

    monkeypatch.setattr(
        restaurant_retrieval,
        "get_settings",
        lambda: SimpleNamespace(GOOGLE_API_KEY=""),
    )
    monkeypatch.setattr(restaurant_retrieval, "_legacy_provider_fallback", fake_fallback)

    results = asyncio.run(
        restaurant_retrieval.retrieve_candidate_restaurants(
            intent,
            {
                "lat": 43.7,
                "lng": -79.4,
                "radius": 7500,
                "bounds": {
                    "north": 43.75,
                    "south": 43.65,
                    "east": -79.34,
                    "west": -79.46,
                },
            },
        )
    )

    assert [item["place_id"] for item in results] == ["inside"]


def test_retrieval_builds_provider_evidence_for_successful_query(monkeypatch):
    intent = spicy_soup_intent()
    intent.search_queries = [
        SearchQuerySpec(text="spicy food", constraint_ids=["c1"]),
        SearchQuerySpec(text="soup", constraint_ids=["c2"]),
    ]
    searched_queries = []

    async def fake_search(_client, query, **_kwargs):
        searched_queries.append(query)
        return [{
            "id": "live-place",
            "displayName": {"text": "Spicy Soup Kitchen"},
            "location": {"latitude": 43.7, "longitude": -79.4},
            "businessStatus": "OPERATIONAL",
            "rating": 4.5,
            "googleMapsUri": "https://maps.google.com/?cid=example",
        }]

    async def unexpected_fallback(*_args):
        raise AssertionError("Successful Text Search must not use the legacy fallback")

    monkeypatch.setattr(
        restaurant_retrieval, "get_settings",
        lambda: SimpleNamespace(GOOGLE_API_KEY="test-google"),
    )
    monkeypatch.setattr(restaurant_retrieval, "_search_text", fake_search)
    monkeypatch.setattr(restaurant_retrieval, "_legacy_provider_fallback", unexpected_fallback)

    results = asyncio.run(restaurant_retrieval.retrieve_candidate_restaurants(
        intent, {"lat": 43.7, "lng": -79.4, "radius": 5000},
    ))

    assert searched_queries == ["spicy food", "soup"]
    assert [item["place_id"] for item in results] == ["live-place"]
    provider_evidence = results[0]["evidence"]
    assert [item["label"] for item in provider_evidence] == ["spicy food", "soup"]
    assert [item["declared_constraint_ids"] for item in provider_evidence] == [["c1"], ["c2"]]
    assert all(item["kind"] == "provider_query" for item in provider_evidence)
    assert all(item["retrieval_rank"] == 1 for item in provider_evidence)
    assert [item["id"] for item in provider_evidence] == ["live-place:e1", "live-place:e2"]


def evidence(
    evidence_id: str,
    label: str,
    *,
    detail: str = "",
    kind: str = "official_menu",
    quality: float = 1.0,
    declared: list[str] | None = None,
    rank: int | None = None,
) -> dict:
    return {
        "id": evidence_id,
        "kind": kind,
        "label": label,
        "detail": detail,
        "source_url": "https://example.com/menu" if kind.startswith("official") else None,
        "quality": quality,
        "declared_constraint_ids": declared or [],
        "retrieval_rank": rank,
    }


def candidate(place_id: str, name: str, evidence_items: list[dict], rating: float = 4.5) -> dict:
    return {
        "place_id": place_id,
        "name": name,
        "rating": rating,
        "address": "123 Test Street",
        "lat": 43.5,
        "lng": -79.7,
        "evidence": evidence_items,
    }


def assessment(place_id: str, *links: tuple[str, list[str], str]) -> CandidateAssessment:
    return CandidateAssessment(
        place_id=place_id,
        links=[
            EvidenceLink(evidence_id=item[0], constraint_ids=item[1], stance=item[2])
            for item in links
        ],
    )


def test_normalize_intent_preserves_maybe_as_preference_and_drops_inferred_trait():
    raw = CravingIntent.model_validate(
        {
            "summary": "Spicy soup",
            "constraints": [
                {
                    "id": "spice",
                    "dimension": "taste",
                    "value": "spicy",
                    "polarity": "include",
                    "strength": "required",
                },
                {
                    "id": "soup",
                    "dimension": "dish_type",
                    "value": "soup",
                    "polarity": "include",
                    "strength": "required",
                },
                {
                    "id": "invented",
                    "dimension": "texture",
                    "value": "brothy",
                    "polarity": "include",
                    "strength": "preferred",
                },
            ],
            "candidate_dishes": ["hot and sour soup"],
            "search_queries": [
                {"text": "spicy soup", "constraint_ids": ["spice", "soup"]}
            ],
        }
    )

    normalized = normalize_intent(
        raw,
        "im craving something spicy, maybe like a soup",
    )

    assert [(item.value, item.strength) for item in normalized.constraints] == [
        ("spicy", "strong"),
        ("soup", "preferred"),
    ]
    assert normalized.search_queries[0].constraint_ids == ["c1", "c2"]


def test_fallback_intent_distinguishes_hard_soft_and_excluded_constraints():
    intent = fallback_intent("I need soup, preferably spicy, but no pork")
    by_value = {item.value: item for item in intent.constraints}

    assert by_value["soup"].strength == "required"
    assert by_value["spicy"].strength == "preferred"
    assert by_value["pork"].polarity == "exclude"


def test_fallback_intent_treats_pub_as_a_strong_venue_constraint():
    intent = fallback_intent("I want some nice pub food")

    assert [
        (item.dimension, item.value, item.strength) for item in intent.constraints
    ] == [("venue", "pub", "strong")]


def test_normalize_intent_repairs_pub_food_to_a_venue_constraint():
    raw = CravingIntent.model_validate(
        {
            "summary": "Pub food",
            "constraints": [
                {
                    "id": "pub-food",
                    "dimension": "meal",
                    "value": "pub food",
                    "polarity": "include",
                    "strength": "strong",
                }
            ],
            "candidate_dishes": [],
            "search_queries": [
                {"text": "pub food", "constraint_ids": ["pub-food"]}
            ],
        }
    )

    normalized = normalize_intent(raw, "I want some nice pub food")

    assert normalized.constraints[0].dimension == "venue"
    assert normalized.constraints[0].value == "pub"
    assert normalized.search_queries[0].constraint_ids == ["c1"]


def test_pub_constraint_rejects_non_pubs_and_accepts_explicit_pub_metadata():
    intent = fallback_intent("I want some nice pub food")

    assert not candidate_matches_venue_constraints(
        intent,
        {"name": "Axia Restaurant", "tags": ["Chinese Restaurant"]},
    )
    assert not candidate_matches_venue_constraints(
        intent,
        {"name": "WingsUp! Mississauga", "tags": ["Chicken Restaurant"]},
    )
    assert candidate_matches_venue_constraints(
        intent,
        {"name": "Cuchulainn's Irish Pub", "tags": ["Bar"]},
    )


def test_final_scorer_rejects_non_pub_returned_by_pub_text_search():
    intent = fallback_intent("I want some nice pub food")
    place = candidate(
        "axia",
        "Axia Restaurant",
        [
            evidence(
                "axia:e1",
                "pub",
                kind="provider_query",
                quality=0.55,
                declared=["c1"],
                rank=1,
            )
        ],
    )
    place["tags"] = ["Chinese Restaurant"]

    assert score_candidate(intent, place, assessment("axia")) is None


def test_menu_parser_extracts_structured_menu_items_without_inventing_text():
    page = _parse_html(
        """
        <html><body><script type="application/ld+json">
        [
          {"@type":"Product","name":"Digital Gift Card"},
          {"@type":"Menu","hasMenuItem":[
            {"@type":"MenuItem","name":"Hot & Sour Soup","description":"Spicy broth"},
            {"@type":"Product","name":"French Onion Soup","description":"Cheesy toast"}
          ]}
        ]
        </script></body></html>
        """
    )

    assert page.menu_items == [
        ("Hot & Sour Soup", "Spicy broth"),
        ("French Onion Soup", "Cheesy toast"),
    ]


def test_menu_parser_does_not_assign_a_price_to_a_different_same_named_record():
    page = _parse_html("""
        <script type="application/ld+json">
          {"@type":"MenuItem","name":"Soup","description":"Lunch cup"}
        </script>
        <div data-hook="item.root">
          <span data-hook="item.name">Soup</span>
          <span data-hook="item.description">Dinner bowl</span>
          <span data-hook="item.price">$15</span>
        </div>
        <div data-hook="item.root">
          <span data-hook="item.name">Rice Bowl</span>
          <span data-hook="item.description">Lunch special</span>
        </div>
        <div data-hook="item.root">
          <span data-hook="item.name">Rice Bowl</span>
          <span data-hook="item.description">Dinner special</span>
          <span data-hook="item.price">$17</span>
        </div>
    """)

    assert page.menu_items == [("Soup", "Lunch cup"), ("Rice Bowl", "Lunch special")]
    assert page.menu_prices == {}


def test_menu_parser_keeps_visible_names_and_evidence_inside_their_dish_cards():
    page = _parse_html("""
        <div data-framer-name="text">
          <div data-framer-name="Title"><h3>Beef Noodles</h3></div>
          <div data-framer-name="description"><h3>S 15, M 20</h3><p>Broccoli and garlic</p><p>Garlic</p></div>
          <div data-framer-name="Choice of meat"><h3>Choice of Meat</h3><p>Beef /</p><p>Pork</p></div>
          <div data-framer-name="Choice of meat"><h3>Choice of Noodles:</h3><p>Rice noodles /</p><p>Wonton noodles</p></div>
          <div data-framer-name="Note"><p>Spicy</p></div>
        </div>
        <div data-framer-name="text">
          <div data-framer-name="Title"><h3>Clear Pork Soup</h3></div>
          <div data-framer-name="description"><p>Clear broth</p></div>
          <h3 aria-hidden="true">S 1, M 2</h3>
          <div data-framer-name="Note" aria-hidden="true"><p>Spicy</p></div>
        </div>
        <article class="wrapper-menu-item">
          <div class="menu-desc">
            <h4><span class="menu-item__title-main">Chicken Noodles<em class="menu-item__title-alt">Alternate title</em></span></h4>
            <p>Egg and bean sprouts</p>
          </div>
          <span class="menu-item__price">17.65</span>
        </article>
        <div data-hook="item.root">
          <span data-hook="item.name">Matcha Pancake</span>
          <span data-hook="item.description">Matcha cream</span>
          <span data-hook="item.price">CA$19.50</span>
        </div>
        <div data-testid="mesh-container-content">
          <h6 class="wixui-rich-text__text">Paper Dosa . . . $12.25</h6>
          <p class="wixui-rich-text__text">Thin crisp dosa</p>
        </div>
        <p>Separate paragraph with potato filling</p>
        <nav><h6 class="wixui-rich-text__text">Gift voucher . . . $25.00</h6></nav>
    """)

    assert page.menu_items == [
        ("Beef Noodles", "Broccoli and garlic · Choice of Meat: Beef / Pork · Choice of Noodles: Rice noodles / Wonton noodles · Spicy"),
        ("Clear Pork Soup", "Clear broth"),
        ("Chicken Noodles", "Egg and bean sprouts"),
        ("Matcha Pancake", "Matcha cream"),
        ("Paper Dosa", "Thin crisp dosa"),
    ]
    assert {
        name: [(price.amount_cents, price.option, price.currency) for price in prices]
        for name, prices in page.menu_prices.items()
    } == {
        "beef noodles": [(1500, "Small", None), (2000, "Medium", None)],
        "chicken noodles": [(1765, None, None)],
        "matcha pancake": [(1950, None, "CAD")],
        "paper dosa": [(1225, None, None)],
    }


def test_visible_menu_evidence_does_not_fuse_adjacent_dishes():
    selected = _select_relevant_blocks(
        [
            ("Hot & Spicy Garlic Ribs", "https://example.com/menu"),
            ("Hunan Beef Soup", "https://example.com/menu"),
        ],
        spicy_soup_intent(),
    )

    assert {item[0] for item in selected} == {
        "Hot & Spicy Garlic Ribs",
        "Hunan Beef Soup",
    }
    assert all(" | " not in item[0] for item in selected)


def test_menu_fetch_guard_rejects_local_and_private_networks():
    for url in ("http://localhost/menu", "http://127.0.0.1/menu", "http://[::1]/menu"):
        try:
            asyncio.run(_validate_public_url(url))
        except ValueError:
            continue
        raise AssertionError(f"Expected {url} to be rejected")


def test_query_results_are_deduplicated_and_keep_each_query_as_evidence():
    first = candidate(
        "same",
        "Same Place",
        [evidence("pending", "spicy soup", kind="provider_query", quality=0.55, declared=["c1", "c2"], rank=1)],
    )
    first["retrieval_score"] = 1.0
    second = candidate(
        "same",
        "Same Place",
        [evidence("pending", "hot and sour soup", kind="provider_query", quality=0.55, declared=["c1", "c2"], rank=2)],
    )
    second["retrieval_score"] = 0.8

    merged = _merge_query_results([[first], [second]])

    assert list(merged) == ["same"]
    assert merged["same"]["retrieval_score"] == 1.8
    assert [item["label"] for item in merged["same"]["evidence"]] == [
        "spicy soup",
        "hot and sour soup",
    ]


def test_spicy_soup_requires_same_dish_overlap_and_filters_partial_matches():
    intent = spicy_soup_intent()
    places = [
        candidate(
            "axia",
            "Axia",
            [evidence("axia:e1", "Tom Yum Noodle Soup", detail="Tangy and spicy broth")],
            4.2,
        ),
        candidate(
            "franklin",
            "Franklin House",
            [
                evidence("franklin:e1", "French Onion Soup"),
                evidence("franklin:e2", "Spicy Buffalo Wings"),
            ],
            4.8,
        ),
        candidate(
            "brasas",
            "Brasas",
            [evidence("brasas:e1", "Spicy Piri-Piri Chicken")],
            4.9,
        ),
    ]
    assessments = [
        assessment("axia", ("axia:e1", ["c1", "c2"], "supports")),
        assessment(
            "franklin",
            ("franklin:e1", ["c2"], "supports"),
            ("franklin:e2", ["c1"], "supports"),
        ),
        assessment("brasas", ("brasas:e1", ["c1"], "supports")),
    ]

    result = rank_evidence_candidates(intent, places, assessments)

    assert [item["place_id"] for item in result["recommendations"]] == ["axia"]
    assert result["recommendations"][0]["matching_dishes"] == ["Tom Yum Noodle Soup"]
    assert "Tom Yum Noodle Soup" in result["recommendations"][0]["reason"]
    assert "French Onion" not in result["recommendations"][0]["reason"]


def test_combo_components_do_not_count_as_one_coherent_matching_dish():
    intent = spicy_soup_intent()
    place = candidate(
        "combo",
        "Combo Restaurant",
        [
            evidence(
                "combo:e1",
                "Roll Bento Box",
                detail="Spicy salmon roll, salad, and plain miso soup.",
            )
        ],
    )
    links = assessment("combo", ("combo:e1", ["c1", "c2"], "supports"))

    assert score_candidate(intent, place, links) is None


def test_explicit_required_constraint_rejects_provider_query_without_menu_proof():
    intent = spicy_soup_intent(spicy_strength="required")
    place = candidate(
        "provider-only",
        "Provider Only",
        [
            evidence(
                "provider-only:e1",
                "spicy soup",
                kind="provider_query",
                quality=0.55,
                declared=["c1", "c2"],
                rank=1,
            )
        ],
    )

    assert score_candidate(intent, place, assessment("provider-only")) is None


def test_provider_only_match_is_labeled_unverified_instead_of_hallucinating_dish():
    intent = spicy_soup_intent()
    place = candidate(
        "provider",
        "Provider Match",
        [
            evidence(
                "provider:e1",
                "spicy soup",
                kind="provider_query",
                quality=0.55,
                declared=["c1", "c2"],
                rank=1,
            )
        ],
        4.8,
    )

    result = score_candidate(intent, place, assessment("provider"))

    assert result is not None
    assert result["confidence"] == "medium"
    assert result["matching_dishes"] == []
    assert "Menu not verified" in result["reason"]


def test_named_official_site_menu_evidence_is_exposed_as_a_matching_dish():
    intent = spicy_soup_intent()
    place = candidate(
        "site-menu",
        "Site Menu",
        [
            evidence(
                "site-menu:e1",
                "Szechuan Mala Spicy Rice Noodle Soup",
                kind="official_website",
                quality=0.8,
            )
        ],
    )
    links = assessment("site-menu", ("site-menu:e1", ["c1", "c2"], "supports"))

    result = score_candidate(intent, place, links)

    assert result is not None
    assert result["matching_dishes"] == ["Szechuan Mala Spicy Rice Noodle Soup"]
    assert result["confidence"] == "medium"


def test_hard_exclusion_removes_violating_dish_but_can_keep_safe_dish():
    intent = CravingIntent.model_validate(
        {
            "summary": "Korean, not fried",
            "constraints": [
                {"id": "c1", "dimension": "cuisine", "value": "Korean", "polarity": "include", "strength": "strong"},
                {"id": "c2", "dimension": "texture", "value": "fried", "polarity": "exclude", "strength": "required"},
            ],
            "candidate_dishes": ["bibimbap", "jjigae"],
            "search_queries": [{"text": "Korean non-fried dishes", "constraint_ids": ["c1"]}],
        }
    )
    place = candidate(
        "korean",
        "Korean Kitchen",
        [
            evidence("korean:e1", "Korean Fried Chicken"),
            evidence("korean:e2", "Dolsot Bibimbap"),
        ],
    )
    links = assessment(
        "korean",
        ("korean:e1", ["c1"], "supports"),
        ("korean:e1", ["c2"], "violates"),
        ("korean:e2", ["c1"], "supports"),
    )

    result = score_candidate(intent, place, links)

    assert result is not None
    assert result["matching_dishes"][0] == "Dolsot Bibimbap"


def test_unknown_evidence_ids_cannot_appear_in_grounded_reason():
    intent = spicy_soup_intent()
    place = candidate(
        "known",
        "Known",
        [evidence("known:e1", "Hot & Sour Soup", detail="Spicy")],
    )
    links = assessment(
        "known",
        ("invented:e9", ["c1", "c2"], "supports"),
    )

    assert score_candidate(intent, place, links) is None


def test_pipeline_timeout_returns_no_ungrounded_rating_fallback(monkeypatch):
    async def slow_intent(_query):
        await asyncio.sleep(0.05)
        return spicy_soup_intent()

    monkeypatch.setattr(rag_pipeline, "extract_craving_intent", slow_intent)
    monkeypatch.setattr(rag_pipeline, "PIPELINE_TIMEOUT_SECONDS", 0.005)

    result = asyncio.run(
        rag_pipeline.generate_recommendations(
            "spicy soup",
            {"lat": 43.5, "lng": -79.7},
        )
    )

    assert result["recommendations"] == []
    assert "verify" in result["reply"].lower()


def malformed_evidence() -> list:
    return [
        {"id": "bad:missing", "label": "Spicy noodles"},
        evidence("bad:kind", "Spicy noodles", kind="unknown"),
        evidence("bad:quality", "Spicy noodles", quality=2.0),
        evidence("bad:rank", "Spicy noodles", rank=0),
        None,
        "Spicy noodles",
    ]


def test_semantic_rejection_is_not_overridden_by_literal_flavor(monkeypatch):
    intent = fallback_intent("I want something spicy")
    places = [candidate("sauce", "Sauce Spot", [evidence("sauce:e1", "Spicy Garlic")])]

    async def fake_parse(**_kwargs):
        batch = AssessmentBatch(candidates=[assessment("sauce")])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=batch))])

    monkeypatch.setattr(evidence_ranker, "get_settings", lambda: SimpleNamespace(
        OPENAI_API_KEY="test-openai", CHAT_RANKING_TIMEOUT_SECONDS=10, MODEL_NAME="test-model",
    ))
    monkeypatch.setattr(evidence_ranker, "AsyncOpenAI", lambda **_kwargs: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(parse=fake_parse)),
    ))
    results = asyncio.run(evidence_ranker.assess_candidate_evidence(intent, places))
    assert results[0].links == []
    assert rank_evidence_candidates(intent, places, results)["recommendations"] == []


def test_menu_breadth_rewards_distinct_matches_and_caps_the_boost():
    intent = fallback_intent("I want something spicy")

    def score(labels):
        items = [evidence(f"dish:{index}", label) for index, label in enumerate(labels)]
        place = candidate("menu", "Menu Spot", items, rating=3.0)
        links = assessment("menu", *((item["id"], ["c1"], "supports") for item in items))
        return score_candidate(intent, place, links)

    single = score(["Spicy noodles"])
    duplicate = score(["Spicy noodles", " SPICY noodles "])
    three = score(["Spicy noodles", "Spicy fish", "Spicy ribs"])
    four = score(["Spicy noodles", "Spicy fish", "Spicy ribs", "Spicy chicken"])
    assert single["menu_match_count"] == duplicate["menu_match_count"] == 1
    assert duplicate["match_score"] == single["match_score"]
    assert three["menu_match_count"] == 3
    assert four["menu_match_count"] == 4
    assert three["match_score"] > single["match_score"]
    assert four["match_score"] == three["match_score"]


def test_menu_breadth_ignores_unsupported_and_excluded_items():
    intent = fallback_intent("I want spicy food but no pork")
    spicy = next(item.id for item in intent.constraints if item.value == "spicy")
    pork = next(item.id for item in intent.constraints if item.value == "pork")
    items = [evidence("fish", "Spicy fish", detail="No pork."), evidence("pork", "Spicy pork"),
             evidence("plain", "Plain rice"), evidence("unknown", "Spicy stew")]
    links = assessment("menu", ("fish", [spicy], "supports"), ("pork", [spicy], "supports"),
                       ("pork", [pork], "violates"), ("unknown", [spicy], "supports"))
    result = score_candidate(intent, candidate("menu", "Menu Spot", items), links)
    assert result["menu_match_count"] == 1
    assert result["matching_dishes"] == ["Spicy fish"]


@pytest.mark.parametrize("request_text", [
    "Soup without peanuts", "Peanut-free soup", "Soup, allergic to peanuts",
    "Soup, peanut allergy", "Soup without pork",
])
def test_fallback_preserves_ingredient_exclusions(request_text):
    intent = fallback_intent(request_text)
    excluded = [item for item in intent.constraints if item.polarity == "exclude"]
    assert len(excluded) == 1
    assert excluded[0].dimension == "ingredient" and excluded[0].strength == "required"
    place = candidate("menu", "Menu Spot", [evidence("soup", "Soup")])
    links = evidence_ranker._lexical_assessments(intent, [place])
    assert not rank_evidence_candidates(intent, [place], links)["recommendations"]


@pytest.mark.parametrize("kind", ["provider_query", "official_website", "restaurant_tag"])
def test_only_dish_evidence_can_establish_ingredient_absence(kind):
    intent = fallback_intent("Soup without pork")
    place = candidate("menu", "Menu Spot", [evidence("item", "Soup", detail="No pork.", kind=kind)])
    links = evidence_ranker._lexical_assessments(intent, [place])
    assert not rank_evidence_candidates(intent, [place], links)["recommendations"]


def test_exclusions_require_the_same_dish_and_reject_conflicting_menu_entries():
    intent = fallback_intent("Soup without pork and without peanuts")
    items = [
        evidence("one", "Chicken soup", detail="No pork."),
        evidence("two", "Tomato soup", detail="No peanuts."),
        evidence("three", "Noodle soup", detail="No pork. No peanuts."),
        evidence("four", "Noodle soup", detail="Pork broth."),
        evidence("five", "Carrot soup", detail="No pork. No peanuts."),
    ]
    place = candidate("menu", "Menu Spot", items)
    links = evidence_ranker._lexical_assessments(intent, [place])
    card, = rank_evidence_candidates(intent, [place], links)["recommendations"]
    assert card["matching_dishes"] == ["Carrot soup"]
    assert card["menu_match_count"] == 1


def test_explicit_absence_cannot_satisfy_positive_ingredient_even_with_model_link():
    intent = fallback_intent("Chicken soup")
    place = candidate("menu", "Menu Spot", [evidence("one", "Soup", detail="No chicken.")])
    links = assessment("menu", ("one", [item.id for item in intent.constraints], "supports"))
    assert score_candidate(intent, place, links) is None


def test_branch_cuisine_can_accompany_a_dish_but_cannot_supply_an_ingredient():
    intent = fallback_intent("Thai chicken soup")
    items = [evidence("tag", "Thai", kind="restaurant_tag"), evidence("dish", "Chicken soup")]
    place = candidate("menu", "Menu Spot", items)
    links = evidence_ranker._lexical_assessments(intent, [place])
    card, = rank_evidence_candidates(intent, [place], links)["recommendations"]
    assert card["matching_dishes"] == ["Chicken soup"]
    items[0]["label"], items[1]["label"] = "Thai chicken", "Soup"
    links = evidence_ranker._lexical_assessments(intent, [place])
    assert not rank_evidence_candidates(intent, [place], links)["recommendations"]


def test_dish_hedge_cannot_weaken_a_hard_ingredient_exclusion():
    query = "Maybe soup, but no peanuts"
    intent = normalize_intent(fallback_intent(query), query)
    assert any(item.value == "peanuts" and item.strength == "required" and item.polarity == "exclude"
               for item in intent.constraints)


@pytest.mark.parametrize("with_candidate", [False, True])
def test_budget_abstention_preserves_exclusion_guidance(monkeypatch, with_candidate):
    async def extract(query):
        return fallback_intent(query)

    async def retrieve(*args, **kwargs):
        return [candidate("menu", "Menu Spot", [evidence("one", "Soup")])] if with_candidate else []

    monkeypatch.setattr(rag_pipeline, "extract_craving_intent", extract)
    monkeypatch.setattr(rag_pipeline, "retrieve_candidate_restaurants", retrieve)
    monkeypatch.setattr(evidence_ranker.llm, "is_configured", lambda _settings: False)
    result = asyncio.run(rag_pipeline.generate_recommendations(
        "Soup under $10 without peanuts", {"lat": 43.65, "lng": -79.38}, use_catalog=False,
    ))
    assert result["recommendations"] == []
    assert "cross-contact" in result["reply"]
    assert "relaxing" not in result["reply"]


@pytest.mark.parametrize("semantic_mode", ["disabled", "success", "failure", "client_failure"])
def test_assessment_skips_bad_evidence_and_computes_lexical_fallback_once(
    monkeypatch, semantic_mode, caplog,
):
    intent = fallback_intent("im craving something spicy")
    places = [
        candidate("mixed", "Mixed", malformed_evidence() + [
            evidence("mixed:good", "Spicy noodles"),
            evidence("mixed:semantic", "Hot & Sour Soup"),
        ]),
        candidate("invalid", "Invalid", malformed_evidence()),
    ]
    monkeypatch.setattr(evidence_ranker, "get_settings", lambda: SimpleNamespace(
        OPENAI_API_KEY="" if semantic_mode == "disabled" else "test-openai",
        CHAT_RANKING_TIMEOUT_SECONDS=10,
        MODEL_NAME="test-model",
    ))
    lexical_calls = 0
    payloads = []
    original_lexical = evidence_ranker._lexical_assessments

    def count_lexical(*args):
        nonlocal lexical_calls
        lexical_calls += 1
        return original_lexical(*args)

    async def fake_parse(**kwargs):
        payloads.append(json.loads(kwargs["messages"][1]["content"]))
        if semantic_mode == "failure":
            raise RuntimeError("Provider unavailable")
        batch = AssessmentBatch(candidates=[
            assessment("mixed",
                       ("mixed:semantic", ["c1"], "supports"),
                       ("bad:quality", ["c1"], "supports")),
            assessment("invalid", ("bad:quality", ["c1"], "supports")),
        ])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=batch))])

    def fake_client(**_kwargs):
        if semantic_mode == "client_failure":
            raise RuntimeError("Client unavailable")
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(parse=fake_parse)))

    monkeypatch.setattr(evidence_ranker, "_lexical_assessments", count_lexical)
    monkeypatch.setattr(evidence_ranker, "AsyncOpenAI", fake_client)
    assessments = asyncio.run(evidence_ranker.assess_candidate_evidence(intent, places))
    by_id = {item.place_id: item for item in assessments}

    assert lexical_calls == 1
    expected_ids = {"mixed:good"}
    if semantic_mode == "success":
        expected_ids = {"mixed:semantic"}
    assert {item.evidence_id for item in by_id["mixed"].links} == expected_ids
    assert by_id["invalid"].links == []
    if semantic_mode in {"success", "failure"}:
        assert len(payloads) == 1
        assert [item["id"] for item in payloads[0]["candidates"][0]["evidence"]] == [
            "mixed:good", "mixed:semantic",
        ]
        assert payloads[0]["candidates"][1]["evidence"] == []
    else:
        assert payloads == []
    assert ("outcome=lexical_fallback" in caplog.text) == (semantic_mode in {"failure", "client_failure"})
    result = rank_evidence_candidates(intent, places, assessments)
    assert [item["place_id"] for item in result["recommendations"]] == ["mixed"]
    assert "outcome=skipped" in caplog.text


@pytest.mark.parametrize("raw_evidence", [malformed_evidence(), {"id": "bad"}, "bad", 42])
def test_scoring_discards_invalid_evidence_without_losing_other_candidates(raw_evidence):
    intent = fallback_intent("im craving something spicy")
    places = [
        candidate("invalid", "Invalid", raw_evidence),
        candidate("good", "Good", [evidence("good:e1", "Spicy noodles")]),
    ]
    result = rank_evidence_candidates(intent, places, [
        assessment("invalid", ("bad:quality", ["c1"], "supports")),
        assessment("good", ("good:e1", ["c1"], "supports")),
    ])
    assert [item["place_id"] for item in result["recommendations"]] == ["good"]


@pytest.mark.parametrize("has_valid_evidence", [True, False])
def test_spicy_pipeline_survives_malformed_retrieved_and_menu_evidence(monkeypatch, has_valid_evidence):
    async def fake_intent(query):
        return fallback_intent(query)

    async def fake_retrieve(*_args, **_options):
        valid = [evidence("mixed:good", "Spicy noodles")] if has_valid_evidence else []
        return [candidate("mixed", "Mixed", malformed_evidence() + valid)]

    async def fake_enrich(places, _intent):
        # Raw retrieval evidence must be safe before menu enrichment uses it.
        assert all(item["id"] == "mixed:good" for item in places[0]["evidence"])
        places[0]["evidence"].extend(malformed_evidence())
        return places

    monkeypatch.setattr(rag_pipeline, "extract_craving_intent", fake_intent)
    monkeypatch.setattr(rag_pipeline, "retrieve_candidate_restaurants", fake_retrieve)
    monkeypatch.setattr(rag_pipeline, "enrich_candidates_with_menu_evidence", fake_enrich)
    monkeypatch.setattr(evidence_ranker, "get_settings", lambda: SimpleNamespace(OPENAI_API_KEY=""))
    result = asyncio.run(rag_pipeline.generate_recommendations(
        "im craving something spicy", {"lat": 43.5, "lng": -79.7},
    ))

    assert result["intent"]["constraints"][0]["value"] == "spicy"
    assert result["intent"]["constraints"][0]["strength"] == "strong"
    assert "the evidence search failed" not in result["reply"]
    assert [item["place_id"] for item in result["recommendations"]] == (["mixed"] if has_valid_evidence else [])


def test_pipeline_error_logs_traceback_without_raw_exception_values(monkeypatch, caplog):
    private_message = "sensitive-provider-payload"

    async def fail_intent(_query):
        try:
            raise ValueError(private_message)
        except ValueError as cause:
            raise RuntimeError(private_message) from cause

    monkeypatch.setattr(rag_pipeline, "extract_craving_intent", fail_intent)
    monkeypatch.setattr(rag_pipeline.logger, "handlers", [caplog.handler])
    result = asyncio.run(rag_pipeline.generate_recommendations(
        "im craving something spicy", {"lat": 43.5, "lng": -79.7},
    ))
    logs = caplog.text

    assert result["recommendations"] == []
    assert "the evidence search failed" in result["reply"]
    assert "stage=intent outcome=error error_type=RuntimeError" in logs
    assert "Traceback (most recent call last)" in logs
    assert "in fail_intent" in logs
    assert "Exception details omitted." in logs
    assert "NoneType: None" not in logs
    assert "sensitive-provider-payload" not in logs
