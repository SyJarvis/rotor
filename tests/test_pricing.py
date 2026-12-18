from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from rotor.gateway.accounting import UsageData
from rotor.gateway.pricing import (
    calculate_usage_cost,
    tariff_from_litellm,
    tariff_from_models_dev,
)


def _channel(tariffs: dict) -> SimpleNamespace:
    return SimpleNamespace(extra={"tariffs": tariffs})


def _usage() -> UsageData:
    return UsageData(
        prompt_tokens=100,
        completion_tokens=5,
        total_tokens=105,
        uncached_input_tokens=10,
        cached_tokens=70,
        cache_write_tokens=20,
        cache_write_5m_tokens=12,
        cache_write_1h_tokens=8,
    )


def test_static_tariff_calculates_each_cache_bucket() -> None:
    channel = _channel({
        "provider-model": {
            "version": "provider-2026-08-19",
            "currency": "USD",
            "rates": {
                "input": 2.0,
                "cache_read": 0.2,
                "cache_write": 2.5,
                "cache_write_5m": 2.5,
                "cache_write_1h": 4.0,
                "output": 12.0,
            },
        }
    })

    result = calculate_usage_cost(
        channel,
        logical_model="logical-model",
        provider_model="provider-model",
        usage=_usage(),
        at=datetime(2026, 8, 19, tzinfo=timezone.utc),
    )

    assert result.status == "calculated"
    assert result.input_cost == pytest.approx(
        (10 * 2.0 + 70 * 0.2 + 12 * 2.5 + 8 * 4.0) / 1_000_000
    )
    assert result.output_cost == pytest.approx(5 * 12.0 / 1_000_000)
    assert result.total_cost == pytest.approx(
        result.input_cost + result.output_cost
    )
    assert result.tariff_version == "provider-2026-08-19"
    assert result.tariff_period == "default"


def test_daily_period_overrides_default_rates_in_configured_timezone() -> None:
    channel = _channel({
        "*": {
            "version": "deepseek-2026-08-19",
            "currency": "CNY",
            "timezone": "Asia/Shanghai",
            "rates": {
                "input": 4.0,
                "cache_read": 1.0,
                "cache_write": 4.0,
                "output": 8.0,
            },
            "periods": [{
                "name": "off_peak",
                "start": "00:30",
                "end": "08:30",
                "rates": {
                    "input": 2.0,
                    "cache_read": 0.5,
                    "cache_write": 2.0,
                    "output": 4.0,
                },
            }],
        }
    })

    off_peak = calculate_usage_cost(
        channel,
        logical_model="model",
        provider_model="model",
        usage=_usage(),
        at=datetime(2026, 8, 18, 17, 0, tzinfo=timezone.utc),
    )
    peak = calculate_usage_cost(
        channel,
        logical_model="model",
        provider_model="model",
        usage=_usage(),
        at=datetime(2026, 8, 19, 2, 0, tzinfo=timezone.utc),
    )

    assert off_peak.tariff_period == "off_peak"
    assert off_peak.snapshot["rates"]["input"] == 2.0
    assert peak.tariff_period == "default"
    assert peak.snapshot["rates"]["input"] == 4.0
    assert off_peak.total_cost < peak.total_cost


def test_epoch_timestamp_anchors_period_to_request_start() -> None:
    channel = _channel({
        "*": {
            "version": "anchored-v1",
            "currency": "USD",
            "timezone": "UTC",
            "rates": {
                "input": 2.0,
                "cache_read": 1.0,
                "cache_write": 2.0,
                "output": 4.0,
            },
            "periods": [{
                "name": "first_hour",
                "start": "00:00",
                "end": "01:00",
                "rates": {"input": 1.0},
            }],
        }
    })

    result = calculate_usage_cost(
        channel,
        logical_model="model",
        provider_model="model",
        usage=_usage(),
        at=datetime(2026, 8, 19, 0, 30, tzinfo=timezone.utc).timestamp(),
    )

    assert result.tariff_period == "first_hour"
    assert result.snapshot["rates"]["input"] == 1.0


def test_cross_midnight_period_is_supported() -> None:
    channel = _channel({
        "*": {
            "version": "night-v1",
            "currency": "USD",
            "timezone": "UTC",
            "rates": {"input": 2, "cache_read": 1, "cache_write": 2, "output": 4},
            "periods": [{
                "name": "night",
                "start": "22:00",
                "end": "06:00",
                "rates": {"input": 1},
            }],
        }
    })

    before_midnight = calculate_usage_cost(
        channel,
        logical_model="model",
        provider_model="model",
        usage=_usage(),
        at=datetime(2026, 8, 19, 23, 0, tzinfo=timezone.utc),
    )
    after_midnight = calculate_usage_cost(
        channel,
        logical_model="model",
        provider_model="model",
        usage=_usage(),
        at=datetime(2026, 8, 20, 1, 0, tzinfo=timezone.utc),
    )

    assert before_midnight.tariff_period == "night"
    assert after_midnight.tariff_period == "night"


def test_missing_tariff_or_required_rate_stays_unknown() -> None:
    no_tariff = calculate_usage_cost(
        SimpleNamespace(extra={}),
        logical_model="model",
        provider_model="model",
        usage=_usage(),
    )
    incomplete = calculate_usage_cost(
        _channel({
            "*": {
                "version": "incomplete-v1",
                "currency": "USD",
                "rates": {"input": 1.0},
            }
        }),
        logical_model="model",
        provider_model="model",
        usage=_usage(),
    )

    assert no_tariff.status == "unknown"
    assert incomplete.status == "incomplete_tariff"
    assert incomplete.total_cost == 0.0


def test_missing_provider_usage_is_not_treated_as_free() -> None:
    result = calculate_usage_cost(
        _channel({
            "*": {
                "version": "configured-v1",
                "currency": "USD",
                "rates": {
                    "input": 1.0,
                    "cache_read": 1.0,
                    "cache_write": 1.0,
                    "output": 1.0,
                },
            }
        }),
        logical_model="model",
        provider_model="model",
        usage=UsageData(usage_source="missing"),
    )

    assert result.status == "unknown"
    assert result.total_cost == 0.0


def test_invalid_timezone_does_not_break_request_accounting() -> None:
    result = calculate_usage_cost(
        _channel({
            "*": {
                "version": "bad-zone-v1",
                "currency": "USD",
                "timezone": "Mars/Olympus",
                "rates": {"input": 1.0, "cache_read": 1.0,
                          "cache_write": 1.0, "output": 1.0},
            }
        }),
        logical_model="model",
        provider_model="model",
        usage=_usage(),
    )

    assert result.status == "invalid_tariff"


@pytest.mark.parametrize(
    "extra",
    [
        ["not", "an", "object"],
        {"tariffs": ["not", "an", "object"]},
        {"tariffs": {"*": "not-an-object"}},
    ],
)
def test_malformed_tariff_container_is_observed_not_raised(extra) -> None:
    result = calculate_usage_cost(
        SimpleNamespace(extra=extra),
        logical_model="model",
        provider_model="model",
        usage=_usage(),
    )

    assert result.status == "invalid_tariff"


def test_period_weekdays_distinguish_weekday_peak_and_weekend_off_peak() -> None:
    channel = _channel({
        "*": {
            "version": "weekday-v1",
            "currency": "USD",
            "timezone": "UTC",
            "rates": {
                "input": 4.0,
                "cache_read": 1.0,
                "cache_write": 4.0,
                "output": 8.0,
            },
            "periods": [
                {
                    "name": "weekday_peak",
                    "weekdays": ["mon", "Tuesday", 2, "THU", "fri"],
                    "start": "09:00",
                    "end": "18:00",
                    "rates": {"input": 6.0, "output": 12.0},
                },
                {
                    "name": "weekend_off_peak",
                    "weekdays": ["sat", "sunday"],
                    "start": "00:00",
                    "end": "23:59",
                    "rates": {"input": 2.0, "output": 4.0},
                },
            ],
        }
    })

    # 2026-08-19 is Wednesday
    wed_peak = calculate_usage_cost(
        channel,
        logical_model="m",
        provider_model="m",
        usage=_usage(),
        at=datetime(2026, 8, 19, 10, 0, tzinfo=timezone.utc),
    )
    wed_evening = calculate_usage_cost(
        channel,
        logical_model="m",
        provider_model="m",
        usage=_usage(),
        at=datetime(2026, 8, 19, 20, 0, tzinfo=timezone.utc),
    )
    # 2026-08-22 is Saturday
    sat_midday = calculate_usage_cost(
        channel,
        logical_model="m",
        provider_model="m",
        usage=_usage(),
        at=datetime(2026, 8, 22, 12, 0, tzinfo=timezone.utc),
    )

    assert wed_peak.tariff_period == "weekday_peak"
    assert wed_peak.snapshot["rates"]["input"] == 6.0
    assert wed_evening.tariff_period == "default"
    assert wed_evening.snapshot["rates"]["input"] == 4.0
    assert sat_midday.tariff_period == "weekend_off_peak"
    assert sat_midday.snapshot["rates"]["input"] == 2.0


def test_cross_midnight_period_checks_previous_weekday_after_midnight() -> None:
    channel = _channel({
        "*": {
            "version": "fri-night-v1",
            "currency": "USD",
            "timezone": "UTC",
            "rates": {
                "input": 4.0,
                "cache_read": 1.0,
                "cache_write": 4.0,
                "output": 8.0,
            },
            "periods": [{
                "name": "friday_night",
                "weekdays": ["fri"],
                "start": "22:00",
                "end": "02:00",
                "rates": {"input": 1.5},
            }],
        }
    })

    # 2026-08-21 is Friday, 2026-08-22 is Saturday
    friday_early = calculate_usage_cost(
        channel,
        logical_model="m",
        provider_model="m",
        usage=_usage(),
        at=datetime(2026, 8, 21, 1, 0, tzinfo=timezone.utc),
    )
    friday_late = calculate_usage_cost(
        channel,
        logical_model="m",
        provider_model="m",
        usage=_usage(),
        at=datetime(2026, 8, 21, 23, 0, tzinfo=timezone.utc),
    )
    saturday_early = calculate_usage_cost(
        channel,
        logical_model="m",
        provider_model="m",
        usage=_usage(),
        at=datetime(2026, 8, 22, 1, 0, tzinfo=timezone.utc),
    )
    saturday_late = calculate_usage_cost(
        channel,
        logical_model="m",
        provider_model="m",
        usage=_usage(),
        at=datetime(2026, 8, 22, 23, 0, tzinfo=timezone.utc),
    )

    assert friday_early.tariff_period == "default"
    assert friday_late.tariff_period == "friday_night"
    assert saturday_early.tariff_period == "friday_night"
    assert saturday_late.tariff_period == "default"


@pytest.mark.parametrize(
    "bad_weekdays",
    [
        [],
        "mon",
        [True],
        [-1],
        [7],
        ["funday"],
        [1.5],
    ],
)
def test_invalid_period_weekdays_returns_invalid_tariff(bad_weekdays) -> None:
    channel = _channel({
        "*": {
            "version": "bad-weekdays-v1",
            "currency": "USD",
            "rates": {"input": 2.0, "cache_read": 0.5, "cache_write": 2.0, "output": 4.0},
            "periods": [{
                "name": "p",
                "weekdays": bad_weekdays,
                "start": "00:00",
                "end": "08:00",
                "rates": {"input": 1.0},
            }],
        }
    })

    result = calculate_usage_cost(
        channel,
        logical_model="m",
        provider_model="m",
        usage=_usage(),
        at=datetime(2026, 8, 19, 12, 0, tzinfo=timezone.utc),
    )
    assert result.status == "invalid_tariff"


def test_tiers_select_highest_matching_threshold_and_compose_with_periods() -> None:
    channel = _channel({
        "*": {
            "version": "tiered-v1",
            "currency": "USD",
            "timezone": "UTC",
            "rates": {
                "input": 3.0,
                "cache_read": 0.3,
                "cache_write": 3.75,
                "output": 15.0,
            },
            "tiers": [
                {
                    "min_input_tokens": 200_001,
                    "rates": {"input": 6.0, "output": 22.5},
                },
                {
                    "name": "ultra_long",
                    "min_input_tokens": 500_000,
                    "rates": {"input": 10.0, "output": 30.0},
                },
            ],
            "periods": [{
                "name": "off_peak",
                "start": "00:00",
                "end": "06:00",
                "rates": {"output": 10.0},
            }],
        }
    })

    below = calculate_usage_cost(
        channel,
        logical_model="m",
        provider_model="m",
        usage=UsageData(
            prompt_tokens=200_000,
            completion_tokens=1000,
            uncached_input_tokens=150_000,
            cached_tokens=50_000,
        ),
        at=datetime(2026, 8, 19, 12, 0, tzinfo=timezone.utc),
    )
    mid_tier = calculate_usage_cost(
        channel,
        logical_model="m",
        provider_model="m",
        usage=UsageData(
            prompt_tokens=250_000,
            completion_tokens=1000,
            uncached_input_tokens=100_000,
            cached_tokens=100_000,
            cache_write_tokens=50_000,
        ),
        at=datetime(2026, 8, 19, 12, 0, tzinfo=timezone.utc),
    )
    high_tier_with_period = calculate_usage_cost(
        channel,
        logical_model="m",
        provider_model="m",
        usage=UsageData(
            prompt_tokens=600_000,
            completion_tokens=1000,
            uncached_input_tokens=600_000,
        ),
        at=datetime(2026, 8, 19, 2, 0, tzinfo=timezone.utc),
    )

    assert below.status == "calculated"
    assert "tier" not in below.snapshot
    assert below.snapshot["rates"]["input"] == 3.0
    assert below.snapshot["rates"]["output"] == 15.0

    assert mid_tier.status == "calculated"
    assert mid_tier.snapshot["tier"] == "gte_200001"
    assert mid_tier.snapshot["rates"]["input"] == 6.0
    assert mid_tier.snapshot["rates"]["cache_read"] == 0.3
    assert mid_tier.snapshot["rates"]["output"] == 22.5
    assert mid_tier.input_cost == pytest.approx(
        (100_000 * 6.0 + 100_000 * 0.3 + 50_000 * 3.75) / 1_000_000
    )

    assert high_tier_with_period.status == "calculated"
    assert high_tier_with_period.snapshot["tier"] == "ultra_long"
    assert high_tier_with_period.tariff_period == "off_peak"
    assert high_tier_with_period.snapshot["rates"]["input"] == 10.0
    assert high_tier_with_period.snapshot["rates"]["output"] == 10.0


@pytest.mark.parametrize(
    "bad_tiers",
    [
        "not-a-list",
        ["not-a-dict"],
        [{"min_input_tokens": 0, "rates": {"input": 5.0}}],
        [{"min_input_tokens": -10, "rates": {"input": 5.0}}],
        [{"min_input_tokens": True, "rates": {"input": 5.0}}],
        [{"min_input_tokens": 1000, "name": "   ", "rates": {"input": 5.0}}],
        [{"min_input_tokens": 1000, "rates": {"input": -1.0}}],
        [
            {"min_input_tokens": 1000, "rates": {"input": 5.0}},
            {"min_input_tokens": 1000, "rates": {"input": 6.0}},
        ],
    ],
)
def test_invalid_tiers_returns_invalid_tariff(bad_tiers) -> None:
    channel = _channel({
        "*": {
            "version": "bad-tiers-v1",
            "currency": "USD",
            "rates": {"input": 2.0, "cache_read": 0.5, "cache_write": 2.0, "output": 4.0},
            "tiers": bad_tiers,
        }
    })

    result = calculate_usage_cost(
        channel,
        logical_model="m",
        provider_model="m",
        usage=_usage(),
    )
    assert result.status == "invalid_tariff"


def test_tariff_from_models_dev_builds_consumable_tariff() -> None:
    nested = tariff_from_models_dev(
        {
            "id": "claude-sonnet-4-5",
            "cost": {
                "input": 3.0,
                "output": 15.0,
                "cache_read": 0.3,
                "cache_write": 3.75,
            },
        },
        version="models-dev-2026-08-19",
    )
    direct = tariff_from_models_dev(
        {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.75},
        version="models-dev-2026-08-19",
    )
    assert nested == direct
    assert nested == {
        "version": "models-dev-2026-08-19",
        "currency": "USD",
        "rates": {
            "input": 3.0,
            "output": 15.0,
            "cache_read": 0.3,
            "cache_write": 3.75,
        },
    }

    cost = calculate_usage_cost(
        _channel({"claude-sonnet-4-5": nested}),
        logical_model="claude-sonnet-4-5",
        provider_model="claude-sonnet-4-5",
        usage=_usage(),
    )
    assert cost.status == "calculated"
    assert cost.input_cost == pytest.approx(
        (10 * 3.0 + 70 * 0.3 + 20 * 3.75) / 1_000_000
    )
    assert cost.output_cost == pytest.approx(5 * 15.0 / 1_000_000)


def test_tariff_from_litellm_builds_consumable_tariff_with_cache_and_200k_tier() -> None:
    tariff = tariff_from_litellm(
        {
            "input_cost_per_token": 3e-6,
            "output_cost_per_token": 1.5e-5,
            "cache_read_input_cost_per_token": 3e-7,
            "cache_creation_input_token_cost": 3.75e-6,
            "cache_creation_input_token_cost_above_1hr": 6e-6,
            "input_cost_per_token_above_200k_tokens": 6e-6,
            "output_cost_per_token_above_200k_tokens": 2.25e-5,
            "cache_read_input_token_cost_above_200k_tokens": 6e-7,
            "cache_creation_input_token_cost_above_200k_tokens": 7.5e-6,
        },
        version="litellm-2026-08-19",
    )

    assert tariff == {
        "version": "litellm-2026-08-19",
        "currency": "USD",
        "rates": {
            "input": 3.0,
            "output": 15.0,
            "cache_read": 0.3,
            "cache_write": 3.75,
            "cache_write_1h": 6.0,
        },
        "tiers": [{
            "name": "above_200k",
            "min_input_tokens": 200_001,
            "rates": {
                "input": 6.0,
                "output": 22.5,
                "cache_read": 0.6,
                "cache_write": 7.5,
            },
        }],
    }

    channel = _channel({"claude-sonnet": tariff})
    standard = calculate_usage_cost(
        channel,
        logical_model="claude-sonnet",
        provider_model="claude-sonnet",
        usage=_usage(),
    )
    long_ctx = calculate_usage_cost(
        channel,
        logical_model="claude-sonnet",
        provider_model="claude-sonnet",
        usage=UsageData(
            prompt_tokens=250_000,
            completion_tokens=1_000,
            uncached_input_tokens=200_000,
            cached_tokens=50_000,
        ),
    )

    assert standard.status == "calculated"
    assert standard.input_cost == pytest.approx(
        (10 * 3.0 + 70 * 0.3 + 12 * 3.75 + 8 * 6.0) / 1_000_000
    )
    assert standard.output_cost == pytest.approx(5 * 15.0 / 1_000_000)

    assert long_ctx.status == "calculated"
    assert long_ctx.snapshot["tier"] == "above_200k"
    assert long_ctx.input_cost == pytest.approx(
        (200_000 * 6.0 + 50_000 * 0.6) / 1_000_000
    )
    assert long_ctx.output_cost == pytest.approx(1_000 * 22.5 / 1_000_000)


@pytest.mark.parametrize(
    "bad_entry",
    [
        {},
        {"cost": "not-a-mapping"},
        {"cache_read": 0.2},
        {"input": -1.0},
        {"input": float("inf")},
        {"input": True},
        {"input": "not-a-number"},
    ],
)
def test_tariff_from_models_dev_rejects_invalid_input(bad_entry) -> None:
    with pytest.raises(ValueError):
        tariff_from_models_dev(bad_entry, version="v1")


@pytest.mark.parametrize(
    "bad_entry",
    [
        {},
        {"cache_read_input_cost_per_token": 1e-6},
        {"input_cost_per_token": -1e-6},
        {"input_cost_per_token": float("nan")},
        {"input_cost_per_token": False},
        {"input_cost_per_token": 1e-6, "output_cost_per_token_above_200k_tokens": -2e-6},
    ],
)
def test_tariff_from_litellm_rejects_invalid_input(bad_entry) -> None:
    with pytest.raises(ValueError):
        tariff_from_litellm(bad_entry, version="v1")
