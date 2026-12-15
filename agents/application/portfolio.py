"""Mark paper positions to market, settle resolved markets, report P&L.

Read-only against Polymarket's public Gamma API; never places orders.
Run:  python -m agents.application.portfolio
"""
import json
import os
from typing import Callable

import httpx

from guardrails import DecisionLog, Guard, PaperBroker

GAMMA_MARKETS = "https://gamma-api.polymarket.com/markets"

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


def is_resolved(market: dict) -> bool:
    return bool(market.get("closed")) and market.get("umaResolutionStatus") == "resolved"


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
        rec = guard.broker.settle(token, token_price(market, token))
        settled.append(rec)
        if log:
            log.write("settled", token=token, market_id=market.get("id"),
                      question=market.get("question"), shares=rec["shares"],
                      cost=rec["cost"], payout=rec["payout"], pnl=rec["pnl"])
    return settled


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
    broker = PaperBroker(log_path=os.getenv("PAPER_TRADES_LOG") or "paper_trades.jsonl")
    guard = Guard(broker, decision_log=DecisionLog(os.getenv("DECISIONS_LOG") or "decisions.jsonl"))
    for rec in settle_resolved(guard):
        print(f'settled {rec["token"][:12]}…  pnl {rec["pnl"]:+.2f}')
    print(format_report(report(broker)))
