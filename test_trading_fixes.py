"""Tests for: bounded retry, outcome-aware orders, read-only client,
paper routing through Guard, and JSONL decision logging. No network, no keys."""
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from guardrails import DecisionLog, Guard, Limits, PaperBroker, Refused
from agents.utils.trading import (
    fee_per_share,
    has_started,
    parse_forecast,
    price_for_outcome,
    token_id_for_outcome,
)
from agents.polymarket.polymarket import Polymarket
from agents.application.trade import Trader

META = {
    "id": 42,
    "question": "Will it rain?",
    "outcomes": "['Yes', 'No']",
    "outcome_prices": "['0.30', '0.70']",
    "clob_token_ids": "['TOKEN_YES', 'TOKEN_NO']",
    "end": (datetime.now(timezone.utc) + timedelta(days=10)).isoformat(),
}


class FakeDoc:
    def __init__(self, metadata):
        self.metadata = metadata

    def dict(self):
        return {"metadata": self.metadata, "page_content": "desc"}


MARKET = (FakeDoc(META), 0.9)  # shape returned by Executor.filter_markets

# Fake order book: (bid, ask) per token, so tests never touch the network.
BOOK = {"TOKEN_YES": (0.30, 0.30), "TOKEN_NO": (0.70, 0.70),
        "SNOW_YES": (0.30, 0.30), "SNOW_NO": (0.70, 0.70)}


def fake_quote(token, side, size=None):
    bid, ask = BOOK[token]
    return ask if side == "BUY" else bid


def read_log(path):
    with open(path) as f:
        return [json.loads(line) for line in f]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POLYGON_WALLET_PRIVATE_KEY", raising=False)
    for name in ("MAX_DAYS_TO_RESOLVE", "SKIP_COOLDOWN_HOURS", "MIN_ENTRY_PRICE", "MIN_EDGE",
                 "MAX_EDGE_RATIO", "MAX_EDGE_ABS", "SKIP_SPORTS", "MAX_SPREAD", "FORECASTS_PER_RUN"):
        monkeypatch.delenv(name, raising=False)   # defaults, not the user's .env
    log = tmp_path / "decisions.jsonl"
    guard = Guard(
        PaperBroker(log_path=str(tmp_path / "paper.jsonl")),
        Limits(),
        decision_log=DecisionLog(str(log)),
    )
    return Polymarket(guard=guard, quote=fake_quote), log


# --- parsing / outcome selection -------------------------------------------

def test_parse_forecast():
    assert parse_forecast('{"reason": "r", "probability": 0.35}') == 0.35


@pytest.mark.parametrize("text", ["nope", "{}", '{"probability": 35}', '{"probability": "0.3"}',
                                  '{"probability": null}', '{"probability": true}'])
def test_parse_refuses_to_guess(text):
    with pytest.raises((ValueError, KeyError)):
        parse_forecast(text)


def test_token_and_price_follow_chosen_outcome():
    # Old code always used clob_token_ids[1] ("No") regardless of the LLM.
    assert token_id_for_outcome(META, "Yes") == "TOKEN_YES"
    assert token_id_for_outcome(META, "no") == "TOKEN_NO"
    assert price_for_outcome(META, "Yes") == 0.30


# --- read-only client ------------------------------------------------------

def test_client_constructs_without_private_key(env):
    pm, _ = env
    assert pm.read_only
    assert pm.client.creds is None          # Level 0: cannot sign or post orders
    with pytest.raises(RuntimeError, match="read-only"):
        pm.get_usdc_balance()
    assert not hasattr(pm, "build_order")       # signing code removed
    assert not hasattr(pm, "_init_approvals")   # on-chain approval code removed


def test_usdc_balance_is_a_read_only_eth_call(env):
    pm, _ = env
    pm.get_address_for_private_key = lambda: "0x" + "Ab" * 20  # no key involved
    sent = {}

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"jsonrpc": "2.0", "id": 1, "result": hex(12_340_000)}

    def fake_post(url, json, timeout):
        sent.update(json)
        return Resp()

    assert pm.get_usdc_balance(post=fake_post) == 12.34
    assert sent["method"] == "eth_call"                    # a read, never a transaction
    call = sent["params"][0]
    assert call["to"] == pm.usdc_address
    assert call["data"] == "0x70a08231" + "0" * 24 + "ab" * 20   # balanceOf(address)


# --- orders go through Guard + PaperBroker ---------------------------------

def test_market_order_buys_chosen_outcome_via_guard(env):
    pm, log = env
    fill = pm.execute_market_order(MARKET, 1000, "Yes")
    assert fill["token"] == "TOKEN_YES" and fill["price"] == 0.30
    assert fill["usd"] == Limits().max_trade_usd          # clamped by Guard
    (rec,) = read_log(log)
    assert rec["status"] == "filled" and rec["outcome"] == "Yes"
    assert rec["requested_usd"] == 1000 and rec["question"] == "Will it rain?"


def test_execute_order_is_paper_and_buy_only(env):
    pm, _ = env
    assert pm.execute_order(0.5, 4, "BUY", "TOKEN_NO")["usd"] == 2.0
    with pytest.raises(ValueError):
        pm.execute_order(0.5, 4, "SELL", "TOKEN_NO")


def test_guard_logs_refusals(env, tmp_path):
    pm, log = env
    (tmp_path / "KILL").touch()
    with pytest.raises(Refused):
        pm.execute_market_order(MARKET, 1, "No")
    (rec,) = read_log(log)
    assert rec["status"] == "refused" and rec["reason"] == "kill switch present"
    assert rec["token"] == "TOKEN_NO"


# --- Trader.one_best_trade -------------------------------------------------

class FakeAgent:
    """Stands in for Executor: no LLM, no Chroma."""

    def __init__(self, pm, prob=0.4, fail=None):
        self.pm, self.prob, self.fail, self.calls = pm, prob, fail, 0

    topics = ()

    def filter_events_with_rag(self, events, topic=None):
        self.topics = (*self.topics, topic)
        return events

    def map_filtered_events_to_markets(self, events):
        return [doc.metadata for doc, _ in self.candidates]

    candidates = [MARKET]

    def filter_markets(self, markets, topic=None):
        return [c for c in self.candidates if c[0].metadata in markets]

    def forecast(self, market):
        """`prob` is one number, or {question: number}. It is for the first outcome."""
        self.calls += 1
        if self.fail:
            raise self.fail
        q = market[0].metadata["question"]
        p = self.prob[q] if isinstance(self.prob, dict) else self.prob
        if isinstance(p, Exception):
            raise p
        return p, f"says {p}"


def make_trader(pm, lookup=None, **kw):
    pm.get_all_tradeable_events = lambda: ["event"]
    agent = FakeAgent(pm, **kw)
    t = Trader(polymarket=pm, agent=agent, gamma=object(),
               market_lookup=lookup or (lambda token: None))
    return t, agent


def test_one_best_trade_paper_fills_llm_outcome_and_logs(env):
    pm, log = env
    t, _ = make_trader(pm)
    fill = t.one_best_trade(delay=0)
    assert fill["token"] == "TOKEN_YES"
    (rec,) = read_log(log)
    assert rec["status"] == "filled" and rec["outcome"] == "Yes"
    assert rec["llm_output"] == "says 0.4" and rec["market_price"] == 0.30
    assert rec["requested_usd"] == 10.0      # 10% of $100 paper cash, pre-clamp


def test_one_best_trade_retry_is_bounded(env):
    pm, log = env
    t, agent = make_trader(pm, fail=ConnectionError("api down"))
    assert t.one_best_trade(attempts=3, delay=0) is None   # no RecursionError
    assert agent.calls == 3
    statuses = [r["status"] for r in read_log(log)]
    assert statuses == ["error", "error", "error", "gave_up"]


def test_one_best_trade_never_retries_a_refusal(env):
    pm, log = env
    pm.guard.limits.max_open_exposure_usd = 1
    t, agent = make_trader(pm)
    assert t.one_best_trade(attempts=3, delay=0) is None
    assert agent.calls == 1
    assert [r["status"] for r in read_log(log)] == ["refused"]


def test_halted_run_spends_nothing_on_the_llm(env, tmp_path):
    pm, log = env
    (tmp_path / "KILL").touch()
    t, agent = make_trader(pm)
    assert t.one_best_trade(delay=0) is None and agent.calls == 0
    assert read_log(log)[-1]["reason"] == "trading is halted"


def test_buys_the_second_outcome_when_the_first_is_too_dear(env):
    pm, log = env
    t, _ = make_trader(pm, prob=0.2)                    # Yes 20% vs 0.30, so No is 80% vs 0.70
    assert t.one_best_trade(delay=0)["token"] == "TOKEN_NO"
    (rec,) = read_log(log)
    assert rec["outcome"] == "No" and rec["llm_price"] == pytest.approx(0.8)


def test_buy_without_edge_is_skipped(env):
    pm, log = env
    t, agent = make_trader(pm, prob=0.31)
    assert t.one_best_trade(delay=0) is None            # 0.31 vs 0.30: inside the 2-point margin
    assert read_log(log)[0]["reason"].startswith("no edge")
    assert agent.calls == 1                             # a decision, not retried


def test_edge_is_measured_against_the_real_cost(env):
    pm, log = env
    pm.quote = lambda token, side, size=None: 0.45      # listed at 0.30, but nobody sells there
    t, _ = make_trader(pm, prob=0.4)
    assert t.one_best_trade(delay=0) is None
    (rec,) = read_log(log)
    assert "cost with fee 0.450" in rec["reason"] and pm.guard.broker.positions == {}


def test_best_of_several_forecasts_is_bought_and_all_are_logged(env):
    pm, log = env
    t, agent = make_trader(pm, prob={"Will it rain?": 0.36, "Will it snow?": 0.50})
    agent.candidates = [MARKET, MARKET2]
    assert t.one_best_trade(delay=0)["token"] == "SNOW_YES"
    runner_up, bought = read_log(log)
    assert bought["status"] == "filled" and runner_up["llm_price"] == 0.36
    assert t.recently_passed() == set()                 # a runner-up may be bought next time


def test_one_failed_forecast_does_not_sink_the_run(env):
    pm, log = env
    t, agent = make_trader(pm, prob={"Will it rain?": ValueError("bad reply"), "Will it snow?": 0.50})
    agent.candidates = [MARKET, MARKET2]
    assert t.one_best_trade(delay=0)["token"] == "SNOW_YES"
    assert [r["status"] for r in read_log(log)] == ["error", "filled"]


def test_only_one_forecast_per_event_and_no_more_than_the_limit(env, monkeypatch):
    pm, _ = env
    t, _ = make_trader(pm)
    ms = [(FakeDoc({**META, "id": i, "event_id": str(i // 2)}), 0.1) for i in range(20)]
    assert [m[0].metadata["id"] for m in t._shortlist(ms)] == [0, 2, 4, 6, 8]


def test_fees_follow_the_markets_schedule():
    m = {"feesEnabled": True, "feeSchedule": {"rate": 0.05, "exponent": 1}}
    assert fee_per_share(m, 0.5) == pytest.approx(0.0125)
    assert fee_per_share({**m, "feesEnabled": False}, 0.5) == 0 == fee_per_share({}, 0.5)


def test_fees_are_paid_on_both_sides_and_survive_a_restart(env):
    pm, _ = env
    b = pm.guard.broker
    meta = {**META, "fees": json.dumps({"feesEnabled": True, "feeSchedule": {"rate": 0.05, "exponent": 1}})}
    fill = pm.execute_market_order((FakeDoc(meta), 1), 5, "Yes")
    each = 0.05 * 0.3 * 0.7
    assert fill["usd"] == 5 and fill["shares"] == pytest.approx(5 / (0.3 + each))
    sale = pm.guard.sell("TOKEN_YES", fill["shares"], 0.30, fee=each)
    assert sale["pnl"] == pytest.approx(-2 * each * fill["shares"])
    assert PaperBroker(log_path=b.log_path).cash == pytest.approx(b.cash)


def test_games_already_under_way_are_not_candidates(env):
    pm, _ = env
    t, _ = make_trader(pm)
    now = datetime.now(timezone.utc)
    fmt = "%Y-%m-%d %H:%M:%S+00"                        # Gamma's format
    assert has_started((now - timedelta(hours=1)).strftime(fmt))
    assert not has_started((now + timedelta(hours=5)).strftime(fmt)) and not has_started("")
    assert t.tradeable([{**META, "game_start": (now - timedelta(hours=1)).strftime(fmt)}]) == []
    assert len(t.tradeable([{**META, "game_start": (now + timedelta(hours=5)).strftime(fmt)}])) == 1


def test_wide_markets_are_skipped_and_one_event_cannot_crowd_out_the_rest(env):
    pm, _ = env
    t, _ = make_trader(pm)
    assert t.tradeable([{**META, "spread": 0.35}]) == []
    ms = [{**META, "id": i, "event_id": "a", "liquidity": i} for i in range(9)] + [{**META, "id": 99, "event_id": "b"}]
    assert [m["id"] for m in t.tradeable(ms)] == [8, 7, 6, 99]


def test_headlines_never_stop_a_run(monkeypatch):
    import httpx
    from agents.connectors.headlines import headlines
    monkeypatch.delenv("HEADLINES", raising=False)
    rss = b"""<rss><channel><item><title>Rain due</title><pubDate>Tue, 15 Dec 2026 08:00:00 GMT</pubDate></item>
              <item><title>Dry spell</title><pubDate>Wed, 16 Dec 2026 08:00:00 GMT</pubDate></item></channel></rss>"""

    def reply(content, code=200):
        return lambda url, **k: httpx.Response(code, content=content, request=httpx.Request("GET", url))

    assert headlines("Will it rain?", get=reply(rss)) == ["2026-12-16: Dry spell", "2026-12-15: Rain due"]
    assert headlines("Will it rain?", get=reply(b"<html")) == [] == headlines("x", get=reply(b"", 503))


def test_forecast_prompt_has_the_date_price_and_news():
    from agents.application.prompts import Prompter
    text = Prompter().forecast("Will it rain?", "rules", ["Yes", "No"], 0.3, "2026-12-31", "", ["a headline"])
    assert f"{datetime.today():%Y-%m-%d}" in text and "a headline" in text
    assert "'Yes' at 0.300" in text and "<class" not in text


def test_paper_mode_includes_restricted_events_but_live_would_not(env):
    from agents.utils.objects import SimpleEvent
    pm, _ = env
    base = dict(id=1, ticker="t", slug="s", title="T", description="", active=True,
                closed=False, archived=False, new=False, featured=False,
                end="2027-01-01", markets="1")
    events = [SimpleEvent(**base, restricted=True), SimpleEvent(**{**base, "id": 2}, restricted=False)]
    assert len(pm.filter_events_for_trading(events)) == 2
    pm.paper_only = False
    assert [e.id for e in pm.filter_events_for_trading(events)] == [2]


def test_market_mapping_skips_closed_and_incomplete_markets(env):
    from agents.application.executor import Executor
    pm, _ = env
    good = {"id": "1", "question": "Q", "endDate": "2027-01-01", "description": "d",
            "active": True, "closed": False, "funded": True, "rewardsMinSize": 0,
            "rewardsMaxSpread": 0, "spread": 0.01, "outcomes": '["Yes","No"]',
            "outcomePrices": '["0.4","0.6"]', "clobTokenIds": '["A","B"]'}
    raw = {"1": good,
           "2": {k: v for k, v in good.items() if k != "endDate"} | {"id": "2"},
           "3": good | {"id": "3", "closed": True}}

    class FakeGamma:
        def get_markets_by_id(self, ids):
            return [raw[i] for i in ids]

    class FakeEvent:
        def json(self):
            return json.dumps({"metadata": {"markets": "1,2,3"}})

    ex = Executor.__new__(Executor)          # skip LLM / Chroma setup
    ex.gamma, ex.polymarket = FakeGamma(), pm
    markets = ex.map_filtered_events_to_markets([(FakeEvent(), 0.1)])
    assert [m["id"] for m in markets] == [1]


# --- portfolio: settlement & reporting --------------------------------------

def gamma_market(closed=False, resolved=False, prices=("0.30", "0.70")):
    return {"id": 42, "question": "Will it rain?", "closed": closed,
            "umaResolutionStatus": "resolved" if resolved else None,
            "outcomes": '["Yes", "No"]', "outcomePrices": json.dumps(list(prices)),
            "clobTokenIds": '["TOKEN_YES", "TOKEN_NO"]'}


def test_settle_resolved_only_settles_resolved_markets(env):
    from agents.application.portfolio import settle_resolved
    pm, log = env
    pm.execute_market_order(MARKET, 3, "Yes")           # 10 sh @ 0.30
    assert settle_resolved(pm.guard, lambda t: gamma_market(closed=True)) == []
    won = {**gamma_market(True, False, ("1", "0")), "resolutionStatus": "resolved"}   # Gamma's new field
    (rec,) = settle_resolved(pm.guard, lambda t: won)
    assert rec["pnl"] == pytest.approx(7.0)
    assert pm.guard.broker.positions == {}
    assert read_log(log)[-1]["status"] == "settled"


def test_settle_still_accepts_the_old_resolved_field():
    from agents.application.portfolio import is_resolved
    assert is_resolved(gamma_market(True, True)) and not is_resolved(gamma_market(False, True))


def test_report_marks_positions(env):
    from agents.application.portfolio import format_report, report
    pm, _ = env
    pm.execute_market_order(MARKET, 3, "Yes")
    snap = report(pm.guard.broker, lambda t: gamma_market(prices=("0.60", "0.40")))
    assert snap["unrealized_pnl"] == pytest.approx(3.0)
    assert snap["positions"][0]["market"] == "Will it rain? [Yes]"
    assert "+3.00 vs start" in format_report(snap)


def test_trader_does_not_trade_if_settlement_check_fails(env):
    pm, log = env
    pm.execute_market_order(MARKET, 1, "Yes")           # an open position

    def down(token):
        raise ConnectionError("gamma down")

    t, agent = make_trader(pm, lookup=down)
    assert t.one_best_trade(delay=0) is None
    assert agent.calls == 0
    assert read_log(log)[-1] == read_log(log)[-1] | {"status": "error", "stage": "maintain"}


META2 = {**META, "id": 43, "question": "Will it snow?",
         "clob_token_ids": "['SNOW_YES', 'SNOW_NO']"}
MARKET2 = (FakeDoc(META2), 0.8)


def test_trader_skips_market_it_already_holds(env):
    pm, log = env
    pm.execute_market_order(MARKET, 1, "No")             # hold the top-ranked market
    t, agent = make_trader(pm)
    agent.candidates = [MARKET, MARKET2]
    fill = t.one_best_trade(delay=0)
    assert fill["token"] == "SNOW_YES"                   # next-ranked market instead
    assert read_log(log)[-1]["question"] == "Will it snow?"


def test_trader_skips_when_every_candidate_is_held(env):
    pm, log = env
    pm.execute_market_order(MARKET, 1, "Yes")
    t, agent = make_trader(pm)
    assert t.one_best_trade(delay=0) is None
    assert agent.calls == 0                              # no LLM spend, no retries
    rec = read_log(log)[-1]
    assert rec["status"] == "skipped" and rec["candidates"] == [42]


def test_market_order_records_market_id(env):
    pm, _ = env
    pm.execute_market_order(MARKET, 1, "Yes")
    assert pm.guard.broker.held_markets() == {"42"}


# --- exit rules ---------------------------------------------------------------

def priced(yes, no=None):
    no = 1 - yes if no is None else no
    return lambda token: gamma_market(prices=(str(yes), str(no)))


def at(yes):
    return lambda token, side, size=None: yes if token == "TOKEN_YES" else 1 - yes


def test_exit_trims_position_over_market_cap(env):
    from agents.application.portfolio import apply_exit_rules
    pm, log = env
    b = pm.guard.broker
    b.buy("TOKEN_YES", 20, 0.30, market_id=42)         # legacy-style $20 position
    (rec,) = apply_exit_rules(pm.guard, priced(0.30), at(0.30))
    assert b.positions["TOKEN_YES"][1] == pytest.approx(10.0)
    assert read_log(log)[-1]["exit_reason"] == "over_market_cap"


def test_stop_loss_does_not_dump_into_a_thin_book(env):
    from agents.application.portfolio import apply_exit_rules
    pm, _ = env
    pm.execute_market_order(MARKET, 3, "Yes")
    assert apply_exit_rules(pm.guard, priced(0.15), at(0.02)) == []   # worth 0.15, bid 0.02


def test_exit_stop_loss_and_take_profit(env):
    from agents.application.portfolio import apply_exit_rules
    pm, log = env
    pm.execute_market_order(MARKET, 3, "Yes")           # 10 sh @ 0.30
    assert apply_exit_rules(pm.guard, priced(0.20), at(0.20)) == []   # -33%: hold
    (rec,) = apply_exit_rules(pm.guard, priced(0.15), at(0.15))       # -50%: stop out
    assert rec["pnl"] == pytest.approx(-1.5)
    assert read_log(log)[-1]["exit_reason"] == "stop_loss"
    pm.execute_market_order(MARKET, 3, "Yes")
    (rec,) = apply_exit_rules(pm.guard, priced(0.96), at(0.96))
    assert read_log(log)[-1]["exit_reason"] == "take_profit"
    assert pm.guard.broker.positions == {}


def test_exit_skips_closed_markets_and_refused_prices(env):
    from agents.application.portfolio import apply_exit_rules
    pm, _ = env
    pm.execute_market_order(MARKET, 3, "Yes")
    assert apply_exit_rules(pm.guard, lambda t: gamma_market(closed=True,
                                                             prices=("0.1", "0.9")), at(0.1)) == []
    assert apply_exit_rules(pm.guard, priced(0.995, 0.005), at(0.995)) == []   # refused, kept
    assert "TOKEN_YES" in pm.guard.broker.positions


@pytest.fixture(autouse=True)
def never_touch_live_history(monkeypatch, tmp_path):
    """On a Mac where GitHub does the trading, remote-state/ is the real account.
    Tests sell and press the kill switch, so point them somewhere empty."""
    from agents.application import remote
    monkeypatch.setattr(remote, "DIR", tmp_path / "no-remote-state")


# --- dashboard ----------------------------------------------------------------

@pytest.fixture
def dash(env, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    import agents.application.dashboard as d
    pm, log = env
    monkeypatch.setenv("PAPER_TRADES_LOG", pm.guard.broker.log_path)
    monkeypatch.setenv("DECISIONS_LOG", str(log))
    monkeypatch.setattr(d, "gamma_market_for_token", lambda token: gamma_market())
    monkeypatch.setattr(d, "best_price", fake_quote)
    d._market_cache.clear()
    return TestClient(d.app, base_url=f"http://127.0.0.1:{d.PORT}"), pm, log


def test_dashboard_state_shows_positions_limits_and_decisions(dash):
    client, pm, _ = dash
    pm.execute_market_order(MARKET, 3, "Yes")
    s = client.get("/api/state").json()
    (p,) = s["positions"]
    assert p["outcome"] == "Yes" and p["question"] == "Will it rain?"
    assert s["limits"]["trades_today"] == 1 and s["limits"]["kill_switch"] is False
    assert s["decisions"][0]["status"] == "filled"
    assert s["deployed_series"][-1]["deployed"] == 3.0
    assert client.get("/").status_code == 200


def test_dashboard_sell_and_kill_switch_go_through_guard(dash, tmp_path):
    client, pm, log = dash
    pm.execute_market_order(MARKET, 3, "Yes")
    r = client.post("/api/sell", json={"token": "TOKEN_YES", "fraction": 0.5})
    assert r.status_code == 200 and r.json()["shares"] == pytest.approx(5.0)
    assert client.post("/api/kill", json={"on": True}).json() == {"kill_switch": True}
    r = client.post("/api/sell", json={"token": "TOKEN_YES", "fraction": 1})
    assert r.status_code == 409 and "kill switch" in r.json()["detail"]
    assert [d["status"] for d in read_log(log)][-3:] == ["sold", "kill_switch", "refused"]


def test_dashboard_rejects_other_sites(dash):
    client, pm, _ = dash
    pm.execute_market_order(MARKET, 3, "Yes")
    evil = client.post("/api/sell", json={"token": "TOKEN_YES", "fraction": 1},
                       headers={"Origin": "https://evil.example"})
    assert evil.status_code == 403
    form = client.post("/api/kill", content="on=true",
                       headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert form.status_code == 415
    assert client.get("/api/state", headers={"Host": "attacker.example"}).status_code == 403
    assert "TOKEN_YES" in pm.guard.broker.positions


# --- wider search: topic rotation & paged event fetch --------------------------

def test_topic_rotates_every_two_hours(monkeypatch):
    from agents.application.trade import DEFAULT_TOPICS, current_topic
    monkeypatch.delenv("PAPER_TOPICS", raising=False)
    seen = [current_topic(h * 3600) for h in range(0, 2 * len(DEFAULT_TOPICS), 2)]
    assert seen == DEFAULT_TOPICS                        # each 2h slot, next topic
    assert current_topic(0) == current_topic(7199)       # stable within a slot
    monkeypatch.setenv("PAPER_TOPICS", "weather, elections")
    assert [current_topic(0), current_topic(7200), current_topic(14400)] == \
        ["weather", "elections", "weather"]


def test_trader_passes_topic_and_logs_it(env, monkeypatch):
    pm, log = env
    monkeypatch.setenv("PAPER_TOPICS", "weather")
    t, agent = make_trader(pm)
    t.one_best_trade(delay=0)
    assert agent.topics == ("weather",)
    assert read_log(log)[-1]["topic"] == "weather"


def test_events_fetch_pages_by_volume(env, monkeypatch):
    import agents.polymarket.polymarket as mod
    pm, _ = env
    calls = []

    def ev(i):
        return {"id": str(i), "ticker": "t", "slug": "s", "title": f"E{i}", "active": True,
                "closed": False, "archived": False, "new": False, "featured": False,
                "restricted": False, "endDate": "2027-01-01", "markets": [{"id": "1"}]}

    class Res:
        status_code = 200
        def __init__(self, data): self._d = data
        def json(self): return self._d

    def fake_get(url, params=None, timeout=None):
        calls.append(params)
        n = 100 if params["offset"] < 200 else 30              # third page is short
        return Res([ev(params["offset"] + i) for i in range(n)])

    monkeypatch.setattr(mod.httpx, "get", fake_get)
    monkeypatch.setenv("EVENTS_TO_FETCH", "500")
    events = pm.get_all_events()
    assert len(events) == 230 and [c["offset"] for c in calls] == [0, 100, 200]
    assert all(c["exclude_tag_id"] == [1, 64] for c in calls)             # no sports or esports
    monkeypatch.setenv("SKIP_SPORTS", "off")
    pm.get_all_events()
    assert "exclude_tag_id" not in calls[-1]
    assert all(c["order"] == "volume24hr" and c["closed"] == "false" for c in calls)


def test_trader_skips_untradeable_longshots(env):
    pm, log = env
    longshot = (FakeDoc({**META2, "id": 44, "outcome_prices": "['0.0015', '0.9985']",
                         "clob_token_ids": "['LS_YES', 'LS_NO']"}), 0.95)
    t, agent = make_trader(pm)
    agent.candidates = [longshot, MARKET]
    assert t.one_best_trade(delay=0)["token"] == "TOKEN_YES"   # longshot passed over
    agent.candidates = [longshot]
    assert t.one_best_trade(delay=0) is None
    assert read_log(log)[-1]["status"] == "skipped"


# --- order book, selection rules, event tagging ------------------------------------

def test_best_price_uses_ask_to_buy_and_bid_to_sell():
    from agents.polymarket.book import NoLiquidity, best_price

    class Res:
        def __init__(self, d): self.d = d
        def raise_for_status(self): pass
        def json(self): return self.d

    book = {"bids": [{"price": "0.01"}, {"price": "0.02"}],
            "asks": [{"price": "0.03"}, {"price": "0.023"}]}
    get = lambda url, params=None, timeout=None: Res(book)
    assert best_price("t", "BUY", get=get) == 0.023
    assert best_price("t", "SELL", get=get) == 0.02
    with pytest.raises(NoLiquidity):
        best_price("t", "SELL", get=lambda *a, **k: Res({"bids": [], "asks": []}))
    # an order bigger than the best quote pays the average of what it takes
    book["asks"] = [{"price": "0.50", "size": "100"}, {"price": "0.20", "size": "10"}]
    assert best_price("t", "BUY", 7, get=get) == pytest.approx(7 / 20)     # $2 at 0.20, $5 at 0.50
    with pytest.raises(NoLiquidity):
        best_price("t", "BUY", 1000, get=get)


def test_buys_fill_at_the_ask_not_the_mid(env):
    pm, _ = env
    pm.quote = lambda token, side, size=None: 0.33 if side == "BUY" else 0.27
    assert pm.execute_market_order(MARKET, 3, "Yes")["price"] == 0.33


def test_implausible_edge_rule():
    from agents.application.trade import implausible_edge
    s = {"max_edge_ratio": 3.0, "max_edge_abs": 0.25}
    assert implausible_edge(0.15, 0.022, s)          # AGI: ~7x the market
    assert implausible_edge(0.80, 0.50, s)           # 30 points away
    assert implausible_edge(0.40, 0.30, s) is None   # modest disagreement: trade


def test_trader_skips_implausible_llm_edge(env):
    pm, log = env
    t, _ = make_trader(pm, prob=0.95)
    assert t.one_best_trade(delay=0) is None
    rec = read_log(log)[-1]
    assert rec["status"] == "skipped" and "market price" in rec["reason"]
    assert pm.guard.broker.positions == {}


def test_trader_skips_markets_below_min_entry_price(env, monkeypatch):
    pm, _ = env
    monkeypatch.setenv("MIN_ENTRY_PRICE", "0.35")    # META's Yes is 0.30
    t, agent = make_trader(pm)
    assert t.one_best_trade(delay=0) is None and agent.calls == 0


def test_trader_skips_markets_in_held_event(env):
    pm, _ = env
    pm.guard.place("OTHER", 5, 0.5, market_id=99, event_id="E1")
    same_event = (FakeDoc({**META, "event_id": "E1"}), 0.9)
    t, agent = make_trader(pm)
    agent.candidates = [same_event, MARKET2]
    assert t.one_best_trade(delay=0)["token"] == "SNOW_YES"


def test_maintain_tags_legacy_positions_with_event(env):
    pm, _ = env
    pm.guard.broker.buy("TOKEN_YES", 5, 0.3)          # legacy fill: no ids
    market = gamma_market() | {"events": [{"id": 777}]}
    t, _ = make_trader(pm, lookup=lambda token: market)
    t.maintain_positions()
    assert pm.guard.broker.events["TOKEN_YES"] == "777"


# --- resolve-soon window and skip cooldown ---------------------------------

from agents.utils.trading import max_days_to_resolve, resolves_in_window, skip_cooldown_hours  # noqa: E402

NOW = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize("end, days, ok", [
    ("2026-12-24T12:00:00Z", 30, True),     # 10 days out
    ("2027-02-01T00:00:00Z", 30, False),    # too far
    ("2027-02-01T00:00:00Z", None, True),   # window off
    ("2026-12-14T12:30:00Z", 30, False),    # closes within the hour
    ("2026-12-01T00:00:00Z", 30, False),    # already past
    (None, 30, False), ("soon", 30, False), # unknown: fail closed
])
def test_resolves_in_window(end, days, ok):
    assert resolves_in_window(end, days, now=NOW) is ok


def test_window_and_cooldown_settings(monkeypatch):
    monkeypatch.delenv("MAX_DAYS_TO_RESOLVE", raising=False)
    monkeypatch.setenv("SKIP_COOLDOWN_HOURS", "")
    assert (max_days_to_resolve(), skip_cooldown_hours()) == (30, 24)
    monkeypatch.setenv("MAX_DAYS_TO_RESOLVE", "off")
    monkeypatch.setenv("SKIP_COOLDOWN_HOURS", "6")
    assert (max_days_to_resolve(), skip_cooldown_hours()) == (None, 6)
    monkeypatch.setenv("MAX_DAYS_TO_RESOLVE", "-3")
    with pytest.raises(ValueError):
        max_days_to_resolve()


def test_trader_skips_markets_that_resolve_too_late(env):
    pm, log = env
    far = (FakeDoc({**META, "id": 44, "clob_token_ids": "['FAR_YES', 'FAR_NO']",
                    "end": (datetime.now(timezone.utc) + timedelta(days=400)).isoformat()}), 0.99)
    t, agent = make_trader(pm)
    agent.candidates = [far, MARKET2]
    assert t.one_best_trade(delay=0)["token"] == "SNOW_YES"


def test_trader_skips_market_passed_on_recently(env, monkeypatch):
    pm, log = env
    pm.guard.decision_log.write("skipped", market_id=42, reason="LLM estimate implausible")
    t, agent = make_trader(pm)
    agent.candidates = [MARKET, MARKET2]
    assert t.one_best_trade(delay=0)["token"] == "SNOW_YES"      # 42 is cooling down

    monkeypatch.setenv("SKIP_COOLDOWN_HOURS", "off")
    t2, agent2 = make_trader(pm)
    agent2.candidates = [MARKET]
    assert t2.one_best_trade(delay=0)["token"] == "TOKEN_YES"    # cooldown off: back in play


def test_cooldown_counts_refusals_and_expires(env):
    pm, log = env
    dl = pm.guard.decision_log
    dl.write("refused", market_id=42, reason="daily trade cap")
    dl.write("filled", market_id=43)
    t, _ = make_trader(pm)
    assert t.recently_passed() == {"42"}                         # fills don't count
    later = time.time() + 25 * 3600
    assert [r["status"] for r in dl.recent(24 * 3600, now=later)] == []


def test_decision_log_recent_skips_bad_lines(tmp_path):
    p = tmp_path / "d.jsonl"
    p.write_text('{"ts": %f, "status": "skipped", "market_id": 1}\nnot json\n[1]\n' % time.time())
    assert [r["market_id"] for r in DecisionLog(str(p)).recent(60)] == [1]
    assert DecisionLog(str(tmp_path / "missing.jsonl")).recent(60) == []


def test_event_fetch_asks_only_for_events_ending_soon(env, monkeypatch):
    pm, _ = env
    import agents.polymarket.polymarket as mod
    seen = []

    class Resp:
        status_code = 200
        def json(self): return []

    monkeypatch.setattr(mod.httpx, "get", lambda url, params, timeout: seen.append(params) or Resp())
    pm.get_all_events()
    lo = datetime.fromisoformat(seen[0]["end_date_min"].replace("Z", "+00:00"))
    hi = datetime.fromisoformat(seen[0]["end_date_max"].replace("Z", "+00:00"))
    assert timedelta(days=29) < hi - lo < timedelta(days=31)
    monkeypatch.setenv("MAX_DAYS_TO_RESOLVE", "off")
    seen.clear(); pm.get_all_events()
    assert "end_date_max" not in seen[0]


# --- station rooms: what the dashboard shows about upcoming runs --------------

def test_upcoming_runs_follow_schedule_and_topic_rotation():
    from agents.application.strategy import current_topic, upcoming_runs
    now = datetime(2026, 12, 14, 21, 30).timestamp()                 # local time
    runs = upcoming_runs([8, 20, 22], now, count=4)
    assert [datetime.fromtimestamp(r["ts"]).strftime("%d %H") for r in runs] == \
        ["14 22", "15 08", "15 20", "15 22"]
    assert all(r["topic"] == current_topic(r["ts"]) for r in runs)
    assert upcoming_runs([], now) == []                              # not installed


def test_dashboard_state_includes_search_rules(dash):
    client, _, _ = dash
    s = client.get("/api/state").json()
    assert s["strategy"]["max_days_to_resolve"] == 30
    assert s["strategy"]["min_edge"] == 0.02
    assert "upcoming" in s["schedule"]


def test_schedule_info_reads_server_timer_then_mac_job(tmp_path):
    import plistlib
    from agents.application.dashboard import schedule_info
    plist, timer = tmp_path / "job.plist", tmp_path / "run.timer"
    assert schedule_info(plist, timer) == {"installed": False, "host": None, "hours": []}
    plist.write_bytes(plistlib.dumps({"StartCalendarInterval": [{"Hour": 10, "Minute": 0}, {"Hour": 8, "Minute": 0}]}))
    assert schedule_info(plist, timer) == {"installed": True, "host": "mac", "hours": [8, 10]}
    timer.write_text("[Timer]\nOnCalendar=*-*-* 8,10,22:00:00\n")
    assert schedule_info(plist, timer) == {"installed": True, "host": "server", "hours": [8, 10, 22]}


def _run_script(tmp_path, url):
    """run-paper-trade.sh in a throwaway folder whose "python" just says it ran."""
    import os, shutil, subprocess  # noqa: E401
    from pathlib import Path
    (tmp_path / "scripts/bash").mkdir(parents=True)
    (tmp_path / ".venv/bin").mkdir(parents=True)
    script = tmp_path / "scripts/bash/run-paper-trade.sh"
    shutil.copy(Path(__file__).parent / "scripts/bash/run-paper-trade.sh", script)
    fake = tmp_path / ".venv/bin/python"
    fake.write_text('#!/bin/sh\necho "TRADED key=[$POLYGON_WALLET_PRIVATE_KEY]"\n')
    fake.chmod(0o755)
    env = {**os.environ, "NETWORK_CHECK_URL": url, "NETWORK_WAIT_SECONDS": "0", "POLYGON_WALLET_PRIVATE_KEY": "x"}
    return subprocess.run([str(script)], env=env, capture_output=True, text=True, timeout=60)


def test_run_script_skips_cleanly_without_internet(tmp_path):
    out = _run_script(tmp_path, "http://127.0.0.1:9/")
    assert out.returncode == 0 and "Skipped: could not reach" in out.stdout and "TRADED" not in out.stdout


def test_run_script_trades_once_online_and_drops_wallet_key(tmp_path):
    out = _run_script(tmp_path, (tmp_path / "up").as_uri() if (tmp_path / "up").write_text("ok") else "")
    assert out.returncode == 0 and "TRADED key=[]" in out.stdout


# --- trade history on a private GitHub repo (a local bare repo stands in) -------

def _git(cwd, *args):
    import subprocess
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "-C", str(cwd), *args],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.fixture
def github(tmp_path, monkeypatch):
    """(bare repo, runner's checkout); remote.DIR is the Mac's clone, already switched."""
    from agents.application import remote
    bare, seed, mac = tmp_path / "gh.git", tmp_path / "seed", tmp_path / "remote-state"
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    _git(tmp_path, "init", "-q", str(seed))
    (seed / ".gitattributes").write_text("*.jsonl merge=union\n")
    for name in ("LIVE", "paper_trades.jsonl", "settings.env"):
        (seed / name).write_text("")
    (seed / "decisions.jsonl").write_text('{"ts": 1, "status": "skipped"}\n')
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", "seed")
    _git(seed, "push", "-q", str(bare), "HEAD:data")
    _git(tmp_path, "clone", "-q", "-b", "data", str(bare), str(mac))
    monkeypatch.setattr(remote, "DIR", mac)
    monkeypatch.setattr(remote, "_status", {"synced": None, "error": None, "tried": 0.0})
    return bare, seed


def _push(seed, name, text):
    (seed / name).write_text(text)
    _git(seed, "add", "-A")
    _git(seed, "commit", "-qm", name)
    _git(seed, "push", "-q", str(seed.parent / "gh.git"), "HEAD:data")


def test_remote_change_is_uploaded_and_failed_change_leaves_nothing(github):
    from agents.application import remote
    bare, _ = github
    assert remote.change("halt", lambda: (remote.DIR / "KILL").touch() or "ok") == "ok"
    assert "KILL" in _git(bare, "ls-tree", "--name-only", "data")

    def broken():
        (remote.DIR / "junk").touch()
        raise Refused("no")
    with pytest.raises(Refused):
        remote.change("sell", broken)
    assert not (remote.DIR / "junk").exists()


def test_remote_sell_waits_for_run_but_halt_does_not(github):
    from agents.application import remote
    _, seed = github
    _push(seed, "RUNNING", str(int(time.time())))
    with pytest.raises(remote.RunInProgress):
        remote.change("sell", lambda: pytest.fail("must not sell during a run"))
    remote.change("halt", lambda: (remote.DIR / "KILL").touch(), during_run=True)
    _git(seed, "pull", "-q", "--rebase", str(github[0]), "data")
    _push(seed, "RUNNING", "1")                                      # left by a crashed run
    assert remote.change("sell", lambda: "sold") == "sold"


def test_remote_change_starts_over_when_a_run_claims_the_history_first(github):
    from agents.application import remote
    _, seed = github
    calls = []

    def sell():
        calls.append(1)
        (remote.DIR / "paper_trades.jsonl").write_text("SOLD\n")
        _push(seed, "RUNNING", str(int(time.time())))                # the run gets there first
    with pytest.raises(remote.RunInProgress):
        remote.change("sell", sell)
    assert calls == [1] and (remote.DIR / "paper_trades.jsonl").read_text() == ""


def test_dashboard_uses_github_history_and_reports_when_offline(github, dash, monkeypatch):
    from agents.application import remote
    client, _, _ = dash
    bare, _ = github
    s = client.get("/api/state").json()
    assert s["schedule"]["host"] == "github" and s["schedule"]["minute"] == 47
    assert s["schedule"]["hours"] == [8, 10, 12, 14, 16, 18, 20, 22]
    assert datetime.fromtimestamp(s["schedule"]["upcoming"][0]["ts"]).minute == 47
    assert s["remote"]["error"] is None and [d["ts"] for d in s["decisions"]] == [1]
    assert client.post("/api/kill", json={"on": True}).json() == {"kill_switch": True}
    assert "KILL" in _git(bare, "ls-tree", "--name-only", "data")
    assert client.get("/api/state").json()["limits"]["kill_switch"] is True

    bare.rename(bare.with_name("gone.git"))
    remote._status["tried"] = 0
    s = client.get("/api/state").json()
    assert s["remote"]["error"] and s["limits"]["kill_switch"] is True   # last copy still shown
    assert client.post("/api/kill", json={"on": False}).status_code == 502
    assert client.get("/api/state").json()["limits"]["kill_switch"] is True


def test_github_tries_run_once_per_window(tmp_path):
    import os, shutil, subprocess  # noqa: E401
    from pathlib import Path
    (tmp_path / "scripts/github").mkdir(parents=True)
    (tmp_path / "state").mkdir()
    script = tmp_path / "scripts/github/due.sh"
    shutil.copy(Path(__file__).parent / "scripts/github/due.sh", script)

    def due(now, event="schedule"):
        return subprocess.run([str(script), event], env={**os.environ, "DUE_NOW": now},
                              capture_output=True, text=True)
    assert due("2026-12-16 08").returncode == 1                       # not switched to GitHub
    (tmp_path / "state/LIVE").touch()
    assert due("2026-12-16 08").returncode == 0
    (tmp_path / "state/LAST_WINDOW").write_text(due("2026-12-16 09", "window").stdout)
    assert due("2026-12-16 08").returncode == due("2026-12-16 09").returncode == 1
    assert due("2026-12-16 10").returncode == due("2026-12-17 08").returncode == 0
    assert due("2026-12-17 00").returncode == due("2026-12-17 07").returncode == 1   # overnight
    assert due("2026-12-16 09", "workflow_dispatch").returncode == 0  # button always works


def test_mac_starts_a_run_github_missed_but_only_once(github, monkeypatch):
    from agents.application import remote
    bare, seed = github
    _git(seed, "push", "-q", str(bare), "HEAD:main")
    monkeypatch.setattr(remote, "_nudged", 0.0)
    at = lambda h, m: datetime(2026, 12, 16, h, m)  # noqa: E731
    assert not remote.nudge(at(14, 20))                  # GitHub still has time
    assert not remote.nudge(at(7, 50))                   # overnight
    assert remote.nudge(at(14, 40)) and not remote.nudge(at(14, 45))
    _git(bare, "rev-parse", "--verify", "run-now")
    monkeypatch.setattr(remote, "_nudged", 0.0)
    (remote.DIR / "LAST_WINDOW").write_text("2026-12-16/7\n")
    assert not remote.missed_window(at(15, 30)) and remote.missed_window(at(16, 40))


def test_late_run_keeps_its_windows_topic(monkeypatch):
    from agents.application.strategy import current_topic
    monkeypatch.setenv("PAPER_TOPIC_TS", "1797426000")
    assert current_topic() == current_topic(1797426000)
