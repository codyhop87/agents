"""Paper-trading broker plus hard risk limits for LLM trading agents.

Drop-in idea for Polymarket/agents: instead of calling
Polymarket.execute_market_order(...), call Guard.place(...).
The agent never sees a private key, and nothing is sent to an exchange
unless you deliberately swap PaperBroker for a live broker later.
"""
import json
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Limits:
    max_trade_usd: float = 5.0        # hard cap per order, whatever the LLM says
    max_open_exposure_usd: float = 25.0
    max_daily_loss_usd: float = 10.0
    max_trades_per_day: int = 5
    kill_switch_file: str = "KILL"    # create this file to halt all trading


@dataclass
class PaperBroker:
    log_path: str = "paper_trades.jsonl"
    cash: float = 100.0
    positions: dict = field(default_factory=dict)  # token_id -> (shares, cost)

    def __post_init__(self):
        # Restore state from previous runs so cash, exposure and daily caps
        # survive process restarts (cron, CLI). The log is the source of truth.
        for rec in self.fills():
            self._apply(rec["token"], rec["usd"], rec["shares"])

    def fills(self) -> list:
        """All fills recorded in the log. A corrupt line raises: fail closed."""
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
                if rec.get("side") == "BUY":
                    out.append(rec)
        return out

    def _apply(self, token_id: str, usd: float, shares: float) -> None:
        self.cash -= usd
        s, c = self.positions.get(token_id, (0.0, 0.0))
        self.positions[token_id] = (s + shares, c + usd)

    def buy(self, token_id: str, usd: float, price: float) -> dict:
        shares = usd / price
        self._apply(token_id, usd, shares)
        rec = {"ts": time.time(), "side": "BUY", "token": token_id,
               "usd": usd, "price": price, "shares": shares}
        with open(self.log_path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        return rec

    def exposure(self) -> float:
        return sum(c for _, c in self.positions.values())


class DecisionLog:
    """Append-only JSONL audit log: one line per trading decision, good or bad."""

    def __init__(self, path: str = "decisions.jsonl"):
        self.path = path

    def write(self, status: str, **fields) -> dict:
        rec = {"ts": time.time(), "status": status, **fields}
        with open(self.path, "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        return rec


class Guard:
    def __init__(self, broker: PaperBroker, limits: Limits | None = None,
                 decision_log: DecisionLog | None = None):
        self.broker, self.limits = broker, limits or Limits()
        self.decision_log = decision_log
        self.day = time.strftime("%Y-%m-%d")
        # Count fills already made today (by earlier runs) toward the daily cap.
        self.trades_today = sum(
            1 for r in broker.fills()
            if time.strftime("%Y-%m-%d", time.localtime(r["ts"])) == self.day
        )
        # PaperBroker never sells or settles, so there are no realized losses
        # to restore yet; this stays 0 until settlement is modelled.
        self.realized_loss_today = 0.0

    def _roll_day(self):
        today = time.strftime("%Y-%m-%d")
        if today != self.day:
            self.day, self.trades_today, self.realized_loss_today = today, 0, 0.0

    def place(self, token_id: str, requested_usd: float, price: float,
              context: dict | None = None) -> dict:
        """Returns the fill, or raises Refused. Never retries on its own.

        Every call (fill or refusal) is written to the decision log, if set,
        together with the caller-supplied context (market, LLM output, ...).
        """
        base = {"token": token_id, "requested_usd": requested_usd,
                "price": price, **(context or {})}
        try:
            fill = self._check_and_fill(token_id, requested_usd, price)
        except Refused as e:
            if self.decision_log:
                self.decision_log.write("refused", reason=str(e), **base)
            raise
        if self.decision_log:
            self.decision_log.write("filled", fill=fill, **base)
        return fill

    def _check_and_fill(self, token_id: str, requested_usd: float,
                        price: float) -> dict:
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
        if usd > self.broker.cash:
            raise Refused("insufficient paper cash")
        self.trades_today += 1
        return self.broker.buy(token_id, usd, price)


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
