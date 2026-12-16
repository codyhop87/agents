"""Recent news headlines for a market question, from Google News' free RSS feed.

Only the public market question is sent. Headlines are a bonus: any problem
returns an empty list, so a news outage never stops a run. HEADLINES=off disables it.
"""
import os
import re
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree

import httpx

RSS_URL = "https://news.google.com/rss/search"


def headlines(question: str, limit: int = 8, get=httpx.get) -> list[str]:
    if (os.getenv("HEADLINES") or "").strip().lower() in ("off", "none"):
        return []
    words = re.sub(r"[^\w\s.$%'-]", " ", question)
    words = re.sub(r"^\s*(will|does|is|are|do)\s+(the\s+)?", "", words, flags=re.I)
    try:
        res = get(RSS_URL, params={"q": f"{words.strip()} when:30d", "hl": "en-US",
                                   "gl": "US", "ceid": "US:en"},
                  timeout=15, follow_redirects=True)
        res.raise_for_status()
        out = []
        for item in ElementTree.fromstring(res.content).iter("item"):
            when = parsedate_to_datetime(item.findtext("pubDate"))
            out.append((when, f"{when:%Y-%m-%d}: {(item.findtext('title') or '')[:200]}"))
        return [text for _, text in sorted(out[:limit], reverse=True)]
    except (httpx.HTTPError, ElementTree.ParseError, TypeError, ValueError) as e:
        print(f"no headlines: {type(e).__name__}")
        return []
