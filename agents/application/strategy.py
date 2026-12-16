"""Trade-selection settings, read from the environment.

Import-light on purpose: the dashboard shows these without loading the LLM and
vector-store libraries that agents.application.trade needs.
"""
import os
import time
from datetime import datetime, timedelta

from agents.utils.trading import max_days_to_resolve, skip_cooldown_hours, skip_sports

DEFAULT_TOPICS = ["politics", "geopolitics", "economy and finance", "crypto",
                  "technology and AI", "science", "culture and entertainment"]


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    val = float(raw)  # a typo raises: fail closed
    if val <= 0:
        raise ValueError(f"{name} must be positive, got {raw}")
    return val


def strategy_settings() -> dict:
    """Trade-selection rules (not risk limits; those live in guardrails.Limits).

    min_entry_price: only consider markets whose outcomes are all priced in
        [min, 1-min]. Long shots below ~5% were where the LLM kept claiming
        10x the market's odds.
    max_spread: skip markets whose buy and sell prices are further apart than this.
        Their listed price is a guess: one shown at 0.33 really cost 0.68.
    forecasts_per_run: how many markets the LLM rates each run. The best one is
        bought; the rest are logged, so its forecasts can be scored later.
    max_edge_ratio / max_edge_abs: skip a trade when the LLM's probability is
        more than ratio x the market price, or more than abs away from it. Real
        mispricings that large are rare; an LLM that confident usually isn't.
    min_edge: buy only if the LLM's probability beats the real cost of a share
        (asking price plus fee) by at least this much.
    """
    return {"min_entry_price": _env_float("MIN_ENTRY_PRICE", 0.05),
            "max_spread": _env_float("MAX_SPREAD", 0.05),
            "min_edge": _env_float("MIN_EDGE", 0.02),
            "max_edge_ratio": _env_float("MAX_EDGE_RATIO", 3.0),
            "max_edge_abs": _env_float("MAX_EDGE_ABS", 0.25)}


def current_topic(now: float | None = None) -> str:
    """Topic for this run. Changes every 2 hours (the schedule's cadence), so
    successive runs search different parts of the market. PAPER_TOPICS in .env
    (comma-separated) overrides the list."""
    if now is None:                      # a delayed GitHub run says which slot it belongs to
        now = float(os.getenv("PAPER_TOPIC_TS") or time.time())
    topics = [t.strip() for t in (os.getenv("PAPER_TOPICS") or "").split(",") if t.strip()]
    topics = topics or DEFAULT_TOPICS
    slot = int(now // 7200)
    return topics[slot % len(topics)]


def upcoming_runs(hours: list[int], now: float | None = None, count: int = 8,
                  minute: int = 0) -> list[dict]:
    """The next `count` scheduled runs (local time) and the topic each will search."""
    start = datetime.fromtimestamp(time.time() if now is None else now)
    runs, day = [], start.replace(hour=0, minute=0, second=0, microsecond=0)
    while hours and len(runs) < count:
        for h in sorted(hours):
            at = day.replace(hour=h, minute=minute)
            if at > start and len(runs) < count:
                runs.append({"ts": at.timestamp(), "topic": current_topic(at.timestamp())})
        day += timedelta(days=1)
    return runs


def search_settings() -> dict:
    """Everything that decides what a run looks at, for display."""
    return {**strategy_settings(),
            "forecasts_per_run": int(os.getenv("FORECASTS_PER_RUN") or 5),
            "events_to_fetch": int(os.getenv("EVENTS_TO_FETCH") or 300),
            "event_candidates": int(os.getenv("EVENT_CANDIDATES") or 20),
            "market_candidates": int(os.getenv("MARKET_CANDIDATES") or 20),
            "skip_sports": skip_sports(),
            "max_days_to_resolve": max_days_to_resolve(),
            "skip_cooldown_hours": skip_cooldown_hours()}
