"""Tests for P1-04 approved menu evidence: schema, TTL, withdrawals, option scoping, and flag rollback."""
from __future__ import annotations

import asyncio
from datetime import date, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

from alembic import command
from alembic.config import Config as AlembicConfig
import pytest
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database import Base
from backend.models import CatalogDish, CatalogDishWithdrawal, CatalogRestaurant
from backend.services import chat_catalog
from backend.services.dish_budget import parse_dish_budget
from backend.services.recommendation_models import CravingIntent, IntentConstraint
from scripts.evaluate_menu_index_pilot import intent_for, location_for
from scripts.import_catalog_menus import (
    DEFAULT_DISH_TTL_DAYS,
    REVIEWED,
    import_index,
    read_reviewed,
    read_withdrawals,
)
from scripts.import_restaurant_catalog import SNAPSHOT, read_catalog_rows, refresh_catalog


def _active_catalog() -> dict[str, dict]:
    return {row["id"]: row for row in read_catalog_rows(SNAPSHOT) if row["listed"]}


def _make_checks(ids: list[str], checked_on: str = "2026-11-21", candidates_map: dict[str, int] | None = None) -> list[dict]:
    counts = candidates_map or {}
    return [
        {
            "restaurant_id": restaurant_id,
            "checked_on": date.fromisoformat(checked_on),
            "outcome": "candidates" if counts.get(restaurant_id, 0) > 0 else "no_readable_dishes",
            "candidates": counts.get(restaurant_id, 0),
            "documents": {},
            "issues": {},
        }
        for restaurant_id in ids
    ]


def _seed_engine(branch_ids: list[str] | None = None):
    active = _active_catalog()
    reviewed = read_reviewed(REVIEWED, active)
    selected_ids = branch_ids or list(reviewed.keys())
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(CatalogRestaurant.__table__.insert(), [active[key] for key in selected_ids])
        connection.execute(
            CatalogDish.__table__.insert(),
            [dish for key in selected_ids for dish in reviewed.get(key, [])],
        )
    return engine


def test_alembic_0008_upgrade_downgrade_reupgrade(tmp_path: Path, monkeypatch):
    import backend.config as app_config
    import backend.database as app_db

    db_path = tmp_path / "p104_migration.sqlite3"
    db_url = f"sqlite:///{db_path.as_posix()}"
    disposable_engine = create_engine(db_url)
    monkeypatch.setattr(app_config, "get_settings", lambda: SimpleNamespace(DATABASE_URL=db_url))
    monkeypatch.setattr(app_db, "get_engine", lambda: disposable_engine)

    # Invoke Alembic without alembic.ini so fileConfig does not disable existing loggers.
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

        command.upgrade(alembic_cfg, "head")
        inspector = inspect(disposable_engine)
        dish_cols = {col["name"] for col in inspector.get_columns("catalog_dishes")}
        assert {"expires_at", "verified_facts", "provenance"} <= dish_cols
        assert inspector.has_table("catalog_dish_withdrawals")
        tombstone_cols = {col["name"] for col in inspector.get_columns("catalog_dish_withdrawals")}
        assert {"restaurant_id", "dish_key", "withdrawn_on", "reason"} <= tombstone_cols

        command.downgrade(alembic_cfg, "0007_catalog_menu_index")
        inspector = inspect(disposable_engine)
        dish_cols = {col["name"] for col in inspector.get_columns("catalog_dishes")}
        assert not ({"expires_at", "verified_facts", "provenance"} & dish_cols)
        assert not inspector.has_table("catalog_dish_withdrawals")

        command.upgrade(alembic_cfg, "head")
        inspector = inspect(disposable_engine)
        dish_cols = {col["name"] for col in inspector.get_columns("catalog_dishes")}
        assert {"expires_at", "verified_facts", "provenance"} <= dish_cols
        assert inspector.has_table("catalog_dish_withdrawals")
    finally:
        disposable_engine.dispose()


def test_reviewed_seed_has_90_day_ttl_and_approved_provenance():
    active = _active_catalog()
    reviewed = read_reviewed(REVIEWED, active)
    assert len(reviewed) == 12
    assert sum(len(rows) for rows in reviewed.values()) == 48

    caprese = next(row for row in reviewed["osm:node:13668069846"] if row["name"] == "Caprese Salad")
    assert caprese["checked_on"] == date(2026, 11, 21)
    assert caprese["expires_at"] == date(2026, 11, 21) + timedelta(days=DEFAULT_DISH_TTL_DAYS)
    assert caprese["verified_facts"] == {"ingredients": ["tomatoes", "mozzarella", "basil"]}
    assert caprese["provenance"]["permission_basis"] == "reviewed_official_menu"
    assert len(caprese["provenance"]["content_hash"]) == 64

    gyoza = next(row for row in reviewed["osm:node:3748566733"] if row["name"] == "Gyoza")
    assert gyoza["expires_at"] == date(2027, 2, 19)
    assert "ingredients" not in gyoza["verified_facts"]
    assert gyoza["verified_facts"]["option_ingredients"]["Deep-fried 3 pieces"] == ["pork"]
    assert gyoza["verified_facts"]["option_ingredients"]["Deep-fried vegetable 6 pieces"] == ["vegetable"]


def test_expiry_filters_only_expired_dishes(monkeypatch):
    branch_id = "osm:node:13668069846"
    engine = _seed_engine([branch_id])
    try:
        session_factory = sessionmaker(engine)
        monkeypatch.setattr(chat_catalog, "get_session_factory", lambda: session_factory)
        intent = intent_for({"query": "Pepperoni pizza under $15", "terms": ["pepperoni pizza"], "under": 1500})
        budget = parse_dish_budget("Pepperoni pizza under $15")
        area = location_for(43.581, -79.575)

        # Unexpired (expires_at == today) is returned.
        monkeypatch.setattr(chat_catalog, "_today", lambda: date(2027, 2, 19))
        candidates = asyncio.run(chat_catalog.find_chat_catalog_candidates(
            intent, 43.581, -79.575, area["radius"], area["bounds"], budget,
        ))
        assert len(candidates) == 1

        # Expired (expires_at < today) is excluded.
        monkeypatch.setattr(chat_catalog, "_today", lambda: date(2027, 2, 20))
        candidates = asyncio.run(chat_catalog.find_chat_catalog_candidates(
            intent, 43.581, -79.575, area["radius"], area["bounds"], budget,
        ))
        assert candidates == []

        # Legacy row with expires_at is None remains readable.
        with engine.begin() as connection:
            connection.execute(
                CatalogDish.__table__.update()
                .where(CatalogDish.restaurant_id == branch_id, CatalogDish.name == "Pepperoni Pizza")
                .values(expires_at=None)
            )
        candidates = asyncio.run(chat_catalog.find_chat_catalog_candidates(
            intent, 43.581, -79.575, area["radius"], area["bounds"], budget,
        ))
        assert len(candidates) == 1
    finally:
        engine.dispose()


def test_withdrawal_hard_deletes_and_blocks_stale_reimport():
    kamen_id = "osm:node:3748566733"
    mama_id = "osm:node:13668069846"
    active = {row["id"]: row for row in read_catalog_rows(SNAPSHOT) if row["id"] in {kamen_id, mama_id}}
    reviewed = {key: rows for key, rows in read_reviewed(REVIEWED, _active_catalog()).items() if key in active}
    checks = _make_checks(list(active.keys()), candidates_map={kamen_id: 6, mama_id: 3})

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        refresh_catalog(connection, list(active.values()))
        import_index(connection, checks, reviewed)

        # Single-dish withdrawal removes Gyoza and writes tombstone.
        single_withdrawal = [{
            "restaurant_id": kamen_id, "dish_key": "gyoza",
            "withdrawn_on": date(2026, 12, 1), "reason": "owner_requested",
        }]
        import_index(connection, checks, reviewed, single_withdrawal)
        kamen_dishes = connection.scalars(
            select(CatalogDish.dish_key).where(CatalogDish.restaurant_id == kamen_id)
        ).all()
        assert "gyoza" not in kamen_dishes
        assert len(kamen_dishes) == 5
        tombstone = connection.execute(
            select(CatalogDishWithdrawal.withdrawn_on).where(
                CatalogDishWithdrawal.restaurant_id == kamen_id,
                CatalogDishWithdrawal.dish_key == "gyoza",
            )
        ).scalar_one()
        assert tombstone == date(2026, 12, 1)

        # Re-importing the older seed (checked_on=2026-11-21) cannot resurrect Gyoza.
        import_index(connection, checks, reviewed)
        kamen_dishes = connection.scalars(
            select(CatalogDish.dish_key).where(CatalogDish.restaurant_id == kamen_id)
        ).all()
        assert "gyoza" not in kamen_dishes

        # Strictly newer reviewed record (checked_on > withdrawn_on) can re-import Gyoza.
        newer_reviewed = {
            kamen_id: [
                dict(row, checked_on=date(2026, 12, 2), expires_at=date(2027, 3, 2))
                for row in reviewed[kamen_id]
            ]
        }
        newer_checks = _make_checks(list(active.keys()), checked_on="2026-12-02", candidates_map={kamen_id: 6, mama_id: 3})
        import_index(connection, newer_checks, newer_reviewed)
        kamen_dishes = connection.scalars(
            select(CatalogDish.dish_key).where(CatalogDish.restaurant_id == kamen_id)
        ).all()
        assert "gyoza" in kamen_dishes

        # Full-branch withdrawal ("*") removes all Mama Molinaro dishes and blocks stale seed.
        branch_withdrawal = [{
            "restaurant_id": mama_id, "dish_key": "*",
            "withdrawn_on": date(2026, 12, 5), "reason": "branch_removed",
        }]
        import_index(connection, checks, {mama_id: reviewed[mama_id]}, branch_withdrawal)
        assert connection.scalars(
            select(CatalogDish.dish_key).where(CatalogDish.restaurant_id == mama_id)
        ).all() == []


def test_import_idempotence_and_stale_update_rejection():
    mama_id = "osm:node:13668069846"
    active = {row["id"]: row for row in read_catalog_rows(SNAPSHOT) if row["id"] == mama_id}
    reviewed = {mama_id: read_reviewed(REVIEWED, _active_catalog())[mama_id]}
    checks = _make_checks([mama_id], candidates_map={mama_id: 3})
    stale_reviewed = {
        mama_id: [
            dict(row, checked_on=date(2026, 11, 20), verified_facts={"ingredients": ["stale"]})
            for row in reviewed[mama_id]
        ]
    }
    stale_checks = _make_checks([mama_id], checked_on="2026-11-20", candidates_map={mama_id: 3})

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        refresh_catalog(connection, list(active.values()))
        import_index(connection, checks, reviewed)
        import_index(connection, checks, reviewed)
        import_index(connection, stale_checks, stale_reviewed)
        caprese = connection.execute(
            select(CatalogDish.checked_on, CatalogDish.verified_facts).where(
                CatalogDish.restaurant_id == mama_id, CatalogDish.name == "Caprese Salad"
            )
        ).one()
        assert caprese.checked_on == date(2026, 11, 21)
        assert caprese.verified_facts == {"ingredients": ["tomatoes", "mozzarella", "basil"]}


def test_option_scoped_ingredients_do_not_leak_pork_to_vegetable_option(monkeypatch):
    kamen_id = "osm:node:3748566733"
    engine = _seed_engine([kamen_id])
    try:
        session_factory = sessionmaker(engine)
        monkeypatch.setattr(chat_catalog, "get_session_factory", lambda: session_factory)
        monkeypatch.setattr(chat_catalog, "_today", lambda: date(2026, 12, 29))
        area = location_for(43.5735, -79.6509)

        intent = intent_for({"query": "Pork dumplings under $15", "terms": ["pork", "dumplings"], "under": 1500})
        budget = parse_dish_budget("Pork dumplings under $15")
        candidates = asyncio.run(chat_catalog.find_chat_catalog_candidates(
            intent, 43.5735, -79.6509, area["radius"], area["bounds"], budget,
        ))
        assert len(candidates) == 1
        gyoza_item = next(item for item in candidates[0]["evidence"] if item["label"] == "Gyoza")
        options = {price["option"] for price in gyoza_item["prices"]}
        assert "Deep-fried 3 pieces" in options
        assert "Deep-fried 6 pieces" in options
        assert "Deep-fried vegetable 6 pieces" not in options
        assert gyoza_item["detail"] == "Verified ingredients: pork."

        # Vegetable gyoza query under $15 should never report "pork" in its detail.
        veg_intent = intent_for({"query": "Vegetable dumplings under $15", "terms": ["vegetable", "dumplings"], "under": 1500})
        veg_candidates = asyncio.run(chat_catalog.find_chat_catalog_candidates(
            veg_intent, 43.5735, -79.6509, area["radius"], area["bounds"], budget,
        ))
        assert len(veg_candidates) == 1
        veg_item = next(item for item in veg_candidates[0]["evidence"] if item["label"] == "Gyoza")
        assert {price["option"] for price in veg_item["prices"]} == {"Deep-fried vegetable 6 pieces"}
        assert veg_item["detail"] == "Verified ingredients: vegetable."
        assert "pork" not in (veg_item["detail"] or "").lower()
    finally:
        engine.dispose()


def test_feature_flag_rollback_disables_verified_facts(monkeypatch):
    engine = _seed_engine(["osm:node:13668069846", "osm:node:3748566733"])
    try:
        session_factory = sessionmaker(engine)
        monkeypatch.setattr(chat_catalog, "get_session_factory", lambda: session_factory)
        monkeypatch.setattr(chat_catalog, "_today", lambda: date(2026, 12, 29))
        monkeypatch.setattr(
            chat_catalog, "get_settings",
            lambda: SimpleNamespace(CATALOG_VERIFIED_FACTS_ENABLED=False),
        )

        # m02 (mozzarella salad) abstains when verified facts are disabled.
        m02_intent = intent_for({"query": "Mozzarella salad under $12", "terms": ["mozzarella", "salad"], "under": 1200})
        m02_area = location_for(43.5860, -79.5753)
        assert asyncio.run(chat_catalog.find_chat_catalog_candidates(
            m02_intent, 43.5860, -79.5753, m02_area["radius"], m02_area["bounds"],
            parse_dish_budget("Mozzarella salad under $12"),
        )) == []

        # m05 (pork dumplings) abstains when verified facts are disabled.
        m05_intent = intent_for({"query": "Pork dumplings under $10", "terms": ["pork", "dumplings"], "under": 1000})
        m05_area = location_for(43.5735, -79.6509)
        assert asyncio.run(chat_catalog.find_chat_catalog_candidates(
            m05_intent, 43.5735, -79.6509, m05_area["radius"], m05_area["bounds"],
            parse_dish_budget("Pork dumplings under $10"),
        )) == []

        # p01 (name-only gyoza) still matches.
        p01_intent = intent_for({"query": "Three-piece deep-fried gyoza under $9", "terms": ["gyoza"], "under": 900})
        p01_area = location_for(43.578, -79.652)
        p01_candidates = asyncio.run(chat_catalog.find_chat_catalog_candidates(
            p01_intent, 43.578, -79.652, p01_area["radius"], p01_area["bounds"],
            parse_dish_budget("Three-piece deep-fried gyoza under $9"),
        ))
        assert len(p01_candidates) == 1
    finally:
        engine.dispose()


def test_p102_hard_exclusion_still_skips_catalog_with_verified_facts(monkeypatch):
    engine = _seed_engine(["osm:node:13668069846"])
    try:
        session_factory = sessionmaker(engine)
        monkeypatch.setattr(chat_catalog, "get_session_factory", lambda: session_factory)
        monkeypatch.setattr(chat_catalog, "_today", lambda: date(2026, 12, 29))
        intent = CravingIntent(
            summary="Salad without peanuts under $15",
            constraints=[
                IntentConstraint(id="c1", dimension="dish_type", value="salad", polarity="include", strength="required"),
                IntentConstraint(id="c2", dimension="ingredient", value="peanuts", polarity="exclude", strength="required"),
            ],
            candidate_dishes=[], search_queries=[],
        )
        area = location_for(43.5860, -79.5753)
        assert asyncio.run(chat_catalog.find_chat_catalog_candidates(
            intent, 43.5860, -79.5753, area["radius"], area["bounds"],
            parse_dish_budget("Salad without peanuts under $15"),
        )) == []
    finally:
        engine.dispose()


def test_validation_rejects_bad_verified_facts_and_withdrawals(tmp_path: Path):
    active = _active_catalog()
    base = {
        "checked_on": "2026-11-21",
        "restaurants": [{
            "id": "osm:node:13668069846",
            "dishes": [{
                "name": "Caprese Salad",
                "source_url": "https://mamamolinaros.ca/menu",
                "channel": "published_menu",
                "prices": {"Regular": 1199},
                "verified_facts": {"option_ingredients": {"Large": ["mozzarella"]}},
            }],
        }],
    }
    bad_path = tmp_path / "bad.json"
    bad_path.write_text(json.dumps(base), encoding="utf-8")
    with pytest.raises(ValueError, match="Unknown option"):
        read_reviewed(bad_path, active)

    base["restaurants"][0]["dishes"][0]["verified_facts"] = {"bad_key": ["x"]}
    bad_path.write_text(json.dumps(base), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid verified_facts"):
        read_reviewed(bad_path, active)

    base["restaurants"][0]["dishes"][0]["verified_facts"] = None
    base["restaurants"][0]["dishes"][0]["expires_at"] = "2026-11-20"
    bad_path.write_text(json.dumps(base), encoding="utf-8")
    with pytest.raises(ValueError, match="expires_at before checked_on"):
        read_reviewed(bad_path, active)

    withdrawal_doc = {
        "checked_on": "2026-11-21",
        "withdrawn": [{
            "restaurant_id": "osm:node:13668069846",
            "dish_key": "Caprese Salad",
            "withdrawn_on": "2026-12-01",
            "reason": "menu_changed",
        }],
        "restaurants": [],
    }
    w_path = tmp_path / "withdrawals.json"
    w_path.write_text(json.dumps(withdrawal_doc), encoding="utf-8")
    parsed = read_withdrawals(w_path, active)
    assert parsed == [{
        "restaurant_id": "osm:node:13668069846",
        "dish_key": "caprese salad",
        "withdrawn_on": date(2026, 12, 1),
        "reason": "menu_changed",
    }]
