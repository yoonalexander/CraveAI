"""Tests for P4-01 hosted rollout verification script and aggregate-only telemetry."""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import Column, MetaData, String, Table, create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.models import CatalogDish, CatalogDishWithdrawal, CatalogRestaurant
from backend.services import chat_catalog, rag_pipeline
from backend.services.catalog_fts import build_fts_index
from backend.services.observability import MAX_STAGE_SAMPLES, PipelineTelemetry, telemetry
from backend.services.recommendation_models import (
    CandidateAssessment,
    CravingIntent,
    EvidenceItem,
    EvidenceLink,
    IntentConstraint,
)
from scripts.verify_hosted_rollout import (
    EXPECTED_GIN_INDEX,
    EXPECTED_REVISION,
    verify_rollout,
)


def _create_rollout_sqlite_db(
    *,
    revision: str = EXPECTED_REVISION,
    today: date = date(2026, 6, 15),
    include_withdrawals: bool = True,
):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    meta = MetaData()
    alembic_version = Table(
        "alembic_version",
        meta,
        Column("version_num", String(64), primary_key=True),
    )
    with engine.begin() as conn:
        alembic_version.create(conn)
        conn.execute(alembic_version.insert().values(version_num=revision))
        CatalogRestaurant.__table__.create(conn)
        CatalogDish.__table__.create(conn)
        if include_withdrawals:
            CatalogDishWithdrawal.__table__.create(conn)

        conn.execute(
            CatalogRestaurant.__table__.insert(),
            [
                {
                    "id": "r1",
                    "name": "Test Noodle House",
                    "address": "100 King St W",
                    "lat": 43.65,
                    "lng": -79.38,
                    "cuisine": "Vietnamese",
                    "website": "https://example.test",
                    "listed": True,
                }
            ],
        )
        conn.execute(
            CatalogDish.__table__.insert(),
            [
                {
                    "restaurant_id": "r1",
                    "slot": 1,
                    "dish_key": "expired pho",
                    "name": "Expired Pho",
                    "family": "noodle soup",
                    "source_url": "https://example.test/menu",
                    "channel": "dine_in",
                    "prices": [],
                    "checked_on": today - timedelta(days=100),
                    "expires_at": today - timedelta(days=10),
                },
                {
                    "restaurant_id": "r1",
                    "slot": 2,
                    "dish_key": "expiring soon ramen",
                    "name": "Expiring Soon Ramen",
                    "family": "noodle soup",
                    "source_url": "https://example.test/menu",
                    "channel": "dine_in",
                    "prices": [],
                    "checked_on": today - timedelta(days=80),
                    "expires_at": today + timedelta(days=10),
                },
                {
                    "restaurant_id": "r1",
                    "slot": 3,
                    "dish_key": "fresh boat noodles",
                    "name": "Fresh Boat Noodles",
                    "family": "noodle soup",
                    "source_url": "https://example.test/menu",
                    "channel": "dine_in",
                    "prices": [],
                    "checked_on": today - timedelta(days=5),
                    "expires_at": today + timedelta(days=85),
                },
                {
                    "restaurant_id": "r1",
                    "slot": 4,
                    "dish_key": "legacy dumplings",
                    "name": "Legacy Dumplings",
                    "family": "dumplings",
                    "source_url": "https://example.test/menu",
                    "channel": "dine_in",
                    "prices": [],
                    "checked_on": today - timedelta(days=120),
                    "expires_at": None,
                },
            ],
        )
    return engine


def test_verify_rollout_sqlite_pass_and_freshness_counts():
    today = date(2026, 6, 15)
    engine = _create_rollout_sqlite_db(revision=EXPECTED_REVISION, today=today)
    try:
        report = verify_rollout(
            engine,
            today=today,
            warn_days=14,
            health_url="https://example.test/api/health",
            http_get=lambda url, timeout: 200,
        )
        assert report["ok"] is True
        assert report["dialect"] == "sqlite"
        assert report["checks"]["alembic_revision"]["status"] == "pass"
        assert report["checks"]["schema_columns_and_tables"]["status"] == "pass"
        assert report["checks"]["postgres_rls_and_grants"]["status"] == "skipped_sqlite"
        assert report["checks"]["postgres_gin_explain"]["status"] == "skipped_sqlite"
        assert report["checks"]["health_endpoint"] == {"status": "pass", "status_code": 200}

        freshness = report["checks"]["catalog_freshness"]
        assert freshness["status"] == "pass"
        assert freshness["total"] == 4
        assert freshness["expired"] == 1
        assert freshness["expiring_soon"] == 1
        assert freshness["active_unexpired"] == 2
        assert freshness["legacy_null_expiry"] == 1
    finally:
        engine.dispose()


def test_verify_rollout_fails_on_0007_revision_and_missing_withdrawals():
    today = date(2026, 6, 15)
    engine = _create_rollout_sqlite_db(
        revision="0007_catalog_menu_index", today=today, include_withdrawals=False
    )
    try:
        report = verify_rollout(engine, today=today)
        assert report["ok"] is False
        assert report["checks"]["alembic_revision"]["status"] == "fail"
        assert report["checks"]["alembic_revision"]["actual"] == "0007_catalog_menu_index"
        schema = report["checks"]["schema_columns_and_tables"]
        assert schema["status"] == "fail"
        assert "catalog_dish_withdrawals" in schema["missing_tables"]
    finally:
        engine.dispose()


def test_verify_rollout_health_503_and_error():
    today = date(2026, 6, 15)
    engine = _create_rollout_sqlite_db(revision=EXPECTED_REVISION, today=today)
    try:
        fail_503 = verify_rollout(
            engine,
            today=today,
            health_url="https://example.test/api/health",
            http_get=lambda url, timeout: 503,
        )
        assert fail_503["ok"] is False
        assert fail_503["checks"]["health_endpoint"] == {"status": "fail", "status_code": 503}

        def boom(url, timeout):
            raise OSError("connection refused")

        fail_err = verify_rollout(
            engine,
            today=today,
            health_url="https://example.test/api/health",
            http_get=boom,
        )
        assert fail_err["ok"] is False
        assert fail_err["checks"]["health_endpoint"]["status"] == "fail"
        assert fail_err["checks"]["health_endpoint"]["error_type"] == "OSError"
    finally:
        engine.dispose()


def _mock_pg_engine(
    *,
    rls_rows,
    grant_rows,
    idx_row,
    plan_json,
):
    conn = MagicMock()

    def execute_side_effect(stmt, params=None):
        sql = str(stmt)
        result = MagicMock()
        if "alembic_version" in sql:
            result.scalars.return_value.all.return_value = [EXPECTED_REVISION]
        elif "pg_class" in sql:
            result.all.return_value = rls_rows
        elif "role_table_grants" in sql:
            result.all.return_value = grant_rows
        elif "pg_indexes" in sql:
            result.first.return_value = idx_row
        elif "EXPLAIN (FORMAT JSON)" in sql:
            result.scalar.return_value = plan_json
        elif "FROM catalog_dishes" in sql:
            result.one.return_value = (10, 1, 2, 7, 2)
        return result

    conn.execute.side_effect = execute_side_effect
    ctx = MagicMock()
    ctx.__enter__.return_value = conn
    ctx.__exit__.return_value = False

    engine = MagicMock()
    engine.dialect.name = "postgresql"
    engine.connect.return_value = ctx
    return engine


def test_verify_rollout_postgres_checks_pass_and_fail(monkeypatch):
    inspector = MagicMock()
    inspector.get_table_names.return_value = [
        "alembic_version",
        "catalog_dishes",
        "catalog_dish_withdrawals",
    ]
    inspector.get_columns.return_value = [
        {"name": "expires_at"},
        {"name": "verified_facts"},
        {"name": "provenance"},
        {"name": "search_vector"},
    ]
    monkeypatch.setattr("scripts.verify_hosted_rollout.inspect", lambda conn: inspector)

    passing_engine = _mock_pg_engine(
        rls_rows=[("catalog_dishes", True), ("catalog_dish_withdrawals", True)],
        grant_rows=[],
        idx_row=(
            EXPECTED_GIN_INDEX,
            f"CREATE INDEX {EXPECTED_GIN_INDEX} ON public.catalog_dishes USING gin (search_vector)",
        ),
        plan_json=[{"Plan": {"Node Type": "Bitmap Index Scan", "Index Name": EXPECTED_GIN_INDEX}}],
    )
    ok_report = verify_rollout(passing_engine, today=date(2026, 6, 15))
    assert ok_report["ok"] is True
    assert ok_report["checks"]["postgres_rls_and_grants"]["status"] == "pass"
    assert ok_report["checks"]["postgres_gin_explain"]["status"] == "pass"
    assert ok_report["checks"]["postgres_gin_explain"]["plan_uses_index"] is True

    failing_engine = _mock_pg_engine(
        rls_rows=[("catalog_dishes", True), ("catalog_dish_withdrawals", False)],
        grant_rows=[("catalog_dish_withdrawals", "anon", "SELECT")],
        idx_row=None,
        plan_json=[{"Plan": {"Node Type": "Seq Scan"}}],
    )
    fail_report = verify_rollout(failing_engine, today=date(2026, 6, 15))
    assert fail_report["ok"] is False
    rls = fail_report["checks"]["postgres_rls_and_grants"]
    assert rls["status"] == "fail"
    assert "catalog_dish_withdrawals" in rls["rls_missing"]
    assert rls["unexpected_grants"][0]["grantee"] == "anon"
    assert fail_report["checks"]["postgres_gin_explain"]["status"] == "fail"


def test_telemetry_bounded_ring_buffer_and_percentiles():
    recorder = PipelineTelemetry()
    for ms in range(1, 251):
        recorder.record_stage("retrieval", float(ms))

    snap = recorder.snapshot()
    stats = snap["stage_durations_ms"]["retrieval"]
    # Last 200 values retained: 51..250
    assert stats["count"] == MAX_STAGE_SAMPLES
    assert stats["p50_ms"] == 150.0
    assert stats["p95_ms"] == 240.0

    recorder.record_fts(used_fts=True, fallback=False)
    recorder.record_fts(used_fts=False, fallback=True)
    snap2 = recorder.snapshot()
    assert snap2["fts_queries_total"] == 1
    assert snap2["fts_fallbacks_total"] == 1

    recorder.reset()
    snap3 = recorder.snapshot()
    assert snap3["requests_total"] == 0
    assert snap3["fts_queries_total"] == 0
    assert snap3["stage_durations_ms"] == {}


def test_rag_pipeline_telemetry_success_abstention_timeout_and_redaction(monkeypatch):
    telemetry.reset()
    secret_query = "SECRET_CRAVING_TOKEN_XYZ spicy ramen"
    secret_user_id = "user-uuid-should-never-appear"
    secret_lat = 43.651234
    secret_lng = -79.383214
    location = {"lat": secret_lat, "lng": secret_lng, "radius": 3000, "user_id": secret_user_id}

    intent = CravingIntent(
        summary="spicy ramen",
        constraints=[
            IntentConstraint(
                id="c1",
                dimension="dish_type",
                value="ramen",
                polarity="include",
                strength="required",
            )
        ],
        candidate_dishes=["ramen"],
        search_queries=[{"text": "ramen", "constraint_ids": ["c1"]}],
    )
    candidate = {
        "place_id": "place-secret-id-999",
        "name": "Secret Ramen Shop",
        "lat": secret_lat,
        "lng": secret_lng,
        "address": "123 Secret St",
        "evidence": [
            EvidenceItem(
                id="e1",
                kind="official_menu",
                label="Spicy Ramen",
                source_url="https://example.test/menu",
                quality=1.0,
                declared_constraint_ids=["c1"],
            ).model_dump()
        ],
    }

    async def fake_extract(_q):
        return intent

    async def fake_enrich(cands, _intent):
        return cands

    async def fake_assess(_intent, cands):
        return [
            CandidateAssessment(
                place_id=cands[0]["place_id"],
                links=[
                    EvidenceLink(
                        evidence_id="e1",
                        constraint_ids=["c1"],
                        stance="supports",
                    )
                ],
            )
        ]

    # 1. Success
    async def fake_retrieve_ok(_intent, _loc, _places, places_count=None):
        if places_count is not None:
            places_count.attempts += 2
        return [dict(candidate)]

    monkeypatch.setattr(rag_pipeline, "extract_craving_intent", fake_extract)
    monkeypatch.setattr(rag_pipeline, "retrieve_candidate_restaurants", fake_retrieve_ok)
    monkeypatch.setattr(rag_pipeline, "enrich_candidates_with_menu_evidence", fake_enrich)
    monkeypatch.setattr(rag_pipeline, "assess_candidate_evidence", fake_assess)
    monkeypatch.setattr(
        rag_pipeline,
        "get_settings",
        lambda: SimpleNamespace(
            CHAT_CATALOG_PILOT_ENABLED=False,
            SESSION_CONSTRAINTS_ENABLED=True,
        ),
    )

    ok_res = asyncio.run(rag_pipeline.generate_recommendations(secret_query, location, use_catalog=False))
    assert len(ok_res["recommendations"]) == 1

    # 2. Abstention (no candidates)
    async def fake_retrieve_empty(_intent, _loc, _places, places_count=None):
        if places_count is not None:
            places_count.attempts += 1
        return []

    monkeypatch.setattr(rag_pipeline, "retrieve_candidate_restaurants", fake_retrieve_empty)
    empty_res = asyncio.run(rag_pipeline.generate_recommendations(secret_query, location, use_catalog=False))
    assert empty_res["recommendations"] == []

    # 3. Timeout
    async def fake_retrieve_timeout(_intent, _loc, _places, places_count=None):
        raise TimeoutError()

    monkeypatch.setattr(rag_pipeline, "retrieve_candidate_restaurants", fake_retrieve_timeout)
    timeout_res = asyncio.run(rag_pipeline.generate_recommendations(secret_query, location, use_catalog=False))
    assert timeout_res["recommendations"] == []

    snap = telemetry.snapshot()
    assert snap["requests_total"] == 3
    assert snap["recommendations_returned"] == 1
    assert snap["abstentions_total"] == 1
    assert snap["timeouts_total"] == 1
    assert snap["errors_total"] == 0
    assert snap["places_attempts_total"] == 3
    assert "total" in snap["stage_durations_ms"]
    assert snap["stage_durations_ms"]["total"]["count"] == 3

    # Assert zero leakage of prompts, coordinates, place IDs, or user identifiers.
    serialized = json.dumps(snap)
    for forbidden in (
        secret_query,
        "SECRET_CRAVING_TOKEN_XYZ",
        "ramen",
        secret_user_id,
        "place-secret-id-999",
        "Secret Ramen Shop",
        str(secret_lat),
        str(secret_lng),
        "43.65",
        "-79.38",
    ):
        assert forbidden not in serialized


def test_chat_catalog_fts_hit_and_fallback_telemetry(monkeypatch):
    telemetry.reset()
    today = date(2026, 6, 15)

    def _make_engine(*, with_fts: bool):
        eng = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        with eng.begin() as conn:
            CatalogRestaurant.__table__.create(conn)
            CatalogDish.__table__.create(conn)
            conn.execute(
                CatalogRestaurant.__table__.insert(),
                [
                    {
                        "id": "r1",
                        "name": "Noodle Spot",
                        "address": "10 Main St",
                        "lat": 43.65,
                        "lng": -79.38,
                        "cuisine": "Thai",
                        "website": "https://example.test",
                        "listed": True,
                    }
                ],
            )
            conn.execute(
                CatalogDish.__table__.insert(),
                [
                    {
                        "restaurant_id": "r1",
                        "slot": 1,
                        "dish_key": "thai chicken noodles",
                        "name": "Thai Chicken Noodles",
                        "family": "noodle soup",
                        "source_url": "https://example.test/menu",
                        "channel": "dine_in",
                        "prices": [],
                        "checked_on": today,
                        "expires_at": today + timedelta(days=90),
                    }
                ],
            )
            if with_fts:
                build_fts_index(conn)
        return eng

    from backend.services.restaurant_catalog import catalog_area_query

    area = catalog_area_query(43.65, -79.38, 2000, None)

    # FTS hit
    eng_fts = _make_engine(with_fts=True)
    try:
        with sessionmaker(eng_fts)() as db:
            rows, used_fts = chat_catalog._fetch_food_rows(db, area, today, ["noodles"], True)
            assert used_fts is True
            assert len(rows) == 1
    finally:
        eng_fts.dispose()

    # Fallback: missing FTS table
    eng_no_fts = _make_engine(with_fts=False)
    try:
        with sessionmaker(eng_no_fts)() as db:
            rows, used_fts = chat_catalog._fetch_food_rows(db, area, today, ["noodles"], True)
            assert used_fts is False
            assert len(rows) == 1
    finally:
        eng_no_fts.dispose()

    # Fallback: simulated SQLAlchemy error
    eng_err = _make_engine(with_fts=True)
    try:
        def boom(_session):
            raise OperationalError("SELECT 1", {}, Exception("fts boom"))

        monkeypatch.setattr(chat_catalog, "has_sqlite_fts_table", boom)
        with sessionmaker(eng_err)() as db:
            rows, used_fts = chat_catalog._fetch_food_rows(db, area, today, ["noodles"], True)
            assert used_fts is False
            assert len(rows) == 1
    finally:
        eng_err.dispose()

    snap = telemetry.snapshot()
    assert snap["fts_queries_total"] == 1
    assert snap["fts_fallbacks_total"] == 2
