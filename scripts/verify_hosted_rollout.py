"""Read-only hosted rollout verification script for CraveAI (P4-01).

Verifies Alembic revision, schema columns/tables, PostgreSQL RLS and grants,
GIN index presence and EXPLAIN plan, catalog dish freshness counts, and an
optional `/api/health` endpoint without mutating any data.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable
from datetime import date, timedelta
import json
import os
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine

EXPECTED_REVISION = "0009_catalog_dish_fts"
EXPECTED_DISH_COLUMNS = ("expires_at", "verified_facts", "provenance")
EXPECTED_TABLES = ("catalog_dishes", "catalog_dish_withdrawals")
EXPECTED_GIN_INDEX = "ix_catalog_dishes_search_vector"
HEALTH_TIMEOUT_SECONDS = 5


def _default_http_get(url: str, timeout: float = HEALTH_TIMEOUT_SECONDS) -> int:
    req = Request(url, method="GET")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return int(resp.status)
    except HTTPError as exc:
        return int(exc.code)


def _check_alembic_revision(conn) -> dict[str, Any]:
    inspector = inspect(conn)
    if "alembic_version" not in set(inspector.get_table_names()):
        return {
            "status": "fail",
            "expected": EXPECTED_REVISION,
            "actual": None,
            "detail": "alembic_version table is missing",
        }
    rows = conn.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
    actual = rows[0] if len(rows) == 1 else list(rows)
    if rows == [EXPECTED_REVISION]:
        return {
            "status": "pass",
            "expected": EXPECTED_REVISION,
            "actual": EXPECTED_REVISION,
        }
    return {
        "status": "fail",
        "expected": EXPECTED_REVISION,
        "actual": actual,
        "detail": f"expected single head {EXPECTED_REVISION}, found {actual}",
    }


def _check_schema_columns_and_tables(conn, dialect: str) -> dict[str, Any]:
    inspector = inspect(conn)
    tables = set(inspector.get_table_names())
    missing_tables = [name for name in EXPECTED_TABLES if name not in tables]
    missing_columns: list[str] = []
    if "catalog_dishes" in tables:
        dish_cols = {col["name"] for col in inspector.get_columns("catalog_dishes")}
        required_cols = list(EXPECTED_DISH_COLUMNS)
        if dialect == "postgresql":
            required_cols.append("search_vector")
        missing_columns = [col for col in required_cols if col not in dish_cols]
    passed = not missing_tables and not missing_columns
    return {
        "status": "pass" if passed else "fail",
        "missing_tables": missing_tables,
        "missing_columns": missing_columns,
    }


def _check_postgres_rls_and_grants(conn, dialect: str) -> dict[str, Any]:
    if dialect != "postgresql":
        return {"status": "skipped_sqlite"}

    rls_rows = conn.execute(
        text(
            "SELECT c.relname, c.relrowsecurity "
            "FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' "
            "AND c.relname IN ('catalog_dishes', 'catalog_dish_withdrawals')"
        )
    ).all()
    rls_map = {str(name): bool(enabled) for name, enabled in rls_rows}
    rls_missing = [tbl for tbl in EXPECTED_TABLES if not rls_map.get(tbl, False)]

    grant_rows = conn.execute(
        text(
            "SELECT table_name, grantee, privilege_type "
            "FROM information_schema.role_table_grants "
            "WHERE table_schema = 'public' "
            "AND table_name IN ('catalog_dishes', 'catalog_dish_withdrawals') "
            "AND grantee IN ('anon', 'authenticated', 'PUBLIC')"
        )
    ).all()
    unexpected_grants = [
        {"table": str(t), "grantee": str(g), "privilege": str(p)}
        for t, g, p in grant_rows
    ]

    passed = not rls_missing and not unexpected_grants
    return {
        "status": "pass" if passed else "fail",
        "rls_enabled": rls_map,
        "rls_missing": rls_missing,
        "unexpected_grants": unexpected_grants,
    }


def _plan_uses_index(node: Any, index_name: str) -> bool:
    if isinstance(node, dict):
        if node.get("Index Name") == index_name:
            return True
        return any(_plan_uses_index(value, index_name) for value in node.values())
    if isinstance(node, list):
        return any(_plan_uses_index(item, index_name) for item in node)
    return False


def _check_postgres_gin_explain(conn, dialect: str) -> dict[str, Any]:
    if dialect != "postgresql":
        return {"status": "skipped_sqlite"}

    idx_row = conn.execute(
        text(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = 'public' "
            "AND tablename = 'catalog_dishes' "
            "AND indexname = :idx_name"
        ),
        {"idx_name": EXPECTED_GIN_INDEX},
    ).first()
    index_present = idx_row is not None
    index_is_gin = bool(idx_row and "using gin" in str(idx_row[1]).lower())

    explain_raw = conn.execute(
        text(
            "EXPLAIN (FORMAT JSON) "
            "SELECT restaurant_id, slot FROM catalog_dishes "
            "WHERE search_vector @@ websearch_to_tsquery('english', 'noodles')"
        )
    ).scalar()
    if isinstance(explain_raw, str):
        plan_json = json.loads(explain_raw)
    else:
        plan_json = explain_raw
    uses_gin_index = _plan_uses_index(plan_json, EXPECTED_GIN_INDEX)

    passed = index_present and index_is_gin
    return {
        "status": "pass" if passed else "fail",
        "index_name": EXPECTED_GIN_INDEX,
        "index_present": index_present,
        "index_is_gin": index_is_gin,
        "plan_uses_index": uses_gin_index,
    }


def _check_catalog_freshness(conn, *, today: date, warn_days: int) -> dict[str, Any]:
    inspector = inspect(conn)
    if "catalog_dishes" not in set(inspector.get_table_names()):
        return {"status": "fail", "detail": "catalog_dishes table is missing"}

    warn_cutoff = today + timedelta(days=max(0, warn_days))
    row = conn.execute(
        text(
            "SELECT "
            "COUNT(*) AS total, "
            "SUM(CASE WHEN expires_at IS NOT NULL AND expires_at < :today THEN 1 ELSE 0 END) AS expired, "
            "SUM(CASE WHEN expires_at IS NOT NULL AND expires_at >= :today AND expires_at <= :warn_cutoff THEN 1 ELSE 0 END) AS expiring_soon, "
            "SUM(CASE WHEN expires_at IS NOT NULL AND expires_at >= :today THEN 1 ELSE 0 END) AS active_unexpired, "
            "SUM(CASE WHEN expires_at IS NULL THEN 1 ELSE 0 END) AS legacy_null_expiry "
            "FROM catalog_dishes"
        ),
        {"today": today.isoformat(), "warn_cutoff": warn_cutoff.isoformat()},
    ).one()
    return {
        "status": "pass",
        "today": today.isoformat(),
        "warn_days": max(0, warn_days),
        "total": int(row[0] or 0),
        "expired": int(row[1] or 0),
        "expiring_soon": int(row[2] or 0),
        "active_unexpired": int(row[3] or 0),
        "legacy_null_expiry": int(row[4] or 0),
    }


def _check_health_endpoint(
    health_url: str,
    http_get: Callable[[str, float], int] | None = None,
) -> dict[str, Any]:
    getter = http_get or _default_http_get
    try:
        status_code = int(getter(health_url, HEALTH_TIMEOUT_SECONDS))
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        return {
            "status": "fail",
            "status_code": None,
            "error_type": type(exc).__name__,
        }
    return {
        "status": "pass" if status_code == 200 else "fail",
        "status_code": status_code,
    }


def verify_rollout(
    engine: Engine,
    *,
    health_url: str | None = None,
    today: date | None = None,
    warn_days: int = 14,
    http_get: Callable[[str, float], int] | None = None,
) -> dict[str, Any]:
    """Run read-only rollout verification checks and return a structured JSON-ready dict."""
    check_date = today or date.today()
    dialect = engine.dialect.name
    checks: dict[str, dict[str, Any]] = {}

    with engine.connect() as conn:
        checks["alembic_revision"] = _check_alembic_revision(conn)
        checks["schema_columns_and_tables"] = _check_schema_columns_and_tables(conn, dialect)
        checks["postgres_rls_and_grants"] = _check_postgres_rls_and_grants(conn, dialect)
        checks["postgres_gin_explain"] = _check_postgres_gin_explain(conn, dialect)
        checks["catalog_freshness"] = _check_catalog_freshness(
            conn, today=check_date, warn_days=warn_days
        )

    if health_url is not None:
        checks["health_endpoint"] = _check_health_endpoint(health_url, http_get=http_get)

    ok = all(item.get("status") != "fail" for item in checks.values())
    return {
        "ok": ok,
        "dialect": dialect,
        "checks": checks,
    }


def _resolve_database_url(cli_value: str | None) -> str:
    if cli_value:
        return cli_value
    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        return env_url
    from backend.config import get_settings

    return get_settings().DATABASE_URL


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only hosted rollout verification for CraveAI."
    )
    parser.add_argument("--database-url", default=None, help="Target database URL.")
    parser.add_argument("--health-url", default=None, help="Optional /api/health URL to check.")
    parser.add_argument("--today", default=None, help="Override check date (YYYY-MM-DD).")
    parser.add_argument("--warn-days", type=int, default=14, help="Expiring-soon window in days.")
    args = parser.parse_args(argv)

    check_date = date.fromisoformat(args.today) if args.today else date.today()
    db_url = _resolve_database_url(args.database_url)
    engine = create_engine(db_url)
    try:
        report = verify_rollout(
            engine,
            health_url=args.health_url,
            today=check_date,
            warn_days=args.warn_days,
        )
    finally:
        engine.dispose()

    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
