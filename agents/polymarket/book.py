"""Executable prices from Polymarket's public CLOB order book (read-only).

Paper fills use these instead of Gamma's mid/last price: a buy pays the best
ask, a sell receives the best bid. For thin long-shot markets the spread is
several percent of the price, so mid-price fills flatter paper results.
"""
import httpx

BOOK_URL = "https://clob.polymarket.com/book"


class NoLiquidity(Exception):
    """No resting order on the side we would trade against."""


def best_price(token_id: str, side: str, get=httpx.get) -> float:
    """Best ask for side="BUY", best bid for side="SELL"."""
    side = side.upper()
    if side not in ("BUY", "SELL"):
        raise ValueError(f"side must be BUY or SELL, got {side!r}")
    res = get(BOOK_URL, params={"token_id": str(token_id)}, timeout=30)
    res.raise_for_status()
    book = res.json()
    levels = book.get("asks" if side == "BUY" else "bids") or []
    prices = [float(level["price"]) for level in levels]
    if not prices:
        raise NoLiquidity(f"no {'asks' if side == 'BUY' else 'bids'} for {token_id}")
    return min(prices) if side == "BUY" else max(prices)
