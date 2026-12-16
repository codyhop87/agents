"""Pure helpers for turning an LLM forecast into an order.

Kept free of network / web3 / LLM imports so it can be unit-tested directly.
"""
import ast
import json
import os
from datetime import datetime, timedelta, timezone

MIN_HOURS_TO_RESOLVE = 1   # skip markets about to close (in-play, thin books)


def _setting(name: str, default: float) -> float | None:
    """Positive number from the environment; empty means default, "off"/"none"
    disables (returns None), anything else invalid raises (fail closed)."""
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    if raw.lower() in ("off", "none"):
        return None
    val = float(raw)
    if val <= 0:
        raise ValueError(f"{name} must be positive or 'off', got {raw}")
    return val


def max_days_to_resolve() -> float | None:
    """Only trade markets that resolve within this many days (MAX_DAYS_TO_RESOLVE,
    default 30), so results arrive in weeks instead of years."""
    return _setting("MAX_DAYS_TO_RESOLVE", 30)


def skip_sports() -> bool:
    """Leave out sports and esports (SKIP_SPORTS=off brings them back). On 1,000 resolved
    markets, nearly all sports, the LLM knew nothing the price didn't."""
    return (os.getenv("SKIP_SPORTS") or "").strip().lower() not in ("off", "no", "false", "0")


def skip_cooldown_hours() -> float | None:
    """Don't reconsider a market skipped or refused within this many hours
    (SKIP_COOLDOWN_HOURS, default 24)."""
    return _setting("SKIP_COOLDOWN_HOURS", 24)


def parse_time(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def resolves_in_window(end, max_days: float | None, now: datetime | None = None) -> bool:
    """True if `end` (ISO time) is at least MIN_HOURS_TO_RESOLVE away and, when
    max_days is set, no more than max_days away. Unknown end dates fail."""
    t = parse_time(end)
    if t is None:
        return False
    now = now or datetime.now(timezone.utc)
    if t < now + timedelta(hours=MIN_HOURS_TO_RESOLVE):
        return False
    return max_days is None or t <= now + timedelta(days=max_days)


def _as_list(value) -> list:
    """Gamma returns outcomes / prices / token ids as stringified lists."""
    if isinstance(value, str):
        return list(ast.literal_eval(value))
    return list(value)


def has_started(game_start, now: datetime | None = None) -> bool:
    """True if a match has begun or is about to. Sports markets stay open for days
    after the game, so their end date can't tell; betting on one in play, against
    people watching it, is a losing game."""
    t = parse_time(game_start) if game_start else None
    return t is not None and t < (now or datetime.now(timezone.utc)) + timedelta(hours=MIN_HOURS_TO_RESOLVE)


def fee_per_share(market: dict, price: float) -> float:
    """Polymarket's taker fee for one share: rate * (p * (1 - p)) ** exponent, from
    the market's own feeSchedule (https://docs.polymarket.com/trading/fees)."""
    if not market.get("feesEnabled"):
        return 0.0
    f = market.get("feeSchedule") or {}
    return float(f.get("rate") or 0) * (price * (1 - price)) ** float(f.get("exponent") or 1)


def parse_forecast(text: str) -> float:
    """Probability of the first outcome from the LLM's JSON. Raises rather than guess."""
    p = json.loads(text)["probability"]
    if isinstance(p, bool) or not isinstance(p, (int, float)) or not 0 <= p <= 1:
        raise ValueError(f"not a probability: {p!r}")
    return float(p)


def outcome_index(market_metadata: dict, outcome: str) -> int:
    outcomes = [str(o).lower() for o in _as_list(market_metadata["outcomes"])]
    try:
        return outcomes.index(outcome.lower())
    except ValueError:
        raise ValueError(f"outcome {outcome!r} not in market outcomes {outcomes}")


def token_id_for_outcome(market_metadata: dict, outcome: str) -> str:
    """CLOB token id for the chosen outcome (outcomes and token ids are parallel)."""
    token_ids = _as_list(market_metadata["clob_token_ids"])
    outcomes = _as_list(market_metadata["outcomes"])
    if len(token_ids) != len(outcomes):
        raise ValueError("clob_token_ids and outcomes have different lengths")
    return str(token_ids[outcome_index(market_metadata, outcome)])


def price_for_outcome(market_metadata: dict, outcome: str) -> float:
    prices = _as_list(market_metadata["outcome_prices"])
    return float(prices[outcome_index(market_metadata, outcome)])
