"""Pure helpers for turning an LLM trade recommendation into an order.

Kept free of network / web3 / LLM imports so it can be unit-tested directly.
"""
import ast
import re
from dataclasses import dataclass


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
