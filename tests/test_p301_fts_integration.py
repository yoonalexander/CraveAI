"""Tests for Work Package P3-01: Conditional FTS integration."""
from __future__ import annotations

import asyncio
from datetime import date
import json
import logging
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.models import CatalogDish, CatalogDishWithdrawal, CatalogMenuCheck, CatalogRestaurant
from backend.services import chat_catalog, rag_pipeline
from backend.services.catalog_fts import FTS_TABLE, build_fts_index, has_sqlite_fts_table, sanitize_fts_query
from backend.services.dish_budget import parse_dish_budget
from backend.services.recommendation_models import CravingIntent
from scripts import evaluate_retrieval_comparison as eval_script
from scripts.evaluate_menu_index_pilot import location_for
from scripts.import_catalog_menus import REVIEWED, import_index, read_reviewed
from scripts.import_restaurant_catalog import SNAPSHOT, read_catalog_rows

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BLIND_CASES_PATH = PROJECT_ROOT / "evaluation" / "p301_blind_cases.json"


def _load_seed():
    catalog = {item["id"]: item for item in read_catalog_rows(SNAPSHOT) if item["listed"]}
    reviewed = read_reviewed(REVIEWED, catalog)
    catalog_rows = [catalog[rid] for rid in reviewed]
    dish_rows = [dish for rows in reviewed.values() for dish in rows]
    spec = json.loads(BLIND_CASES_PATH.read_text(encoding="utf-8"))
    return catalog, reviewed, catalog_rows, dish_rows, spec


def _make_intent(case: dict) -> CravingIntent:
    constraints = [
        {"id": f"c{idx}", "dimension": "dish_type", "value": term, "polarity": "include", "strength": "required"}
        for idx, term in enumerate(case.get("terms", ()))
    ]
    for idx, excl in enumerate(case.get("exclusions", ())):
        constraints.append(
            {"id": f"x{idx}", "dimension": "ingredient", "value": excl, "polarity": "exclude", "strength": "required"}
        )
    if case.get("budget"):
        constraints.append(
            {"id": "budget", "dimension": "price", "value": "under budget", "polarity": "include", "strength": "required"}
        )
    return CravingIntent(
        summary=case["query"],
        constraints=constraints,
        candidate_dishes=list(case.get("terms", ())),
        search_queries=[{"text": case["query"], "constraint_ids": [c["id"] for c in constraints if c["polarity"] == "include"]}],
    )


def _create_sqlite_catalog(catalog_rows, dish_rows, *, with_fts: bool = True, with_withdrawals: bool = True):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as conn:
        CatalogRestaurant.__table__.create(conn)
        CatalogMenuCheck.__table__.create(conn)
        CatalogDish.__table__.create(conn)
        if with_withdrawals:
            CatalogDishWithdrawal.__table__.create(conn)
        conn.execute(CatalogRestaurant.__table__.insert(), catalog_rows)
        conn.execute(CatalogDish.__table__.insert(), dish_rows)
        if with_fts:
            build_fts_index(conn)
    return engine, sessionmaker(engine)


@pytest.fixture(scope="module")
def fts_env():
    catalog, reviewed, catalog_rows, dish_rows, spec = _load_seed()
    engine, factory = _create_sqlite_catalog(catalog_rows, dish_rows, with_fts=True)
    yield {
        "catalog": catalog,
        "reviewed": reviewed,
        "catalog_rows": catalog_rows,
        "dish_rows": dish_rows,
        "spec": spec,
        "engine": engine,
        "factory": factory,
    }
    engine.dispose()


def _extract_matches(candidates: list[dict]) -> set[tuple[str, str, str]]:
    found: set[tuple[str, str, str]] = set()
    for place in candidates:
        for ev in place.get("evidence", ()):
            if ev.get("kind") == "official_menu":
                found.add((place["place_id"], ev["label"], ev["source_url"]))
    return found


def test_p301_blind_cases_citations_and_accuracy(fts_env, monkeypatch):
    spec = fts_env["spec"]
    default_today = date.fromisoformat(spec["today"])
    cases = spec["cases"]
    assert 16 <= len(cases) <= 18

    sample_checked = fts_env["dish_rows"][0]["checked_on"]
    sample_expires = fts_env["dish_rows"][0]["expires_at"]
    monkeypatch.setattr(chat_catalog, "get_settings", lambda: SimpleNamespace(
        CATALOG_VERIFIED_FACTS_ENABLED=True,
        CATALOG_FTS_ENABLED=True,
    ))

    for case in cases:
        today = date.fromisoformat(case["today_override"]) if case.get("today_override") else default_today
        monkeypatch.setattr(chat_catalog, "_today", lambda t=today: t)

        filler_count = case.get("dense_filler_branches")
        if filler_count:
            filler_r, filler_d = eval_script._make_dense_filler(
                case["center"], filler_count, sample_checked, sample_expires
            )
            dense_engine, dense_factory = _create_sqlite_catalog(
                fts_env["catalog_rows"] + filler_r, fts_env["dish_rows"] + filler_d, with_fts=True
            )
            try:
                monkeypatch.setattr(chat_catalog, "get_session_factory", lambda f=dense_factory: f)
                intent = _make_intent(case)
                budget = parse_dish_budget(case["query"]) if case.get("budget") else None
                area = location_for(*case["center"])
                candidates = asyncio.run(chat_catalog.find_chat_catalog_candidates(
                    intent, *case["center"], area["radius"], area["bounds"], budget
                ))
            finally:
                dense_engine.dispose()
        else:
            monkeypatch.setattr(chat_catalog, "get_session_factory", lambda: fts_env["factory"])
            intent = _make_intent(case)
            budget = parse_dish_budget(case["query"]) if case.get("budget") else None
            area = location_for(*case["center"])
            candidates = asyncio.run(chat_catalog.find_chat_catalog_candidates(
                intent, *case["center"], area["radius"], area["bounds"], budget
            ))

        expected = {
            (e["branch_id"], e["dish_name"], e["source_url"])
            for e in case["expected"]
        }
        actual = _extract_matches(candidates)
        if not expected:
            assert actual == set(), f"False positive on negative control {case['id']}: {actual}"
        else:
            assert expected <= actual, f"Missing expected citation on {case['id']}: expected={expected}, actual={actual}"


def test_missing_fts_table_falls_back_to_baseline(monkeypatch):
    _, _, catalog_rows, dish_rows, spec = _load_seed()
    engine, factory = _create_sqlite_catalog(catalog_rows, dish_rows, with_fts=False)
    try:
        with engine.connect() as conn:
            assert has_sqlite_fts_table(conn) is False
        monkeypatch.setattr(chat_catalog, "get_session_factory", lambda: factory)
        monkeypatch.setattr(chat_catalog, "_today", lambda: date.fromisoformat(spec["today"]))
        monkeypatch.setattr(chat_catalog, "get_settings", lambda: SimpleNamespace(
            CATALOG_VERIFIED_FACTS_ENABLED=True,
            CATALOG_FTS_ENABLED=True,
        ))
        case = spec["cases"][0]  # Thai Chicken Wings
        area = location_for(*case["center"])
        candidates = asyncio.run(chat_catalog.find_chat_catalog_candidates(
            _make_intent(case), *case["center"], area["radius"], area["bounds"], parse_dish_budget(case["query"])
        ))
        actual = _extract_matches(candidates)
        assert ("osm:node:5718263121", "Thai Chicken Wings", "https://bangkokgarden.ca/toronto-thai-food-menu/") in actual
    finally:
        engine.dispose()


def test_simulated_fts_sql_error_rolls_back_logs_redacted_and_falls_back(fts_env, monkeypatch, caplog):
    spec = fts_env["spec"]
    case = spec["cases"][0]  # Thai Chicken Wings
    secret_query_token = "Thai Chicken Wings"
    monkeypatch.setattr(chat_catalog, "get_session_factory", lambda: fts_env["factory"])
    monkeypatch.setattr(chat_catalog, "_today", lambda: date.fromisoformat(spec["today"]))
    monkeypatch.setattr(chat_catalog, "get_settings", lambda: SimpleNamespace(
        CATALOG_VERIFIED_FACTS_ENABLED=True,
        CATALOG_FTS_ENABLED=True,
    ))

    def boom(_session):
        raise OperationalError("SELECT 1", {}, Exception("fts5 index corrupted"))

    monkeypatch.setattr(chat_catalog, "has_sqlite_fts_table", boom)
    area = location_for(*case["center"])
    with caplog.at_level(logging.WARNING, logger="backend.services.chat_catalog"):
        candidates = asyncio.run(chat_catalog.find_chat_catalog_candidates(
            _make_intent(case), *case["center"], area["radius"], area["bounds"], parse_dish_budget(case["query"])
        ))

    actual = _extract_matches(candidates)
    assert ("osm:node:5718263121", "Thai Chicken Wings", "https://bangkokgarden.ca/toronto-thai-food-menu/") in actual
    warnings = [rec.getMessage() for rec in caplog.records if "fts_fallback" in rec.getMessage()]
    assert warnings == ["chat_catalog fts_fallback dialect=sqlite"]
    assert secret_query_token not in warnings[0]


def test_fts_disabled_flag_bypasses_fts_and_uses_baseline(fts_env, monkeypatch):
    spec = fts_env["spec"]
    case = spec["cases"][0]
    monkeypatch.setattr(chat_catalog, "get_session_factory", lambda: fts_env["factory"])
    monkeypatch.setattr(chat_catalog, "_today", lambda: date.fromisoformat(spec["today"]))
    monkeypatch.setattr(chat_catalog, "get_settings", lambda: SimpleNamespace(
        CATALOG_VERIFIED_FACTS_ENABLED=True,
        CATALOG_FTS_ENABLED=False,
    ))

    def should_not_be_called(_session):
        raise AssertionError("has_sqlite_fts_table should not be called when CATALOG_FTS_ENABLED=False")

    monkeypatch.setattr(chat_catalog, "has_sqlite_fts_table", should_not_be_called)
    area = location_for(*case["center"])
    candidates = asyncio.run(chat_catalog.find_chat_catalog_candidates(
        _make_intent(case), *case["center"], area["radius"], area["bounds"], parse_dish_budget(case["query"])
    ))
    actual = _extract_matches(candidates)
    assert ("osm:node:5718263121", "Thai Chicken Wings", "https://bangkokgarden.ca/toronto-thai-food-menu/") in actual


def test_google_places_503_outage_still_returns_fts_catalog_citations(fts_env, monkeypatch):
    import httpx
    from backend.services import restaurant_retrieval

    spec = fts_env["spec"]
    case = next(c for c in spec["cases"] if c["id"] == "b01")
    monkeypatch.setattr(chat_catalog, "get_session_factory", lambda: fts_env["factory"])
    monkeypatch.setattr(chat_catalog, "_today", lambda: date.fromisoformat(spec["today"]))
    monkeypatch.setattr(chat_catalog, "get_settings", lambda: SimpleNamespace(
        CATALOG_VERIFIED_FACTS_ENABLED=True,
        CATALOG_FTS_ENABLED=True,
    ))
    monkeypatch.setattr(rag_pipeline, "get_settings", lambda: SimpleNamespace(
        CHAT_CATALOG_PILOT_ENABLED=True,
        SESSION_CONSTRAINTS_ENABLED=True,
    ))
    monkeypatch.setattr(restaurant_retrieval, "get_settings", lambda: SimpleNamespace(
        GOOGLE_API_KEY="test-key-for-503-outage",
    ))

    async def mock_extract_intent(query):
        return _make_intent(case)

    async def mock_places_503(*args, **kwargs):
        request = httpx.Request("POST", restaurant_retrieval.PLACES_TEXT_SEARCH_URL)
        response = httpx.Response(503, request=request)
        raise httpx.HTTPStatusError("503 Service Unavailable", request=request, response=response)

    async def mock_legacy_empty(*args, **kwargs):
        return {}

    async def mock_no_assess(intent, candidates):
        return []

    monkeypatch.setattr(rag_pipeline, "extract_craving_intent", mock_extract_intent)
    monkeypatch.setattr(restaurant_retrieval, "_search_text", mock_places_503)
    monkeypatch.setattr(restaurant_retrieval, "_legacy_provider_fallback", mock_legacy_empty)
    monkeypatch.setattr(rag_pipeline, "assess_candidate_evidence", mock_no_assess)

    area = location_for(*case["center"])
    result = asyncio.run(rag_pipeline.generate_recommendations(
        case["query"],
        location={"lat": case["center"][0], "lng": case["center"][1], "radius": area["radius"], "bounds": area["bounds"]},
    ))
    recs = result.get("recommendations", [])
    assert len(recs) >= 1
    expected = case["expected"][0]
    card = next(r for r in recs if r["place_id"] == expected["branch_id"])
    assert expected["dish_name"] in card["matching_dishes"]
    assert any(
        ev.get("type") == "official_menu"
        and ev.get("label") == expected["dish_name"]
        and ev.get("source_url") == expected["source_url"]
        for ev in card.get("evidence", ())
    )


@pytest.mark.parametrize(
    "hostile",
    [
        'foo" OR NOT NEAR(bar, 1) * ^ : ()',
        "*** ^^^ ::: () \"\"\"",
        "'; DROP TABLE catalog_dishes_fts; --",
    ],
)
def test_hostile_fts_syntax_sanitized_zero_exceptions(fts_env, monkeypatch, hostile):
    assert isinstance(sanitize_fts_query([hostile]), str)
    monkeypatch.setattr(chat_catalog, "get_session_factory", lambda: fts_env["factory"])
    monkeypatch.setattr(chat_catalog, "_today", lambda: date.fromisoformat(fts_env["spec"]["today"]))
    monkeypatch.setattr(chat_catalog, "get_settings", lambda: SimpleNamespace(
        CATALOG_VERIFIED_FACTS_ENABLED=True,
        CATALOG_FTS_ENABLED=True,
    ))
    intent = CravingIntent(
        summary=hostile,
        constraints=[{"id": "c0", "dimension": "dish_type", "value": hostile, "polarity": "include", "strength": "required"}],
        candidate_dishes=[hostile],
        search_queries=[{"text": hostile, "constraint_ids": ["c0"]}],
    )
    area = location_for(43.6578, -79.3828)
    result = asyncio.run(chat_catalog.find_chat_catalog_candidates(
        intent, 43.6578, -79.3828, area["radius"], area["bounds"], None
    ))
    assert isinstance(result, list)


def test_import_withdrawal_immediately_removes_dish_from_sqlite_fts(monkeypatch):
    catalog, reviewed, catalog_rows, dish_rows, spec = _load_seed()
    engine, factory = _create_sqlite_catalog(catalog_rows, dish_rows, with_fts=True, with_withdrawals=True)
    try:
        checks = [
            {
                "restaurant_id": rid,
                "outcome": "candidates" if rid in reviewed else "no_readable_dishes",
                "candidates": len(reviewed.get(rid, ())),
                "checked_on": date(2026, 11, 21),
                "documents": 1,
                "issues": [],
            }
            for rid in catalog
        ]
        # Seed all listed restaurants so import_index active check matches.
        existing_ids = set(catalog_rows[i]["id"] for i in range(len(catalog_rows)))
        missing_rows = [row for rid, row in catalog.items() if rid not in existing_ids]
        with engine.begin() as conn:
            if missing_rows:
                conn.execute(CatalogRestaurant.__table__.insert(), missing_rows)
            # Confirm Takoyaki is present in FTS before withdrawal.
            before = conn.execute(
                text(f"SELECT COUNT(*) FROM {FTS_TABLE} WHERE {FTS_TABLE} MATCH :q"),
                {"q": '"takoyaki"'},
            ).scalar_one()
            assert before == 1

            # Import withdrawal for Takoyaki.
            import_index(
                conn,
                checks,
                reviewed,
                withdrawals=[{
                    "restaurant_id": "osm:node:3748566733",
                    "dish_key": "takoyaki",
                    "withdrawn_on": date(2026, 12, 29),
                    "reason": "menu_removed_test",
                }],
            )
            after = conn.execute(
                text(f"SELECT COUNT(*) FROM {FTS_TABLE} WHERE {FTS_TABLE} MATCH :q"),
                {"q": '"takoyaki"'},
            ).scalar_one()
            assert after == 0
    finally:
        engine.dispose()


def test_migration_0009_sqlite_roundtrip(tmp_path, monkeypatch):
    from alembic import command
    from alembic.config import Config as AlembicConfig
    import backend.config as app_config
    import backend.database as app_db

    db_path = tmp_path / "rehearsal.sqlite3"
    db_url = f"sqlite:///{db_path.as_posix()}"
    disposable_engine = create_engine(db_url)
    monkeypatch.setattr(app_config, "get_settings", lambda: SimpleNamespace(DATABASE_URL=db_url))
    monkeypatch.setattr(app_db, "get_engine", lambda: disposable_engine)

    alembic_cfg = AlembicConfig()
    alembic_cfg.set_main_option("script_location", "backend/migrations")
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)

    try:
        # 0001_supabase_security contains PostgreSQL-only auth.users DDL, so start SQLite at 0007.
        with disposable_engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE catalog_restaurants (id VARCHAR(40) PRIMARY KEY, name VARCHAR(250) NOT NULL, "
                "lat FLOAT NOT NULL, lng FLOAT NOT NULL, address VARCHAR(300) NOT NULL, "
                "cuisine VARCHAR(250) NOT NULL, website VARCHAR(500) NOT NULL, "
                "listed BOOLEAN NOT NULL DEFAULT 1, checked_on DATE, phone VARCHAR(40), hours VARCHAR(500))"
            )
            connection.exec_driver_sql(
                "CREATE TABLE catalog_menu_checks (restaurant_id VARCHAR(40) PRIMARY KEY "
                "REFERENCES catalog_restaurants(id), checked_on DATE NOT NULL, outcome VARCHAR(24) NOT NULL, "
                "candidates INTEGER NOT NULL, documents JSON NOT NULL, issues JSON NOT NULL)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE catalog_dishes (restaurant_id VARCHAR(40) NOT NULL "
                "REFERENCES catalog_restaurants(id), slot INTEGER NOT NULL, dish_key VARCHAR(160) NOT NULL, "
                "name VARCHAR(160) NOT NULL, family VARCHAR(160) NOT NULL, source_url VARCHAR(500) NOT NULL, "
                "checked_on DATE NOT NULL, channel VARCHAR(20) NOT NULL, prices JSON NOT NULL, "
                "PRIMARY KEY (restaurant_id, slot), UNIQUE (restaurant_id, dish_key), "
                "CHECK (slot BETWEEN 1 AND 10))"
            )
        command.stamp(alembic_cfg, "0007_catalog_menu_index")
        command.upgrade(alembic_cfg, "0008_catalog_dish_evidence")
        command.upgrade(alembic_cfg, "0009_catalog_dish_fts")
        command.downgrade(alembic_cfg, "0008_catalog_dish_evidence")
        command.upgrade(alembic_cfg, "0009_catalog_dish_fts")
    finally:
        disposable_engine.dispose()


def test_migration_0009_postgres_offline_sql_generation():
    import os
    pg_env = {**os.environ, "DATABASE_URL": "postgresql+psycopg://user:pass@localhost:5432/craveai"}

    up = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "0008_catalog_dish_evidence:0009_catalog_dish_fts", "--sql"],
        cwd=str(PROJECT_ROOT),
        env=pg_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert up.returncode == 0, f"upgrade --sql failed:\n{up.stdout}\n{up.stderr}"
    assert "GENERATED ALWAYS AS" in up.stdout
    assert "USING GIN" in up.stdout
    assert "ix_catalog_dishes_search_vector" in up.stdout

    down = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "0009_catalog_dish_fts:0008_catalog_dish_evidence", "--sql"],
        cwd=str(PROJECT_ROOT),
        env=pg_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert down.returncode == 0, f"downgrade --sql failed:\n{down.stdout}\n{down.stderr}"
    drop_idx = down.stdout.find("DROP INDEX IF EXISTS ix_catalog_dishes_search_vector")
    drop_col = down.stdout.find("DROP COLUMN IF EXISTS search_vector")
    assert drop_idx != -1, f"Missing DROP INDEX in:\n{down.stdout}"
    assert drop_col != -1, f"Missing DROP COLUMN in:\n{down.stdout}"
    assert drop_idx < drop_col, "DROP INDEX must precede DROP COLUMN"
