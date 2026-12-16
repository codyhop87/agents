"""Mark paper positions to market, settle resolved markets, report P&L.

Read-only against Polymarket's public Gamma API; never places orders.
Run:  python -m agents.application.portfolio            # settle + report
      python -m agents.application.portfolio --exits    # also apply exit rules
"""
import json
import os
import sys
from typing import Callable

import httpx

from agents.polymarket.book import NoLiquidity, best_price
from agents.utils.trading import fee_per_share
from guardrails import DecisionLog, Guard, Limits, PaperBroker, Refused

GAMMA_MARKETS = "https://gamma-api.polymarket.com/markets"
MIN_FILL = 0.7   # exit rules never sell for less than this share of the market price

# token_id -> raw Gamma market dict (or None if not found)
MarketLookup = Callable[[str], "dict | None"]


def gamma_market_for_token(token_id: str) -> "dict | None":
    """Gamma hides closed markets unless asked, so try open, then closed."""
    for extra in ({}, {"closed": "true"}):
        res = httpx.get(GAMMA_MARKETS, params={"clob_token_ids": token_id, **extra},
                        timeout=30)
        res.raise_for_status()
        data = res.json()
        if data:
            return data[0]
    return None


def _as_list(value) -> list:
    return json.loads(value) if isinstance(value, str) else list(value)


def token_price(market: dict, token_id: str) -> float:
    tokens = [str(t) for t in _as_list(market["clobTokenIds"])]
    prices = _as_list(market["outcomePrices"])
    return float(prices[tokens.index(str(token_id))])


def event_id_of(market: dict):
    events = market.get("events") or []
    return str(events[0]["id"]) if events and events[0].get("id") is not None else None


def tag_positions(guard: Guard, lookup: MarketLookup = gamma_market_for_token) -> None:
    """Give held positions their market/event ids (older fills lack them), so
    per-market and per-event caps and the candidate filter see them."""
    for token in list(guard.broker.positions):
        market = lookup(token)
        if market:
            guard.broker.tag(token, market.get("id"), event_id_of(market))


def is_resolved(market: dict) -> bool:
    """Gamma moved this from umaResolutionStatus to resolutionStatus in December 2026."""
    return bool(market.get("closed")) and "resolved" in (market.get("umaResolutionStatus"),
                                                         market.get("resolutionStatus"))


def settle_resolved(guard: Guard, lookup: MarketLookup = gamma_market_for_token,
                    decision_log: DecisionLog | None = None) -> list:
    """Settle every open position whose market has resolved. Returns settlements.

    Lookup errors propagate: callers should not trade on stale loss figures.
    """
    log = decision_log or guard.decision_log
    settled = []
    for token in list(guard.broker.positions):
        market = lookup(token)
        if market is None or not is_resolved(market):
            continue
        rec = guard.settle(token, token_price(market, token))
        settled.append(rec)
        if log:
            log.write("settled", token=token, market_id=market.get("id"),
                      question=market.get("question"), shares=rec["shares"],
                      cost=rec["cost"], payout=rec["payout"], pnl=rec["pnl"])
    return settled


def exit_reason(guard: Guard, token: str, price: float) -> "tuple[str, float] | None":
    """Which exit rule (if any) fires for a position, and how many shares to sell."""
    L, broker = guard.limits, guard.broker
    shares, cost = broker.positions[token]
    if L.take_profit_price is not None and price >= L.take_profit_price:
        return "take_profit", shares
    if L.stop_loss_pct is not None and shares * price <= cost * (1 - L.stop_loss_pct):
        return "stop_loss", shares
    exposure = broker.market_exposure(token, broker.markets.get(token))
    if exposure > L.max_market_exposure_usd + 1e-9:
        # Trim this token's cost basis by the excess, at average cost.
        excess = min(exposure - L.max_market_exposure_usd, cost)
        return "over_market_cap", shares * excess / cost
    return None


def apply_exit_rules(guard: Guard, lookup: MarketLookup = gamma_market_for_token,
                     quote=best_price) -> list:
    """Sell positions that hit take-profit, stop-loss, or exceed the per-market cap.

    Rules trigger on the Gamma price; the sell fills at what the bids pay. A sell the
    guard refuses (kill switch), one without enough bids, or one that would fetch far
    less than the market price (a thin book, not a real loss) waits for a later run
    or settlement; it does not stop the other exits.
    """
    sold = []
    for token in list(guard.broker.positions):
        market = lookup(token)
        if market is None or market.get("closed"):
            continue  # can't trade it; settle_resolved handles resolution
        price = token_price(market, token)
        rule = exit_reason(guard, token, price)
        if rule is None:
            continue
        reason, shares = rule
        try:
            bid = quote(token, "SELL", shares)
        except (NoLiquidity, httpx.HTTPError):
            continue
        if bid < MIN_FILL * price or not 0.01 <= bid <= 0.99:
            continue
        try:
            sold.append(guard.sell(token, shares, bid, reason=reason, fee=fee_per_share(market, bid),
                                   context={"market_id": market.get("id"),
                                            "question": market.get("question")}))
        except Refused:
            pass
    return sold


def report(broker: PaperBroker, lookup: MarketLookup = gamma_market_for_token) -> dict:
    """Snapshot with current prices and market questions attached."""
    prices, questions = {}, {}
    for token in broker.positions:
        try:
            market = lookup(token)
        except httpx.HTTPError:
            market = None
        if market:
            prices[token] = token_price(market, token)
            outcomes = _as_list(market["outcomes"])
            tokens = [str(t) for t in _as_list(market["clobTokenIds"])]
            questions[token] = f'{market.get("question")} [{outcomes[tokens.index(token)]}]'
    snap = broker.snapshot(prices)
    for row in snap["positions"]:
        row["market"] = questions.get(row["token"], "?")
    return snap


def _money(x) -> str:
    return "n/a" if x is None else f"${x:,.2f}"


def format_report(snap: dict, starting_cash: float = 100.0) -> str:
    lines = ["Paper portfolio", ""]
    for r in snap["positions"]:
        price = "n/a" if r["price"] is None else f'{r["price"]:.3f}'
        lines.append(f'  {r["market"]}')
        lines.append(f'    {r["shares"]:.1f} sh  cost {_money(r["cost"])}  price {price}'
                     f'  value {_money(r["value"])}  P&L {_money(r["unrealized_pnl"])}')
    if not snap["positions"]:
        lines.append("  (no open positions)")
    lines += ["",
              f'  cash            {_money(snap["cash"])}',
              f'  open cost basis {_money(snap["cost_basis"])}',
              f'  market value    {_money(snap["market_value"])}',
              f'  unrealized P&L  {_money(snap["unrealized_pnl"])}',
              f'  realized P&L    {_money(snap["realized_pnl"])}',
              f'  equity          {_money(snap["equity"])}'
              + ("" if snap["equity"] is None
                 else f'  ({snap["equity"] - starting_cash:+.2f} vs start)')]
    return "\n".join(lines)


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv()
    broker = PaperBroker(log_path=os.getenv("PAPER_TRADES_LOG") or "paper_trades.jsonl")
    guard = Guard(broker, Limits.from_env(), decision_log=DecisionLog(os.getenv("DECISIONS_LOG") or "decisions.jsonl"))
    for rec in settle_resolved(guard):
        print(f'settled {rec["token"][:12]}…  pnl {rec["pnl"]:+.2f}')
    if "--exits" in sys.argv:
        for rec in apply_exit_rules(guard):
            print(f'sold {rec["shares"]:.1f} sh of {rec["token"][:12]}…  pnl {rec["pnl"]:+.2f}')
    print(format_report(report(broker)))
