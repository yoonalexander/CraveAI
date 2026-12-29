"""Import reviewed menu facts and a complete first-pass source report."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import delete, or_, select, text
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from backend.database import get_engine
from backend.models import CatalogDish, CatalogDishWithdrawal, CatalogMenuCheck, CatalogRestaurant
from backend.services.catalog_fts import build_fts_index, has_sqlite_fts_table
from backend.services.menu_index import MAX_DISHES_PER_FAMILY, MAX_DISHES_PER_RESTAURANT, _dish_family, _dish_key
from scripts.import_restaurant_catalog import REFRESH_LOCK, SNAPSHOT, read_catalog_rows

REVIEWED = SNAPSHOT.with_name("gta-menu-reviewed.json")
OUTCOMES = {"no_website", "source_issue", "no_readable_dishes", "candidates"}
CHANNELS = {"published_menu", "dine_in", "pickup", "delivery"}
DEFAULT_DISH_TTL_DAYS = 90
_ALLOWED_FACT_KEYS = {"ingredients", "option_ingredients"}


def _validate_fact_list(values: object, context: str) -> list[str]:
    if not isinstance(values, list) or any(
        not isinstance(item, str) or not item.strip() or len(item.strip()) > 60
        for item in values
    ):
        raise ValueError(f"Invalid verified ingredient list for {context}")
    return [item.strip() for item in values]


def _validate_verified_facts(facts: object, amounts: dict, restaurant_id: str, name: str) -> dict | None:
    if facts is None:
        return None
    if not isinstance(facts, dict) or not set(facts).issubset(_ALLOWED_FACT_KEYS):
        raise ValueError(f"Invalid verified_facts for {restaurant_id}: {name}")
    cleaned: dict = {}
    if "ingredients" in facts:
        cleaned["ingredients"] = _validate_fact_list(facts["ingredients"], f"{restaurant_id}: {name}")
    if "option_ingredients" in facts:
        option_map = facts["option_ingredients"]
        if not isinstance(option_map, dict):
            raise ValueError(f"Invalid option_ingredients for {restaurant_id}: {name}")
        cleaned_options: dict[str, list[str]] = {}
        for option, items in option_map.items():
            if option not in amounts:
                raise ValueError(f"Unknown option {option!r} in verified_facts for {restaurant_id}: {name}")
            cleaned_options[option] = _validate_fact_list(items, f"{restaurant_id}: {name} ({option})")
        cleaned["option_ingredients"] = cleaned_options
    return cleaned


def _content_hash(name: str, prices: list[dict], verified_facts: dict | None, source_url: str) -> str:
    payload = json.dumps(
        {"name": name, "prices": prices, "verified_facts": verified_facts, "source_url": source_url},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def read_checks(path: Path, catalog: dict[str, dict]) -> list[dict]:
    checks = {}
    with path.open(encoding="utf-8") as report:
        for line in report:
            entry = json.loads(line)
            restaurant_id = entry["restaurant_id"]
            outcome = entry["outcome"]
            count = entry["candidates"]
            if (restaurant_id in checks or restaurant_id not in catalog or outcome not in OUTCOMES
                    or not isinstance(count, int) or not 0 <= count <= MAX_DISHES_PER_RESTAURANT
                    or (outcome == "candidates") != (count > 0)
                    or (outcome == "no_website") != (not catalog[restaurant_id]["website"])):
                raise ValueError(f"Invalid menu check for {restaurant_id}")
            checks[restaurant_id] = {
                "restaurant_id": restaurant_id, "outcome": outcome, "candidates": count,
                "checked_on": date.fromisoformat(entry["checked_on"]),
                "documents": entry["documents"], "issues": entry["issues"],
            }
    if checks.keys() != catalog.keys():
        raise ValueError(f"Source report is missing {len(catalog.keys() - checks.keys())} active catalog IDs.")
    return list(checks.values())


def read_reviewed(path: Path, catalog: dict[str, dict]) -> dict[str, list[dict]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    default_checked_on = date.fromisoformat(data["checked_on"])
    ttl_days = data.get("default_ttl_days", DEFAULT_DISH_TTL_DAYS)
    if type(ttl_days) is not int or ttl_days < 0:
        raise ValueError("Invalid default_ttl_days")
    reviewed = {}
    for listing in data["restaurants"]:
        restaurant_id = listing["id"]
        dishes = listing["dishes"]
        if restaurant_id in reviewed or restaurant_id not in catalog or not 1 <= len(dishes) <= MAX_DISHES_PER_RESTAURANT:
            raise ValueError(f"Invalid reviewed listing {restaurant_id}")
        branch_checked_on = (
            date.fromisoformat(listing["checked_on"]) if "checked_on" in listing else default_checked_on
        )
        branch_expires_at = (
            date.fromisoformat(listing["expires_at"]) if "expires_at" in listing else None
        )
        rows = []
        families = Counter()
        keys = set()
        for slot, dish in enumerate(dishes, start=1):
            name = dish["name"].strip()
            key = _dish_key(name)
            family = _dish_key(dish["family"]) if "family" in dish else _dish_family(key)
            url = dish["source_url"]
            parsed = urlsplit(url)
            channel = dish["channel"]
            if (not key or key in keys or len(name) > 160 or len(key) > 160 or not 1 <= len(family) <= 160
                    or parsed.scheme != "https" or not parsed.hostname or parsed.username
                    or parsed.password or len(url) > 500 or channel not in CHANNELS):
                raise ValueError(f"Invalid reviewed dish for {restaurant_id}: {name}")
            keys.add(key)
            families[family] += 1
            if families[family] > MAX_DISHES_PER_FAMILY:
                raise ValueError(f"Too many dishes in the {family} family for {restaurant_id}")
            amounts = dish.get("prices", {})
            if not isinstance(amounts, dict) or any(
                type(amount) is not int or not 0 < amount <= 1_000_000 or len(option) > 80
                for option, amount in amounts.items()
            ):
                raise ValueError(f"Invalid price for {restaurant_id}: {name}")
            dish_checked_on = (
                date.fromisoformat(dish["checked_on"]) if "checked_on" in dish else branch_checked_on
            )
            if "expires_at" in dish:
                dish_expires_at = date.fromisoformat(dish["expires_at"])
            elif branch_expires_at is not None:
                dish_expires_at = branch_expires_at
            else:
                dish_expires_at = dish_checked_on + timedelta(days=ttl_days)
            if dish_expires_at < dish_checked_on:
                raise ValueError(f"expires_at before checked_on for {restaurant_id}: {name}")
            verified_facts = _validate_verified_facts(dish.get("verified_facts"), amounts, restaurant_id, name)
            prices = [
                {"option": option or None, "amount_cents": amount, "currency": "CAD"}
                for option, amount in amounts.items()
            ]
            raw_provenance = dish.get("provenance") or {}
            if not isinstance(raw_provenance, dict):
                raise ValueError(f"Invalid provenance for {restaurant_id}: {name}")
            provenance = {
                "permission_basis": raw_provenance.get("permission_basis", "reviewed_official_menu"),
                "source_url": url,
                "reviewed_on": raw_provenance.get("reviewed_on", dish_checked_on.isoformat()),
                "content_hash": _content_hash(name, prices, verified_facts, url),
            }
            if "source_owner" in raw_provenance:
                provenance["source_owner"] = raw_provenance["source_owner"]
            rows.append({
                "restaurant_id": restaurant_id, "slot": slot, "dish_key": key, "name": name,
                "family": family, "source_url": url, "checked_on": dish_checked_on,
                "expires_at": dish_expires_at, "channel": channel, "prices": prices,
                "verified_facts": verified_facts, "provenance": provenance,
            })
        reviewed[restaurant_id] = rows
    return reviewed


def read_withdrawals(path: Path, catalog: dict[str, dict]) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = data.get("withdrawn", [])
    if not isinstance(entries, list):
        raise ValueError("Invalid withdrawn entries")
    withdrawals: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        restaurant_id = entry.get("restaurant_id")
        if restaurant_id not in catalog:
            raise ValueError(f"Invalid withdrawn restaurant_id: {restaurant_id}")
        raw_dish = entry.get("dish_key")
        if raw_dish == "*":
            dish_key = "*"
        elif isinstance(raw_dish, str) and raw_dish.strip():
            dish_key = _dish_key(raw_dish)
        elif isinstance(entry.get("dish_name"), str) and entry["dish_name"].strip():
            dish_key = _dish_key(entry["dish_name"])
        else:
            raise ValueError(f"Invalid withdrawn dish_key for {restaurant_id}")
        reason = str(entry.get("reason") or "").strip()
        if not dish_key or len(dish_key) > 160 or not reason or len(reason) > 160:
            raise ValueError(f"Invalid withdrawal entry for {restaurant_id}: {dish_key}")
        withdrawn_on = date.fromisoformat(entry["withdrawn_on"])
        key = (restaurant_id, dish_key)
        if key in seen:
            raise ValueError(f"Duplicate withdrawal entry for {restaurant_id}: {dish_key}")
        seen.add(key)
        withdrawals.append({
            "restaurant_id": restaurant_id,
            "dish_key": dish_key,
            "withdrawn_on": withdrawn_on,
            "reason": reason,
        })
    return withdrawals


def import_index(
    connection,
    checks: list[dict],
    reviewed: dict[str, list[dict]],
    withdrawals: list[dict] | tuple[dict, ...] = (),
) -> None:
    check_table = CatalogMenuCheck.__table__
    dishes = CatalogDish.__table__
    tombstones = CatalogDishWithdrawal.__table__
    if connection.dialect.name == "postgresql":
        connection.execute(text(REFRESH_LOCK))
        dialect_insert = postgres_insert
    elif connection.dialect.name == "sqlite":
        dialect_insert = sqlite_insert
    else:
        raise ValueError("Use PostgreSQL or SQLite to import the catalog menu index.")

    active = set(connection.scalars(select(CatalogRestaurant.id).where(CatalogRestaurant.listed.is_(True))))
    if active != {row["restaurant_id"] for row in checks}:
        raise ValueError("The destination catalog differs from the menu check report.")
    upsert = dialect_insert(check_table)
    upsert = upsert.on_conflict_do_update(
        index_elements=[check_table.c.restaurant_id],
        set_={col.name: upsert.excluded[col.name] for col in check_table.columns if not col.primary_key},
        where=check_table.c.checked_on <= upsert.excluded.checked_on,
    )
    for start in range(0, len(checks), 500):
        connection.execute(upsert, checks[start:start + 500])

    if withdrawals:
        tombstone_upsert = dialect_insert(tombstones)
        tombstone_upsert = tombstone_upsert.on_conflict_do_update(
            index_elements=[tombstones.c.restaurant_id, tombstones.c.dish_key],
            set_={
                "withdrawn_on": tombstone_upsert.excluded.withdrawn_on,
                "reason": tombstone_upsert.excluded.reason,
            },
            where=tombstones.c.withdrawn_on <= tombstone_upsert.excluded.withdrawn_on,
        )
        connection.execute(tombstone_upsert, list(withdrawals))
        for item in withdrawals:
            if item["dish_key"] == "*":
                connection.execute(delete(dishes).where(dishes.c.restaurant_id == item["restaurant_id"]))
            else:
                connection.execute(delete(dishes).where(
                    dishes.c.restaurant_id == item["restaurant_id"],
                    dishes.c.dish_key == item["dish_key"],
                ))

    blocked_rows = connection.execute(
        select(tombstones.c.restaurant_id, tombstones.c.dish_key, tombstones.c.withdrawn_on)
    ).all()
    blocked_map: dict[tuple[str, str], date] = {
        (row.restaurant_id, row.dish_key): row.withdrawn_on for row in blocked_rows
    }

    dates = defaultdict(list)
    for restaurant_id, rows in reviewed.items():
        if rows:
            dates[max(row["checked_on"] for row in rows)].append(restaurant_id)
    for checked_on, ids in dates.items():
        newer = set(connection.scalars(select(dishes.c.restaurant_id).where(
            dishes.c.restaurant_id.in_(ids), dishes.c.checked_on > checked_on,
        )))
        replace = [restaurant_id for restaurant_id in ids if restaurant_id not in newer]
        for restaurant_id in replace:
            allowed_rows = []
            for row in reviewed[restaurant_id]:
                branch_block = blocked_map.get((restaurant_id, "*"))
                dish_block = blocked_map.get((restaurant_id, row["dish_key"]))
                if branch_block is not None and branch_block >= row["checked_on"]:
                    continue
                if dish_block is not None and dish_block >= row["checked_on"]:
                    continue
                allowed_rows.append(row)
            connection.execute(delete(dishes).where(dishes.c.restaurant_id == restaurant_id))
            if allowed_rows:
                connection.execute(dishes.insert(), allowed_rows)

    if connection.dialect.name == "sqlite" and has_sqlite_fts_table(connection):
        build_fts_index(connection)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checks", type=Path, required=True)
    parser.add_argument("--reviewed", type=Path, default=REVIEWED)
    args = parser.parse_args()
    catalog = {row["id"]: row for row in read_catalog_rows(SNAPSHOT) if row["listed"]}
    checks = read_checks(args.checks, catalog)
    reviewed = read_reviewed(args.reviewed, catalog)
    withdrawals = read_withdrawals(args.reviewed, catalog)
    with get_engine().begin() as connection:
        import_index(connection, checks, reviewed, withdrawals)
    print(
        f"Imported {len(checks):,} source checks, {sum(map(len, reviewed.values())):,} reviewed dishes, "
        f"and {len(withdrawals):,} withdrawals."
    )


if __name__ == "__main__":
    main()
