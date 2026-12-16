from agents.application.executor import Executor as Agent
from agents.polymarket.gamma import GammaMarketClient as Gamma
from agents.polymarket.polymarket import Polymarket
from agents.application.strategy import (DEFAULT_TOPICS, current_topic, search_settings,  # noqa: F401
                                         strategy_settings)
from agents.application.portfolio import (
    apply_exit_rules,
    gamma_market_for_token,
    settle_resolved,
    tag_positions,
)
from agents.polymarket.book import NoLiquidity
from agents.utils.trading import (has_started, max_days_to_resolve, resolves_in_window,
                                  skip_cooldown_hours)
from guardrails import Refused, run_bounded

import ast
import shutil
from pathlib import Path


PER_EVENT = 3        # candidates taken from any one event


def no_edge(llm_prob: float, market_price: float, s: dict, what: str = "market price") -> str | None:
    if llm_prob < market_price + s["min_edge"]:
        return (f"no edge: LLM estimate {llm_prob:.3f} is not at least "
                f"{s['min_edge']:g} above the {what} {market_price:.3f}")
    return None


def implausible_edge(llm_prob: float, market_price: float, s: dict) -> str | None:
    if market_price <= 0:
        return "market price is zero"
    if llm_prob > market_price * s["max_edge_ratio"]:
        return (f"LLM estimate {llm_prob:.3f} is over {s['max_edge_ratio']:g}x "
                f"the market price {market_price:.3f}")
    if abs(llm_prob - market_price) > s["max_edge_abs"]:
        return (f"LLM estimate {llm_prob:.3f} is more than {s['max_edge_abs']:g} "
                f"from the market price {market_price:.3f}")
    return None


class Trader:
    def __init__(self, polymarket=None, agent=None, gamma=None,
                 market_lookup=gamma_market_for_token):
        self.polymarket = polymarket or Polymarket()
        self.gamma = gamma or Gamma()
        # Share one Polymarket (and therefore one Guard / PaperBroker) with the agent.
        self.agent = agent or Agent(polymarket=self.polymarket)
        self.market_lookup = market_lookup
        self.quote = getattr(self.polymarket, "quote", None)

    @property
    def decision_log(self):
        return self.polymarket.guard.decision_log

    def _log(self, status: str, **fields) -> None:
        if self.decision_log:
            self.decision_log.write(status, **fields)

    def pre_trade_logic(self) -> None:
        self.clear_local_dbs()

    def clear_local_dbs(self) -> None:
        try:
            shutil.rmtree("local_db_events")
        except:
            pass
        try:
            shutil.rmtree("local_db_markets")
        except:
            pass
        # Chroma caches DB handles per process; after deleting the directories
        # a retry would otherwise reuse a stale handle ("readonly database").
        try:
            from chromadb.api.client import SharedSystemClient
            SharedSystemClient.clear_system_cache()
        except Exception:
            pass

    def one_best_trade(self, attempts: int = 3, delay: float = 5.0):
        """

        one_best_trade is a strategy that evaluates all events, markets, and orderbooks

        leverages all available information sources accessible to the autonomous agent

        then places that trade with the paper broker, subject to Guard's risk limits.

        Transient failures are retried at most `attempts` times (no recursion);
        risk refusals are never retried. Every outcome lands in the decision log.

        """
        # Settle first so the daily-loss cap sees today's losses. If that
        # fails, don't trade on stale numbers (fail closed).
        try:
            run_bounded(self.maintain_positions, attempts, delay)
        except Exception as e:
            self._log("error", stage="maintain", error=str(e))
            print(f"Not trading: could not settle positions: {e}")
            return None
        if Path(self.polymarket.guard.limits.kill_switch_file).exists():
            self._log("skipped", reason="trading is halted")       # and no LLM spend
            return None
        try:
            return run_bounded(self._one_best_trade_attempt, attempts, delay)
        except Refused as e:
            print(f"Trade refused by guard: {e}")  # Guard already logged it
        except RuntimeError as e:
            self._log("gave_up", reason=str(e), attempts=attempts)
            print(f"Giving up: {e}")
        return None

    def _one_best_trade_attempt(self):
        stage = "start"
        topic = current_topic()
        ctx: dict = {"topic": topic}
        try:
            self.pre_trade_logic()

            stage = "events"
            events = self.polymarket.get_all_tradeable_events()
            print(f"1. FOUND {len(events)} EVENTS (topic: {topic})")

            filtered_events = self.agent.filter_events_with_rag(events, topic)
            print(f"2. FILTERED {len(filtered_events)} EVENTS")

            stage = "markets"
            markets = self.agent.map_filtered_events_to_markets(filtered_events)
            print()
            print(f"3. FOUND {len(markets)} MARKETS")

            print()
            candidates = self.tradeable(markets)       # before ranking, so the top 20 are all usable
            print(f"4. {len(candidates)} TRADEABLE MARKETS")
            if not candidates:
                # Not an error: retrying would find the same markets again.
                self._log("skipped", reason="no candidate is unheld, new, resolving soon and fairly priced",
                          topic=topic, candidates=[m.get("id") for m in markets][:50])
                return None
            filtered_markets = self.agent.filter_markets(candidates, topic)

            stage = "llm"
            rated, failed = [], []
            for market in self._shortlist(filtered_markets):
                meta = market[0].dict()["metadata"]
                seen = {**ctx, "market_id": meta.get("id"), "question": meta.get("question")}
                try:
                    rated.append(self._rate(market, seen))
                except Exception as e:
                    failed.append((e, seen))
            if not rated:
                ctx = failed[0][1]
                raise failed[0][0]
            for e, seen in failed:
                self._log("error", stage=stage, error=f"{type(e).__name__}: {e}", **seen)

            # Only the best one is bought. Every forecast is logged, so they can be scored.
            good = sorted((r for r in rated if not r["why"]), key=lambda r: -r["edge"])
            for r in rated:
                if r["why"]:
                    self._log("skipped", reason=r["why"], **r["ctx"])
            for r in good[1:]:
                self._log("skipped", reason="another market this run had a bigger edge",
                          try_again=True, **r["ctx"])
            print(f"5. RATED {len(rated)} MARKETS, {len(good)} WORTH BUYING")
            if not good:
                return None

            stage, best = "order", good[0]
            ctx = best["ctx"]
            # Paper trade only: Guard clamps size and enforces limits, then logs.
            trade = self.polymarket.execute_market_order(
                best["market"], self._stake(), ctx["outcome"], context=ctx)
            print(f"6. PAPER TRADED {trade}")
            return trade
        except Refused:
            raise  # already logged by Guard; must not be retried
        except Exception as e:
            self._log("error", stage=stage, error=f"{type(e).__name__}: {e}", **ctx)
            print(f"Error at {stage}: {e}")
            raise

    def _stake(self) -> float:
        """A flat 10% of cash (Guard caps it). Not sized by edge: the LLM's edges are
        unproven, and betting more on the biggest ones would bet most on its worst errors."""
        return 0.1 * self.polymarket.guard.broker.cash

    def _rate(self, market, ctx: dict) -> dict:
        """Forecast one market, then see whether either side is worth its real cost."""
        meta = market[0].dict()["metadata"]
        outcomes = ast.literal_eval(meta["outcomes"])
        prices = [float(p) for p in ast.literal_eval(meta["outcome_prices"])]
        first, reply = self.agent.forecast(market)
        i = 0 if first >= prices[0] else 1                # the side the LLM thinks is too cheap
        prob, price = (first, 1 - first)[i], prices[i]
        ctx = {**ctx, "llm_output": reply, "llm_price": round(prob, 6), "market_price": price,
               "outcome": outcomes[i], "side": "BUY"}
        s, cost = strategy_settings(), price
        why = no_edge(prob, price, s) or implausible_edge(prob, price, s)
        if not why:
            try:
                ask, fee = self.polymarket.buy_price(meta, outcomes[i], self._stake())
                cost = ask + fee
                ctx["cost_per_share"] = round(cost, 6)
                why = no_edge(prob, cost, s, "cost with fee")
            except NoLiquidity:
                why = "not enough sellers in the order book"
        return {"market": market, "ctx": ctx, "why": why, "edge": prob - cost}

    def recently_passed(self) -> set[str]:
        """Market ids skipped or refused within the cooldown window."""
        hours = skip_cooldown_hours()
        if not hours or not self.decision_log:
            return set()
        return {str(r["market_id"]) for r in self.decision_log.recent(hours * 3600)
                if r.get("status") in ("skipped", "refused") and r.get("market_id") is not None
                and not r.get("try_again")}

    def _shortlist(self, markets) -> list:
        """The highest-ranked candidates, one per event, up to forecasts_per_run."""
        out, events = [], set()
        for m in markets:
            meta = m[0].dict()["metadata"]
            event = meta.get("event_id") or f"market {meta.get('id')}"
            if event not in events:
                events.add(event)
                out.append(m)
        return out[:search_settings()["forecasts_per_run"]]

    def tradeable(self, markets: list[dict]) -> list[dict]:
        """Markets worth asking the LLM about: not already held (same market or event),
        not passed on recently, two outcomes, resolving within the window, tightly quoted, not
        a match already being played, and priced within [min_entry, 1-min_entry]."""
        broker = self.polymarket.guard.broker
        held_tokens, held_markets = set(broker.positions), broker.held_markets()
        held_events = broker.held_events()
        passed = self.recently_passed()
        days = max_days_to_resolve()
        s = strategy_settings()
        lo, out = s["min_entry_price"], []
        for meta in markets:
            try:
                tokens = {str(t) for t in ast.literal_eval(meta["clob_token_ids"])}
                prices = [float(p) for p in ast.literal_eval(meta["outcome_prices"])]
            except (ValueError, SyntaxError, TypeError):
                continue
            if (str(meta.get("id")) not in held_markets | passed
                    and not tokens & held_tokens
                    and (meta.get("event_id") is None or str(meta["event_id"]) not in held_events)
                    and resolves_in_window(meta.get("end"), days)
                    and float(meta.get("spread") or 0) <= s["max_spread"]
                    and not has_started(meta.get("game_start"))
                    and len(prices) == 2 and all(lo <= p <= 1 - lo for p in prices)):
                out.append(meta)
        # A big event can have hundreds of markets; keep its most traded few
        out.sort(key=lambda m: -(m.get("liquidity") or 0))
        kept, per_event = [], {}
        for m in out:
            n = per_event[m.get("event_id")] = per_event.get(m.get("event_id"), 0) + 1
            if n <= PER_EVENT or m.get("event_id") is None:
                kept.append(m)
        return kept

    def maintain_positions(self) -> list:
        """Settle resolved markets, then apply exit rules (take-profit,
        stop-loss, per-market cap trim). Returns settlement + sell records."""
        guard = self.polymarket.guard
        cache: dict = {}

        def lookup(token):  # one Gamma request per token per run
            if token not in cache:
                cache[token] = self.market_lookup(token)
            return cache[token]

        tag_positions(guard, lookup)
        return (settle_resolved(guard, lookup)
                + apply_exit_rules(guard, lookup, self.quote))

    def incentive_farm(self):
        pass


if __name__ == "__main__":
    t = Trader()
    t.one_best_trade()
