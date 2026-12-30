"""Audit reviewed catalog menu coverage and 90-day TTL freshness."""
from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import sys

from scripts.import_catalog_menus import REVIEWED, read_reviewed
from scripts.import_restaurant_catalog import SNAPSHOT, read_catalog_rows

_STATUS_SEVERITY = {
    "active": 0,
    "no_ttl": 1,
    "expiring_soon": 2,
    "expired": 3,
}


def _classify_expiry(expires_at: date | None, today: date, warn_days: int) -> tuple[str, int | None]:
    if expires_at is None:
        return "no_ttl", None
    days_remaining = (expires_at - today).days
    if days_remaining < 0:
        return "expired", days_remaining
    if days_remaining <= warn_days:
        return "expiring_soon", days_remaining
    return "active", days_remaining


def audit_freshness(
    *,
    today: date | None = None,
    warn_days: int = 30,
    reviewed_path: Path = REVIEWED,
    snapshot_path: Path = SNAPSHOT,
) -> dict:
    """Return a deterministic coverage and TTL freshness report for reviewed catalog menus."""
    if warn_days < 0:
        raise ValueError("warn_days must be non-negative")
    effective_today = today if today is not None else date.today()
    active_rows = [row for row in read_catalog_rows(snapshot_path) if row.get("listed")]
    active_by_id = {row["id"]: row for row in active_rows}
    reviewed = read_reviewed(reviewed_path, active_by_id)

    status_counts = {
        "active": 0,
        "expiring_soon": 0,
        "expired": 0,
        "no_ttl": 0,
    }
    all_expiries: list[date] = []
    reviewed_dishes_total = 0
    priced_options_total = 0
    branches: list[dict] = []

    for restaurant_id, dishes in reviewed.items():
        reviewed_dishes_total += len(dishes)
        branch_checked_dates: list[date] = []
        branch_expiries: list[date] = []
        branch_status = "active"
        branch_min_days: int | None = None

        for dish in dishes:
            priced_options_total += len(dish.get("prices") or ())
            if dish.get("checked_on") is not None:
                branch_checked_dates.append(dish["checked_on"])
            expires_at = dish.get("expires_at")
            if expires_at is not None:
                branch_expiries.append(expires_at)
                all_expiries.append(expires_at)
            status, days_remaining = _classify_expiry(expires_at, effective_today, warn_days)
            status_counts[status] += 1
            if _STATUS_SEVERITY[status] > _STATUS_SEVERITY[branch_status]:
                branch_status = status
            if days_remaining is not None and (branch_min_days is None or days_remaining < branch_min_days):
                branch_min_days = days_remaining

        earliest_checked = min(branch_checked_dates).isoformat() if branch_checked_dates else None
        earliest_branch_expiry = min(branch_expiries).isoformat() if branch_expiries else None
        branches.append({
            "restaurant_id": restaurant_id,
            "name": active_by_id[restaurant_id]["name"],
            "dish_count": len(dishes),
            "checked_on": earliest_checked,
            "earliest_expires_at": earliest_branch_expiry,
            "days_remaining": branch_min_days,
            "status": branch_status,
        })

    branches.sort(
        key=lambda item: (
            item["days_remaining"] is None,
            item["days_remaining"] if item["days_remaining"] is not None else 0,
            item["restaurant_id"],
        )
    )

    catalog_branches_total = len(active_by_id)
    reviewed_branches_total = len(reviewed)
    branch_coverage_pct = (
        round((reviewed_branches_total / catalog_branches_total) * 100.0, 2)
        if catalog_branches_total
        else 0.0
    )

    return {
        "today": effective_today.isoformat(),
        "warn_days": warn_days,
        "catalog_branches_total": catalog_branches_total,
        "reviewed_branches_total": reviewed_branches_total,
        "branch_coverage_pct": branch_coverage_pct,
        "reviewed_dishes_total": reviewed_dishes_total,
        "priced_options_total": priced_options_total,
        "status_counts": status_counts,
        "earliest_expiry": min(all_expiries).isoformat() if all_expiries else None,
        "latest_expiry": max(all_expiries).isoformat() if all_expiries else None,
        "branches": branches,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--today", type=date.fromisoformat, default=None, help="Evaluation date (YYYY-MM-DD).")
    parser.add_argument("--warn-days", type=int, default=30, help="Days before expiry flagged as expiring_soon.")
    parser.add_argument("--reviewed", type=Path, default=REVIEWED, help="Path to gta-menu-reviewed.json.")
    parser.add_argument("--snapshot", type=Path, default=SNAPSHOT, help="Path to gta-restaurants.json.")
    parser.add_argument(
        "--fail-on-expired",
        action="store_true",
        help="Exit non-zero if any reviewed dishes are expired.",
    )
    args = parser.parse_args(argv)

    report = audit_freshness(
        today=args.today,
        warn_days=args.warn_days,
        reviewed_path=args.reviewed,
        snapshot_path=args.snapshot,
    )
    print(json.dumps(report, indent=2))
    if args.fail_on_expired and report["status_counts"]["expired"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
