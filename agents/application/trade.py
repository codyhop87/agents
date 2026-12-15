from agents.application.executor import Executor as Agent
from agents.polymarket.gamma import GammaMarketClient as Gamma
from agents.polymarket.polymarket import Polymarket
from agents.application.portfolio import (
    apply_exit_rules,
    gamma_market_for_token,
    settle_resolved,
    tag_positions,
)
from agents.utils.trading import (max_days_to_resolve, opposite_buy, resolves_in_window,
                                  skip_cooldown_hours)
from guardrails import Refused, run_bounded

import ast
import os
import shutil
import time

DEFAULT_TOPICS = ["politics", "geopolitics", "economy and finance", "crypto",
                  "technology and AI", "sports", "science", "culture and entertainment"]


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    val = float(raw)  # a typo raises: fail closed
    if val <= 0:
        raise ValueError(f"{name} must be positive, got {raw}")
    return val


def strategy_settings() -> dict:
    """Trade-selection rules (not risk limits; those live in guardrails.Limits).

    min_entry_price: only consider markets whose outcomes are all priced in
        [min, 1-min]. Long shots below ~5% were where the LLM kept claiming
        10x the market's odds.
    max_edge_ratio / max_edge_abs: skip a trade when the LLM's probability is
        more than ratio x the market price, or more than abs away from it. Real
        mispricings that large are rare; an LLM that confident usually isn't.
    min_edge: buy only if the LLM's probability beats the market price by at
        least this much (covers the spread); otherwise there's nothing to gain.
    """
    return {"min_entry_price": _env_float("MIN_ENTRY_PRICE", 0.05),
            "min_edge": _env_float("MIN_EDGE", 0.02),
            "max_edge_ratio": _env_float("MAX_EDGE_RATIO", 3.0),
            "max_edge_abs": _env_float("MAX_EDGE_ABS", 0.25)}


def no_edge(llm_prob: float, market_price: float, s: dict) -> str | None:
    if llm_prob < market_price + s["min_edge"]:
        return (f"no edge: LLM estimate {llm_prob:.3f} is not at least "
                f"{s['min_edge']:g} above the market price {market_price:.3f}")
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


def current_topic(now: float | None = None) -> str:
    """Topic for this run. Changes every 2 hours (the schedule's cadence), so
    successive runs search different parts of the market. PAPER_TOPICS in .env
    (comma-separated) overrides the list."""
    topics = [t.strip() for t in (os.getenv("PAPER_TOPICS") or "").split(",") if t.strip()]
    topics = topics or DEFAULT_TOPICS
    slot = int((time.time() if now is None else now) // 7200)
    return topics[slot % len(topics)]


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
            self.maintain_positions()
        except Exception as e:
            self._log("error", stage="maintain", error=f"{type(e).__name__}: {e}")
            print(f"Not trading: could not settle positions: {e}")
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
            filtered_markets = self.agent.filter_markets(markets, topic)
            print(f"4. FILTERED {len(filtered_markets)} MARKETS")
            if not filtered_markets:
                raise ValueError("no markets left after filtering")

            market = self._first_unheld(filtered_markets)
            if market is None:
                # Not an error: retrying would pick the same markets again.
                self._log("skipped", reason="no candidate is unheld, new, resolving soon and fairly priced",
                          topic=topic, candidates=[m[0].dict()["metadata"].get("id")
                                      for m in filtered_markets])
                print("5. SKIPPED: no unheld, tradeable candidate market")
                return None
            metadata = market[0].dict()["metadata"]
            ctx.update(market_id=metadata.get("id"), question=metadata.get("question"))

            stage = "llm"
            best_trade = self.agent.source_best_trade(market)
            ctx["llm_output"] = best_trade
            print(f"5. CALCULATED TRADE {best_trade}")

            stage = "parse"
            outcomes = ast.literal_eval(metadata["outcomes"])
            decision, amount = self.agent.format_trade_prompt_for_execution(
                best_trade, outcomes
            )
            if decision.side == "SELL":
                # "Sell Yes" (it's overpriced) is the same bet as "buy No"; the
                # paper broker only buys, so restate it that way.
                flipped = opposite_buy(decision, outcomes)
                if flipped is None:
                    ctx.update(llm_price=decision.price, side="SELL", outcome=decision.outcome)
                    self._log("skipped", reason="SELL on a market without exactly two outcomes", **ctx)
                    print("6. SKIPPED: SELL on a market without exactly two outcomes")
                    return None
                ctx["flipped_from"] = f"SELL {decision.outcome} at {decision.price:g}"
                decision = flipped
            ctx.update(llm_price=decision.price, size_fraction=decision.size_fraction,
                       side=decision.side, outcome=decision.outcome)

            prices = dict(zip([str(o).lower() for o in outcomes],
                              ast.literal_eval(metadata["outcome_prices"])))
            market_price = float(prices[decision.outcome.lower()])
            s = strategy_settings()
            why = no_edge(decision.price, market_price, s) or implausible_edge(decision.price, market_price, s)
            if why:
                self._log("skipped", reason=why, market_price=market_price, **ctx)
                print(f"6. SKIPPED: {why}")
                return None

            stage = "order"
            # Paper trade only: Guard clamps size and enforces limits, then logs.
            trade = self.polymarket.execute_market_order(
                market, amount, decision.outcome, context=ctx
            )
            print(f"6. PAPER TRADED {trade}")
            return trade
        except Refused:
            raise  # already logged by Guard; must not be retried
        except Exception as e:
            self._log("error", stage=stage, error=f"{type(e).__name__}: {e}", **ctx)
            print(f"Error at {stage}: {e}")
            raise

    def recently_passed(self) -> set[str]:
        """Market ids skipped or refused within the cooldown window."""
        hours = skip_cooldown_hours()
        if not hours or not self.decision_log:
            return set()
        return {str(r["market_id"]) for r in self.decision_log.recent(hours * 3600)
                if r.get("status") in ("skipped", "refused") and r.get("market_id") is not None}

    def _first_unheld(self, markets):
        """Highest-ranked candidate that is not already held (same market or same
        event), was not skipped or refused recently, resolves within the window,
        and whose outcomes are all priced within [min_entry, 1-min_entry], so no
        LLM call is spent on long shots, repeats, or markets the caps would block."""
        broker = self.polymarket.guard.broker
        held_tokens, held_markets = set(broker.positions), broker.held_markets()
        held_events = broker.held_events()
        passed = self.recently_passed()
        days = max_days_to_resolve()
        lo = strategy_settings()["min_entry_price"]
        for m in markets:
            meta = m[0].dict()["metadata"]
            tokens = {str(t) for t in ast.literal_eval(meta["clob_token_ids"])}
            if str(meta.get("id")) in held_markets or tokens & held_tokens:
                continue
            if meta.get("event_id") is not None and str(meta["event_id"]) in held_events:
                continue
            if str(meta.get("id")) in passed:
                continue
            if not resolves_in_window(meta.get("end"), days):
                continue
            try:
                prices = [float(p) for p in ast.literal_eval(meta["outcome_prices"])]
            except (ValueError, SyntaxError, TypeError):
                continue
            if not prices or not all(lo <= p <= 1 - lo for p in prices):
                continue
            return m
        return None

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
