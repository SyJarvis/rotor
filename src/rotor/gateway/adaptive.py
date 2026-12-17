from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from typing import Iterable


#: One out of every N ranked requests per model promotes a least-measured
#: channel of the top priority tier to the head of that tier. A fixed
#: exploration ratio is used instead of a score bonus because a cold channel's
#: score can never catch a warm channel's (see ``AdaptiveScorer.rank``); a ratio
#: guarantees the probe happens while leaving warm-channel ordering untouched.
DEFAULT_PROBE_EVERY = 10

#: A channel keeps being eligible for probes until it has this many outcomes.
#: With the default 9:1 success prior, 10 observations are where the prior and
#: the observed data carry equal weight; below that the score is still mostly a
#: guess, so probing must continue on merit grounds rather than score grounds.
DEFAULT_PROBE_MIN_OBSERVATIONS = 10


@dataclass(frozen=True, slots=True)
class AdaptiveWeights:
    """Weights used by the first, deliberately explainable routing policy."""

    success: float = 0.55
    latency: float = 0.25
    cost: float = 0.10
    load: float = 0.10


@dataclass(slots=True)
class ChannelPerformance:
    successes: int = 0
    failures: int = 0
    latency_ewma_ms: float | None = None
    cost_ewma: float | None = None
    inflight: int = 0

    @property
    def observations(self) -> int:
        return self.successes + self.failures


@dataclass(frozen=True, slots=True)
class AdaptiveScore:
    channel_id: int
    score: float
    success_probability: float
    latency_utility: float
    cost_utility: float
    load_utility: float
    observations: int


class AdaptiveScorer:
    """Maintain online channel statistics and produce explainable scores.

    Statistics are process-local in the MVP. Every outcome is also persisted in
    Rotor's usage ledger, which provides the training source for a later model.
    """

    def __init__(
        self,
        *,
        weights: AdaptiveWeights | None = None,
        ewma_alpha: float = 0.2,
        prior_successes: float = 9.0,
        prior_failures: float = 1.0,
        latency_target_ms: float = 2_000.0,
        cost_target: float = 0.01,
        probe_every: int = DEFAULT_PROBE_EVERY,
        probe_min_observations: int = DEFAULT_PROBE_MIN_OBSERVATIONS,
    ) -> None:
        self.weights = weights or AdaptiveWeights()
        self.ewma_alpha = ewma_alpha
        self.prior_successes = prior_successes
        self.prior_failures = prior_failures
        self.latency_target_ms = latency_target_ms
        self.cost_target = cost_target
        self.probe_every = max(int(probe_every), 0)
        self.probe_min_observations = max(int(probe_min_observations), 0)
        self._stats: dict[tuple[str, int], ChannelPerformance] = {}
        # One exploration tick per rank() call, plus a round-robin cursor so
        # several under-measured channels take turns instead of one of them
        # hogging every probe.
        self._probe_ticks: dict[str, int] = {}
        self._probe_cursor: dict[str, int] = {}
        self._lock = RLock()

    def configure(
        self,
        *,
        weights: AdaptiveWeights,
        ewma_alpha: float,
        prior_successes: float,
        prior_failures: float,
        latency_target_ms: float,
        cost_target: float,
    ) -> None:
        with self._lock:
            self.weights = weights
            self.ewma_alpha = ewma_alpha
            self.prior_successes = prior_successes
            self.prior_failures = prior_failures
            self.latency_target_ms = latency_target_ms
            self.cost_target = cost_target

    def begin(self, model: str, channel_id: int) -> None:
        with self._lock:
            self._get(model, channel_id).inflight += 1

    def end(self, model: str, channel_id: int) -> None:
        """Release an attempt that ended without an observable provider result."""
        with self._lock:
            stats = self._get(model, channel_id)
            stats.inflight = max(0, stats.inflight - 1)

    def observe(
        self,
        model: str,
        channel_id: int,
        *,
        success: bool,
        latency_ms: int | float | None,
        cost: float | None = None,
    ) -> None:
        with self._lock:
            stats = self._get(model, channel_id)
            stats.inflight = max(0, stats.inflight - 1)
            if success:
                stats.successes += 1
            else:
                stats.failures += 1
            if latency_ms is not None and latency_ms >= 0:
                stats.latency_ewma_ms = self._ewma(
                    stats.latency_ewma_ms, float(latency_ms)
                )
            if cost is not None and cost >= 0:
                stats.cost_ewma = self._ewma(stats.cost_ewma, float(cost))

    def rank(
        self,
        model: str,
        channels: Iterable[object],
        *,
        tie_order: dict[int, int] | None = None,
    ) -> list[object]:
        channels = list(channels)
        tie_order = tie_order or {}
        with self._lock:
            # Priority remains a hard administrative tier. ML only optimizes
            # within a tier so it cannot silently defeat operator intent.
            ordered = sorted(
                channels,
                key=lambda channel: (
                    -int(getattr(channel, "priority", 0)),
                    -self.score(model, channel).score,
                    tie_order.get(
                        int(getattr(channel, "id")),
                        int(getattr(channel, "id")),
                    ),
                ),
            )
            return self._promote_probe(model, ordered)

    def _promote_probe(
        self,
        model: str,
        ordered: list[object],
    ) -> list[object]:
        """Give an under-measured channel one slot at the head of its tier.

        Scores cannot express exploration: a zero-observation channel lands
        near the middle of the 0..1 range (default priors and default latency
        and cost utilities), so no bonus small enough not to disturb warm
        ordering can lift it above a healthy incumbent. Exploration is instead
        a fixed sampling ratio per model, which bounds the traffic an
        under-measured channel can take and cannot reorder warm channels at all.
        """
        if self.probe_every <= 0 or len(ordered) < 2:
            return ordered
        tick = self._probe_ticks.get(model, 0)
        self._probe_ticks[model] = tick + 1
        # The first probe lands on the probe_every-th rank() call so the
        # process keeps its initial ordering during the first exploration
        # window instead of sending the very first request to an unknown.
        if (tick + 1) % self.probe_every:
            return ordered
        top_priority = int(getattr(ordered[0], "priority", 0))
        candidates = [
            channel
            for channel in ordered
            if int(getattr(channel, "priority", 0)) == top_priority
            and float(getattr(channel, "weight", 1)) > 0
            and self._observations(model, int(getattr(channel, "id")))
            < self.probe_min_observations
        ]
        if not candidates:
            return ordered
        # A saturated channel would be rejected by admit_attempt(), which would
        # waste the tick; wait for the next window instead.
        idle = [
            channel
            for channel in candidates
            if self._inflight(model, int(getattr(channel, "id"))) == 0
        ]
        if not idle:
            return ordered
        candidates = idle
        cursor = self._probe_cursor.get(model, 0)
        self._probe_cursor[model] = cursor + 1
        probe = candidates[cursor % len(candidates)]
        probe_id = int(getattr(probe, "id"))
        if int(getattr(ordered[0], "id")) == probe_id:
            return ordered
        return [
            probe,
            *(channel for channel in ordered if int(getattr(channel, "id")) != probe_id),
        ]

    def _observations(self, model: str, channel_id: int) -> int:
        stats = self._stats.get((model, channel_id))
        return 0 if stats is None else stats.observations

    def _inflight(self, model: str, channel_id: int) -> int:
        stats = self._stats.get((model, channel_id))
        return 0 if stats is None else stats.inflight

    def score(self, model: str, channel: object) -> AdaptiveScore:
        channel_id = int(getattr(channel, "id"))
        with self._lock:
            stats = self._get(model, channel_id)
            success_probability = (
                stats.successes + self.prior_successes
            ) / (
                stats.observations + self.prior_successes + self.prior_failures
            )
            latency_utility = self._inverse_utility(
                stats.latency_ewma_ms, self.latency_target_ms
            )
            cost_utility = self._inverse_utility(
                stats.cost_ewma, self.cost_target
            )
            load_utility = 1.0 / (1.0 + stats.inflight)
            weights = self.weights
            score = (
                weights.success * success_probability
                + weights.latency * latency_utility
                + weights.cost * cost_utility
                + weights.load * load_utility
            )
            return AdaptiveScore(
                channel_id=channel_id,
                score=score,
                success_probability=success_probability,
                latency_utility=latency_utility,
                cost_utility=cost_utility,
                load_utility=load_utility,
                observations=stats.observations,
            )

    def snapshot(self, model: str, channels: Iterable[object]) -> dict[int, dict]:
        return {
            item.channel_id: {
                "score": round(item.score, 6),
                "success_probability": round(item.success_probability, 6),
                "latency_utility": round(item.latency_utility, 6),
                "cost_utility": round(item.cost_utility, 6),
                "load_utility": round(item.load_utility, 6),
                "observations": item.observations,
            }
            for item in (self.score(model, channel) for channel in channels)
        }

    def _get(self, model: str, channel_id: int) -> ChannelPerformance:
        return self._stats.setdefault((model, channel_id), ChannelPerformance())

    def _ewma(self, previous: float | None, value: float) -> float:
        if previous is None:
            return value
        return self.ewma_alpha * value + (1.0 - self.ewma_alpha) * previous

    @staticmethod
    def _inverse_utility(value: float | None, target: float) -> float:
        if value is None:
            return 0.5
        if target <= 0:
            return 1.0 if value <= 0 else 0.0
        return target / (target + value)
