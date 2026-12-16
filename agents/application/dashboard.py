"""Local dashboard for the paper-trading agent.

    python -m agents.application.dashboard      # http://127.0.0.1:8765

Reads paper_trades.jsonl / decisions.jsonl fresh on every request, so it shows
what any other run (cron, CLI) has done. Its only actions are paper sells and
the kill switch, both through Guard. It binds to 127.0.0.1 and rejects requests
from other origins, so no other website in your browser can drive it.
"""
import json
import os
import plistlib
import re
import threading
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from agents.application import remote
from agents.application.portfolio import gamma_market_for_token, token_price, _as_list
from agents.application.strategy import search_settings, upcoming_runs
from agents.utils.trading import fee_per_share
from agents.polymarket.book import NoLiquidity, best_price
from guardrails import DecisionLog, Guard, Limits, PaperBroker, Refused

load_dotenv()
HOST = "127.0.0.1"
PORT = int(os.getenv("DASHBOARD_PORT") or 8765)
HTML = Path(__file__).with_name("dashboard.html")
STARTING_CASH = 100.0
PRICE_TTL = 20.0  # seconds; avoid hammering Gamma on every refresh

app = FastAPI(title="Paper trading dashboard", docs_url=None, redoc_url=None)
_market_cache: dict = {}  # token -> (fetched_at, market | None)


def trades_path() -> str:
    if remote.live():                      # GitHub runs the agent: show its history
        return remote.path("paper_trades.jsonl")
    return os.getenv("PAPER_TRADES_LOG") or "paper_trades.jsonl"


def decisions_path() -> str:
    if remote.live():
        return remote.path("decisions.jsonl")
    return os.getenv("DECISIONS_LOG") or "decisions.jsonl"


def kill_path() -> Path:
    name = Limits().kill_switch_file
    return Path(remote.path(name) if remote.live() else name)


def change(message: str, apply, during_run: bool = False):
    """Make a change here, or on GitHub when GitHub runs the agent."""
    if not remote.live():
        return apply()
    try:
        return remote.change(message, apply, during_run)
    except remote.RunInProgress as e:
        raise HTTPException(409, str(e))
    except remote.RemoteError as e:
        raise HTTPException(502, f"nothing changed, could not update GitHub ({e})")


def load_guard() -> Guard:
    limits = Limits.from_env()
    limits.kill_switch_file = str(kill_path())
    return Guard(PaperBroker(log_path=trades_path()), limits,
                 decision_log=DecisionLog(decisions_path()))


def market_for(token: str, fresh: bool = False):
    hit = _market_cache.get(token)
    if hit and not fresh and time.time() - hit[0] < PRICE_TTL:
        return hit[1]
    try:
        market = gamma_market_for_token(token)
    except httpx.HTTPError:
        return hit[1] if hit else None
    _market_cache[token] = (time.time(), market)
    return market


def sell_value(market: dict, i: int, shares: float) -> float | None:
    """What the best bid would pay for these shares after the fee. Gamma quotes the
    first outcome; a bid for the second is an offer to sell the first."""
    bid, ask = market.get("bestBid"), market.get("bestAsk")
    if len(_as_list(market["outcomes"])) != 2 or (bid if i == 0 else ask) is None:
        return None
    price = float(bid) if i == 0 else 1 - float(ask)
    return shares * (price - fee_per_share(market, price))


SCHEDULE_PLIST = Path.home() / "Library/LaunchAgents/local.polymarket-agents.paper-trade.plist"
# systemd creates this link only while the server's timer is enabled
SCHEDULE_TIMER = Path("/etc/systemd/system/timers.target.wants/polymarket-paper-trade.timer")


def schedule_info(plist: Path = SCHEDULE_PLIST, timer: Path = SCHEDULE_TIMER) -> dict:
    """Hours the paper-trade job runs at, if it is installed: a systemd timer on
    the server (scripts/cloud), a launchd job on a Mac, or a GitHub workflow."""
    if remote.live():
        return {"installed": True, "host": "github", **remote.workflow_schedule()}
    try:
        m = re.search(r"^OnCalendar=\*-\*-\* ([\d,]+):00:00", timer.read_text(), re.M)
        if m:
            return {"installed": True, "host": "server", "hours": sorted(int(h) for h in m[1].split(","))}
    except OSError:
        pass
    try:
        with open(plist, "rb") as f:
            data = plistlib.load(f)
    except (OSError, plistlib.InvalidFileException):
        return {"installed": False, "host": None, "hours": []}
    hours = sorted({int(d.get("Hour", 0)) for d in data.get("StartCalendarInterval", [])})
    return {"installed": True, "host": "mac", "hours": hours}


def read_jsonl(path: str, limit: int | None = None) -> list:
    p = Path(path)
    if not p.exists():
        return []
    rows = []
    for line in p.read_text().splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                rows.append({"status": "corrupt", "raw": line[:200]})
    return rows[-limit:] if limit else rows


@app.middleware("http")
async def same_origin_only(request: Request, call_next):
    allowed = {f"{HOST}:{PORT}", f"localhost:{PORT}"}
    if request.headers.get("host") not in allowed:            # DNS rebinding
        return JSONResponse({"detail": "bad host"}, status_code=403)
    if request.method != "GET":
        origin = request.headers.get("origin")
        if origin and origin.split("://", 1)[-1] not in allowed:
            return JSONResponse({"detail": "cross-origin request"}, status_code=403)
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            return JSONResponse({"detail": "JSON only"}, status_code=415)
    return await call_next(request)


@app.get("/")
def index():
    return FileResponse(HTML, headers={"Cache-Control": "no-cache"})   # always show the latest version


@app.get("/api/state")
def state():
    if remote.live():
        remote.refresh()
    guard = load_guard()
    broker, L = guard.broker, guard.limits

    positions = []
    prices = {}
    for token, (shares, cost) in broker.positions.items():
        m = market_for(token)
        row = {"token": token, "shares": shares, "cost": cost,
               "avg_price": cost / shares if shares else None,
               "market_id": broker.markets.get(token), "question": None,
               "outcome": None, "price": None, "value": None, "pnl": None,
               "end": None, "closed": None}
        if m:
            tokens = [str(t) for t in _as_list(m["clobTokenIds"])]
            row.update(question=m.get("question"), market_id=str(m.get("id")),
                       outcome=_as_list(m["outcomes"])[tokens.index(token)],
                       end=m.get("endDate"), closed=bool(m.get("closed")))
            prices[token] = row["price"] = token_price(m, token)
            row["value"] = shares * row["price"]
            row["pnl"] = row["value"] - cost
            row["sell_value"] = sell_value(m, tokens.index(token), shares)
        positions.append(row)

    snap = broker.snapshot(prices)
    per_market: dict = {}
    for r in positions:
        key = r["market_id"] or r["token"]
        e = per_market.setdefault(key, {"market_id": key, "question": r["question"],
                                        "cost": 0.0})
        e["cost"] += r["cost"]

    records = read_jsonl(trades_path())
    deployed, series = 0.0, []
    for r in records:
        if r.get("side") == "BUY":
            deployed += r["usd"]
        elif r.get("side") in ("SELL", "SETTLE"):
            deployed -= r["cost"]
        else:
            continue
        series.append({"ts": r["ts"], "deployed": round(deployed, 6), "side": r["side"]})

    # Label trade-log rows with market questions from decisions where known.
    names = {}
    for d in read_jsonl(decisions_path()):
        if d.get("token") and d.get("question"):
            names[d["token"]] = (d["question"], d.get("outcome"))
    for p in positions:
        if p["question"]:
            names[p["token"]] = (p["question"], p["outcome"])
    for r in records:
        q = names.get(r.get("token"))
        r["question"], r["outcome"] = (q if q else (None, None))

    schedule = schedule_info()
    return {
        "now": time.time(),
        "starting_cash": STARTING_CASH,
        "summary": {**{k: v for k, v in snap.items() if k != "positions"},
                    "open_positions": len(positions),
                    # cash if everything were sold now: best bids, less fees
                    "cash_out": None if any(p.get("sell_value") is None for p in positions)
                    else broker.cash + sum(p["sell_value"] for p in positions)},
        "positions": positions,
        "per_market": sorted(per_market.values(), key=lambda e: -e["cost"]),
        "limits": {
            "max_trade_usd": L.max_trade_usd,
            "trades_today": guard.trades_today, "max_trades_per_day": L.max_trades_per_day,
            "exposure": broker.exposure(), "max_open_exposure_usd": L.max_open_exposure_usd,
            "max_market_exposure_usd": L.max_market_exposure_usd,
            "max_event_exposure_usd": L.max_event_exposure_usd,
            "realized_loss_today": guard.realized_loss_today,
            "max_daily_loss_usd": L.max_daily_loss_usd,
            "stop_loss_pct": L.stop_loss_pct, "take_profit_price": L.take_profit_price,
            "kill_switch": Path(L.kill_switch_file).exists(),
        },
        "deployed_series": series,
        "schedule": {**schedule, "upcoming": upcoming_runs(schedule["hours"], minute=schedule.get("minute", 0))},
        "remote": remote.status(),
        "strategy": search_settings(),
        "trades": list(reversed(records)),
        "decisions": list(reversed(read_jsonl(decisions_path(), limit=500))),
    }


class SellRequest(BaseModel):
    token: str
    fraction: float = Field(gt=0, le=1)


@app.post("/api/sell")
def sell(req: SellRequest):
    return change("Manual sell", lambda: _sell(req))


def _sell(req: SellRequest):
    guard = load_guard()
    if req.token not in guard.broker.positions:
        raise HTTPException(404, "no such position")
    m = market_for(req.token, fresh=True)
    if m is None:
        raise HTTPException(502, "could not fetch a current price")
    if m.get("closed"):
        raise HTTPException(409, "market is closed; it will settle on resolution")
    shares = guard.broker.positions[req.token][0] * req.fraction
    try:
        bid = best_price(req.token, "SELL", shares)
    except (NoLiquidity, httpx.HTTPError) as e:
        raise HTTPException(409, f"no buyer in the order book: {e}")
    try:
        fill = guard.sell(req.token, shares, bid, reason="manual", fee=fee_per_share(m, bid),
                          context={"market_id": m.get("id"), "question": m.get("question")})
    except Refused as e:
        raise HTTPException(409, f"refused: {e}")
    return fill


class KillRequest(BaseModel):
    on: bool


@app.post("/api/kill")
def kill(req: KillRequest):
    return change("Halt trading" if req.on else "Resume trading", lambda: _kill(req), during_run=True)


def _kill(req: KillRequest):
    path = kill_path()
    if req.on:
        path.touch()
    elif path.exists():
        path.unlink()
    DecisionLog(decisions_path()).write("kill_switch", on=req.on, source="dashboard")
    return {"kill_switch": path.exists()}


if __name__ == "__main__":
    import uvicorn

    print(f"Dashboard: http://{HOST}:{PORT}")
    threading.Thread(target=remote.keep_nudging, daemon=True).start()
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
