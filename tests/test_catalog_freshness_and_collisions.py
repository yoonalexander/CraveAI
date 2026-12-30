"""Tests for offline catalog freshness and collision audit scripts."""
from __future__ import annotations

from datetime import date
import hashlib
from pathlib import Path

from scripts.audit_catalog_collisions import audit_collisions
from scripts.check_catalog_freshness import audit_freshness
from scripts.import_catalog_menus import REVIEWED
from scripts.import_restaurant_catalog import SNAPSHOT

_VALID_CLASSIFICATIONS = {
    "likely_duplicate_same_location",
    "multi_unit_or_nearby_branch",
    "distinct_branch_or_address_reuse",
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_audit_freshness_active_window():
    report = audit_freshness(today=date(2026, 12, 29), warn_days=30)

    assert report["today"] == "2026-12-29"
    assert report["warn_days"] == 30
    assert report["reviewed_branches_total"] == 12
    assert report["reviewed_dishes_total"] == 48
    assert report["earliest_expiry"] == "2027-02-19"
    assert report["latest_expiry"] == "2027-02-19"
    assert report["status_counts"] == {
        "active": 48,
        "expiring_soon": 0,
        "expired": 0,
        "no_ttl": 0,
    }
    assert report["catalog_branches_total"] > 12
    assert 0.0 < report["branch_coverage_pct"] < 100.0
    assert report["priced_options_total"] >= 48
    assert len(report["branches"]) == 12
    assert all(branch["status"] == "active" for branch in report["branches"])
    days = [branch["days_remaining"] for branch in report["branches"]]
    assert days == sorted(days)


def test_audit_freshness_expiring_soon_window():
    report = audit_freshness(today=date(2027, 2, 1), warn_days=30)

    assert report["status_counts"] == {
        "active": 0,
        "expiring_soon": 48,
        "expired": 0,
        "no_ttl": 0,
    }
    assert all(branch["status"] == "expiring_soon" for branch in report["branches"])


def test_audit_freshness_expired_window():
    report = audit_freshness(today=date(2027, 2, 20), warn_days=30)

    assert report["status_counts"] == {
        "active": 0,
        "expiring_soon": 0,
        "expired": 48,
        "no_ttl": 0,
    }
    assert all(branch["status"] == "expired" for branch in report["branches"])


def test_audit_collisions_deterministic_and_read_only():
    snapshot_before = _sha256(SNAPSHOT)
    reviewed_before = _sha256(REVIEWED)

    first = audit_collisions()
    second = audit_collisions()

    assert first == second
    assert _sha256(SNAPSHOT) == snapshot_before
    assert _sha256(REVIEWED) == reviewed_before

    assert first["active_listed_branches"] > 0
    assert 0 < first["rows_with_address"] <= first["active_listed_branches"]
    assert first["collision_groups_count"] == len(first["groups"])
    assert first["collision_groups_count"] > 0
    assert first["collision_rows_count"] == sum(group["count"] for group in first["groups"])
    assert set(first["by_classification"]) == _VALID_CLASSIFICATIONS
    assert sum(first["by_classification"].values()) == first["collision_groups_count"]

    for group in first["groups"]:
        assert group["count"] >= 2
        assert group["max_distance_meters"] >= 0.0
        assert group["classification"] in _VALID_CLASSIFICATIONS
        assert isinstance(group["has_reviewed_dishes"], bool)
        assert len(group["records"]) == group["count"]
        for record in group["records"]:
            assert set(record) == {"id", "name", "address", "lat", "lng", "cuisine", "website"}
