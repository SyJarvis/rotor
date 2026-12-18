"""Calculate observed request cost from explicit, versioned channel tariffs."""

from dataclasses import dataclass
from datetime import datetime, time, timezone
import math
from typing import Any, Mapping, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class UsageLike(Protocol):
    completion_tokens: int
    uncached_input_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    cache_write_5m_tokens: int
    cache_write_1h_tokens: int
    usage_source: str


@dataclass(frozen=True, slots=True)
class UsageCost:
    status: str
    input_cost: float = 0.0
    output_cost: float = 0.0
    total_cost: float = 0.0
    currency: str | None = None
    tariff_version: str | None = None
    tariff_period: str | None = None
    snapshot: dict[str, Any] | None = None


def calculate_usage_cost(
    channel: Any,
    *,
    logical_model: str,
    provider_model: str | None,
    usage: UsageLike,
    at: datetime | float | None = None,
) -> UsageCost:
    if usage.usage_source != "provider":
        return UsageCost(status="unknown")

    extra = getattr(channel, "extra", None)
    if extra is None:
        return UsageCost(status="unknown")
    if not isinstance(extra, Mapping):
        return UsageCost(status="invalid_tariff")
    tariffs = extra.get("tariffs")
    if tariffs is None:
        return UsageCost(status="unknown")
    if not isinstance(tariffs, Mapping):
        return UsageCost(status="invalid_tariff")

    tariff_key, tariff = _select_model_tariff(
        tariffs,
        logical_model,
        provider_model,
    )
    if tariff is None:
        return UsageCost(status="unknown")
    if not isinstance(tariff, Mapping):
        return UsageCost(status="invalid_tariff")

    total_input_tokens = (
        max(int(usage.uncached_input_tokens or 0), 0)
        + max(int(usage.cached_tokens or 0), 0)
        + max(int(usage.cache_write_tokens or 0), 0)
    )

    try:
        version = _required_text(tariff, "version")
        currency = _required_text(tariff, "currency")
        timezone_name = str(tariff.get("timezone") or "UTC")
        local_timezone = ZoneInfo(timezone_name)
        rates = _rates(tariff.get("rates"))
        tier_name, tier_rates = _active_tier(
            tariff.get("tiers"),
            total_input_tokens=total_input_tokens,
        )
        rates.update(tier_rates)
        period_name, period_rates = _active_period(
            tariff.get("periods"),
            at=at,
            local_timezone=local_timezone,
        )
        rates.update(period_rates)
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        return UsageCost(status="invalid_tariff")

    snapshot: dict[str, Any] = {
        "tariff_key": tariff_key,
        "version": version,
        "currency": currency,
        "timezone": timezone_name,
        "period": period_name,
        "rates": rates,
        "unit": "per_million_tokens",
    }
    if tier_name is not None:
        snapshot["tier"] = tier_name

    cache_write_5m = max(int(usage.cache_write_5m_tokens or 0), 0)
    cache_write_1h = max(int(usage.cache_write_1h_tokens or 0), 0)
    cache_write_other = max(
        int(usage.cache_write_tokens or 0)
        - cache_write_5m
        - cache_write_1h,
        0,
    )
    buckets = (
        (max(int(usage.uncached_input_tokens or 0), 0), "input", None),
        (max(int(usage.cached_tokens or 0), 0), "cache_read", None),
        (cache_write_other, "cache_write", None),
        (cache_write_5m, "cache_write_5m", "cache_write"),
        (cache_write_1h, "cache_write_1h", "cache_write"),
    )
    input_cost = 0.0
    for tokens, rate_name, fallback_name in buckets:
        if tokens == 0:
            continue
        rate = rates.get(rate_name)
        if rate is None and fallback_name is not None:
            rate = rates.get(fallback_name)
        if rate is None:
            return UsageCost(
                status="incomplete_tariff",
                currency=currency,
                tariff_version=version,
                tariff_period=period_name,
                snapshot=snapshot,
            )
        input_cost += tokens * rate / 1_000_000

    output_tokens = max(int(usage.completion_tokens or 0), 0)
    output_rate = rates.get("output")
    if output_tokens and output_rate is None:
        return UsageCost(
            status="incomplete_tariff",
            currency=currency,
            tariff_version=version,
            tariff_period=period_name,
            snapshot=snapshot,
        )
    output_cost = output_tokens * (output_rate or 0.0) / 1_000_000
    return UsageCost(
        status="calculated",
        input_cost=input_cost,
        output_cost=output_cost,
        total_cost=input_cost + output_cost,
        currency=currency,
        tariff_version=version,
        tariff_period=period_name,
        snapshot=snapshot,
    )


def _select_model_tariff(
    tariffs: Mapping[str, Any],
    logical_model: str,
    provider_model: str | None,
) -> tuple[str, Any]:
    for key in (provider_model, logical_model, "*"):
        if key is not None and key in tariffs:
            return str(key), tariffs[key]
    return "", None


def _required_text(tariff: Mapping[str, Any], key: str) -> str:
    value = tariff.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"tariff {key} is required")
    return value.strip()


def _rates(value: Any) -> dict[str, float]:
    if not isinstance(value, Mapping):
        raise ValueError("tariff rates must be an object")
    normalized: dict[str, float] = {}
    for name, raw_rate in value.items():
        if isinstance(raw_rate, bool):
            raise ValueError("tariff rates must be numeric")
        try:
            rate = float(raw_rate)
        except (TypeError, ValueError) as exc:
            raise ValueError("tariff rates must be numeric") from exc
        if not math.isfinite(rate) or rate < 0:
            raise ValueError("tariff rates must be finite and non-negative")
        normalized[str(name)] = rate
    return normalized


_WEEKDAY_NAMES: dict[str, int] = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}


def _parse_weekdays(value: Any) -> set[int] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value:
        raise ValueError("tariff period weekdays must be a non-empty list")
    parsed: set[int] = set()
    for item in value:
        if isinstance(item, bool):
            raise ValueError("tariff period weekday must be int 0..6 or weekday name")
        if isinstance(item, int):
            if not 0 <= item <= 6:
                raise ValueError("tariff period weekday integer must be between 0 and 6")
            parsed.add(item)
        elif isinstance(item, str):
            key = item.strip().lower()
            if key not in _WEEKDAY_NAMES:
                raise ValueError(f"unknown tariff period weekday: {item!r}")
            parsed.add(_WEEKDAY_NAMES[key])
        else:
            raise ValueError("tariff period weekday must be int 0..6 or weekday name")
    return parsed


def _active_tier(
    value: Any,
    *,
    total_input_tokens: int,
) -> tuple[str | None, dict[str, float]]:
    if value is None:
        return None, {}
    if not isinstance(value, list):
        raise ValueError("tariff tiers must be a list")
    seen_thresholds: set[int] = set()
    matched_threshold = -1
    matched_name: str | None = None
    matched_rates: dict[str, float] = {}
    for tier in value:
        if not isinstance(tier, Mapping):
            raise ValueError("tariff tier must be an object")
        min_input_tokens = tier.get("min_input_tokens")
        if (
            isinstance(min_input_tokens, bool)
            or not isinstance(min_input_tokens, int)
            or min_input_tokens <= 0
        ):
            raise ValueError("tariff tier min_input_tokens must be a positive integer")
        if min_input_tokens in seen_thresholds:
            raise ValueError("tariff tier min_input_tokens must be unique")
        seen_thresholds.add(min_input_tokens)
        raw_name = tier.get("name")
        if raw_name is None:
            name = f"gte_{min_input_tokens}"
        elif isinstance(raw_name, str) and raw_name.strip():
            name = raw_name.strip()
        else:
            raise ValueError("tariff tier name must be a non-empty string")
        tier_rates = _rates(tier.get("rates"))
        if total_input_tokens >= min_input_tokens and min_input_tokens > matched_threshold:
            matched_threshold = min_input_tokens
            matched_name = name
            matched_rates = tier_rates
    return matched_name, matched_rates


def _active_period(
    value: Any,
    *,
    at: datetime | float | None,
    local_timezone: ZoneInfo,
) -> tuple[str, dict[str, float]]:
    if value is None:
        return "default", {}
    if not isinstance(value, list):
        raise ValueError("tariff periods must be a list")
    observed_at = datetime.now(timezone.utc) if at is None else at
    if isinstance(observed_at, (int, float)):
        observed_at = datetime.fromtimestamp(observed_at, timezone.utc)
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=timezone.utc)
    local_dt = observed_at.astimezone(local_timezone)
    local_time = local_dt.time()
    local_weekday = local_dt.weekday()
    for period in value:
        if not isinstance(period, Mapping):
            raise ValueError("tariff period must be an object")
        name = _required_text(period, "name")
        start = _parse_time(period.get("start"))
        end = _parse_time(period.get("end"))
        if start == end:
            raise ValueError("tariff period start and end must differ")
        weekdays = _parse_weekdays(period.get("weekdays"))
        if start < end:
            active = (
                start <= local_time < end
                and (weekdays is None or local_weekday in weekdays)
            )
        elif local_time >= start:
            active = weekdays is None or local_weekday in weekdays
        elif local_time < end:
            active = weekdays is None or ((local_weekday - 1) % 7) in weekdays
        else:
            active = False
        if active:
            return name, _rates(period.get("rates"))
    return "default", {}


def _parse_time(value: Any) -> time:
    if not isinstance(value, str):
        raise ValueError("tariff period time must be HH:MM")
    parsed = time.fromisoformat(value)
    if parsed.second or parsed.microsecond:
        raise ValueError("tariff period time must be HH:MM")
    return parsed


def _validate_non_empty_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"tariff {field} is required")
    return value.strip()


def _per_token_to_per_million(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("token cost must be numeric")
    try:
        rate = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("token cost must be numeric") from exc
    if not math.isfinite(rate) or rate < 0:
        raise ValueError("token cost must be finite and non-negative")
    return round(rate * 1_000_000, 6)


def tariff_from_models_dev(
    entry: Mapping[str, Any],
    *,
    version: str,
    currency: str = "USD",
) -> dict[str, Any]:
    if not isinstance(entry, Mapping):
        raise ValueError("models.dev entry must be a mapping")
    version_text = _validate_non_empty_text(version, "version")
    currency_text = _validate_non_empty_text(currency, "currency")
    if "cost" in entry:
        cost_obj = entry["cost"]
        if not isinstance(cost_obj, Mapping):
            raise ValueError("models.dev cost field must be a mapping")
    else:
        cost_obj = entry

    raw_rates: dict[str, Any] = {}
    for key in ("input", "output", "cache_read", "cache_write"):
        if cost_obj.get(key) is not None:
            raw_rates[key] = cost_obj[key]

    rates = _rates(raw_rates)
    if "input" not in rates and "output" not in rates:
        raise ValueError("models.dev tariff requires at least input or output rate")
    return {
        "version": version_text,
        "currency": currency_text,
        "rates": rates,
    }


def tariff_from_litellm(
    entry: Mapping[str, Any],
    *,
    version: str,
    currency: str = "USD",
) -> dict[str, Any]:
    if not isinstance(entry, Mapping):
        raise ValueError("litellm entry must be a mapping")
    version_text = _validate_non_empty_text(version, "version")
    currency_text = _validate_non_empty_text(currency, "currency")

    base_field_map = (
        ("input_cost_per_token", "input"),
        ("output_cost_per_token", "output"),
        ("cache_read_input_cost_per_token", "cache_read"),
        ("cache_creation_input_token_cost", "cache_write"),
        ("cache_creation_input_token_cost_above_1hr", "cache_write_1h"),
    )
    raw_rates: dict[str, float] = {}
    for src_key, dst_key in base_field_map:
        if entry.get(src_key) is not None:
            raw_rates[dst_key] = _per_token_to_per_million(entry[src_key])

    rates = _rates(raw_rates)
    if "input" not in rates and "output" not in rates:
        raise ValueError("litellm tariff requires at least input or output rate")

    tariff: dict[str, Any] = {
        "version": version_text,
        "currency": currency_text,
        "rates": rates,
    }

    tier_field_map = (
        ("input_cost_per_token_above_200k_tokens", "input"),
        ("output_cost_per_token_above_200k_tokens", "output"),
        ("cache_read_input_token_cost_above_200k_tokens", "cache_read"),
        ("cache_creation_input_token_cost_above_200k_tokens", "cache_write"),
    )
    raw_tier_rates: dict[str, float] = {}
    for src_key, dst_key in tier_field_map:
        if entry.get(src_key) is not None:
            raw_tier_rates[dst_key] = _per_token_to_per_million(entry[src_key])

    if raw_tier_rates:
        tariff["tiers"] = [{
            "name": "above_200k",
            "min_input_tokens": 200_001,
            "rates": _rates(raw_tier_rates),
        }]

    return tariff
