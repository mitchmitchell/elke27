from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

LINK_WAIT_SLICE_S: Final[float] = 1.0

DEFAULT_LINK_TOTAL_TIMEOUT_S: Final[float] = 15.0
"""Provisional overall deadline for ``async_link`` until hardware timing confirms it."""


@dataclass(frozen=True, slots=True)
class LinkDeadline:
    """Monotonic expiry for one full link attempt (connect, discovery, API_LINK)."""

    expiry: float
    total_timeout_s: float
    _monotonic: Callable[[], float]

    @classmethod
    def from_duration(
        cls,
        total_timeout_s: float,
        *,
        monotonic: Callable[[], float] | None = None,
    ) -> LinkDeadline:
        if monotonic is None:
            from time import monotonic as mono

            monotonic = mono
        start = monotonic()
        return cls(
            expiry=start + float(total_timeout_s),
            total_timeout_s=float(total_timeout_s),
            _monotonic=monotonic,
        )

    def expired(self) -> bool:
        return self._monotonic() >= self.expiry

    def remaining_s(self) -> float:
        return max(0.0, self.expiry - self._monotonic())

    def raise_if_expired(self, phase: str, *, api_link_sent: bool = False) -> None:
        from .errors import E27LinkTimeout

        now = self._monotonic()
        if now >= self.expiry:
            raise E27LinkTimeout(
                phase=phase,
                total_timeout_s=self.total_timeout_s,
                api_link_sent=api_link_sent,
            )

    def next_wait(self, phase: str, *, api_link_sent: bool = False) -> float:
        from .errors import E27LinkTimeout

        now = self._monotonic()
        remaining = self.expiry - now
        if remaining <= 0:
            raise E27LinkTimeout(
                phase=phase,
                total_timeout_s=self.total_timeout_s,
                api_link_sent=api_link_sent,
            )
        return min(LINK_WAIT_SLICE_S, remaining)


@dataclass
class LinkProgress:
    phase: str = "connect"
    api_link_sent: bool = False


def link_total_timeout_s_is_valid(value: float) -> bool:
    return math.isfinite(value) and value > 0.0
