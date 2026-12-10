"""Persistence throttle for high-frequency transient progress events.

Non-terminal ``file_change_preview`` frames and repeated same-phase
``model_activity`` heartbeats are purely cosmetic progress signals. Persisting
every 200ms/1s tick to SQLite causes severe WAL write amplification and lock
contention during long code-generation turns.

All audit, recovery, tool, text, usage, phase-transition, and terminal
``file_change_preview(complete=True)`` events remain 100% durable with
contiguous ``seq`` numbers.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import JsonValue

DEFAULT_PREVIEW_MIN_INTERVAL = 3.0
DEFAULT_MAX_INTERMEDIATE_PREVIEWS = 2
DEFAULT_ACTIVITY_MIN_INTERVAL = 5.0
DEFAULT_ACTIVITY_BACKOFF_INTERVAL = 10.0
DEFAULT_ACTIVITY_BACKOFF_AFTER = 3


@dataclass
class _PreviewState:
    count: int = 0
    last_at: float = float("-inf")
    saw_path: bool = False


@dataclass
class _ActivityState:
    phase: str | None = None
    same_phase_count: int = 0
    last_at: float = float("-inf")


class TransientEventThrottle:
    """Decide whether a transient progress event should be persisted to SQLite."""

    def __init__(
        self,
        *,
        preview_min_interval: float = DEFAULT_PREVIEW_MIN_INTERVAL,
        max_intermediate_previews: int = DEFAULT_MAX_INTERMEDIATE_PREVIEWS,
        activity_min_interval: float = DEFAULT_ACTIVITY_MIN_INTERVAL,
        activity_backoff_interval: float = DEFAULT_ACTIVITY_BACKOFF_INTERVAL,
        activity_backoff_after: int = DEFAULT_ACTIVITY_BACKOFF_AFTER,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._preview_min_interval = preview_min_interval
        self._max_intermediate_previews = max_intermediate_previews
        self._activity_min_interval = activity_min_interval
        self._activity_backoff_interval = activity_backoff_interval
        self._activity_backoff_after = activity_backoff_after
        self._clock = clock
        self._previews: dict[tuple[object, object], _PreviewState] = {}
        self._activities: dict[object, _ActivityState] = {}

    def should_persist(self, kind: str, data: dict[str, JsonValue]) -> bool:
        if kind == "file_change_preview":
            return self._should_persist_preview(data)
        if kind == "model_activity":
            return self._should_persist_activity(data)
        return True

    def _should_persist_preview(self, data: dict[str, JsonValue]) -> bool:
        if data.get("complete") is True:
            return True
        step_index = data.get("step_index")
        call_id = data.get("provider_call_id")
        replaces = data.get("replaces_provider_call_id")
        key = (step_index, call_id)
        if replaces is not None and replaces != call_id:
            prior = self._previews.pop((step_index, replaces), None)
            if prior is not None:
                self._previews[key] = prior
                # Ensure frontend migrates the already-emitted preview card id.
                prior.last_at = self._clock()
                prior.count += 1
                if data.get("path") is not None:
                    prior.saw_path = True
                return True
        state = self._previews.get(key)
        now = self._clock()
        has_path = data.get("path") is not None
        if state is None:
            if self._max_intermediate_previews <= 0:
                return False
            self._previews[key] = _PreviewState(count=1, last_at=now, saw_path=has_path)
            return True
        if state.count >= self._max_intermediate_previews:
            return False
        if has_path and not state.saw_path:
            state.count += 1
            state.last_at = now
            state.saw_path = True
            return True
        if now - state.last_at < self._preview_min_interval:
            return False
        state.count += 1
        state.last_at = now
        state.saw_path = state.saw_path or has_path
        return True

    def _should_persist_activity(self, data: dict[str, JsonValue]) -> bool:
        step_index = data.get("step_index")
        phase = data.get("phase")
        phase_key = phase if isinstance(phase, str) else None
        now = self._clock()
        state = self._activities.get(step_index)
        if state is None or state.phase != phase_key:
            self._activities[step_index] = _ActivityState(
                phase=phase_key,
                same_phase_count=1,
                last_at=now,
            )
            return True
        interval = (
            self._activity_backoff_interval
            if state.same_phase_count >= self._activity_backoff_after
            else self._activity_min_interval
        )
        if now - state.last_at < interval:
            return False
        state.same_phase_count += 1
        state.last_at = now
        return True


__all__ = [
    "DEFAULT_ACTIVITY_BACKOFF_AFTER",
    "DEFAULT_ACTIVITY_BACKOFF_INTERVAL",
    "DEFAULT_ACTIVITY_MIN_INTERVAL",
    "DEFAULT_MAX_INTERMEDIATE_PREVIEWS",
    "DEFAULT_PREVIEW_MIN_INTERVAL",
    "TransientEventThrottle",
]
