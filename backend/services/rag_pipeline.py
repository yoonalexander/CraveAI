from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, Sequence

from backend.config import get_settings
from backend.services.chat_catalog import find_chat_catalog_candidates, merge_catalog_candidates
from backend.services.craving_intent import extract_craving_intent, fallback_intent
from backend.services.dish_budget import BUDGET_CONSTRAINT_ID, parse_dish_budget
from backend.services.evidence_ranker import (
    assess_candidate_evidence,
    rank_evidence_candidates,
    requires_ingredient_verification,
    sanitize_candidate_evidence,
)
from backend.services.menu_evidence import enrich_candidates_with_menu_evidence
from backend.services.observability import telemetry
from backend.services.recommendation_models import IntentConstraint
from backend.services.restaurant_retrieval import (
    PlacesRequestCount, _number_or_none, _validated_bounds, retrieve_candidate_restaurants,
)
from backend.services.session_constraints import (
    extract_user_turns,
    filter_candidates_by_area,
    intersect_location_with_distance,
    resolve_session_constraints,
)

logger = logging.getLogger(__name__)
if not logger.handlers:
    _log_handler = logging.StreamHandler()
    _log_handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    logger.addHandler(_log_handler)
logger.setLevel(logging.INFO)
logger.propagate = False

settings = get_settings()
PIPELINE_TIMEOUT_SECONDS = settings.CHAT_PIPELINE_TIMEOUT_SECONDS


async def generate_recommendations(
    user_query: str,
    location: dict[str, Any],
    candidate_places: Sequence[dict[str, Any]] | None = None,
    on_stage: Callable[[str, str], Awaitable[None]] | None = None,
    *,
    latest_query: str | None = None,
    use_catalog: bool = True,
) -> dict[str, Any]:
    """Run the evidence-grounded, dish-oriented recommendation pipeline."""
    total_started = time.perf_counter()
    stage = "intent"
    candidate_count = 0
    local_count = 0
    recommendations_count = 0
    abstained = False
    timed_out = False
    errored = False
    places_count = PlacesRequestCount()
    session_enabled = getattr(get_settings(), "SESSION_CONSTRAINTS_ENABLED", True)
    if session_enabled:
        session = resolve_session_constraints(extract_user_turns(user_query, latest_query))
        budget = session.budget
        distance = session.distance
    else:
        budget = parse_dish_budget(latest_query if latest_query is not None else user_query)
        distance = None
    effective_location = intersect_location_with_distance(location, distance)

    def measured(result):
        return {**result, "places_requests": places_count.attempts, "catalog_candidates": local_count}

    try:
        async with asyncio.timeout(PIPELINE_TIMEOUT_SECONDS):
            started = time.perf_counter()
            await _emit_stage(on_stage, "understanding", "Understanding your craving")
            intent = await extract_craving_intent(user_query)
            if budget:
                # Price evidence is checked against the request and stored
                # amount in code. The model's free-text price constraints
                # cannot establish a verified price.
                intent = intent.model_copy(update={"constraints": [
                    *(item for item in intent.constraints if item.dimension != "price"),
                    IntentConstraint(
                        id=BUDGET_CONSTRAINT_ID, dimension="price", value="published price within budget",
                        polarity="include", strength="required",
                    ),
                ]})
            _log_stage("intent", started, constraints=len(intent.constraints))

            stage = "retrieval"
            started = time.perf_counter()
            await _emit_stage(on_stage, "retrieval", "Searching restaurants in the confirmed area")
            provider = retrieve_candidate_restaurants(intent, effective_location, candidate_places or (), places_count=places_count)
            lat, lng = _number_or_none(effective_location.get("lat")), _number_or_none(effective_location.get("lng"))
            if use_catalog and get_settings().CHAT_CATALOG_PILOT_ENABLED and lat is not None and lng is not None:
                radius = max(100, min(int(effective_location.get("radius") or 5000), 20000))
                candidates, local = await asyncio.gather(
                    provider, find_chat_catalog_candidates(
                        intent, lat, lng, radius, _validated_bounds(effective_location.get("bounds")), budget,
                    ),
                )
                local_count = len(local)
                candidates = merge_catalog_candidates(candidates, local)
            else:
                candidates = await provider
            candidates = filter_candidates_by_area(candidates, location, distance)
            candidate_count = len(candidates)
            _log_stage("retrieval", started, candidates=candidate_count)
            if not candidates:
                abstained = True
                if requires_ingredient_verification(intent):
                    return measured(rank_evidence_candidates(intent, [], []))
                return measured(_empty_response(intent.model_dump(), "no evidence-backed candidates"))

            stage = "menu_evidence"
            started = time.perf_counter()
            await _emit_stage(on_stage, "evidence", "Checking attributable menu evidence")
            candidates = sanitize_candidate_evidence(candidates)
            if not budget:
                candidates = await enrich_candidates_with_menu_evidence(candidates, intent)
            candidates = sanitize_candidate_evidence(candidates)
            menu_evidence_count = sum(
                evidence.get("kind") in {"official_menu", "official_website"}
                for candidate in candidates
                for evidence in candidate.get("evidence") or []
            )
            _log_stage(
                "menu_evidence",
                started,
                candidates=candidate_count,
                evidence=menu_evidence_count,
            )

            stage = "assessment"
            started = time.perf_counter()
            await _emit_stage(on_stage, "assessment", "Comparing evidence with your constraints")
            assessments = await assess_candidate_evidence(intent, candidates)
            _log_stage("assessment", started, candidates=len(assessments))

            stage = "scoring"
            started = time.perf_counter()
            await _emit_stage(on_stage, "ranking", "Ranking the verified nearby matches")
            result = rank_evidence_candidates(intent, candidates, assessments, budget=budget)
            recommendations_count = len(result.get("recommendations") or [])
            abstained = recommendations_count == 0
            if budget and not result["recommendations"] and not requires_ingredient_verification(intent):
                result["reply"] = "I couldn't verify a published CAD price for the requested dish and portion within your budget."
            _log_stage(
                "scoring",
                started,
                candidates=recommendations_count,
            )
            return measured(result)
    except TimeoutError:
        timed_out = True
        logger.warning(
            "recommendation_pipeline stage=%s outcome=timeout candidates=%d",
            stage,
            candidate_count,
        )
        intent = fallback_intent(user_query)
        return measured(_empty_response(intent.model_dump(), "the search timed out"))
    except Exception as exc:
        errored = True
        logger.exception(
            "recommendation_pipeline stage=%s outcome=error error_type=%s",
            stage,
            type(exc).__name__,
            # Keep the original frames and error_type field without messages or
            # chained causes containing request/provider data (see SECURITY.md).
            exc_info=(Exception, Exception("Exception details omitted."), exc.__traceback__),
        )
        intent = fallback_intent(user_query)
        return measured(_empty_response(intent.model_dump(), "the evidence search failed"))
    finally:
        total_duration_ms = (time.perf_counter() - total_started) * 1000
        telemetry.record_stage("total", total_duration_ms)
        telemetry.record_request(
            recommendations_count=recommendations_count,
            abstained=abstained,
            timed_out=timed_out,
            errored=errored,
            places_attempts=places_count.attempts,
            catalog_candidates=local_count,
        )
        logger.info(
            "recommendation_pipeline stage=total duration_ms=%.1f candidates=%d catalog_candidates=%d places_requests=%d",
            total_duration_ms,
            candidate_count,
            local_count,
            places_count.attempts,
        )


async def _emit_stage(
    callback: Callable[[str, str], Awaitable[None]] | None,
    stage: str,
    message: str,
) -> None:
    if callback is not None:
        await callback(stage, message)


def extract_search_terms(user_query: str) -> list[str]:
    """Backward-compatible local helper used by diagnostics and older clients."""
    return [item.text for item in fallback_intent(user_query).search_queries]


def _empty_response(intent: dict[str, Any], outcome: str) -> dict[str, Any]:
    return {
        "reply": (
            "I couldn't verify a strong nearby match from the available menu evidence "
            f"because {outcome}. Try widening the search area or relaxing one preference."
        ),
        "recommendations": [],
        "intent": intent,
    }


def _log_stage(
    stage: str,
    started: float,
    *,
    candidates: int = 0,
    constraints: int = 0,
    evidence: int = 0,
) -> None:
    duration_ms = (time.perf_counter() - started) * 1000
    telemetry.record_stage(stage, duration_ms)
    logger.info(
        (
            "recommendation_pipeline stage=%s duration_ms=%.1f "
            "candidates=%d constraints=%d evidence=%d"
        ),
        stage,
        duration_ms,
        candidates,
        constraints,
        evidence,
    )


def _normalize_query(user_query: str) -> str:
    """Retained for compatibility with existing diagnostics."""
    normalized = re.sub(r"[^\w\s-]", " ", user_query.lower(), flags=re.UNICODE)
    return re.sub(r"\s+", " ", normalized).strip()
