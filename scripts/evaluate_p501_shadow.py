"""Offline P5-01 shadow comparison and expanded blind evaluation harness.

Strictly offline and read-only:
- Does NOT modify runtime `/chat` behavior.
- Makes zero live API calls, zero paid calls, and zero embedding calls.
- Evaluates adaptive local-first bypass (skipping simulated Google Places when
  local catalog FTS returns >= N verified dishes, for N in {1, 2, 3}) against
  the always-merged production default on the 34-case historical replay.
- Evaluates diversity metrics on the always-merged path.
- Evaluates all 40 cases in `evaluation/p501_expanded_blind_cases.json` broken
  down by split (`dev` / `sealed`) and slice (8 slices).
"""
from __future__ import annotations

import asyncio
from datetime import date
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database import Base
from backend.models import CatalogDish, CatalogDishWithdrawal, CatalogMenuCheck, CatalogRestaurant
from backend.services import chat_catalog, evidence_ranker, rag_pipeline, restaurant_retrieval
from backend.services.catalog_fts import build_fts_index
from backend.services.dish_budget import parse_dish_budget
from backend.services.places import is_coordinate_in_bounds
from backend.services.recommendation_models import CravingIntent, EvidenceItem
from backend.services.session_constraints import intersect_location_with_distance, resolve_session_constraints
from scripts.evaluate_chat_catalog import verified_venues
from scripts.evaluate_menu_index_pilot import DATA, intent_for, location_for
from scripts.import_catalog_menus import REVIEWED, read_reviewed
from scripts.import_restaurant_catalog import SNAPSHOT, read_catalog_rows

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXPANDED_BLIND_PATH = PROJECT_ROOT / "evaluation" / "p501_expanded_blind_cases.json"
BYPASS_THRESHOLDS = (1, 2, 3)


def _build_engine(catalog_rows: list[dict], dish_rows: list[dict]):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as conn:
        CatalogRestaurant.__table__.create(conn)
        CatalogMenuCheck.__table__.create(conn)
        CatalogDish.__table__.create(conn)
        CatalogDishWithdrawal.__table__.create(conn)
        conn.execute(CatalogRestaurant.__table__.insert(), catalog_rows)
        conn.execute(CatalogDish.__table__.insert(), dish_rows)
        build_fts_index(conn)
    return engine, sessionmaker(engine)


def _build_full_replay_engine(catalog: dict[str, dict], reviewed: dict[str, list[dict]]):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(CatalogRestaurant.__table__.insert(), list(catalog.values()))
        conn.execute(
            CatalogDish.__table__.insert(),
            [dish for rows in reviewed.values() for dish in rows],
        )
        build_fts_index(conn)
    return engine, sessionmaker(engine)


def _make_blind_intent(case: dict) -> CravingIntent:
    constraints = [
        {
            "id": f"c{idx}",
            "dimension": "dish_type",
            "value": term,
            "polarity": "include",
            "strength": "required",
        }
        for idx, term in enumerate(case.get("terms", ()))
    ]
    for idx, excl in enumerate(case.get("exclusions", ())):
        constraints.append(
            {
                "id": f"x{idx}",
                "dimension": "ingredient",
                "value": excl,
                "polarity": "exclude",
                "strength": "required",
            }
        )
    if case.get("budget"):
        constraints.append(
            {
                "id": "budget",
                "dimension": "price",
                "value": "under budget",
                "polarity": "include",
                "strength": "required",
            }
        )
    return CravingIntent(
        summary=case["query"],
        constraints=constraints,
        candidate_dishes=list(case.get("terms", ())),
        search_queries=[
            {
                "text": case["query"],
                "constraint_ids": [c["id"] for c in constraints if c["polarity"] == "include"],
            }
        ],
    )


def _extract_candidate_citations(candidates: list[dict]) -> set[tuple[str, str, str]]:
    found: set[tuple[str, str, str]] = set()
    for place in candidates:
        for ev in place.get("evidence", ()):
            if ev.get("kind") == "official_menu":
                found.add((place["place_id"], ev["label"], ev["source_url"]))
    return found


def _extract_recommendation_citations(recommendations: list[dict]) -> set[tuple[str, str, str]]:
    found: set[tuple[str, str, str]] = set()
    for card in recommendations:
        for ev in card.get("evidence", ()):
            if ev.get("type") == "official_menu":
                found.add((card["place_id"], ev["label"], ev["source_url"]))
    return found


def _count_local_verified_dishes(local_candidates: list[dict]) -> int:
    return len(_extract_candidate_citations(local_candidates))


def _compute_diversity_metrics(recommendations_per_case: list[list[dict]]) -> dict:
    hits = [recs for recs in recommendations_per_case if recs]
    unique_venues: set[str] = set()
    unique_dishes: set[str] = set()
    duplicate_venue_cards = 0
    total_cards = 0
    multi_card_queries = 0

    for recs in hits:
        total_cards += len(recs)
        if len(recs) > 1:
            multi_card_queries += 1
        seen_in_query: set[str] = set()
        for card in recs:
            pid = card.get("place_id") or card.get("name", "")
            if pid in seen_in_query:
                duplicate_venue_cards += 1
            seen_in_query.add(pid)
            unique_venues.add(pid)
            for dish in card.get("matching_dishes", ()):
                unique_dishes.add(dish)

    avg_recs = round(total_cards / len(hits), 4) if hits else 0.0
    return {
        "avg_recommendations_per_hit": avg_recs,
        "unique_venues_returned": len(unique_venues),
        "unique_dishes_returned": len(unique_dishes),
        "multi_card_queries": multi_card_queries,
        "duplicate_venue_cards": duplicate_venue_cards,
    }


def _load_historical_cases() -> tuple[dict[str, dict], dict[str, list[dict]], dict[str, dict], list[dict]]:
    catalog = {item["id"]: item for item in read_catalog_rows(SNAPSHOT) if item["listed"]}
    reviewed = read_reviewed(REVIEWED, catalog)
    fixture = json.loads(DATA.read_text(encoding="utf-8"))
    provider_rows = {f"provider-{row['id']}": {**catalog[row["id"]], **row} for row in fixture["restaurants"]}
    cases = json.loads(Path(DATA.with_name("menu_index_holdout.json")).read_text(encoding="utf-8"))
    cases += [
        {"id": "b01", "query": "Thai restaurants nearby", "center": [43.662, -79.382], "terms": ["Thai"], "cuisine": True},
        {"id": "b02", "query": "Italian restaurants near Port Credit", "center": [43.553, -79.588], "terms": ["Italian"], "cuisine": True},
        {"id": "b03", "query": "Boat noodles near Ottawa", "center": [45.42, -75.70], "terms": ["boat noodles"]},
        {"id": "p01", "query": "Three-piece deep-fried gyoza under $9", "center": [43.578, -79.652], "terms": ["gyoza"]},
        {"id": "p02", "query": "16-inch pepperoni pizza under $15", "center": [43.581, -79.575], "terms": ["pepperoni pizza"]},
        {"id": "p03", "query": "12-inch pepperoni pizza at most $14.25", "center": [43.581, -79.575], "terms": ["pepperoni pizza"]},
    ]
    return catalog, reviewed, provider_rows, cases


async def _run_historical_replay(
    catalog: dict[str, dict],
    reviewed: dict[str, list[dict]],
    provider_rows: dict[str, dict],
    cases: list[dict],
) -> dict:
    engine, factory = _build_full_replay_engine(catalog, reviewed)
    replay_today = date(2026, 12, 29)
    try:
        async def replay_arm(case: dict, *, bypass_min: int | None, local_verified_count: int) -> dict:
            intent = intent_for(case)
            if case.get("cuisine"):
                intent = intent.model_copy(update={"constraints": [
                    intent.constraints[0].model_copy(update={"dimension": "cuisine"})
                ]})
            location = location_for(*case["center"])
            skip_provider = bypass_min is not None and local_verified_count >= bypass_min
            calls = 0

            async def retrieve(_intent, area, _pool, **_options):
                nonlocal calls
                if skip_provider:
                    return []
                calls += 1
                return [
                    {
                        "place_id": provider_id,
                        **{key: row[key] for key in ("name", "address", "lat", "lng")},
                        "evidence": [],
                    }
                    for provider_id, row in provider_rows.items()
                    if is_coordinate_in_bounds(row["lat"], row["lng"], area["bounds"])
                ]

            async def enrich(places: list[dict], _intent: CravingIntent):
                for place in places:
                    row = provider_rows.get(place["place_id"], {})
                    for number, dish in enumerate(row.get("dishes", []), start=1):
                        place["evidence"].append(EvidenceItem(
                            id=f"{place['place_id']}:fixture:{number}",
                            kind="official_menu",
                            label=dish["name"],
                            detail=dish["detail"],
                            source_url=dish["source"],
                            quality=1,
                        ).model_dump())
                return places

            async def extract(_query):
                return intent

            async def assess(parsed, candidates):
                return evidence_ranker._lexical_assessments(parsed, candidates)

            with (
                patch.object(chat_catalog, "get_session_factory", return_value=factory),
                patch.object(chat_catalog, "_today", return_value=replay_today),
                patch.object(chat_catalog, "get_settings", return_value=SimpleNamespace(
                    CATALOG_VERIFIED_FACTS_ENABLED=True,
                    CATALOG_FTS_ENABLED=True,
                )),
                patch.object(rag_pipeline, "get_settings", return_value=SimpleNamespace(
                    CHAT_CATALOG_PILOT_ENABLED=True,
                    SESSION_CONSTRAINTS_ENABLED=True,
                )),
                patch.object(rag_pipeline, "extract_craving_intent", extract),
                patch.object(rag_pipeline, "retrieve_candidate_restaurants", retrieve),
                patch.object(rag_pipeline, "enrich_candidates_with_menu_evidence", enrich),
                patch.object(rag_pipeline, "assess_candidate_evidence", assess),
            ):
                result = await rag_pipeline.generate_recommendations(case["query"], location, use_catalog=True)
            if "timed out" in result["reply"] or "search failed" in result["reply"]:
                raise RuntimeError(result["reply"])
            return {
                "places_replays": calls,
                "skipped_provider": skip_provider,
                "local_verified_dishes": local_verified_count,
                "recommendations": result["recommendations"],
            }

        arm_names = ("always_merged", *(f"adaptive_bypass_min_{n}" for n in BYPASS_THRESHOLDS))
        per_arm_rows: dict[str, list[dict]] = {name: [] for name in arm_names}

        for case in cases:
            intent = intent_for(case)
            if case.get("cuisine"):
                intent = intent.model_copy(update={"constraints": [
                    intent.constraints[0].model_copy(update={"dimension": "cuisine"})
                ]})
            location = location_for(*case["center"])
            budget = parse_dish_budget(case["query"])
            with (
                patch.object(chat_catalog, "get_session_factory", return_value=factory),
                patch.object(chat_catalog, "_today", return_value=replay_today),
                patch.object(chat_catalog, "get_settings", return_value=SimpleNamespace(
                    CATALOG_VERIFIED_FACTS_ENABLED=True,
                    CATALOG_FTS_ENABLED=True,
                )),
            ):
                local_candidates = await chat_catalog.find_chat_catalog_candidates(
                    intent,
                    location["lat"],
                    location["lng"],
                    location["radius"],
                    location["bounds"],
                    budget,
                )
            local_verified = _count_local_verified_dishes(local_candidates)

            merged = await replay_arm(case, bypass_min=None, local_verified_count=local_verified)
            per_arm_rows["always_merged"].append({"id": case["id"], "query": case["query"], **merged})

            for n in BYPASS_THRESHOLDS:
                arm = await replay_arm(case, bypass_min=n, local_verified_count=local_verified)
                per_arm_rows[f"adaptive_bypass_min_{n}"].append({"id": case["id"], "query": case["query"], **arm})

        base_rows = per_arm_rows["always_merged"]
        base_replays = sum(r["places_replays"] for r in base_rows)
        base_menu_evidence = sum(bool(verified_venues(r["recommendations"])) for r in base_rows)
        arms_summary: dict[str, dict] = {}

        for name in arm_names:
            rows = per_arm_rows[name]
            displaced: list[str] = []
            for base_row, arm_row in zip(base_rows, rows):
                lost = verified_venues(base_row["recommendations"]) - verified_venues(arm_row["recommendations"])
                if lost:
                    displaced.append(arm_row["id"])
            replays = sum(r["places_replays"] for r in rows)
            saved = base_replays - replays
            with_menu = sum(bool(verified_venues(r["recommendations"])) for r in rows)
            arms_summary[name] = {
                "places_replays": replays,
                "places_calls_saved": saved,
                "queries_with_recommendations": sum(bool(r["recommendations"]) for r in rows),
                "queries_with_menu_evidence": with_menu,
                "recall_delta": with_menu - base_menu_evidence,
                "queries_with_verified_venues_displaced": displaced,
                "safe_to_enable": (not displaced) and (saved > 0) if name != "always_merged" else True,
            }

        diversity = _compute_diversity_metrics([r["recommendations"] for r in base_rows])
        return {
            "total_cases": len(cases),
            "arms": arms_summary,
            "diversity": diversity,
        }
    finally:
        engine.dispose()


async def _run_blind_case(case: dict, factory, default_today: date) -> dict:
    today = date.fromisoformat(case["today_override"]) if case.get("today_override") else default_today
    intent = _make_blind_intent(case)
    area = location_for(*case["center"])
    expected = {(e["branch_id"], e["dish_name"], e["source_url"]) for e in case["expected"]}

    if case.get("simulate_outage"):
        async def mock_extract_intent(_query):
            return intent

        async def mock_places_503(*args, **kwargs):
            request = httpx.Request("POST", restaurant_retrieval.PLACES_TEXT_SEARCH_URL)
            response = httpx.Response(503, request=request)
            raise httpx.HTTPStatusError("503 Service Unavailable", request=request, response=response)

        async def mock_legacy_empty(*args, **kwargs):
            return {}

        async def mock_no_assess(_intent, _candidates):
            return []

        with (
            patch.object(chat_catalog, "get_session_factory", return_value=factory),
            patch.object(chat_catalog, "_today", return_value=today),
            patch.object(chat_catalog, "get_settings", return_value=SimpleNamespace(
                CATALOG_VERIFIED_FACTS_ENABLED=True,
                CATALOG_FTS_ENABLED=True,
            )),
            patch.object(rag_pipeline, "get_settings", return_value=SimpleNamespace(
                CHAT_CATALOG_PILOT_ENABLED=True,
                SESSION_CONSTRAINTS_ENABLED=True,
            )),
            patch.object(restaurant_retrieval, "get_settings", return_value=SimpleNamespace(
                GOOGLE_API_KEY="offline-503-simulation",
            )),
            patch.object(rag_pipeline, "extract_craving_intent", mock_extract_intent),
            patch.object(restaurant_retrieval, "_search_text", mock_places_503),
            patch.object(restaurant_retrieval, "_legacy_provider_fallback", mock_legacy_empty),
            patch.object(rag_pipeline, "assess_candidate_evidence", mock_no_assess),
        ):
            result = await rag_pipeline.generate_recommendations(
                case["query"],
                location={
                    "lat": case["center"][0],
                    "lng": case["center"][1],
                    "radius": area["radius"],
                    "bounds": area["bounds"],
                },
            )
        actual = _extract_recommendation_citations(result.get("recommendations", []))
    else:
        if case.get("history") is not None:
            turns = [*case["history"], case["query"]]
            resolved = resolve_session_constraints(turns)
            budget = resolved.budget
            effective_area = intersect_location_with_distance(area, resolved.distance)
        else:
            budget = parse_dish_budget(case["query"]) if case.get("budget") else None
            effective_area = area

        with (
            patch.object(chat_catalog, "get_session_factory", return_value=factory),
            patch.object(chat_catalog, "_today", return_value=today),
            patch.object(chat_catalog, "get_settings", return_value=SimpleNamespace(
                CATALOG_VERIFIED_FACTS_ENABLED=True,
                CATALOG_FTS_ENABLED=True,
            )),
        ):
            candidates = await chat_catalog.find_chat_catalog_candidates(
                intent,
                effective_area["lat"],
                effective_area["lng"],
                effective_area["radius"],
                effective_area["bounds"],
                budget,
            )
        actual = _extract_candidate_citations(candidates)

    if not expected:
        passed = actual == set()
        false_positive = not passed
        citation_mismatch = False
    else:
        passed = expected <= actual
        false_positive = False
        citation_mismatch = not passed

    return {
        "id": case["id"],
        "split": case["split"],
        "slice": case["slice"],
        "city": case.get("city"),
        "passed": passed,
        "false_positive": false_positive,
        "citation_mismatch": citation_mismatch,
        "expected_count": len(expected),
        "actual_count": len(actual),
    }


def _aggregate_blind_results(rows: list[dict], key: str) -> dict[str, dict]:
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(row[key], []).append(row)
    summary: dict[str, dict] = {}
    for name in sorted(groups):
        items = groups[name]
        summary[name] = {
            "passed": sum(1 for item in items if item["passed"]),
            "total": len(items),
            "false_positives": sum(1 for item in items if item["false_positive"]),
            "citation_mismatches": sum(1 for item in items if item["citation_mismatch"]),
        }
    return summary


async def _run_expanded_blind_suite(catalog: dict[str, dict], reviewed: dict[str, list[dict]]) -> dict:
    spec = json.loads(EXPANDED_BLIND_PATH.read_text(encoding="utf-8"))
    default_today = date.fromisoformat(spec["today"])
    catalog_rows = [catalog[rid] for rid in reviewed]
    dish_rows = [dish for rows in reviewed.values() for dish in rows]
    engine, factory = _build_engine(catalog_rows, dish_rows)
    try:
        rows = [await _run_blind_case(case, factory, default_today) for case in spec["cases"]]
        return {
            "total": len(rows),
            "passed": sum(1 for r in rows if r["passed"]),
            "false_positives": sum(1 for r in rows if r["false_positive"]),
            "citation_mismatches": sum(1 for r in rows if r["citation_mismatch"]),
            "by_split": _aggregate_blind_results(rows, "split"),
            "by_slice": _aggregate_blind_results(rows, "slice"),
            "cases": rows,
        }
    finally:
        engine.dispose()


async def _evaluate_shadow_async() -> dict:
    catalog, reviewed, provider_rows, historical_cases = _load_historical_cases()
    shadow = await _run_historical_replay(catalog, reviewed, provider_rows, historical_cases)
    blind = await _run_expanded_blind_suite(catalog, reviewed)
    return {
        "shadow_replay": shadow,
        "expanded_blind_suite": blind,
    }


def evaluate_shadow() -> dict:
    """Run the offline P5-01 shadow comparison and expanded blind evaluation."""
    return asyncio.run(_evaluate_shadow_async())


if __name__ == "__main__":
    rag_pipeline.logger.setLevel(logging.WARNING)
    print(json.dumps(evaluate_shadow(), indent=2))
