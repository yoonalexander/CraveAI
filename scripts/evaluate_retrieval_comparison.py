"""Offline paired retrieval comparison benchmark (P2-01).

Compares `baseline`, `sql_pushdown`, and `fts` arms on:
1. Historical 34-case replay (matching `scripts.evaluate_chat_catalog`)
2. P2-01 5-family query & dense-truncation benchmark (`evaluation/p201_retrieval_cases.json`)
"""
from __future__ import annotations

import asyncio
from datetime import date
import json
import logging
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database import Base
from backend.models import CatalogDish, CatalogRestaurant
from backend.services import chat_catalog, evidence_ranker, rag_pipeline
from backend.services.dish_budget import DishBudget, parse_dish_budget
from backend.services.places import is_coordinate_in_bounds
from backend.services.recommendation_models import CravingIntent, EvidenceItem
from backend.services.retrieval_experiments import (
    POSTGRES_FTS_SPEC,
    SUPPORTED_ARMS,
    build_fts_index,
    find_candidates_by_arm,
)
from scripts.evaluate_chat_catalog import verified_venues
from scripts.evaluate_menu_index_pilot import DATA, intent_for, location_for
from scripts.import_catalog_menus import REVIEWED, read_reviewed
from scripts.import_restaurant_catalog import SNAPSHOT, read_catalog_rows

P201_CASES = Path(__file__).resolve().parents[1] / "evaluation" / "p201_retrieval_cases.json"
TIMED_ITERATIONS = 5


def _build_engine(catalog_rows: list[dict], dish_rows: list[dict]):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(CatalogRestaurant.__table__.insert(), catalog_rows)
        connection.execute(CatalogDish.__table__.insert(), dish_rows)
        fts_stats = build_fts_index(connection)
    return engine, fts_stats


def _make_dense_filler(center: list[float], count: int, checked_on: date, expires_at: date) -> tuple[list[dict], list[dict]]:
    lat0, lng0 = center
    restaurants: list[dict] = []
    dishes: list[dict] = []
    for idx in range(count):
        rid = f"filler:branch:{idx:03d}"
        # Keep all filler branches strictly within ~50m–220m of the search center.
        offset_lat = ((idx % 10) - 4.5) * 0.0002
        offset_lng = ((idx // 10) - 4.5) * 0.0002
        restaurants.append({
            "id": rid,
            "name": f"Filler Bistro {idx:03d}",
            "lat": lat0 + offset_lat,
            "lng": lng0 + offset_lng,
            "address": f"{100 + idx} Test Ave",
            "cuisine": "cafe",
            "website": "https://example.invalid",
            "listed": True,
            "checked_on": checked_on,
            "phone": None,
            "hours": None,
        })
        for slot in range(1, 5):
            name = f"Filler Toast {slot}"
            dishes.append({
                "restaurant_id": rid,
                "slot": slot,
                "dish_key": f"filler toast {slot}",
                "name": name,
                "family": "toast",
                "source_url": "https://example.invalid/menu",
                "checked_on": checked_on,
                "channel": "published_menu",
                "prices": [{"option": None, "amount_cents": 1100, "currency": "CAD"}],
                "expires_at": expires_at,
                "verified_facts": {"ingredients": ["sourdough", "butter"]},
                "provenance": {"permission_basis": "synthetic_filler"},
            })
    return restaurants, dishes


def _p201_intent(case: dict) -> CravingIntent:
    constraints = [
        {
            "id": f"c{idx}",
            "dimension": "dish_type" if idx == 0 else "ingredient",
            "value": term,
            "polarity": "include",
            "strength": "required",
        }
        for idx, term in enumerate(case["terms"])
    ]
    for idx, excl in enumerate(case.get("exclusions", [])):
        constraints.append({
            "id": f"ex{idx}",
            "dimension": "ingredient",
            "value": excl,
            "polarity": "exclude",
            "strength": "required",
        })
    if case.get("budget"):
        constraints.append({
            "id": "budget",
            "dimension": "price",
            "value": "published price within requested limit",
            "polarity": "include",
            "strength": "required",
        })
    return CravingIntent(
        summary=case["query"],
        constraints=constraints,
        candidate_dishes=[case["terms"][0]],
        search_queries=[{
            "text": case["query"],
            "constraint_ids": [c["id"] for c in constraints if c["dimension"] not in {"price"}],
        }],
    )


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1))))
    return round(ordered[index], 3)


def _build_historical_cases() -> list[dict]:
    cases = json.loads(Path(DATA.with_name("menu_index_holdout.json")).read_text(encoding="utf-8"))
    cases += [
        {"id": "b01", "query": "Thai restaurants nearby", "center": [43.662, -79.382], "terms": ["Thai"], "cuisine": True},
        {"id": "b02", "query": "Italian restaurants near Port Credit", "center": [43.553, -79.588], "terms": ["Italian"], "cuisine": True},
        {"id": "b03", "query": "Boat noodles near Ottawa", "center": [45.42, -75.70], "terms": ["boat noodles"]},
        {"id": "p01", "query": "Three-piece deep-fried gyoza under $9", "center": [43.578, -79.652], "terms": ["gyoza"]},
        {"id": "p02", "query": "16-inch pepperoni pizza under $15", "center": [43.581, -79.575], "terms": ["pepperoni pizza"]},
        {"id": "p03", "query": "12-inch pepperoni pizza at most $14.25", "center": [43.581, -79.575], "terms": ["pepperoni pizza"]},
    ]
    return cases


async def _run_historical_replay(
    catalog_rows: list[dict],
    dish_rows: list[dict],
    provider_rows: dict[str, dict],
    today: date,
) -> dict:
    engine, _ = _build_engine(catalog_rows, dish_rows)
    factory = sessionmaker(engine)
    cases = _build_historical_cases()

    async def replay(case: dict, arm: str) -> dict:
        intent = intent_for(case)
        if case.get("cuisine"):
            intent = intent.model_copy(update={"constraints": [
                intent.constraints[0].model_copy(update={"dimension": "cuisine"})
            ]})
        location = location_for(*case["center"])

        async def retrieve(_intent, area, _pool, **_options):
            return [
                {"place_id": provider_id, **{key: row[key] for key in ("name", "address", "lat", "lng")}, "evidence": []}
                for provider_id, row in provider_rows.items()
                if is_coordinate_in_bounds(row["lat"], row["lng"], area["bounds"])
            ]

        async def enrich(places: list[dict], _intent: CravingIntent):
            for place in places:
                row = provider_rows.get(place["place_id"], {})
                for number, dish in enumerate(row.get("dishes", []), start=1):
                    place["evidence"].append(EvidenceItem(
                        id=f"{place['place_id']}:fixture:{number}", kind="official_menu",
                        label=dish["name"], detail=dish["detail"], source_url=dish["source"], quality=1,
                    ).model_dump())
            return places

        async def extract(_query):
            return intent

        async def assess(parsed, candidates):
            return evidence_ranker._lexical_assessments(parsed, candidates)

        async def arm_lookup(
            parsed_intent: CravingIntent, lat: float, lng: float, radius: int,
            bounds: dict | None, budget: DishBudget | None,
        ) -> list[dict]:
            places, _ = find_candidates_by_arm(
                arm, parsed_intent, lat, lng, radius, bounds, budget,
                session_factory=factory, today=today, capture_diagnostics=False,
            )
            return places

        with (
            patch.object(rag_pipeline, "find_chat_catalog_candidates", arm_lookup),
            patch.object(chat_catalog, "get_session_factory", return_value=factory),
            patch.object(rag_pipeline, "extract_craving_intent", extract),
            patch.object(rag_pipeline, "retrieve_candidate_restaurants", retrieve),
            patch.object(rag_pipeline, "enrich_candidates_with_menu_evidence", enrich),
            patch.object(rag_pipeline, "assess_candidate_evidence", assess),
        ):
            result = await rag_pipeline.generate_recommendations(case["query"], location, use_catalog=True)
        return result["recommendations"]

    per_arm: dict[str, dict] = {}
    baseline_verified: dict[str, set[str]] = {}
    for arm in SUPPORTED_ARMS:
        recs_with_results = 0
        recs_with_menu = 0
        displaced: list[str] = []
        for case in cases:
            recs = await replay(case, arm)
            verified = verified_venues(recs)
            if recs:
                recs_with_results += 1
            if verified:
                recs_with_menu += 1
            if arm == "baseline":
                baseline_verified[case["id"]] = verified
            elif baseline_verified[case["id"]] - verified:
                displaced.append(case["id"])
        per_arm[arm] = {
            "total_cases": len(cases),
            "queries_with_recommendations": recs_with_results,
            "queries_with_menu_evidence": recs_with_menu,
            "queries_with_verified_venues_displaced": displaced,
        }
    engine.dispose()
    return per_arm


async def evaluate() -> dict:
    catalog = {item["id"]: item for item in read_catalog_rows(SNAPSHOT) if item["listed"]}
    reviewed = read_reviewed(REVIEWED, catalog)
    catalog_rows = list(catalog.values())
    dish_rows = [dish for rows in reviewed.values() for dish in rows]
    fixture = json.loads(DATA.read_text(encoding="utf-8"))
    provider_rows = {f"provider-{row['id']}": {**catalog[row["id"]], **row} for row in fixture["restaurants"]}

    spec = json.loads(P201_CASES.read_text(encoding="utf-8"))
    default_today = date.fromisoformat(spec["today"])
    cases = spec["cases"]

    base_engine, fts_stats = _build_engine(catalog_rows, dish_rows)
    base_factory = sessionmaker(base_engine)

    # Pre-build dense-truncation engines (one per distinct filler center).
    dense_engines: dict[tuple[float, float, int], tuple[object, sessionmaker]] = {}
    sample_checked = dish_rows[0]["checked_on"]
    sample_expires = dish_rows[0]["expires_at"]
    for case in cases:
        filler_count = int(case.get("dense_filler_branches") or 0)
        if not filler_count:
            continue
        key = (case["center"][0], case["center"][1], filler_count)
        if key not in dense_engines:
            filler_r, filler_d = _make_dense_filler(case["center"], filler_count, sample_checked, sample_expires)
            eng, _ = _build_engine(catalog_rows + filler_r, dish_rows + filler_d)
            dense_engines[key] = (eng, sessionmaker(eng))

    historical_replay = await _run_historical_replay(catalog_rows, dish_rows, provider_rows, default_today)

    arm_reports: dict[str, dict] = {}
    for arm in SUPPORTED_ARMS:
        families: dict[str, dict] = {}
        all_latencies_ms: list[float] = []
        sample_plans: dict[str, list[str]] = {}
        total_answerable = 0
        total_hits_20 = 0
        total_rr = 0.0
        total_neg_fp = 0
        trunc_300 = 0
        trunc_4 = 0
        trunc_3 = 0

        for case in cases:
            family = case["family"]
            fam_bucket = families.setdefault(family, {
                "answerable_cases": 0,
                "hits_at_20": 0,
                "mrr_sum": 0.0,
                "truncation_losses": {"at_300_scan": 0, "at_4_local_venues": 0, "at_3_displayed": 0},
                "negative_control_false_positives": 0,
            })

            intent = _p201_intent(case)
            budget = parse_dish_budget(case["query"]) if case.get("budget") else None
            location = location_for(*case["center"])
            case_today = date.fromisoformat(case["today_override"]) if case.get("today_override") else default_today
            filler_count = int(case.get("dense_filler_branches") or 0)
            factory = (
                dense_engines[(case["center"][0], case["center"][1], filler_count)][1]
                if filler_count
                else base_factory
            )

            # Timed iterations for latency
            places: list[dict] = []
            diag: dict = {}
            for iter_idx in range(TIMED_ITERATIONS):
                t0 = perf_counter()
                places, diag = find_candidates_by_arm(
                    arm, intent, location["lat"], location["lng"], location["radius"], location["bounds"], budget,
                    session_factory=factory, today=case_today,
                    capture_diagnostics=(iter_idx == TIMED_ITERATIONS - 1),
                )
                all_latencies_ms.append((perf_counter() - t0) * 1000.0)

            if family == "exact_dish" and "standard" not in sample_plans:
                sample_plans["standard"] = diag.get("explain_query_plan", [])
            if family == "dense_truncation" and "dense" not in sample_plans:
                sample_plans["dense"] = diag.get("explain_query_plan", [])

            expected = {tuple(pair) for pair in case["expected_dishes"]}
            pre_cap = [tuple(pair) for pair in diag.get("pre_cap_dish_ids", [])]

            if not expected:
                if places or pre_cap:
                    fam_bucket["negative_control_false_positives"] += 1
                    total_neg_fp += 1
                continue

            fam_bucket["answerable_cases"] += 1
            total_answerable += 1

            rank_found = next((idx + 1 for idx, item in enumerate(pre_cap) if item in expected), None)
            if rank_found is not None:
                fam_bucket["hits_at_20"] += 1
                fam_bucket["mrr_sum"] += 1.0 / rank_found
                total_hits_20 += 1
                total_rr += 1.0 / rank_found
                if rank_found > 4:
                    fam_bucket["truncation_losses"]["at_4_local_venues"] += 1
                    trunc_4 += 1
                if rank_found > 3:
                    fam_bucket["truncation_losses"]["at_3_displayed"] += 1
                    trunc_3 += 1
            elif diag.get("truncated_at_300"):
                fam_bucket["truncation_losses"]["at_300_scan"] += 1
                trunc_300 += 1

        by_family = {}
        for fam_name, bucket in families.items():
            ans = bucket["answerable_cases"]
            by_family[fam_name] = {
                "answerable_cases": ans,
                "hits_at_20": bucket["hits_at_20"],
                "recall_at_20": round(bucket["hits_at_20"] / ans, 4) if ans else None,
                "mrr": round(bucket["mrr_sum"] / ans, 4) if ans else None,
                "truncation_losses": bucket["truncation_losses"],
                "negative_control_false_positives": bucket["negative_control_false_positives"],
            }

        arm_reports[arm] = {
            "summary": {
                "answerable_cases": total_answerable,
                "hits_at_20": total_hits_20,
                "recall_at_20": round(total_hits_20 / total_answerable, 4) if total_answerable else 0.0,
                "mrr": round(total_rr / total_answerable, 4) if total_answerable else 0.0,
                "truncation_losses": {
                    "at_300_scan": trunc_300,
                    "at_4_local_venues": trunc_4,
                    "at_3_displayed": trunc_3,
                },
                "negative_control_false_positives": total_neg_fp,
                "latency_ms": {
                    "p50": _percentile(all_latencies_ms, 50),
                    "p95": _percentile(all_latencies_ms, 95),
                    "iterations_per_case": TIMED_ITERATIONS,
                },
            },
            "by_family": by_family,
            "explain_query_plan": sample_plans,
        }

    base_engine.dispose()
    for eng, _ in dense_engines.values():
        eng.dispose()

    return {
        "work_package": "P2-01",
        "today": default_today.isoformat(),
        "historical_replay_34": historical_replay,
        "arms": arm_reports,
        "fts_index_stats": fts_stats,
        "postgres_fts_spec": POSTGRES_FTS_SPEC,
    }


if __name__ == "__main__":
    rag_pipeline.logger.setLevel(logging.WARNING)
    print(json.dumps(asyncio.run(evaluate()), indent=2))
