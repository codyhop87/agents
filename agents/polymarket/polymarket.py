# core polymarket api
# https://github.com/Polymarket/py-clob-client/tree/main/examples

import json
import os
from datetime import datetime, timedelta, timezone

import httpx
from dotenv import load_dotenv
from eth_account import Account
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import OrderBookSummary

from agents.polymarket.book import best_price
from agents.utils.objects import SimpleMarket, SimpleEvent
from agents.utils.trading import MIN_HOURS_TO_RESOLVE, fee_per_share, max_days_to_resolve, skip_sports, token_id_for_outcome
from guardrails import DecisionLog, Guard, Limits, PaperBroker

load_dotenv()

SPORTS_TAGS = [1, 64]   # Polymarket's tag ids for sports and esports


class Polymarket:
    """Read-only market data client. Orders are paper-only, via Guard.

    No private key is needed. If POLYGON_WALLET_PRIVATE_KEY happens to be set it
    is used only for read-only wallet queries (address, USDC balance); nothing
    in this class posts an order to the exchange.
    """

    # Orders only ever reach PaperBroker. If a live broker is ever added this
    # must be False for it, which re-enables skipping region-restricted events.
    paper_only = True

    def __init__(self, guard: Guard | None = None, quote=best_price) -> None:
        self.gamma_url = "https://gamma-api.polymarket.com"
        self.gamma_markets_endpoint = self.gamma_url + "/markets"
        self.gamma_events_endpoint = self.gamma_url + "/events"

        self.clob_url = "https://clob.polymarket.com"
        self.clob_auth_endpoint = self.clob_url + "/auth/api-key"

        self.chain_id = 137  # POLYGON
        self.private_key = os.getenv("POLYGON_WALLET_PRIVATE_KEY") or None
        self.polygon_rpc = "https://polygon-rpc.com"
        self.usdc_address = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"

        # Public (Level 0) CLOB client: prices, order books, markets. No key,
        # no API credentials, so it cannot place or cancel orders.
        self.client = ClobClient(self.clob_url, chain_id=self.chain_id)

        # Executable price source: quote(token_id, "BUY"|"SELL") -> float.
        self.quote = quote

        # Every order goes through risk limits into a paper broker.
        self.guard = guard or Guard(
            PaperBroker(log_path=os.getenv("PAPER_TRADES_LOG") or "paper_trades.jsonl"),
            Limits.from_env(),
            decision_log=DecisionLog(os.getenv("DECISIONS_LOG") or "decisions.jsonl"),
        )

    @property
    def read_only(self) -> bool:
        return not self.private_key

    def _require_key(self, what: str) -> None:
        if self.read_only:
            raise RuntimeError(
                f"{what} needs POLYGON_WALLET_PRIVATE_KEY; client is read-only"
            )

    def get_all_markets(self) -> "list[SimpleMarket]":
        markets = []
        res = httpx.get(self.gamma_markets_endpoint)
        if res.status_code == 200:
            for market in res.json():
                try:
                    market_data = self.map_api_to_market(market)
                    markets.append(SimpleMarket(**market_data))
                except Exception as e:
                    print(e)
                    pass
        return markets

    def filter_markets_for_trading(self, markets: "list[SimpleMarket]"):
        tradeable_markets = []
        for market in markets:
            if market.active:
                tradeable_markets.append(market)
        return tradeable_markets

    def get_market(self, token_id: str) -> SimpleMarket:
        params = {"clob_token_ids": token_id}
        res = httpx.get(self.gamma_markets_endpoint, params=params)
        if res.status_code == 200:
            data = res.json()
            market = data[0]
            return self.map_api_to_market(market, token_id)

    def map_api_to_market(self, market, token_id: str = "") -> SimpleMarket:
        market = {
            "id": int(market["id"]),
            "question": market["question"],
            "end": market["endDate"],
            "description": market["description"],
            "active": market["active"],
            # "deployed": market["deployed"],
            "funded": market["funded"],
            "rewardsMinSize": float(market["rewardsMinSize"]),
            "rewardsMaxSpread": float(market["rewardsMaxSpread"]),
            # "volume": float(market["volume"]),
            "spread": float(market["spread"]),
            "outcomes": str(market["outcomes"]),
            "outcome_prices": str(market["outcomePrices"]),
            "clob_token_ids": str(market["clobTokenIds"]),
            "liquidity": float(market.get("liquidityNum") or market.get("liquidity") or 0),
            "event_title": str(((market.get("events") or [{}])[0]).get("title") or ""),
            "game_start": str(market.get("gameStartTime") or ""),
            "fees": json.dumps({k: market.get(k) for k in ("feesEnabled", "feeSchedule")}),
        }
        if token_id:
            market["clob_token_ids"] = token_id
        return market

    def get_all_events(self) -> "list[SimpleEvent]":
        events = []
        # Open events, most traded first. Gamma pages at 100; without filters
        # it returns the oldest (long-closed) events.
        wanted = int(os.getenv("EVENTS_TO_FETCH") or 300)
        window = {}
        days = max_days_to_resolve()
        if days is not None:  # only events that end soon (markets are rechecked later)
            now = datetime.now(timezone.utc)
            fmt = "%Y-%m-%dT%H:%M:%SZ"
            window = {"end_date_min": (now + timedelta(hours=MIN_HOURS_TO_RESOLVE)).strftime(fmt),
                      "end_date_max": (now + timedelta(days=days)).strftime(fmt)}
        if skip_sports():
            window["exclude_tag_id"] = SPORTS_TAGS
        for offset in range(0, wanted, 100):
            params = {"active": "true", "closed": "false", "archived": "false",
                      "order": "volume24hr", "ascending": "false",
                      "limit": min(100, wanted - offset), "offset": offset, **window}
            res = httpx.get(self.gamma_events_endpoint, params=params, timeout=60)
            if res.status_code != 200:
                break
            page = res.json()
            for event in page:
                try:
                    event_data = self.map_api_to_event(event)
                    events.append(SimpleEvent(**event_data))
                except Exception as e:
                    print(e)
            if len(page) < params["limit"]:
                break
        return events

    def map_api_to_event(self, event) -> SimpleEvent:
        description = event["description"] if "description" in event.keys() else ""
        return {
            "id": int(event["id"]),
            "ticker": event["ticker"],
            "slug": event["slug"],
            "title": event["title"],
            "description": description,
            "active": event["active"],
            "closed": event["closed"],
            "archived": event["archived"],
            "new": event["new"],
            "featured": event["featured"],
            "restricted": event["restricted"],
            "end": event["endDate"],
            "markets": ",".join([x["id"] for x in event["markets"]]),
        }

    def filter_events_for_trading(
        self, events: "list[SimpleEvent]"
    ) -> "list[SimpleEvent]":
        tradeable_events = []
        for event in events:
            if (
                event.active
                # Restricted (region-limited) events are fine to simulate, never to trade.
                and (self.paper_only or not event.restricted)
                and not event.archived
                and not event.closed
            ):
                tradeable_events.append(event)
        return tradeable_events

    def get_all_tradeable_events(self) -> "list[SimpleEvent]":
        all_events = self.get_all_events()
        return self.filter_events_for_trading(all_events)

    def get_sampling_simplified_markets(self) -> "list[SimpleEvent]":
        markets = []
        raw_sampling_simplified_markets = self.client.get_sampling_simplified_markets()
        for raw_market in raw_sampling_simplified_markets["data"]:
            token_one_id = raw_market["tokens"][0]["token_id"]
            market = self.get_market(token_one_id)
            markets.append(market)
        return markets

    def get_orderbook(self, token_id: str) -> OrderBookSummary:
        return self.client.get_order_book(token_id)

    def get_orderbook_price(self, token_id: str, side: str = "BUY") -> float:
        return float(self.client.get_price(token_id, side)["price"])

    def get_address_for_private_key(self):
        self._require_key("wallet address")
        return Account.from_key(str(self.private_key)).address

    def execute_order(
        self, price, size, side, token_id, context: dict | None = None
    ) -> dict:
        """Limit-style order, paper only: buys `size` shares at `price` via Guard."""
        if str(side).upper() != "BUY":
            raise ValueError("paper broker only supports BUY orders")
        return self.guard.place(
            token_id, float(price) * float(size), float(price), context=context
        )

    def execute_market_order(
        self, market, amount: float, outcome: str, context: dict | None = None
    ) -> dict:
        """Paper-buy `amount` USD of the chosen outcome, via Guard.

        `market` is the (Document, score) pair returned by Executor.filter_markets.
        """
        metadata = market[0].dict()["metadata"]
        token_id = token_id_for_outcome(metadata, outcome)
        price, fee = self.buy_price(metadata, outcome, amount)
        ctx = {"market_id": metadata.get("id"), "question": metadata.get("question"),
               "outcome": outcome, **(context or {})}
        return self.guard.place(token_id, float(amount), price, context=ctx,
                                market_id=metadata.get("id"),
                                event_id=metadata.get("event_id"), fee=fee)

    def buy_price(self, metadata: dict, outcome: str, amount: float) -> "tuple[float, float]":
        """What a share really costs when buying `amount` USD: (average ask, fee)."""
        usd = min(float(amount), self.guard.limits.max_trade_usd)
        price = self.quote(token_id_for_outcome(metadata, outcome), "BUY", usd)
        return price, fee_per_share(json.loads(metadata.get("fees") or "{}"), price)

    def get_usdc_balance(self, post=httpx.post) -> float:
        """Wallet USDC balance via a read-only eth_call of balanceOf(address)."""
        address = self.get_address_for_private_key()
        data = "0x70a08231" + address.lower().removeprefix("0x").rjust(64, "0")
        res = post(self.polygon_rpc, timeout=10, json={
            "jsonrpc": "2.0", "id": 1, "method": "eth_call",
            "params": [{"to": self.usdc_address, "data": data}, "latest"]})
        res.raise_for_status()
        body = res.json()
        if "error" in body:
            raise RuntimeError(f"USDC balance query failed: {body['error']}")
        return int(body["result"], 16) / 1e6  # USDC has 6 decimals
