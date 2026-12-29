"""Shared leaf helpers for catalog Full-Text Search (P3-01).

Kept free of imports from `chat_catalog` and `retrieval_experiments` so both
modules and `scripts/import_catalog_menus.py` can share FTS logic safely.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from typing import Any, Iterable

from sqlalchemy import text

from backend.services.dish_budget import normalize_portion_text

FTS_TABLE = "catalog_dishes_fts"
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
_THREAD_LOCAL = threading.local()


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


def build_postgres_fts_query(terms: Iterable[str]) -> str:
    """Build a clean OR-joined input string for PostgreSQL `websearch_to_tsquery('english', ...)`.

    Strips every token to lowercase `[A-Za-z0-9]+` so dashes (negation),
    quotes, and punctuation cannot alter query semantics.
    """
    clauses: list[str] = []
    seen: set[str] = set()
    for raw in terms:
        tokens = [
            tok for tok in _FTS_TOKEN_RE.findall(normalize_portion_text(raw))
            if tok != "or"
        ]
        if not tokens:
            continue
        clause = " ".join(tokens)
        if clause not in seen:
            seen.add(clause)
            clauses.append(clause)
    return " or ".join(clauses)


def has_sqlite_fts_table(connection_or_session: Any) -> bool:
    """Return True if the target SQLite database has the `catalog_dishes_fts` table."""
    is_sa_session = hasattr(connection_or_session, "get_bind")
    is_sa_conn = hasattr(connection_or_session, "exec_driver_sql")
    if is_sa_session:
        if connection_or_session.get_bind().dialect.name != "sqlite":
            return False
        row = connection_or_session.execute(
            text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:name"),
            {"name": FTS_TABLE},
        ).fetchone()
        return row is not None
    if is_sa_conn:
        if connection_or_session.dialect.name != "sqlite":
            return False
        row = connection_or_session.execute(
            text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:name"),
            {"name": FTS_TABLE},
        ).fetchone()
        return row is not None
    row = connection_or_session.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (FTS_TABLE,),
    ).fetchone()
    return row is not None


def _get_porter_conn() -> sqlite3.Connection:
    conn: sqlite3.Connection | None = getattr(_THREAD_LOCAL, "porter_conn", None)
    if conn is None:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.execute("CREATE VIRTUAL TABLE _porter_match USING fts5(content, tokenize='porter unicode61')")
        _THREAD_LOCAL.porter_conn = conn
    return conn


def _tokens_match_basic(value: str, text_value: str, menu_terms: dict[str, set[str]]) -> bool:
    key = normalize_portion_text(value)
    if not key:
        return False
    targets = set(key.split())
    words = set(text_value.split())
    singular = lambda word: word[:-1] if len(word) > 3 and word.endswith("s") else word
    return {singular(word) for word in targets} <= {singular(word) for word in words} or any(
        f" {alias} " in f" {text_value} " for alias in menu_terms.get(key, ())
    )


def tokens_match_porter(value: str, text_value: str, menu_terms: dict[str, set[str]]) -> bool:
    """Match a constraint value against normalized text using exact rules or FTS5 Porter stems."""
    if _tokens_match_basic(value, text_value, menu_terms):
        return True
    key = normalize_portion_text(value)
    if not key:
        return False
    query_tokens = _FTS_TOKEN_RE.findall(key)
    if not query_tokens:
        return False
    candidates = [query_tokens] + [
        _FTS_TOKEN_RE.findall(normalize_portion_text(alias))
        for alias in menu_terms.get(key, ())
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
    """Create and populate the SQLite FTS5 virtual table.

    Excludes withdrawn dishes if `catalog_dish_withdrawals` exists (honoring
    branch-wide `dish_key = '*'` and `withdrawn_on >= checked_on`). Expands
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
