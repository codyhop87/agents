from agents.application.executor import Executor as Agent
from agents.polymarket.gamma import GammaMarketClient as Gamma
from agents.polymarket.polymarket import Polymarket
from agents.application.portfolio import (
    apply_exit_rules,
    gamma_market_for_token,
    settle_resolved,
)
from guardrails import Refused, run_bounded

import ast
import os
import shutil
import time

DEFAULT_TOPICS = ["politics", "geopolitics", "economy and finance", "crypto",
                  "technology and AI", "sports", "science", "culture and entertainment"]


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
                self._log("skipped", reason="no candidate market is unheld and tradeable",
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
            ctx.update(llm_price=decision.price, size_fraction=decision.size_fraction,
                       side=decision.side, outcome=decision.outcome)

            if decision.side != "BUY":
                # Paper broker holds no inventory to sell; a decision, not an error.
                self._log("skipped", reason="SELL not supported by paper broker", **ctx)
                print("6. SKIPPED: SELL not supported by paper broker")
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

    def _first_unheld(self, markets):
        """Highest-ranked market with no open paper position in any outcome and
        every outcome priced inside the guard's 0.01-0.99 range (the guard
        refuses anything outside it, so don't spend an LLM call on it)."""
        broker = self.polymarket.guard.broker
        held_tokens, held_markets = set(broker.positions), broker.held_markets()
        for m in markets:
            meta = m[0].dict()["metadata"]
            tokens = {str(t) for t in ast.literal_eval(meta["clob_token_ids"])}
            if str(meta.get("id")) in held_markets or tokens & held_tokens:
                continue
            try:
                prices = [float(p) for p in ast.literal_eval(meta["outcome_prices"])]
            except (ValueError, SyntaxError, TypeError):
                continue
            if not prices or not all(0.01 <= p <= 0.99 for p in prices):
                continue
            return m
        return None

    def maintain_positions(self) -> list:
        """Settle resolved markets, then apply exit rules (take-profit,
        stop-loss, per-market cap trim). Returns settlement + sell records."""
        guard = self.polymarket.guard
        return (settle_resolved(guard, self.market_lookup)
                + apply_exit_rules(guard, self.market_lookup))

    def incentive_farm(self):
        pass


if __name__ == "__main__":
    t = Trader()
    t.one_best_trade()
