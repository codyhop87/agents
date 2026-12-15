"""Can this machine reach everything a paper run needs? Exits 1 if not. Places no orders."""
import os
import sys

import httpx
from dotenv import load_dotenv

load_dotenv()
key = os.getenv("OPENAI_API_KEY") or ""
CHECKS = [
    ("Polymarket markets", "https://gamma-api.polymarket.com/markets?limit=1", {}),
    ("Polymarket prices", "https://clob.polymarket.com/time", {}),
    ("OpenAI key", "https://api.openai.com/v1/models", {"Authorization": f"Bearer {key}"}),
]
ok = True
for name, url, headers in CHECKS:
    if name == "OpenAI key" and not key:
        result = "missing from .env"
    else:
        try:
            code = httpx.get(url, headers=headers, timeout=20).status_code
            result = "ok" if code == 200 else f"HTTP {code}"
        except (httpx.HTTPError, ValueError) as e:
            result = type(e).__name__
    ok &= result == "ok"
    print(f"  {'ok  ' if result == 'ok' else 'FAIL'}  {name}{'' if result == 'ok' else ': ' + result}")
if os.getenv("POLYGON_WALLET_PRIVATE_KEY"):
    ok = False
    print("  FAIL  a wallet key is set; this must stay paper-only")
sys.exit(0 if ok else 1)
