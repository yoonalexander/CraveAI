"""Deterministic tests for Work Package P2-01 retrieval comparison."""
from __future__ import annotations

import asyncio
from datetime import date
import json

import pytest
from sqlalchemy.orm import sessionmaker

from backend.services.dish_budget import parse_dish_budget
from backend.services.recommendation_models import CravingIntent
from backend.services.retrieval_experiments import (
    SUPPORTED_ARMS,
    build_fts_index,
    find_candidates_by_arm,
    sanitize_fts_query,
)
from scripts import evaluate_retrieval_comparison as eval_script
from scripts.evaluate_menu_index_pilot import location_for
from scripts.import_catalog_menus import REVIEWED, read_reviewed
from scripts.import_restaurant_catalog import SNAPSHOT, read_catalog_rows


def _load_fixture_data():
    catalog = {item["id"]: item for item in read_catalog_rows(SNAPSHOT) if item["listed"]}
    reviewed = read_reviewed(REVIEWED, catalog)
    catalog_rows = list(catalog.values())
    dish_rows = [dish for rows in reviewed.values() for dish in rows]
    spec = json.loads(eval_script.P201_CASES.read_text(encoding="utf-8"))
    return catalog_rows, dish_rows, spec


@pytest.fixture(scope="module")
def base_env():
    catalog_rows, dish_rows, spec = _load_fixture_data()
    engine, fts_stats = eval_script._build_engine(catalog_rows, dish_rows)
    factory = sessionmaker(engine)
    yield {
        "engine": engine,
        "factory": factory,
        "catalog_rows": catalog_rows,
        "dish_rows": dish_rows,
        "spec": spec,
        "fts_stats": fts_stats,
    }
    engine.dispose()


def test_build_fts_index_populates_rows(base_env):
    stats = base_env["fts_stats"]
    assert stats["indexed_rows"] == len(base_env["dish_rows"])
    assert stats["text_bytes"] > 0
    assert stats["fts_tokens_bytes"] > 0


@pytest.mark.parametrize("arm", SUPPORTED_ARMS)
def test_negative_controls_zero_false_positives(base_env, arm):
    factory = base_env["factory"]
    spec = base_env["spec"]
    default_today = date.fromisoformat(spec["today"])
    neg_cases = [c for c in spec["cases"] if c["family"] == "negative_control"]
    assert len(neg_cases) == 4
    for case in neg_cases:
        intent = eval_script._p201_intent(case)
        budget = parse_dish_budget(case["query"]) if case.get("budget") else None
        location = location_for(*case["center"])
        today = date.fromisoformat(case["today_override"]) if case.get("today_override") else default_today
        places, diag = find_candidates_by_arm(
            arm, intent, location["lat"], location["lng"], location["radius"], location["bounds"], budget,
            session_factory=factory, today=today, capture_diagnostics=True,
        )
        assert places == [], f"{arm} returned unexpected match for {case['id']}"
        assert diag["pre_cap_dish_ids"] == []


@pytest.mark.parametrize("arm", SUPPORTED_ARMS)
def test_option_scoped_ingredient_isolation_pork_never_leaks_to_vegetable(base_env, arm):
    factory = base_env["factory"]
    today = date.fromisoformat(base_env["spec"]["today"])
    intent = CravingIntent(
        summary="Vegetable pork dumplings under $14 near Erindale",
        constraints=[
            {"id": "c0", "dimension": "dish_type", "value": "dumplings", "polarity": "include", "strength": "required"},
            {"id": "c1", "dimension": "ingredient", "value": "pork", "polarity": "include", "strength": "required"},
            {"id": "c2", "dimension": "ingredient", "value": "vegetable", "polarity": "include", "strength": "required"},
            {"id": "budget", "dimension": "price", "value": "under $14", "polarity": "include", "strength": "required"},
        ],
        candidate_dishes=["dumplings"],
        search_queries=[{"text": "vegetable pork dumplings under $14", "constraint_ids": ["c0", "c1", "c2"]}],
    )
    budget = parse_dish_budget("Vegetable pork dumplings under $14")
    location = location_for(43.5735, -79.6509)
    places, _ = find_candidates_by_arm(
        arm, intent, location["lat"], location["lng"], location["radius"], location["bounds"], budget,
        session_factory=factory, today=today,
    )
    assert places == [], f"{arm} leaked pork ingredient onto vegetable gyoza option"


def test_dense_truncation_recovery(base_env):
    catalog_rows = base_env["catalog_rows"]
    dish_rows = base_env["dish_rows"]
    spec = base_env["spec"]
    default_today = date.fromisoformat(spec["today"])
    sample_checked = dish_rows[0]["checked_on"]
    sample_expires = dish_rows[0]["expires_at"]
    dense_cases = [c for c in spec["cases"] if c["family"] == "dense_truncation"]
    assert len(dense_cases) == 3

    for case in dense_cases:
        filler_r, filler_d = eval_script._make_dense_filler(
            case["center"], case["dense_filler_branches"], sample_checked, sample_expires
        )
        engine, _ = eval_script._build_engine(catalog_rows + filler_r, dish_rows + filler_d)
        factory = sessionmaker(engine)
        try:
            intent = eval_script._p201_intent(case)
            budget = parse_dish_budget(case["query"]) if case.get("budget") else None
            location = location_for(*case["center"])
            expected = {tuple(pair) for pair in case["expected_dishes"]}

            _, base_diag = find_candidates_by_arm(
                "baseline", intent, location["lat"], location["lng"], location["radius"], location["bounds"], budget,
                session_factory=factory, today=default_today, capture_diagnostics=True,
            )
            assert base_diag["truncated_at_300"] is True
            assert not ({tuple(p) for p in base_diag["pre_cap_dish_ids"]} & expected)

            for arm in ("sql_pushdown", "fts"):
                places, diag = find_candidates_by_arm(
                    arm, intent, location["lat"], location["lng"], location["radius"], location["bounds"], budget,
                    session_factory=factory, today=default_today, capture_diagnostics=True,
                )
                assert places, f"{arm} missed dense target {case['id']}"
                assert {tuple(p) for p in diag["pre_cap_dish_ids"]} & expected
                assert diag["truncated_at_300"] is False
        finally:
            engine.dispose()


def test_morphological_alias_fts_recovers_all_cases(base_env):
    factory = base_env["factory"]
    spec = base_env["spec"]
    default_today = date.fromisoformat(spec["today"])
    morph_cases = [c for c in spec["cases"] if c["family"] == "morphological_alias"]
    assert len(morph_cases) == 4
    for case in morph_cases:
        intent = eval_script._p201_intent(case)
        location = location_for(*case["center"])
        expected = {tuple(pair) for pair in case["expected_dishes"]}
        places, diag = find_candidates_by_arm(
            "fts", intent, location["lat"], location["lng"], location["radius"], location["bounds"], None,
            session_factory=factory, today=default_today, capture_diagnostics=True,
        )
        assert places, f"fts missed morphological case {case['id']}"
        assert {tuple(p) for p in diag["pre_cap_dish_ids"]} == expected


@pytest.mark.parametrize(
    "hostile",
    [
        '"boat" NEAR/2 "noodles"',
        "NOT (pork OR beef)*",
        "name:gyoza^2 (spicy)",
        "'; DROP TABLE catalog_dishes_fts; --",
        "*** ^^^ ::: () \"\"\"",
    ],
)
def test_fts_sanitization_handles_hostile_syntax(base_env, hostile):
    sanitized = sanitize_fts_query([hostile])
    assert isinstance(sanitized, str)
    factory = base_env["factory"]
    today = date.fromisoformat(base_env["spec"]["today"])
    intent = CravingIntent(
        summary=hostile,
        constraints=[
            {"id": "c0", "dimension": "dish_type", "value": hostile, "polarity": "include", "strength": "required"},
        ],
        candidate_dishes=[hostile],
        search_queries=[{"text": hostile, "constraint_ids": ["c0"]}],
    )
    location = location_for(43.6631, -79.3841)
    places, diag = find_candidates_by_arm(
        "fts", intent, location["lat"], location["lng"], location["radius"], location["bounds"], None,
        session_factory=factory, today=today, capture_diagnostics=True,
    )
    assert isinstance(places, list)
    assert isinstance(diag, dict)


def test_evaluate_retrieval_comparison_smoke():
    report = asyncio.run(eval_script.evaluate())
    for key in ("work_package", "today", "historical_replay_34", "arms", "fts_index_stats", "postgres_fts_spec"):
        assert key in report
    assert report["work_package"] == "P2-01"
    for arm in SUPPORTED_ARMS:
        assert report["historical_replay_34"][arm]["queries_with_verified_venues_displaced"] == []
        assert report["arms"][arm]["summary"]["negative_control_false_positives"] == 0
        assert report["arms"][arm]["explain_query_plan"]["standard"]
        assert "unavailable:" not in report["arms"][arm]["explain_query_plan"]["standard"][0]
    assert report["arms"]["baseline"]["summary"]["truncation_losses"]["at_300_scan"] == 3
    assert report["arms"]["sql_pushdown"]["summary"]["truncation_losses"]["at_300_scan"] == 0
    assert report["arms"]["fts"]["summary"]["truncation_losses"]["at_300_scan"] == 0
    assert report["arms"]["fts"]["summary"]["recall_at_20"] == 1.0
