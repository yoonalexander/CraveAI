"""Claim checks for the nine catalog gains, two price traps and two coverage gaps."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.models import CatalogDish, CatalogRestaurant
from backend.services import chat_catalog, rag_pipeline
from backend.services.dish_budget import parse_dish_budget
from scripts import evaluate_chat_catalog as replay
from scripts.evaluate_menu_index_pilot import DATA, intent_for, location_for
from scripts.import_catalog_menus import REVIEWED, read_reviewed
from scripts.import_restaurant_catalog import SNAPSHOT, read_catalog_rows


LABELS = json.loads(DATA.with_name("p101_catalog.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def cases():
    # Use the existing replay's patched providers and in-memory SQLite, even when
    # the developer's local environment has disabled the chat catalog pilot.
    with patch.object(rag_pipeline, "get_settings", return_value=SimpleNamespace(CHAT_CATALOG_PILOT_ENABLED=True)):
        report = asyncio.run(replay.evaluate())
    return {row["id"]: row for row in report["cases"]}


@pytest.fixture(scope="module")
def dishes():
    seed = json.loads(REVIEWED.read_text(encoding="utf-8"))
    return {(branch["id"], dish["name"]): dish
            for branch in seed["restaurants"] for dish in branch["dishes"]}


@pytest.fixture(scope="module")
def local_catalog():
    # Run paired controls on the same seed without the live or fixture provider.
    active = {r["id"]: r for r in read_catalog_rows(SNAPSHOT) if r["listed"]}
    menus = read_reviewed(REVIEWED, active)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    try:
        with engine.begin() as db:
            branches = CatalogRestaurant.__table__
            items = CatalogDish.__table__
            branches.create(db)
            items.create(db)
            db.execute(branches.insert(), [active[key] for key in menus])
            db.execute(items.insert(), [dish for menu in menus.values() for dish in menu])
        yield sessionmaker(engine)
    finally:
        engine.dispose()


@pytest.mark.parametrize(("case_id", "query", "terms", "center"), [
    ("m02", "A salad under $12", ["salad"], (43.5860, -79.5753)),
    ("m05", "Dumplings under $10", ["dumplings"], (43.5735, -79.6509)),
    ("m06", "Grilled six-piece gyoza under $16", ["gyoza"], (43.5735, -79.6509)),
    ("p02", "16-inch pepperoni pizza under $19", ["pepperoni pizza"], (43.581, -79.575)),
])
def test_abstention_has_a_retrievable_counterpart(local_catalog, monkeypatch, case_id, query, terms, center):
    expected = LABELS[case_id]
    monkeypatch.setattr(chat_catalog, "get_session_factory", lambda: local_catalog)
    budget = parse_dish_budget(query)
    assert budget is not None
    intent = intent_for({"query": query, "terms": terms, "under": budget.cents})
    area = location_for(*center)
    candidates = asyncio.run(chat_catalog.find_chat_catalog_candidates(
        intent, *center, area["radius"], area["bounds"], budget,
    ))
    assert any(
        candidate["place_id"] == expected["branch"] and item["label"] == expected["dish"]
        and price["option"] == expected["option"] and price["amount_cents"] == expected["cad_cents"]
        for candidate in candidates for item in candidate["evidence"] for price in item["prices"]
    )


@pytest.mark.parametrize("case_id", LABELS)
def test_reviewed_dish_claims(cases, dishes, case_id):
    expected = LABELS[case_id]
    row = cases[case_id]
    branch, name = expected["branch"], expected["dish"]
    dish = dishes[branch, name]
    cards = row["merged"]["recommendations"]
    assert row["merged"]["places_replays"] == 1
    assert row["baseline"]["recommendations"] == []

    if "cad_cents" in expected:
        amount, option = expected["cad_cents"], expected["option"]
        assert dish["prices"][option] == amount
        assert dish["channel"] == expected["channel"]
        if "under" in expected and amount >= expected["under"]:
            assert cards == [], "A cheaper variant cannot satisfy this request"
            return
        if "at_most" in expected:
            assert amount <= expected["at_most"]
        if "verified_ingredient" in expected:
            ingredient = expected["verified_ingredient"]
            facts = dish.get("verified_facts") or {}
            option_ingredients = (facts.get("option_ingredients") or {}).get(option, [])
            verified = [item.lower() for item in (facts.get("ingredients") or []) + option_ingredients]
            assert ingredient.lower() in verified
            assert ingredient.lower() not in f"{name} {option}".lower()

    assert row["merged"]["catalog_candidates"] > 0
    card, = cards
    assert card["place_id"].removeprefix("provider-") == branch
    assert card["matching_dishes"] == [name]
    assert {"type": "official_menu", "label": name, "source_url": dish["source_url"]} in card["evidence"]
    if "cad_cents" in expected:
        variant = f" ({option})" if option else ""
        channel = expected["channel"].replace("_", " ")
        assert f"{name}{variant} CA${amount / 100:.2f} ({channel})" in card["reason"]
