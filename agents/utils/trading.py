"""Pure helpers for turning an LLM trade recommendation into an order.

Kept free of network / web3 / LLM imports so it can be unit-tested directly.
"""
import ast
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

MIN_HOURS_TO_RESOLVE = 1   # skip markets about to close (in-play, thin books)


def opposite_buy(decision: "TradeDecision", outcomes) -> "TradeDecision | None":
    """A SELL of one outcome, restated as a BUY of the other in a two-outcome
    market. The LLM's `price` is its probability for the outcome it named, so
    the other outcome gets 1 - price. None if the market isn't two-outcome."""
    names = [str(o) for o in _as_list(outcomes)]
    if len(names) != 2:
        return None
    other = [o for o in names if o.lower() != decision.outcome.lower()]
    if len(other) != 1:
        return None
    return TradeDecision(price=round(1 - decision.price, 6),
                         size_fraction=decision.size_fraction, side="BUY", outcome=other[0])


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


@dataclass
class TradeDecision:
    price: float
    size_fraction: float  # fraction of available funds, 0 < x <= 1
    side: str             # "BUY" or "SELL"
    outcome: str          # one of the market's outcomes, canonical spelling


def _as_list(value) -> list:
    """Gamma returns outcomes / prices / token ids as stringified lists."""
    if isinstance(value, str):
        return list(ast.literal_eval(value))
    return list(value)


def _field(text: str, name: str, pattern: str) -> str | None:
    m = re.search(rf"\b{name}\s*:\s*['\"`$]?\s*({pattern})", text, re.IGNORECASE)
    return m.group(1).strip() if m else None


def parse_best_trade(text: str, outcomes) -> TradeDecision:
    """Parse the one_best_trade LLM response. Raises ValueError rather than guess."""
    outcomes = [str(o) for o in _as_list(outcomes)]
    price = _field(text, "price", r"\d*\.?\d+")
    size = _field(text, "size", r"\d*\.?\d+")
    side = _field(text, "side", r"BUY|SELL")
    outcome = _field(text, "outcome", r"[^,'\"`\n]+")

    if price is None or size is None:
        raise ValueError(f"could not parse price/size from LLM output: {text!r}")
    if outcome is None:
        raise ValueError(f"LLM output names no outcome: {text!r}")
    matches = [o for o in outcomes if o.lower() == outcome.lower()]
    if not matches:
        raise ValueError(f"LLM outcome {outcome!r} is not one of {outcomes}")

    size_fraction = float(size)
    if not 0 < size_fraction <= 1:
        raise ValueError(f"size {size_fraction} is not a fraction in (0, 1]")
    return TradeDecision(
        price=float(price),
        size_fraction=size_fraction,
        side=(side or "BUY").upper(),
        outcome=matches[0],
    )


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
