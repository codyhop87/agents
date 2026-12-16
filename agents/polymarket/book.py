"""Executable prices from Polymarket's public CLOB order book (read-only).

Paper fills use these instead of Gamma's mid/last price. An order walks the book
like a real one: $5 may take the few shares at the best ask, then dearer ones.
"""
import httpx

BOOK_URL = "https://clob.polymarket.com/book"


class NoLiquidity(Exception):
    """Not enough resting orders on the side we would trade against."""


def best_price(token_id: str, side: str, size: float | None = None, get=httpx.get) -> float:
    """Average price an order would fill at: side="BUY" spends `size` dollars on the
    asks, side="SELL" sells `size` shares to the bids. Without a size, the best quote."""
    side = side.upper()
    if side not in ("BUY", "SELL"):
        raise ValueError(f"side must be BUY or SELL, got {side!r}")
    res = get(BOOK_URL, params={"token_id": str(token_id)}, timeout=30)
    res.raise_for_status()
    buying = side == "BUY"
    levels = sorted(((float(x["price"]), float(x.get("size") or 0))
                     for x in res.json().get("asks" if buying else "bids") or []),
                    reverse=not buying)
    if not levels:
        raise NoLiquidity(f"no {'asks' if buying else 'bids'} for {token_id}")
    if size is None:
        return levels[0][0]
    left, shares, dollars = size, 0.0, 0.0
    for price, available in levels:
        take = min(available, left / price if buying else left)
        shares += take
        dollars += take * price
        left -= take * price if buying else take
        if left <= 1e-9:
            return dollars / shares
    raise NoLiquidity(f"only ${dollars:.2f} of {'asks' if buying else 'bids'} for {token_id}")
