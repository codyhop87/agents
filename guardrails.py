"""Paper-trading broker plus hard risk limits for LLM trading agents.

Drop-in idea for Polymarket/agents: instead of calling
Polymarket.execute_market_order(...), call Guard.place(...).
The agent never sees a private key, and nothing is sent to an exchange
unless you deliberately swap PaperBroker for a live broker later.
"""
import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from pathlib import Path

try:
    import fcntl  # POSIX; on other platforms locking is a no-op
except ImportError:  # pragma: no cover
    fcntl = None


@dataclass
class Limits:
    max_trade_usd: float = 5.0        # hard cap per order, whatever the LLM says
    max_open_exposure_usd: float = 25.0
    max_market_exposure_usd: float = 10.0   # all outcomes of one market combined
    max_event_exposure_usd: float = 15.0    # all markets of one event (e.g. "IPO by March"
                                            # and "IPO by June") combined
    max_daily_loss_usd: float = 10.0
    max_trades_per_day: int = 5
    kill_switch_file: str = "KILL"    # create this file to halt all trading
    # Exit rules applied before each trade (None disables a rule):
    stop_loss_pct: float | None = 0.5      # sell if value <= 50% of cost
    take_profit_price: float | None = 0.95  # sell once price >= 0.95

    # Field -> environment variable. Empty/unset keeps the default above.
    ENV = {"max_trade_usd": "MAX_TRADE_USD",
           "max_open_exposure_usd": "MAX_OPEN_EXPOSURE_USD",
           "max_market_exposure_usd": "MAX_MARKET_EXPOSURE_USD",
           "max_event_exposure_usd": "MAX_EVENT_EXPOSURE_USD",
           "max_daily_loss_usd": "MAX_DAILY_LOSS_USD",
           "max_trades_per_day": "MAX_TRADES_PER_DAY",
           "stop_loss_pct": "STOP_LOSS_PCT",
           "take_profit_price": "TAKE_PROFIT_PRICE"}

    @classmethod
    def from_env(cls, env=None) -> "Limits":
        """Build limits from environment variables. Invalid values raise
        (fail closed) rather than silently fall back."""
        env = os.environ if env is None else env
        kw = {}
        for f in fields(cls):
            name = cls.ENV.get(f.name)
            raw = (env.get(name) or "").strip() if name else ""
            if not raw:
                continue
            if f.name in ("stop_loss_pct", "take_profit_price") and raw.lower() in ("off", "none"):
                kw[f.name] = None
                continue
            try:
                val = int(raw) if f.name == "max_trades_per_day" else float(raw)
            except ValueError:
                raise ValueError(f"{name}={raw!r} is not a number")
            if val <= 0:
                raise ValueError(f"{name} must be positive, got {raw}")
            if f.name in ("stop_loss_pct", "take_profit_price") and val > 1:
                raise ValueError(f"{name} must be at most 1, got {raw}")
            kw[f.name] = val
        return cls(**kw)


@dataclass
class PaperBroker:
    log_path: str = "paper_trades.jsonl"
    cash: float = 100.0
    positions: dict = field(default_factory=dict)  # token_id -> (shares, cost)
    closed: list = field(default_factory=list)  # SELL and SETTLE records (realized P&L)
    markets: dict = field(default_factory=dict)  # token_id -> market_id
    events: dict = field(default_factory=dict)   # token_id -> event_id

    def __post_init__(self):
        self.starting_cash = self.cash
        self._replay()

    def _replay(self) -> None:
        # Restore state from previous runs so cash, exposure and daily caps
        # survive process restarts (cron, CLI). The log is the source of truth.
        for rec in self.records():
            if rec.get("side") == "BUY":
                self._apply(rec["token"], rec["usd"], rec["shares"],
                            rec.get("market"), rec.get("event"))
            elif rec.get("side") == "SETTLE":
                self._apply_settle(rec)
            elif rec.get("side") == "SELL":
                self._apply_sell(rec)

    def reload(self) -> None:
        """Re-read the log, picking up fills/sells from other processes (the
        dashboard, a scheduled run). In-memory tags for held tokens survive."""
        old_markets, old_events = dict(self.markets), dict(self.events)
        self.cash = self.starting_cash
        self.positions, self.closed, self.markets, self.events = {}, [], {}, {}
        self._replay()
        for t in self.positions:
            if t not in self.markets and old_markets.get(t) is not None:
                self.markets[t] = old_markets[t]
            if t not in self.events and old_events.get(t) is not None:
                self.events[t] = old_events[t]

    def tag(self, token_id: str, market_id=None, event_id=None) -> None:
        """Attach market/event ids to a held position (in memory only). Used to
        classify fills logged before ids were recorded."""
        if token_id in self.positions:
            if market_id is not None:
                self.markets.setdefault(token_id, str(market_id))
            if event_id is not None:
                self.events.setdefault(token_id, str(event_id))

    @contextmanager
    def locked(self):
        """Exclusive lock across processes for read-check-append sequences."""
        if fcntl is None:
            yield
            return
        with open(self.log_path + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def fills(self) -> list:
        return [r for r in self.records() if r.get("side") == "BUY"]

    def records(self) -> list:
        """All records in the log. A corrupt line raises: fail closed."""
        path = Path(self.log_path)
        if not path.exists():
            return []
        out = []
        with open(path) as f:
            for n, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError as e:
                    raise ValueError(f"{self.log_path}:{n} is corrupt: {e}") from e
                out.append(rec)
        return out

    def _apply(self, token_id: str, usd: float, shares: float,
               market_id=None, event_id=None) -> None:
        if market_id is not None:
            self.markets[token_id] = str(market_id)
        if event_id is not None:
            self.events[token_id] = str(event_id)
        self.cash -= usd
        s, c = self.positions.get(token_id, (0.0, 0.0))
        self.positions[token_id] = (s + shares, c + usd)

    def buy(self, token_id: str, usd: float, price: float, market_id=None,
            event_id=None, fee: float = 0.0) -> dict:
        """Spend `usd` in total; `fee` is the exchange's charge per share."""
        shares = usd / (price + fee)
        self._apply(token_id, usd, shares, market_id, event_id)
        rec = {"ts": time.time(), "side": "BUY", "token": token_id,
               "usd": usd, "price": price, "shares": shares, "fee": shares * fee}
        if market_id is not None:
            rec["market"] = str(market_id)
        if event_id is not None:
            rec["event"] = str(event_id)
        with open(self.log_path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        return rec

    def _apply_settle(self, rec: dict) -> None:
        self.positions.pop(rec["token"], None)
        self.markets.pop(rec["token"], None)
        self.events.pop(rec["token"], None)
        self.cash += rec["payout"]
        self.closed.append(rec)

    def _apply_sell(self, rec: dict) -> None:
        shares, cost = self.positions[rec["token"]]
        left_shares, left_cost = shares - rec["shares"], cost - rec["cost"]
        if left_shares <= 1e-9:
            self.positions.pop(rec["token"])
            self.markets.pop(rec["token"], None)
            self.events.pop(rec["token"], None)
        else:
            self.positions[rec["token"]] = (left_shares, left_cost)
        self.cash += rec["proceeds"]
        self.closed.append(rec)

    def sell(self, token_id: str, shares: float, price: float, fee: float = 0.0) -> dict:
        """Sell shares at `price`; cost basis is removed at the average cost."""
        held, cost = self.positions[token_id]
        shares = min(shares, held)
        cost_out = cost * shares / held
        proceeds = shares * (price - fee)
        rec = {"ts": time.time(), "side": "SELL", "token": token_id,
               "shares": shares, "price": price, "proceeds": proceeds,
               "cost": cost_out, "pnl": proceeds - cost_out, "fee": shares * fee}
        if token_id in self.markets:
            rec["market"] = self.markets[token_id]
        if token_id in self.events:
            rec["event"] = self.events[token_id]
        with open(self.log_path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        self._apply_sell(rec)
        return rec

    def settle(self, token_id: str, payout_per_share: float) -> dict:
        """Close a position at the market's final price ($1 win, $0 loss)."""
        if token_id not in self.positions:
            raise KeyError(f"no open position in {token_id}")
        if not 0.0 <= payout_per_share <= 1.0:
            raise ValueError(f"payout {payout_per_share} outside [0, 1]")
        shares, cost = self.positions[token_id]
        payout = shares * payout_per_share
        rec = {"ts": time.time(), "side": "SETTLE", "token": token_id,
               "shares": shares, "cost": cost,
               "payout_per_share": payout_per_share, "payout": payout,
               "pnl": payout - cost}
        with open(self.log_path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        self._apply_settle(rec)
        return rec

    def exposure(self) -> float:
        return sum(c for _, c in self.positions.values())

    def market_exposure(self, token_id: str, market_id=None) -> float:
        """Open cost in this token, plus any other outcome of the same market.

        Legacy fills without a market id still match on the token itself.
        """
        mid = None if market_id is None else str(market_id)
        return sum(c for t, (_, c) in self.positions.items()
                   if t == token_id or (mid is not None and self.markets.get(t) == mid))

    def held_markets(self) -> set:
        return set(self.markets.values())

    def event_exposure(self, event_id) -> float:
        eid = str(event_id)
        return sum(c for t, (_, c) in self.positions.items() if self.events.get(t) == eid)

    def held_events(self) -> set:
        return set(self.events.values())

    def realized_pnl(self, day: str | None = None) -> float:
        """Realized P&L (sells + settlements), all time or for one local date."""
        return sum(r["pnl"] for r in self.closed
                   if day is None or _day(r["ts"]) == day)

    def snapshot(self, prices: dict) -> dict:
        """Mark open positions to `prices` (token -> price; missing = unpriced)."""
        rows, value, unrealized = [], 0.0, 0.0
        for token, (shares, cost) in self.positions.items():
            price = prices.get(token)
            row = {"token": token, "shares": shares, "cost": cost, "price": price,
                   "value": None, "unrealized_pnl": None}
            if price is not None:
                row["value"] = shares * price
                row["unrealized_pnl"] = row["value"] - cost
                value += row["value"]
                unrealized += row["unrealized_pnl"]
            rows.append(row)
        all_priced = all(r["price"] is not None for r in rows)
        return {"cash": self.cash, "positions": rows, "cost_basis": self.exposure(),
                "market_value": value if all_priced else None,
                "unrealized_pnl": unrealized if all_priced else None,
                "realized_pnl": self.realized_pnl(),
                "equity": self.cash + value if all_priced else None}


def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


class DecisionLog:
    """Append-only JSONL audit log: one line per trading decision, good or bad."""

    def __init__(self, path: str = "decisions.jsonl"):
        self.path = path

    def write(self, status: str, **fields) -> dict:
        rec = {"ts": time.time(), "status": status, **fields}
        with open(self.path, "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        return rec

    def recent(self, seconds: float, now: float | None = None) -> list[dict]:
        """Records from the last `seconds`. Unreadable lines are skipped: this
        log is for audit and for avoiding repeats, not for money."""
        cutoff = (time.time() if now is None else now) - seconds
        out = []
        try:
            with open(self.path) as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict) and float(rec.get("ts", 0)) >= cutoff:
                        out.append(rec)
        except FileNotFoundError:
            pass
        return out


class Guard:
    def __init__(self, broker: PaperBroker, limits: Limits | None = None,
                 decision_log: DecisionLog | None = None):
        self.broker, self.limits = broker, limits or Limits()
        self.decision_log = decision_log
        self.day = time.strftime("%Y-%m-%d")
        # Count fills already made today (by earlier runs) toward the daily cap.
        self.trades_today = sum(
            1 for r in broker.fills() if _day(r["ts"]) == self.day
        )

    @property
    def realized_loss_today(self) -> float:
        """Net realized loss today from sells and settlements (0 if net positive)."""
        return max(0.0, -self.broker.realized_pnl(time.strftime("%Y-%m-%d")))

    def _roll_day(self):
        today = time.strftime("%Y-%m-%d")
        if today != self.day:
            self.day, self.trades_today = today, 0

    def place(self, token_id: str, requested_usd: float, price: float,
              context: dict | None = None, market_id=None, event_id=None,
              fee: float = 0.0) -> dict:
        """Returns the fill, or raises Refused. Never retries on its own.

        Every call (fill or refusal) is written to the decision log, if set,
        together with the caller-supplied context (market, LLM output, ...).
        """
        base = {"token": token_id, "requested_usd": requested_usd,
                "price": price, **(context or {})}
        try:
            with self.broker.locked():
                self._sync()
                fill = self._check_and_fill(token_id, requested_usd, price,
                                            market_id, event_id, fee)
        except Refused as e:
            if self.decision_log:
                self.decision_log.write("refused", reason=str(e), **base)
            raise
        if self.decision_log:
            self.decision_log.write("filled", fill=fill, **base)
        return fill

    def _sync(self) -> None:
        """Pick up changes other processes made (call with the lock held)."""
        self.broker.reload()
        self.day = time.strftime("%Y-%m-%d")
        self.trades_today = sum(1 for r in self.broker.fills() if _day(r["ts"]) == self.day)

    def settle(self, token_id: str, payout_per_share: float) -> dict:
        with self.broker.locked():
            self._sync()
            return self.broker.settle(token_id, payout_per_share)

    def sell(self, token_id: str, shares: float, price: float,
             reason: str = "manual", context: dict | None = None, fee: float = 0.0) -> dict:
        """Sell (part of) a held position. Risk-reducing, so it does not count
        toward the daily trade cap, but the kill switch still halts it."""
        base = {"token": token_id, "side": "SELL", "requested_shares": shares,
                "price": price, "exit_reason": reason, **(context or {})}
        try:
            if Path(self.limits.kill_switch_file).exists():
                raise Refused("kill switch present")
            if not (0.01 <= price <= 0.99):
                raise Refused(f"price {price} outside sane range")
            if shares <= 0:
                raise Refused("non-positive size")
            with self.broker.locked():
                self._sync()
                if token_id not in self.broker.positions:
                    raise Refused("no position to sell")
                fill = self.broker.sell(token_id, shares, price, fee)
        except Refused as e:
            if self.decision_log:
                self.decision_log.write("refused", reason=str(e), **base)
            raise
        if self.decision_log:
            self.decision_log.write("sold", fill=fill, **base)
        return fill

    def _check_and_fill(self, token_id: str, requested_usd: float,
                        price: float, market_id=None, event_id=None, fee: float = 0.0) -> dict:
        self._roll_day()
        L = self.limits
        if Path(L.kill_switch_file).exists():
            raise Refused("kill switch present")
        if not (0.01 <= price <= 0.99):
            raise Refused(f"price {price} outside sane range")
        if requested_usd <= 0:
            raise Refused("non-positive size")
        usd = min(requested_usd, L.max_trade_usd)       # clamp, don't trust LLM
        if self.trades_today >= L.max_trades_per_day:
            raise Refused("daily trade cap reached")
        if self.realized_loss_today >= L.max_daily_loss_usd:
            raise Refused("daily loss cap reached")
        if self.broker.exposure() + usd > L.max_open_exposure_usd:
            raise Refused("open exposure cap reached")
        if self.broker.market_exposure(token_id, market_id) + usd > L.max_market_exposure_usd:
            raise Refused("per-market exposure cap reached")
        if (event_id is not None and
                self.broker.event_exposure(event_id) + usd > L.max_event_exposure_usd):
            raise Refused("per-event exposure cap reached")
        if usd > self.broker.cash:
            raise Refused("insufficient paper cash")
        self.trades_today += 1
        return self.broker.buy(token_id, usd, price, market_id, event_id, fee)


class Refused(Exception):
    pass


def run_bounded(fn, attempts: int = 3, delay: float = 5.0):
    """Replacement for the repo's unbounded recursive retry in one_best_trade."""
    last = None
    for _ in range(attempts):
        try:
            return fn()
        except Refused:
            raise                                       # risk refusals never retry
        except Exception as e:                          # noqa: BLE001
            last = e
            time.sleep(delay)
    raise RuntimeError(f"gave up after {attempts} attempts: {last}")
