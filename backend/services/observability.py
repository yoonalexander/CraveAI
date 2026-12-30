"""Lightweight, aggregate-only, thread-safe telemetry for the recommendation pipeline.

Strictly prohibits storing prompts, menu text, user identifiers, IPs, place IDs,
or coordinates. Only integer counters and bounded stage latency samples are kept.
"""
from __future__ import annotations

from collections import deque
import math
import threading
from typing import Any

MAX_STAGE_SAMPLES = 200
_ALLOWED_STAGES = frozenset({
    "intent",
    "retrieval",
    "menu_evidence",
    "assessment",
    "scoring",
    "total",
})


def _percentile(ordered: list[float], fraction: float) -> float:
    if not ordered:
        return 0.0
    index = min(len(ordered) - 1, max(0, math.ceil(fraction * len(ordered)) - 1))
    return round(ordered[index], 1)


class PipelineTelemetry:
    """In-memory aggregate counters and bounded per-stage latency ring buffers."""

    def __init__(self, max_stage_samples: int = MAX_STAGE_SAMPLES) -> None:
        self._max_stage_samples = max(1, int(max_stage_samples))
        self._lock = threading.Lock()
        self._reset_locked()

    def _reset_locked(self) -> None:
        self._requests_total = 0
        self._recommendations_returned = 0
        self._abstentions_total = 0
        self._timeouts_total = 0
        self._errors_total = 0
        self._places_attempts_total = 0
        self._catalog_candidates_total = 0
        self._fts_queries_total = 0
        self._fts_fallbacks_total = 0
        self._stage_durations_ms: dict[str, deque[float]] = {}

    def record_stage(self, stage: str, duration_ms: float) -> None:
        safe_stage = stage if stage in _ALLOWED_STAGES else "other"
        safe_duration = max(0.0, float(duration_ms))
        with self._lock:
            buf = self._stage_durations_ms.get(safe_stage)
            if buf is None:
                buf = deque(maxlen=self._max_stage_samples)
                self._stage_durations_ms[safe_stage] = buf
            buf.append(safe_duration)

    def record_fts(self, used_fts: bool, fallback: bool) -> None:
        with self._lock:
            if used_fts:
                self._fts_queries_total += 1
            if fallback:
                self._fts_fallbacks_total += 1

    def record_request(
        self,
        *,
        recommendations_count: int = 0,
        abstained: bool = False,
        timed_out: bool = False,
        errored: bool = False,
        places_attempts: int = 0,
        catalog_candidates: int = 0,
    ) -> None:
        with self._lock:
            self._requests_total += 1
            self._recommendations_returned += max(0, int(recommendations_count))
            if abstained:
                self._abstentions_total += 1
            if timed_out:
                self._timeouts_total += 1
            if errored:
                self._errors_total += 1
            self._places_attempts_total += max(0, int(places_attempts))
            self._catalog_candidates_total += max(0, int(catalog_candidates))

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            stages: dict[str, dict[str, int | float]] = {}
            for stage, samples in sorted(self._stage_durations_ms.items()):
                ordered = sorted(samples)
                stages[stage] = {
                    "count": len(ordered),
                    "p50_ms": _percentile(ordered, 0.50),
                    "p95_ms": _percentile(ordered, 0.95),
                }
            return {
                "requests_total": self._requests_total,
                "recommendations_returned": self._recommendations_returned,
                "abstentions_total": self._abstentions_total,
                "timeouts_total": self._timeouts_total,
                "errors_total": self._errors_total,
                "places_attempts_total": self._places_attempts_total,
                "catalog_candidates_total": self._catalog_candidates_total,
                "fts_queries_total": self._fts_queries_total,
                "fts_fallbacks_total": self._fts_fallbacks_total,
                "stage_durations_ms": stages,
            }

    def reset(self) -> None:
        with self._lock:
            self._reset_locked()


telemetry = PipelineTelemetry()
