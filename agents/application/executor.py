import os
import json
import ast
from typing import List, Dict, Any

import math

from dotenv import load_dotenv
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from agents.polymarket.gamma import GammaMarketClient as Gamma
from agents.connectors.chroma import PolymarketRAG as Chroma
from agents.utils.objects import SimpleEvent, SimpleMarket
from agents.application.prompts import Prompter
from agents.polymarket.polymarket import Polymarket
from agents.connectors.headlines import headlines
from agents.utils.trading import parse_forecast

def retain_keys(data, keys_to_retain):
    if isinstance(data, dict):
        return {
            key: retain_keys(value, keys_to_retain)
            for key, value in data.items()
            if key in keys_to_retain
        }
    elif isinstance(data, list):
        return [retain_keys(item, keys_to_retain) for item in data]
    else:
        return data

class Executor:
    def __init__(self, default_model: str | None = None, polymarket: Polymarket | None = None) -> None:
        load_dotenv()
        # gpt-3.5-turbo-16k is retired; override with OPENAI_MODEL in .env.
        default_model = default_model or (os.getenv("OPENAI_MODEL") or "gpt-4o-mini")
        max_token_model = {'gpt-3.5-turbo-16k':15000, 'gpt-4-1106-preview':95000}
        self.token_limit = max_token_model.get(default_model, 95000)
        self.prompter = Prompter()
        self.openai_api_key = os.getenv("OPENAI_API_KEY")
        self.llm = ChatOpenAI(
            model=default_model, #gpt-3.5-turbo"
            # newer reasoning models reject any temperature but 1
            temperature=0 if default_model.startswith(("gpt-3", "gpt-4")) else 1,
        )
        self.gamma = Gamma()
        self.chroma = Chroma()
        self.polymarket = polymarket or Polymarket()

    def get_llm_response(self, user_input: str) -> str:
        system_message = SystemMessage(content=str(self.prompter.market_analyst()))
        human_message = HumanMessage(content=user_input)
        messages = [system_message, human_message]
        result = self.llm.invoke(messages)
        return result.content

    def get_superforecast(
        self, event_title: str, market_question: str, outcome: str
    ) -> str:
        messages = self.prompter.superforecaster(
            description=event_title, question=market_question, outcome=outcome
        )
        result = self.llm.invoke(messages)
        return result.content


    def estimate_tokens(self, text: str) -> int:
        # This is a rough estimate. For more accurate results, consider using a tokenizer.
        return len(text) // 4  # Assuming average of 4 characters per token

    def process_data_chunk(self, data1: List[Dict[Any, Any]], data2: List[Dict[Any, Any]], user_input: str) -> str:
        system_message = SystemMessage(
            content=str(self.prompter.prompts_polymarket(data1=data1, data2=data2))
        )
        human_message = HumanMessage(content=user_input)
        messages = [system_message, human_message]
        result = self.llm.invoke(messages)
        return result.content


    def divide_list(self, original_list, i):
        # Calculate the size of each sublist
        sublist_size = math.ceil(len(original_list) / i)
        
        # Use list comprehension to create sublists
        return [original_list[j:j+sublist_size] for j in range(0, len(original_list), sublist_size)]
    
    def get_polymarket_llm(self, user_input: str) -> str:
        data1 = self.gamma.get_current_events()
        data2 = self.gamma.get_current_markets()
        
        combined_data = str(self.prompter.prompts_polymarket(data1=data1, data2=data2))
        
        # Estimate total tokens
        total_tokens = self.estimate_tokens(combined_data)
        
        # Set a token limit (adjust as needed, leaving room for system and user messages)
        token_limit = self.token_limit
        if total_tokens <= token_limit:
            # If within limit, process normally
            return self.process_data_chunk(data1, data2, user_input)
        else:
            # If exceeding limit, process in chunks
            chunk_size = len(combined_data) // ((total_tokens // token_limit) + 1)
            print(f'total tokens {total_tokens} exceeding llm capacity, now will split and answer')
            group_size = (total_tokens // token_limit) + 1 # 3 is safe factor
            keys_no_meaning = ['image','pagerDutyNotificationEnabled','resolvedBy','endDate','clobTokenIds','negRiskMarketID','conditionId','updatedAt','startDate']
            useful_keys = ['id','questionID','description','liquidity','clobTokenIds','outcomes','outcomePrices','volume','startDate','endDate','question','questionID','events']
            data1 = retain_keys(data1, useful_keys)
            cut_1 = self.divide_list(data1, group_size)
            cut_2 = self.divide_list(data2, group_size)
            cut_data_12 = zip(cut_1, cut_2)

            results = []

            for cut_data in cut_data_12:
                sub_data1 = cut_data[0]
                sub_data2 = cut_data[1]
                sub_tokens = self.estimate_tokens(str(self.prompter.prompts_polymarket(data1=sub_data1, data2=sub_data2)))

                result = self.process_data_chunk(sub_data1, sub_data2, user_input)
                results.append(result)
            
            combined_result = " ".join(results)
            
        
            
            return combined_result
    def filter_events(self, events: "list[SimpleEvent]") -> str:
        prompt = self.prompter.filter_events(events)
        result = self.llm.invoke(prompt)
        return result.content

    def filter_events_with_rag(self, events: "list[SimpleEvent]", topic: str | None = None) -> str:
        prompt = self.prompter.filter_events(topic)
        print()
        print("... prompting ... ", prompt)
        print()
        k = int(os.getenv("EVENT_CANDIDATES") or 20)
        return self.chroma.events(events, prompt, k=k)

    def map_filtered_events_to_markets(
        self, filtered_events: "list[SimpleEvent]"
    ) -> "list[SimpleMarket]":
        markets = []
        for e in filtered_events:
            meta = json.loads(e[0].json())["metadata"]
            for market_data in self.gamma.get_markets_by_id([m for m in meta["markets"].split(",") if m]):
                if market_data.get("closed") or not market_data.get("active", True):
                    continue  # can't trade a closed market
                try:
                    market = self.polymarket.map_api_to_market(market_data)
                except (KeyError, TypeError, ValueError) as err:
                    # e.g. no endDate / clobTokenIds yet: skip, don't abort the run
                    print(f"skipping market {market_data.get('id')}: missing/invalid {err}")
                    continue
                markets.append({**market, "event_id": meta.get("id")})
        return markets

    def filter_markets(self, markets, topic: str | None = None) -> "list[tuple]":
        prompt = self.prompter.filter_markets(topic)
        print()
        print("... prompting ... ", prompt)
        print()
        k = int(os.getenv("MARKET_CANDIDATES") or 20)
        return self.chroma.markets(markets, prompt, k=k)

    def forecast(self, market_object) -> "tuple[float, str]":
        """The LLM's probability for the market's first outcome, and its full reply."""
        document = market_object[0].dict()
        market = document["metadata"]
        event = market.get("event_title") or ""
        news = headlines(market["question"]) or (headlines(event) if event else [])
        prompt = self.prompter.forecast(
            market["question"], document["page_content"], ast.literal_eval(market["outcomes"]),
            float(ast.literal_eval(market["outcome_prices"])[0]),
            str(market.get("end")), market.get("game_start") or "", news, event)
        reply = self.llm.bind(response_format={"type": "json_object"}).invoke(prompt).content
        print(f"forecast for {market['question']!r} using {len(news)} headlines: {reply}")
        return parse_forecast(reply), reply

    def source_best_market_to_create(self, filtered_markets) -> str:
        prompt = self.prompter.create_new_market(filtered_markets)
        print()
        print("... prompting ... ", prompt)
        print()
        result = self.llm.invoke(prompt)
        content = result.content
        return content
