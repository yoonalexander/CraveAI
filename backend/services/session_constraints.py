"""Session-scoped conversation constraints derived strictly from user turns."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
import math
import re
from typing import Any

from backend.services.dish_budget import (
    DishBudget,
    parse_dish_budget,
    parse_dish_channel,
    parse_dish_portions,
)
from backend.services.restaurant_retrieval import _number_or_none, _validated_bounds

_METERS_PER_DEGREE = 111_195
_PERSONALIZATION_MARKER = "\nSECONDARY PERSONALIZATION DATA"
_LATEST_MARKER = "LATEST USER REQUEST (authoritative):"
_USER_LINE = re.compile(r"^USER:\s*(.*)$")
_PLACE_IDS_SUFFIX = re.compile(r"\s*\[Place IDs:[^\]]*\]\s*$")

_DISTANCE_VALUE = r"(?<![-\d.])(?P<value>\d{1,5}(?:\.\d{1,3})?)(?!\d|[.,]\d)"
_DISTANCE_UNIT = (
    r"(?P<unit>kilometres?|kilometers?|km|metres?|meters?|m|miles?|mi)\b"
)
_DISTANCE_BEFORE = re.compile(
    r"\b(?P<limit>within|under|less than|below|at most|no more than|up to|max(?:imum)?(?: of)?|not over)\s+"
    + _DISTANCE_VALUE + r"\s*" + _DISTANCE_UNIT,
    re.I,
)
_DISTANCE_AFTER = re.compile(
    r"\b" + _DISTANCE_VALUE + r"\s*" + _DISTANCE_UNIT
    + r"\s*(?P<limit>or less|or under|at most|max(?:imum)?|radius)\b",
    re.I,
)
_STRICT_LIMITS = frozenset({"under", "less than", "below", "or under"})

_FULL_RESET = re.compile(
    r"\b(?:start over|new search|reset|forget that|scratch that)\b",
    re.I,
)
_BUDGET_CLEAR = re.compile(
    r"\b(?:no price limit|no budget|any price|any budget|unlimited budget"
    r"|price doesn['\u2019]?t matter"
    r"|(?:remove|drop|clear|ignore)\s+(?:the\s+)?(?:price|budget)(?:\s+limit)?)\b",
    re.I,
)
_DISTANCE_CLEAR = re.compile(
    r"\b(?:no distance limit|any distance|anywhere"
    r"|(?:remove|drop|clear|ignore)\s+(?:the\s+)?(?:distance|radius)(?:\s+limit)?)\b",
    re.I,
)
_CHANNEL_CLEAR = re.compile(
    r"\b(?:any order\s+(?:type|channel)|dine[\s-]?in or take[\s-]?out)\b",
    re.I,
)


@dataclass(frozen=True)
class DistanceConstraint:
    meters: int
    inclusive: bool = True

    def accepts(self, meters: float) -> bool:
        if self.inclusive:
            return meters <= self.meters
        return meters < self.meters


@dataclass(frozen=True)
class SessionConstraints:
    budget: DishBudget | None = None
    distance: DistanceConstraint | None = None


def extract_user_turns(user_query: str, latest_query: str | None = None) -> list[str]:
    """Return user-authored turns in chronological order without assistant/personalization text."""
    text = user_query or ""
    marker_index = text.find(_PERSONALIZATION_MARKER)
    if marker_index != -1:
        text = text[:marker_index]

    lines = text.splitlines()
    user_turns: list[str] = []
    has_latest_marker = False
    latest_from_text: str | None = None

    for line in lines:
        if line.startswith(_LATEST_MARKER):
            has_latest_marker = True
            latest_from_text = line[len(_LATEST_MARKER):].strip()
            continue
        match = _USER_LINE.match(line)
        if match:
            turn = _PLACE_IDS_SUFFIX.sub("", match.group(1)).strip()
            if turn:
                user_turns.append(turn)

    if user_turns or has_latest_marker:
        final_turn = latest_query if latest_query is not None else latest_from_text
        if final_turn is not None and final_turn.strip():
            user_turns.append(final_turn.strip())
        return user_turns

    single = latest_query if latest_query is not None else text
    return [single] if single else []


def _unit_to_meters(value: Decimal, unit: str) -> int:
    normalized = unit.lower()
    if normalized.startswith(("km", "kilometre", "kilometer")):
        return int(round(value * Decimal("1000")))
    if normalized.startswith(("mi", "mile")):
        return int(round(value * Decimal("1609.344")))
    return int(round(value))


def parse_distance_constraint(text: str) -> DistanceConstraint | None:
    """Parse an explicit distance/radius constraint into meters."""
    if not text:
        return None
    match = _DISTANCE_BEFORE.search(text) or _DISTANCE_AFTER.search(text)
    if match is None:
        return None
    value = Decimal(match.group("value"))
    if value <= 0:
        return None
    meters = _unit_to_meters(value, match.group("unit"))
    if meters <= 0:
        return None
    inclusive = match.group("limit").lower() not in _STRICT_LIMITS
    return DistanceConstraint(meters=meters, inclusive=inclusive)


def resolve_session_constraints(turns: Sequence[str]) -> SessionConstraints:
    """Fold user-authored turns oldest-to-newest into active session constraints."""
    budget: DishBudget | None = None
    distance: DistanceConstraint | None = None

    for turn in turns:
        if not turn or not turn.strip():
            continue

        if _FULL_RESET.search(turn):
            budget = None
            distance = None

        if _BUDGET_CLEAR.search(turn):
            budget = None

        if _DISTANCE_CLEAR.search(turn):
            distance = None

        channel_cleared = bool(_CHANNEL_CLEAR.search(turn))
        if channel_cleared and budget is not None:
            budget = DishBudget(
                cents=budget.cents,
                inclusive=budget.inclusive,
                portion=budget.portion,
                channel=None,
                supported_currency=budget.supported_currency,
            )

        parsed_budget = parse_dish_budget(turn)
        if parsed_budget is not None:
            portion = parsed_budget.portion or (budget.portion if budget is not None else ())
            if channel_cleared:
                channel = None
            else:
                channel = (
                    parsed_budget.channel
                    if parsed_budget.channel is not None
                    else (budget.channel if budget is not None else None)
                )
            budget = DishBudget(
                cents=parsed_budget.cents,
                inclusive=parsed_budget.inclusive,
                portion=portion,
                channel=channel,
                supported_currency=parsed_budget.supported_currency,
            )
        elif budget is not None:
            new_portion = parse_dish_portions(turn)
            new_channel = None if channel_cleared else parse_dish_channel(turn)
            if new_portion or new_channel is not None or channel_cleared:
                budget = DishBudget(
                    cents=budget.cents,
                    inclusive=budget.inclusive,
                    portion=new_portion or budget.portion,
                    channel=None if channel_cleared else (
                        new_channel if new_channel is not None else budget.channel
                    ),
                    supported_currency=budget.supported_currency,
                )

        parsed_distance = parse_distance_constraint(turn)
        if parsed_distance is not None:
            distance = parsed_distance

    return SessionConstraints(budget=budget, distance=distance)


def distance_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Equirectangular distance in meters matching restaurant_catalog.py."""
    lng_scale = _METERS_PER_DEGREE * max(math.cos(math.radians(lat1)), 0.001)
    lat_offset = (lat2 - lat1) * _METERS_PER_DEGREE
    lng_offset = (lng2 - lng1) * lng_scale
    return math.hypot(lat_offset, lng_offset)


def intersect_location_with_distance(
    location: dict[str, Any],
    distance: DistanceConstraint | None,
) -> dict[str, Any]:
    """Return a shallow copy of location intersected with an active typed radius."""
    effective = dict(location)
    if distance is None:
        return effective

    base_radius = int(location.get("radius") or 5000)
    effective["radius"] = max(100, min(base_radius, distance.meters, 20000))

    bounds = _validated_bounds(location.get("bounds"))
    lat = _number_or_none(location.get("lat"))
    lng = _number_or_none(location.get("lng"))
    if bounds is not None and lat is not None and lng is not None:
        lng_scale = _METERS_PER_DEGREE * max(math.cos(math.radians(lat)), 0.001)
        lat_delta = distance.meters / _METERS_PER_DEGREE
        lng_delta = distance.meters / lng_scale
        intersected = {
            "south": max(bounds["south"], lat - lat_delta),
            "west": max(bounds["west"], lng - lng_delta),
            "north": min(bounds["north"], lat + lat_delta),
            "east": min(bounds["east"], lng + lng_delta),
        }
        if intersected["north"] > intersected["south"] and intersected["east"] > intersected["west"]:
            effective["bounds"] = intersected

    return effective


def filter_candidates_by_area(
    candidates: Sequence[dict[str, Any]],
    location: dict[str, Any],
    distance: DistanceConstraint | None,
) -> list[dict[str, Any]]:
    """Enforce typed radius and map bounds across merged candidates before menu fetches."""
    if distance is None:
        return list(candidates)

    lat = _number_or_none(location.get("lat"))
    lng = _number_or_none(location.get("lng"))
    if lat is None or lng is None:
        return list(candidates)

    bounds = _validated_bounds(location.get("bounds"))
    raw_radius = location.get("radius")
    map_radius = (
        max(100, min(int(raw_radius), 20000))
        if bounds is None and raw_radius is not None
        else None
    )
    filtered: list[dict[str, Any]] = []
    for candidate in candidates:
        c_lat = _number_or_none(candidate.get("lat"))
        c_lng = _number_or_none(candidate.get("lng"))
        if c_lat is None or c_lng is None:
            continue
        dist = distance_meters(lat, lng, c_lat, c_lng)
        if not distance.accepts(dist):
            continue
        if map_radius is not None and dist > map_radius:
            continue
        if bounds is not None and not (
            bounds["south"] <= c_lat <= bounds["north"]
            and bounds["west"] <= c_lng <= bounds["east"]
        ):
            continue
        filtered.append(candidate)
    return filtered
