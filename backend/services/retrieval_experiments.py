"""Isolated offline retrieval comparison arms (P2-01).

Do NOT wire these arms into the production `/chat` read path before P3-01.
All arms share Phase 1 eligibility rules, same-dish checks, option-scoped
ingredient isolation, 90-day expiry filtering, and fail-closed hard exclusions.
"""
from __future__ import annotations

from datetime import date
import re
import sqlite3
import threading
from typing import Any, Iterable

from sqlalchemy import Integer, String, and_, cast, column, func, or_, select, table, text
from sqlalchemy.orm import sessionmaker

from backend.config import get_settings
from backend.database import get_session_factory
from backend.models import CatalogDish, CatalogRestaurant
from backend.services.chat_catalog import (
    MAX_LOCAL_EVIDENCE,
    MAX_LOCAL_LISTINGS,
    MAX_LOCAL_MENU_PLACES,
    MAX_PILOT_RADIUS,
    _MENU_TERMS,
    _REVIEWABLE_TRAITS,
    _catalog_tags,
    _format_verified_detail,
    _is_hard,
    _tag_evidence,
    _tokens_match,
    _verified_ingredients_for_option,
)
from backend.services.dish_budget import DishBudget, normalize_portion_text
from backend.services.recommendation_models import CravingIntent, EvidenceItem, IntentConstraint
from backend.services.restaurant_catalog import _suggestion, catalog_area_query
from backend.services.venue_constraints import candidate_matches_venue_constraints

SUPPORTED_ARMS = ("baseline", "sql_pushdown", "fts")
FTS_TABLE = "catalog_dishes_fts"
SCAN_LIMIT = 300
PRE_CAP_ID_LIMIT = 20
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_THREAD_LOCAL = threading.local()

POSTGRES_FTS_SPEC: dict[str, Any] = {
    "status": "design_spec_for_p301_not_applied",
    "column_ddl": (
        "ALTER TABLE catalog_dishes ADD COLUMN IF NOT EXISTS search_vector tsvector "
        "GENERATED ALWAYS AS ("
        "to_tsvector('english', coalesce(name, '') || ' ' || coalesce(family, '') || ' ' "
        "|| coalesce(prices::text, '') || ' ' || coalesce(verified_facts::text, ''))"
        ") STORED;"
    ),
    "index_ddl": (
        "CREATE INDEX IF NOT EXISTS ix_catalog_dishes_search_vector "
        "ON catalog_dishes USING GIN (search_vector);"
    ),
    "query_template": (
        "SELECT r.*, d.* "
        "FROM catalog_restaurants r "
        "JOIN catalog_dishes d ON r.id = d.restaurant_id "
        "WHERE r.listed IS TRUE "
        "AND r.lat BETWEEN :south AND :north "
        "AND r.lng BETWEEN :west AND :east "
        "AND (d.expires_at IS NULL OR d.expires_at >= :today) "
        "AND d.search_vector @@ websearch_to_tsquery('english', :query) "
        "ORDER BY :distance_squared, r.id, d.slot "
        "LIMIT 300;"
    ),
    "rollback_order": [
        "1. Disable the PostgreSQL FTS read flag so traffic reverts to baseline.",
        "2. Verify recommendation health and error rates return to baseline.",
        "3. DROP INDEX IF EXISTS ix_catalog_dishes_search_vector;",
        "4. Optionally ALTER TABLE catalog_dishes DROP COLUMN IF EXISTS search_vector;",
    ],
    "notes": [
        "Python option-scoped ingredient verification remains mandatory after SQL FTS retrieval.",
        "Do not apply DDL until P3-01 rehearsal is explicitly authorized.",
    ],
}


def _flatten_dish_options(prices: object) -> str:
    if not isinstance(prices, list):
        return ""
    return " ".join(
        str(entry.get("option") or "").strip()
        for entry in prices
        if isinstance(entry, dict) and str(entry.get("option") or "").strip()
    )


def _flatten_dish_ingredients(verified_facts: object) -> str:
    if not isinstance(verified_facts, dict):
        return ""
    items: list[str] = []
    seen: set[str] = set()
    for raw in verified_facts.get("ingredients") or ():
        value = str(raw).strip()
        key = value.lower()
        if value and key not in seen:
            seen.add(key)
            items.append(value)
    option_map = verified_facts.get("option_ingredients")
    if isinstance(option_map, dict):
        for option_items in option_map.values():
            for raw in option_items or ():
                value = str(raw).strip()
                key = value.lower()
                if value and key not in seen:
                    seen.add(key)
                    items.append(value)
    return " ".join(items)


def _expand_terms(constraints: Iterable[IntentConstraint]) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    for item in constraints:
        key = normalize_portion_text(item.value)
        for candidate in (key, *_MENU_TERMS.get(key, ())):
            cleaned = normalize_portion_text(candidate)
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                terms.append(cleaned)
    return terms


def sanitize_fts_query(terms: Iterable[str]) -> str:
    """Build a safe SQLite FTS5 MATCH expression from untrusted terms.

    Every token is stripped to `[A-Za-z0-9]+` and double-quoted so FTS5 syntax
    operators (`NEAR`, `NOT`, `AND`, `OR`, `*`, `^`, `:`, parentheses, quotes)
    cannot inject query syntax or raise `OperationalError`.
    """
    clauses: list[str] = []
    seen: set[str] = set()
    for raw in terms:
        tokens = _FTS_TOKEN_RE.findall(normalize_portion_text(raw))
        if not tokens:
            continue
        clause = " AND ".join(f'"{tok}"' for tok in tokens)
        if len(tokens) > 1:
            clause = f"({clause})"
        if clause not in seen:
            seen.add(clause)
            clauses.append(clause)
    return " OR ".join(clauses)


def _get_porter_conn() -> sqlite3.Connection:
    conn: sqlite3.Connection | None = getattr(_THREAD_LOCAL, "porter_conn", None)
    if conn is None:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.execute("CREATE VIRTUAL TABLE _porter_match USING fts5(content, tokenize='porter unicode61')")
        _THREAD_LOCAL.porter_conn = conn
    return conn


def _tokens_match_porter(value: str, text_value: str) -> bool:
    if _tokens_match(value, text_value):
        return True
    key = normalize_portion_text(value)
    if not key:
        return False
    query_tokens = _FTS_TOKEN_RE.findall(key)
    if not query_tokens:
        return False
    # Check aliases first using exact phrase/token rules via Porter.
    candidates = [query_tokens] + [
        _FTS_TOKEN_RE.findall(normalize_portion_text(alias))
        for alias in _MENU_TERMS.get(key, ())
    ]
    candidates = [toks for toks in candidates if toks]
    conn = _get_porter_conn()
    conn.execute("DELETE FROM _porter_match")
    conn.execute("INSERT INTO _porter_match(content) VALUES (?)", (text_value,))
    for toks in candidates:
        expr = " AND ".join(f'"{tok}"' for tok in toks)
        row = conn.execute("SELECT 1 FROM _porter_match WHERE _porter_match MATCH ?", (expr,)).fetchone()
        if row is not None:
            return True
    return False


def build_fts_index(connection: Any) -> dict[str, int]:
    """Create and populate the isolated SQLite FTS5 virtual table.

    Excludes withdrawn dishes if `catalog_dish_withdrawals` exists. Expands
    dish-level and option-level verified ingredients into searchable text so FTS
    finds candidate rows; Python verification enforces strict option scoping.
    """
    is_sa = hasattr(connection, "exec_driver_sql")

    def exec_sql(sql: str, params: dict[str, Any] | None = None):
        if is_sa:
            return connection.execute(text(sql), params or {})
        return connection.execute(sql, params or {})

    exec_sql(f"DROP TABLE IF EXISTS {FTS_TABLE}")
    exec_sql(
        f"CREATE VIRTUAL TABLE {FTS_TABLE} USING fts5("
        "restaurant_id UNINDEXED, "
        "slot UNINDEXED, "
        "dish_key UNINDEXED, "
        "name, "
        "family, "
        "options_text, "
        "ingredients_text, "
        "tokenize='porter unicode61'"
        ")"
    )

    has_withdrawals = (
        exec_sql(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_dish_withdrawals'"
        ).fetchone()
        is not None
    )
    if has_withdrawals:
        rows = exec_sql(
            "SELECT d.restaurant_id, d.slot, d.dish_key, d.name, d.family, d.prices, d.verified_facts "
            "FROM catalog_dishes d "
            "WHERE NOT EXISTS ("
            "  SELECT 1 FROM catalog_dish_withdrawals w "
            "  WHERE w.restaurant_id = d.restaurant_id "
            "  AND (w.dish_key = d.dish_key OR w.dish_key = '*') "
            "  AND w.withdrawn_on >= d.checked_on"
            ") "
            "ORDER BY d.restaurant_id, d.slot"
        ).fetchall()
    else:
        rows = exec_sql(
            "SELECT d.restaurant_id, d.slot, d.dish_key, d.name, d.family, d.prices, d.verified_facts "
            "FROM catalog_dishes d "
            "ORDER BY d.restaurant_id, d.slot"
        ).fetchall()

    import json

    indexed_rows = 0
    text_bytes = 0
    for restaurant_id, slot, dish_key, name, family, raw_prices, raw_facts in rows:
        prices = json.loads(raw_prices) if isinstance(raw_prices, str) else raw_prices
        facts = json.loads(raw_facts) if isinstance(raw_facts, str) else raw_facts
        options_text = normalize_portion_text(_flatten_dish_options(prices))
        ingredients_text = normalize_portion_text(_flatten_dish_ingredients(facts))
        name_text = str(name or "")
        family_text = str(family or "")
        exec_sql(
            f"INSERT INTO {FTS_TABLE}(restaurant_id, slot, dish_key, name, family, options_text, ingredients_text) "
            "VALUES (:restaurant_id, :slot, :dish_key, :name, :family, :options_text, :ingredients_text)",
            {
                "restaurant_id": restaurant_id,
                "slot": slot,
                "dish_key": dish_key,
                "name": name_text,
                "family": family_text,
                "options_text": options_text,
                "ingredients_text": ingredients_text,
            },
        )
        indexed_rows += 1
        text_bytes += len(f"{name_text} {family_text} {options_text} {ingredients_text}".encode("utf-8"))

    fts_tokens_bytes = text_bytes
    try:
        stat = exec_sql(
            "SELECT SUM(pgsize) FROM dbstat WHERE name LIKE :prefix",
            {"prefix": f"{FTS_TABLE}%"},
        ).fetchone()
        if stat and stat[0] is not None:
            fts_tokens_bytes = int(stat[0])
    except Exception:
        pass

    return {
        "indexed_rows": indexed_rows,
        "text_bytes": text_bytes,
        "fts_tokens_bytes": fts_tokens_bytes,
    }


def _explain_query_plan(db, stmt, params: dict[str, Any] | None = None) -> list[str]:
    try:
        if isinstance(stmt, str):
            rows = db.execute(text(f"EXPLAIN QUERY PLAN {stmt}"), params or {}).fetchall()
        else:
            compiled = stmt.compile(dialect=db.get_bind().dialect)
            raw_sql = f"EXPLAIN QUERY PLAN {compiled}"
            if compiled.positiontup:
                ordered = tuple(compiled.params[name] for name in compiled.positiontup)
                # SQLite Date parameters must be ISO strings when passed via DBAPI exec_driver_sql.
                ordered = tuple(v.isoformat() if isinstance(v, date) else v for v in ordered)
                rows = db.connection().exec_driver_sql(raw_sql, ordered).fetchall()
            else:
                rows = db.connection().exec_driver_sql(raw_sql).fetchall()
        return [str(row[-1]) for row in rows]
    except Exception as exc:
        return [f"unavailable: {type(exc).__name__}"]


def _sql_pushdown_filter(food: list[IntentConstraint]):
    clauses = []
    seen: set[str] = set()
    for term in _expand_terms(food):
        for token in term.split():
            if len(token) < 2 or token in seen:
                continue
            seen.add(token)
            clauses.append(func.lower(CatalogDish.name).contains(token, autoescape=True))
            clauses.append(func.lower(CatalogDish.family).contains(token, autoescape=True))
            clauses.append(func.lower(cast(CatalogDish.prices, String)).contains(token, autoescape=True))
            clauses.append(func.lower(cast(CatalogDish.verified_facts, String)).contains(token, autoescape=True))
    return or_(*clauses) if clauses else None


def _empty_diagnostics(arm: str) -> dict[str, Any]:
    return {
        "arm": arm,
        "scanned_rows": 0,
        "truncated_at_300": False,
        "pre_cap_dish_ids": [],
        "matched_venue_count": 0,
        "explain_query_plan": [],
    }


def find_candidates_by_arm(
    arm: str,
    intent: CravingIntent,
    lat: float,
    lng: float,
    radius: int,
    bounds: dict | None,
    budget: DishBudget | None,
    *,
    session_factory: sessionmaker | None = None,
    today: date | None = None,
    capture_diagnostics: bool = False,
) -> tuple[list[dict], dict[str, Any]]:
    """Run one isolated retrieval arm with shared Phase 1 eligibility checks."""
    if arm not in SUPPORTED_ARMS:
        raise ValueError(f"Unsupported retrieval arm: {arm!r}")

    diagnostics = _empty_diagnostics(arm)
    if radius > MAX_PILOT_RADIUS:
        return [], diagnostics
    if bounds and (
        bounds["north"] - bounds["south"] > 0.13 or bounds["east"] - bounds["west"] > 0.18
    ):
        return [], diagnostics
    area = catalog_area_query(lat, lng, radius, bounds)
    if area is None:
        return [], diagnostics

    constraints = [item for item in intent.constraints if item.polarity == "include"]
    food = [item for item in constraints if item.dimension in _REVIEWABLE_TRAITS]
    metadata_only = bool(constraints) and all(item.dimension in {"cuisine", "venue"} for item in constraints)
    hard_exclusion = any(
        item.polarity == "exclude" and _is_hard(item) and item.dimension != "venue"
        for item in intent.constraints
    )
    if hard_exclusion or (not food and not metadata_only):
        return [], diagnostics

    effective_today = today or date.today()
    verified_facts_enabled = getattr(get_settings(), "CATALOG_VERIFIED_FACTS_ENABLED", True)
    factory = session_factory or get_session_factory()
    candidates: dict[str, dict] = {}
    strengths: dict[str, int] = {}
    pre_cap_dish_ids: list[list[str]] = []

    matcher = _tokens_match_porter if arm == "fts" else _tokens_match

    with factory() as db:
        if food:
            query = area.add_columns(CatalogDish).join(
                CatalogDish, CatalogRestaurant.id == CatalogDish.restaurant_id
            )
            expiry_filter = or_(CatalogDish.expires_at.is_(None), CatalogDish.expires_at >= effective_today)

            if arm == "baseline":
                stmt = query.order_by(CatalogDish.slot).limit(SCAN_LIMIT)
            elif arm == "sql_pushdown":
                pushdown = _sql_pushdown_filter(food)
                stmt = query.where(expiry_filter)
                if pushdown is not None:
                    stmt = stmt.where(pushdown)
                stmt = stmt.order_by(CatalogDish.slot).limit(SCAN_LIMIT)
            else:  # fts
                fts_query = sanitize_fts_query(_expand_terms(food))
                if not fts_query:
                    return [], diagnostics
                fts_table = table(
                    FTS_TABLE,
                    column("restaurant_id", String),
                    column("slot", Integer),
                )
                fts_hits = (
                    select(fts_table.c.restaurant_id, fts_table.c.slot)
                    .where(text(f"{FTS_TABLE} MATCH :fts_query"))
                    .params(fts_query=fts_query)
                    .subquery("fts_hits")
                )
                stmt = (
                    query.join(
                        fts_hits,
                        and_(
                            CatalogDish.restaurant_id == fts_hits.c.restaurant_id,
                            CatalogDish.slot == fts_hits.c.slot,
                        ),
                    )
                    .where(expiry_filter)
                    .order_by(CatalogDish.slot)
                    .limit(SCAN_LIMIT)
                )

            if capture_diagnostics:
                diagnostics["explain_query_plan"] = _explain_query_plan(db, stmt)

            rows = db.execute(stmt).all()
            if capture_diagnostics:
                diagnostics["scanned_rows"] = len(rows)
                diagnostics["truncated_at_300"] = len(rows) >= SCAN_LIMIT

            hard_food = [
                item for item in constraints
                if _is_hard(item) and item.dimension not in {"price", "cuisine", "venue"}
            ]

            def matches_food(text_value: str) -> bool:
                return all(
                    item.dimension in _REVIEWABLE_TRAITS | {"other"} and matcher(item.value, text_value)
                    for item in hard_food
                ) and any(matcher(item.value, text_value) for item in food)

            for restaurant, dish in rows:
                if dish.expires_at is not None and dish.expires_at < effective_today:
                    continue
                place = candidates.get(restaurant.id) or _suggestion(restaurant)
                if not candidate_matches_venue_constraints(intent, place):
                    continue
                evidence = EvidenceItem(
                    id="pending", kind="official_menu", label=dish.name, source_url=dish.source_url,
                    quality=1, prices=dish.prices, price_channel=dish.channel,
                )

                if budget:
                    matched_prices = []
                    evidence_labels = []
                    detail_ingredients: list[str] = []
                    seen_detail: set[str] = set()
                    for price in evidence.prices:
                        if not budget.accepts(price, dish.name, dish.channel):
                            continue
                        option_ingredients = _verified_ingredients_for_option(
                            dish, price.option, verified_facts_enabled
                        )
                        combined_text = normalize_portion_text(
                            f"{dish.name} {price.option or ''} {' '.join(option_ingredients)}"
                        )
                        if matches_food(combined_text):
                            matched_prices.append(price)
                            evidence_labels.append(combined_text)
                            for ingredient in option_ingredients:
                                key = ingredient.lower()
                                if key not in seen_detail:
                                    seen_detail.add(key)
                                    detail_ingredients.append(ingredient)
                    evidence.prices = matched_prices
                    evidence.detail = _format_verified_detail(detail_ingredients)
                else:
                    dish_ingredients = _verified_ingredients_for_option(dish, None, verified_facts_enabled)
                    label = normalize_portion_text(f"{dish.name} {' '.join(dish_ingredients)}")
                    evidence_labels = [label] if matches_food(label) else []
                    evidence.detail = _format_verified_detail(dish_ingredients) if evidence_labels else ""

                matched = next((
                    [
                        item.id for item in constraints
                        if item.dimension in _REVIEWABLE_TRAITS | {"other"} and matcher(item.value, label_text)
                    ]
                    for label_text in evidence_labels
                ), [])
                if not matched:
                    continue
                if capture_diagnostics and len(pre_cap_dish_ids) < PRE_CAP_ID_LIMIT:
                    pre_cap_dish_ids.append([restaurant.id, dish.dish_key])
                evidence.declared_constraint_ids = matched
                items = place.setdefault("evidence", [])
                if len(items) < MAX_LOCAL_EVIDENCE:
                    items.append(evidence.model_dump())
                    candidates[restaurant.id] = place
                    strengths[restaurant.id] = max(strengths.get(restaurant.id, 0), len(matched))

            for place in candidates.values():
                matched_tags = _catalog_tags(intent, place)
                if matched_tags:
                    place["evidence"].append(_tag_evidence(place, matched_tags))

            results = sorted(candidates.values(), key=lambda place: strengths[place["place_id"]], reverse=True)
            if capture_diagnostics:
                diagnostics["pre_cap_dish_ids"] = pre_cap_dish_ids
                diagnostics["matched_venue_count"] = len(results)
            return results, diagnostics

        # Metadata-only branch (same across all arms)
        if budget:
            return [], diagnostics
        cuisines = [item for item in constraints if item.dimension == "cuisine"]
        meta_query = area
        if cuisines:
            meta_query = meta_query.where(or_(*(
                CatalogRestaurant.cuisine.icontains(item.value.split()[0], autoescape=True)
                for item in cuisines if item.value.split()
            )))
        meta_stmt = meta_query.limit(100)
        if capture_diagnostics:
            diagnostics["explain_query_plan"] = _explain_query_plan(db, meta_stmt)
        rows = db.scalars(meta_stmt).all()
        if capture_diagnostics:
            diagnostics["scanned_rows"] = len(rows)
        for restaurant in rows:
            place = _suggestion(restaurant)
            if not candidate_matches_venue_constraints(intent, place):
                continue
            matched = _catalog_tags(intent, place)
            if not matched or any(_is_hard(item) and item.id not in matched for item in constraints):
                continue
            place["evidence"] = [_tag_evidence(place, matched)]
            candidates[restaurant.id] = place
            if len(candidates) == MAX_LOCAL_LISTINGS:
                break
        results = list(candidates.values())
        if capture_diagnostics:
            diagnostics["matched_venue_count"] = len(results)
        return results, diagnostics
