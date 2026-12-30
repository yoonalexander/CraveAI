"""Audit normalized (name, address) collisions in the active restaurant catalog snapshot."""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import sys

from backend.services.menu_index import _dish_key
from backend.services.session_constraints import distance_meters
from scripts.import_catalog_menus import REVIEWED
from scripts.import_restaurant_catalog import SNAPSHOT, read_catalog_rows

_ADDRESS_PUNCT_RE = re.compile(r"[^\w\s]+")

_CLASSIFICATIONS = (
    "likely_duplicate_same_location",
    "multi_unit_or_nearby_branch",
    "distinct_branch_or_address_reuse",
)


def _normalize_address(address: str | None) -> str:
    if not address:
        return ""
    cleaned = _ADDRESS_PUNCT_RE.sub(" ", address.lower())
    return " ".join(cleaned.split())


def _classify_distance(max_dist: float) -> str:
    if max_dist <= 35.0:
        return "likely_duplicate_same_location"
    if max_dist <= 250.0:
        return "multi_unit_or_nearby_branch"
    return "distinct_branch_or_address_reuse"


def _max_pairwise_distance(records: list[dict]) -> float:
    max_dist = 0.0
    for i in range(len(records)):
        lat1 = records[i].get("lat")
        lng1 = records[i].get("lng")
        if lat1 is None or lng1 is None:
            continue
        for j in range(i + 1, len(records)):
            lat2 = records[j].get("lat")
            lng2 = records[j].get("lng")
            if lat2 is None or lng2 is None:
                continue
            dist = distance_meters(float(lat1), float(lng1), float(lat2), float(lng2))
            if dist > max_dist:
                max_dist = dist
    return round(max_dist, 2)


def audit_collisions(
    *,
    snapshot_path: Path = SNAPSHOT,
    reviewed_path: Path | None = REVIEWED,
) -> dict:
    """Detect and classify normalized (name, address) collisions without mutating catalog IDs."""
    active_rows = [row for row in read_catalog_rows(snapshot_path) if row.get("listed")]

    reviewed_ids: set[str] = set()
    if reviewed_path is not None and reviewed_path.exists():
        reviewed_data = json.loads(reviewed_path.read_text(encoding="utf-8"))
        reviewed_ids = {entry["id"] for entry in reviewed_data.get("restaurants", [])}

    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    rows_with_address = 0
    for row in active_rows:
        norm_addr = _normalize_address(row.get("address"))
        if not norm_addr:
            continue
        rows_with_address += 1
        norm_name = _dish_key(row.get("name") or "")
        grouped[(norm_name, norm_addr)].append(row)

    by_classification = {name: 0 for name in _CLASSIFICATIONS}
    groups: list[dict] = []
    collision_rows_count = 0

    for (norm_name, norm_addr), items in sorted(grouped.items()):
        if len(items) <= 1:
            continue
        collision_rows_count += len(items)
        ordered = sorted(items, key=lambda r: r["id"])
        max_dist = _max_pairwise_distance(ordered)
        classification = _classify_distance(max_dist)
        by_classification[classification] += 1
        source_prefixes = sorted({r["id"].split(":", 1)[0] for r in ordered})
        records = [
            {
                "id": r["id"],
                "name": r["name"],
                "address": r["address"],
                "lat": r["lat"],
                "lng": r["lng"],
                "cuisine": r.get("cuisine", ""),
                "website": r.get("website", ""),
            }
            for r in ordered
        ]
        groups.append({
            "normalized_name": norm_name,
            "normalized_address": norm_addr,
            "count": len(ordered),
            "max_distance_meters": max_dist,
            "classification": classification,
            "source_prefixes": source_prefixes,
            "has_reviewed_dishes": any(r["id"] in reviewed_ids for r in ordered),
            "records": records,
        })

    return {
        "active_listed_branches": len(active_rows),
        "rows_with_address": rows_with_address,
        "collision_groups_count": len(groups),
        "collision_rows_count": collision_rows_count,
        "by_classification": by_classification,
        "groups": groups,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, default=SNAPSHOT, help="Path to gta-restaurants.json.")
    parser.add_argument("--reviewed", type=Path, default=REVIEWED, help="Path to gta-menu-reviewed.json.")
    args = parser.parse_args(argv)

    report = audit_collisions(snapshot_path=args.snapshot, reviewed_path=args.reviewed)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
