import json, os, tempfile, pytest
from guardrails import Guard, PaperBroker, Limits, Refused, run_bounded


def make(**kw):
    d = tempfile.mkdtemp()
    os.chdir(d)
    return Guard(PaperBroker(log_path=os.path.join(d, "t.jsonl")), Limits(**kw))


def test_clamps_llm_size():
    g = make()
    assert g.place("t", 1000, 0.5)["usd"] == 5.0   # LLM asked for $1000


def test_exposure_cap():
    g = make(max_trade_usd=10, max_open_exposure_usd=20)
    g.place("a", 10, 0.5); g.place("b", 10, 0.5)
    with pytest.raises(Refused):
        g.place("c", 10, 0.5)


def test_trade_cap_and_price_range():
    g = make(max_trades_per_day=1)
    g.place("a", 1, 0.5)
    with pytest.raises(Refused):
        g.place("a", 1, 0.5)
    with pytest.raises(Refused):
        make().place("a", 1, 1.0)


def test_kill_switch():
    g = make()
    open("KILL", "w").close()
    with pytest.raises(Refused):
        g.place("a", 1, 0.5)


def test_bounded_retry_stops():
    calls = []
    def boom():
        calls.append(1); raise ValueError("x")
    with pytest.raises(RuntimeError):
        run_bounded(boom, attempts=3, delay=0)
    assert len(calls) == 3


# --- state survives restarts -----------------------------------------------

def test_restart_restores_cash_positions_and_daily_count():
    g = make(max_trades_per_day=2, max_trade_usd=10, max_market_exposure_usd=100)
    path = g.broker.log_path
    g.place("a", 10, 0.5)
    g.place("a", 4, 0.5)

    b2 = PaperBroker(log_path=path)                    # simulated new process
    assert b2.cash == 86.0
    assert b2.positions == {"a": (28.0, 14.0)}
    g2 = Guard(b2, Limits(max_trades_per_day=2, max_trade_usd=10,
                          max_market_exposure_usd=100))
    assert g2.trades_today == 2
    with pytest.raises(Refused, match="daily trade cap"):
        g2.place("b", 1, 0.5)


def test_restart_counts_exposure_from_previous_runs():
    g = make(max_trade_usd=10, max_open_exposure_usd=15)
    g.place("a", 10, 0.5)
    g2 = Guard(PaperBroker(log_path=g.broker.log_path),
               Limits(max_trade_usd=10, max_open_exposure_usd=15))
    with pytest.raises(Refused, match="exposure"):
        g2.place("b", 10, 0.5)


def test_old_fills_do_not_count_toward_today():
    g = make(max_trades_per_day=1)
    rec = {"ts": 0, "side": "BUY", "token": "a", "usd": 1.0, "price": 0.5, "shares": 2.0}
    with open(g.broker.log_path, "w") as f:
        f.write(json.dumps(rec) + "\n")                # a fill from 1970
    g2 = Guard(PaperBroker(log_path=g.broker.log_path), Limits(max_trades_per_day=1))
    assert g2.trades_today == 0 and g2.broker.cash == 99.0
    g2.place("a", 1, 0.5)


def test_corrupt_trade_log_fails_closed():
    g = make()
    with open(g.broker.log_path, "w") as f:
        f.write('{"ts": 1, "side": "BU\n')               # truncated write
    with pytest.raises(ValueError, match="corrupt"):
        PaperBroker(log_path=g.broker.log_path)


# --- settlement / P&L ------------------------------------------------------

def test_settle_win_pays_one_dollar_per_share():
    g = make()
    g.place("a", 5, 0.5)                               # 10 shares for $5
    rec = g.broker.settle("a", 1.0)
    assert rec["pnl"] == 5.0 and g.broker.cash == 105.0
    assert g.broker.positions == {} and g.broker.exposure() == 0


def test_settled_loss_trips_daily_loss_cap():
    g = make(max_daily_loss_usd=4)
    g.place("a", 5, 0.5)
    g.broker.settle("a", 0.0)                          # lose the $5
    assert g.realized_loss_today == 5.0
    with pytest.raises(Refused, match="daily loss cap"):
        g.place("b", 1, 0.5)


def test_settlement_survives_restart():
    g = make(max_daily_loss_usd=4)
    g.place("a", 5, 0.5)
    g.broker.settle("a", 0.0)
    b2 = PaperBroker(log_path=g.broker.log_path)
    assert b2.cash == 95.0 and b2.positions == {} and b2.realized_pnl() == -5.0
    with pytest.raises(Refused, match="daily loss cap"):
        Guard(b2, Limits(max_daily_loss_usd=4)).place("b", 1, 0.5)


def test_snapshot_marks_to_market():
    g = make()
    g.place("a", 5, 0.5)
    snap = g.broker.snapshot({"a": 0.6})
    assert snap["market_value"] == pytest.approx(6.0)
    assert snap["unrealized_pnl"] == pytest.approx(1.0)
    assert snap["equity"] == pytest.approx(101.0)
    assert g.broker.snapshot({})["equity"] is None     # unpriced: don't guess


# --- per-market exposure ----------------------------------------------------

def test_per_market_cap_counts_all_outcomes():
    g = make(max_trade_usd=5, max_market_exposure_usd=10)
    g.place("yes", 5, 0.5, market_id=1)
    g.place("no", 5, 0.5, market_id=1)                  # other outcome, same market
    with pytest.raises(Refused, match="per-market"):
        g.place("yes", 1, 0.5, market_id=1)
    g.place("other", 5, 0.5, market_id=2)               # different market is fine


def test_per_market_cap_survives_restart_and_legacy_fills():
    g = make(max_market_exposure_usd=10)
    g.place("legacy", 5, 0.5)                            # old-style fill, no market id
    g.place("yes", 5, 0.5, market_id=7)
    g.place("yes", 5, 0.5, market_id=7)                  # market 7 now at its $10 cap
    b2 = PaperBroker(log_path=g.broker.log_path)
    assert b2.held_markets() == {"7"}
    g2 = Guard(b2, Limits(max_market_exposure_usd=10))
    with pytest.raises(Refused, match="per-market"):
        g2.place("no", 1, 0.5, market_id=7)
    g2.place("legacy", 5, 0.5, market_id=8)              # token match: $5 + $5 ok
    with pytest.raises(Refused, match="per-market"):
        g2.place("legacy", 1, 0.5, market_id=8)


# --- selling ----------------------------------------------------------------

def test_partial_sell_uses_average_cost():
    g = make()
    g.place("a", 5, 0.5)                               # 10 sh, $5 cost
    rec = g.sell("a", 4, 0.75)
    assert rec["proceeds"] == 3.0 and rec["cost"] == 2.0 and rec["pnl"] == 1.0
    assert g.broker.positions["a"] == (6.0, 3.0)
    assert g.broker.cash == 98.0 and g.broker.realized_pnl() == 1.0


def test_sell_more_than_held_closes_position_and_frees_exposure():
    g = make(max_open_exposure_usd=5)
    g.place("a", 5, 0.5)
    g.sell("a", 999, 0.5)
    assert g.broker.positions == {} and g.broker.exposure() == 0
    g.place("b", 5, 0.5)                               # room again


def test_sell_does_not_use_daily_trade_cap_but_kill_switch_stops_it():
    g = make(max_trades_per_day=1)
    g.place("a", 5, 0.5)
    g.sell("a", 2, 0.5)                                # allowed after cap is used
    open("KILL", "w").close()
    with pytest.raises(Refused, match="kill"):
        g.sell("a", 2, 0.5)


def test_sell_refusals():
    g = make()
    with pytest.raises(Refused, match="no position"):
        g.sell("a", 1, 0.5)
    g.place("a", 5, 0.5)
    with pytest.raises(Refused, match="price"):
        g.sell("a", 1, 0.995)


def test_sell_loss_counts_toward_daily_loss_cap_and_survives_restart():
    g = make(max_daily_loss_usd=2)
    g.place("a", 5, 0.5)
    g.sell("a", 10, 0.2)                               # -$3
    b2 = PaperBroker(log_path=g.broker.log_path)
    assert b2.cash == pytest.approx(97.0) and b2.positions == {}
    with pytest.raises(Refused, match="daily loss"):
        Guard(b2, Limits(max_daily_loss_usd=2)).place("b", 1, 0.5)


# --- limits from environment ---------------------------------------------------

def test_limits_from_env_overrides_and_defaults():
    L = Limits.from_env({"MAX_TRADES_PER_DAY": "20", "MAX_OPEN_EXPOSURE_USD": "60",
                         "MAX_TRADE_USD": "", "STOP_LOSS_PCT": "off"})
    assert L.max_trades_per_day == 20 and L.max_open_exposure_usd == 60.0
    assert L.max_trade_usd == Limits().max_trade_usd     # empty -> default
    assert L.stop_loss_pct is None and L.take_profit_price == 0.95


@pytest.mark.parametrize("env", [
    {"MAX_TRADES_PER_DAY": "twenty"},
    {"MAX_TRADES_PER_DAY": "2.5"},
    {"MAX_OPEN_EXPOSURE_USD": "-5"},
    {"MAX_TRADE_USD": "0"},
    {"TAKE_PROFIT_PRICE": "1.5"},
    {"MAX_TRADE_USD": "off"},            # only exit rules can be turned off
])
def test_limits_from_env_rejects_bad_values(env):
    with pytest.raises(ValueError):
        Limits.from_env(env)


# --- per-event cap & cross-process consistency ------------------------------------

def test_per_event_cap_spans_markets_in_one_event():
    g = make(max_trade_usd=5, max_market_exposure_usd=10, max_event_exposure_usd=10)
    g.place("ipo_march", 5, 0.5, market_id=1, event_id="E")
    g.place("ipo_june", 5, 0.5, market_id=2, event_id="E")      # other market, same event
    with pytest.raises(Refused, match="per-event"):
        g.place("ipo_dec", 1, 0.5, market_id=3, event_id="E")
    g.place("other", 5, 0.5, market_id=4, event_id="F")


def test_legacy_positions_tagged_with_event_count_toward_cap():
    g = make(max_event_exposure_usd=8)
    g.place("old", 5, 0.5)                                       # no ids recorded
    g.broker.tag("old", market_id=1, event_id="E")               # learned from Gamma
    with pytest.raises(Refused, match="per-event"):
        g.place("new", 5, 0.5, market_id=2, event_id="E")
    assert g.broker.events["old"] == "E"                         # tag survived reload


def test_two_processes_see_each_others_trades():
    trader = make(max_trades_per_day=2)
    dashboard = Guard(PaperBroker(log_path=trader.broker.log_path), Limits(max_trades_per_day=2))
    trader.place("a", 5, 0.5)
    dashboard.sell("a", 10, 0.5)                                 # sees the buy, sells it
    trader.place("b", 5, 0.5)                                    # sees the sell
    assert trader.broker.positions.keys() == {"b"}
    assert trader.broker.cash == pytest.approx(95.0)
    with pytest.raises(Refused, match="daily trade cap"):        # 2 buys across both
        dashboard.place("c", 1, 0.5)


def test_event_ids_survive_restart():
    g = make()
    g.place("a", 5, 0.5, market_id=1, event_id="E")
    assert PaperBroker(log_path=g.broker.log_path).held_events() == {"E"}
