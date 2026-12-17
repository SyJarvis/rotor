"""Behaviour of the adaptive scorer's exploration floor for under-measured channels.

A channel whose score can never beat a warm incumbent would receive no traffic
and therefore never accumulate the observations that would raise its score. The
scorer breaks that deadlock with a fixed per-model sampling ratio instead of a
score bonus, because a bonus small enough not to disturb warm ordering cannot
close the gap.
"""

from types import SimpleNamespace

from rotor.gateway.adaptive import (
    DEFAULT_PROBE_EVERY,
    DEFAULT_PROBE_MIN_OBSERVATIONS,
    AdaptiveScorer,
)


def channel(channel_id: int, *, priority: int = 1, weight: int = 1):
    return SimpleNamespace(id=channel_id, priority=priority, weight=weight)


def warm_channel(scorer: AdaptiveScorer, model: str, target) -> None:
    """Give a channel enough successful outcomes to look healthy."""
    for _ in range(DEFAULT_PROBE_MIN_OBSERVATIONS):
        scorer.observe(model, target.id, success=True, latency_ms=50.0, cost=1e-5)


def test_under_measured_channel_eventually_reaches_the_head() -> None:
    scorer = AdaptiveScorer(probe_every=4)
    warm = channel(1)
    cold = channel(2)
    warm_channel(scorer, "model", warm)

    # The warm channel outranks the cold one in the first window.
    assert scorer.rank("model", [warm, cold])[0] is warm

    # Within one probe window the cold channel is promoted exactly once.
    leaders = [scorer.rank("model", [warm, cold])[0] for _ in range(4)]
    assert cold in leaders


def test_probe_ratio_is_bounded_per_model() -> None:
    scorer = AdaptiveScorer(probe_every=10)
    warm = channel(1)
    cold = channel(2)
    warm_channel(scorer, "model", warm)

    promotions = sum(
        1 for _ in range(100) if scorer.rank("model", [warm, cold])[0] is cold
    )
    # One promotion per window, not a takeover of the warm channel's traffic.
    assert promotions == 10


def test_probe_does_not_cross_priority_tiers() -> None:
    scorer = AdaptiveScorer(probe_every=2)
    preferred = channel(1, priority=10)
    cold_low = channel(2, priority=1)

    leaders = [scorer.rank("model", [preferred, cold_low])[0] for _ in range(4)]
    assert all(leader is preferred for leader in leaders)


def test_probe_stops_once_a_channel_is_measured() -> None:
    scorer = AdaptiveScorer(probe_every=2)
    warm = channel(1)
    explored = channel(2)
    warm_channel(scorer, "model", warm)
    warm_channel(scorer, "model", explored)

    leaders = [scorer.rank("model", [warm, explored])[0] for _ in range(8)]
    # Both are fully measured, so ordering falls back to score alone.
    assert len(set(id(leader) for leader in leaders)) == 1


def test_zero_weight_channel_is_never_probed() -> None:
    scorer = AdaptiveScorer(probe_every=2)
    warm = channel(1)
    disabled = channel(2, weight=0)
    warm_channel(scorer, "model", warm)

    leaders = [scorer.rank("model", [warm, disabled])[0] for _ in range(8)]
    assert all(leader is warm for leader in leaders)


def test_single_channel_is_returned_unchanged() -> None:
    scorer = AdaptiveScorer(probe_every=1)
    only = channel(1)
    assert scorer.rank("model", [only]) == [only]


def test_probe_every_zero_disables_exploration() -> None:
    scorer = AdaptiveScorer(probe_every=0)
    warm = channel(1)
    cold = channel(2)
    warm_channel(scorer, "model", warm)

    leaders = [scorer.rank("model", [warm, cold])[0] for _ in range(20)]
    assert all(leader is warm for leader in leaders)


def test_ranked_channels_keep_their_membership() -> None:
    scorer = AdaptiveScorer(probe_every=1)
    warm = channel(1)
    cold = channel(2)
    warm_channel(scorer, "model", warm)

    ranked = scorer.rank("model", [warm, cold])
    assert sorted(id(item) for item in ranked) == sorted([id(warm), id(cold)])


def test_probe_defaults_are_shared_by_the_router() -> None:
    scorer = AdaptiveScorer()
    assert scorer.probe_every == DEFAULT_PROBE_EVERY
    assert scorer.probe_min_observations == DEFAULT_PROBE_MIN_OBSERVATIONS
