<!-- PROJECT SHIELDS -->
[![Contributors][contributors-shield]][contributors-url]
[![Forks][forks-shield]][forks-url]
[![Stargazers][stars-shield]][stars-url]
[![Issues][issues-shield]][issues-url]
[![MIT License][license-shield]][license-url]


<!-- PROJECT LOGO -->
<br />
<div align="center">
  <a href="https://github.com/polymarket/agents">
    <img src="docs/images/cli.png" alt="Logo" width="466" height="262">
  </a>

<h3 align="center">Polymarket Agents</h3>

  <p align="center">
    Trade autonomously on Polymarket using AI Agents
    <br />
    <a href="https://github.com/polymarket/agents"><strong>Explore the docs »</strong></a>
    <br />
    <br />
    <a href="https://github.com/polymarket/agents">View Demo</a>
    ·
    <a href="https://github.com/polymarket/agents/issues/new?labels=bug&template=bug-report---.md">Report Bug</a>
    ·
    <a href="https://github.com/polymarket/agents/issues/new?labels=enhancement&template=feature-request---.md">Request Feature</a>
  </p>
</div>


<!-- CONTENT -->
# Polymarket Agents

Polymarket Agents is a developer framework and set of utilities for building AI agents for Polymarket.

This code is free and publicly available under MIT License open source license ([terms of service](#terms-of-service))!

## Features

- Integration with Polymarket API
- AI agent utilities for prediction markets
- Local and remote RAG (Retrieval-Augmented Generation) support
- Data sourcing from betting services, news providers, and web search
- Comphrehensive LLM tools for prompt engineering

# Getting started

This repo is intended for use with Python 3.11 or 3.12 (tests pass on both)

1. Clone the repository

   ```
   git clone https://github.com/{username}/polymarket-agents.git
   cd polymarket-agents
   ```

2. Create the virtual environment

   ```
   python3.12 -m venv .venv
   ```

3. Activate the virtual environment

   - On Windows:

   ```
   .venv\Scripts\activate
   ```

   - On macOS and Linux:

   ```
   source .venv/bin/activate
   ```

4. Install the required dependencies:

   ```
   pip install -r requirements.txt
   ```

5. Set up your environment variables:

   - Create a `.env` file in the project root directory

   ```
   cp .env.example .env
   ```

   - Add the following environment variables:

   ```
   POLYGON_WALLET_PRIVATE_KEY=""
   OPENAI_API_KEY=""
   ```

6. Load your wallet with USDC.

7. Try the command line interface...

   ```
   python scripts/python/cli.py
   ```

   Or just go trade! 

   ```
   python agents/application/trade.py
   ```

8. Note: If running the command outside of docker, please set the following env var:

   ```
   export PYTHONPATH="."
   ```

   If running with docker is preferred, we provide the following scripts:

   ```
   ./scripts/bash/build-docker.sh
   ./scripts/bash/run-docker-dev.sh
   ```

## Paper trading (default)

All orders go through `guardrails.Guard` into a `PaperBroker`; nothing is sent
to the exchange and no private key is needed (this fork has no order-signing
code). Per-trade, per-market, per-event, total exposure, daily trade and daily
loss limits apply, plus exit rules (take-profit, stop-loss, trimming over-cap
positions). Orders fill against the real order book, walking past the best quote when it is
too small, and pay Polymarket's own taker fee.

Each run the LLM rates up to five markets from different events (`FORECASTS_PER_RUN`).
It gets the date, the rules, recent headlines (Google News RSS; only the market's
question is sent) and the market price. The best one is bought if its estimate beats
the full cost of a share by `MIN_EDGE`; every estimate is logged so it can be scored.
Sports and esports are left out (`SKIP_SPORTS=off` brings them back); so are matches
already under way and markets with a spread over `MAX_SPREAD`.
The agent only considers markets priced 5-95% that resolve within 30 days (so
results arrive in weeks), passes over any market it skipped or was refused on in
the last 24 hours, and skips trades where the LLM's probability is implausibly
far from the market's. It buys only when the LLM's probability beats the market
price by at least 2 points; when the LLM says an outcome is overpriced, it buys
the other side of the (two-outcome) market instead. Every decision is logged to
`decisions.jsonl`; fills, sells and settlements to `paper_trades.jsonl`.
Create a file named `KILL` to halt all trading.

```
python agents/application/trade.py                 # one paper trade
python -m agents.application.portfolio [--exits]   # settle resolved markets, P&L report
python -m agents.application.dashboard             # http://127.0.0.1:8765
```

Limits and selection rules are set in `.env` (see `.env.example`). On macOS:

```
scripts/bash/schedule-paper-trading.sh install   # paper trade every 2 h, 8:00-22:00
scripts/bash/dashboard-service.sh install        # keep the dashboard running from login
```

Both accept `uninstall` and `status`; logs go to `logs/`. The dashboard opens on
a pixel-art office tower with one room per part of the agent (search, LLM
forecast, risk guard, fills, cash, exits, logs, schedule). Bright rooms had work in
the latest run. The sky follows your clock, and it rains when the account is below
its starting balance. Click a room to step inside, then click any object in it (a
wall chart, a trader's desk, the kill switch) to open a page with just that. Escape
or the browser's Back button steps back out. The full dashboard is behind the
Dashboard button and the Command Deck's console.

A room flashes red and its crew panics when something needs attention (a failed step, a position
near its stop-loss, no recent run) and room and crew catch fire when it's serious (the run gave up, three
failures at one step, a position past its stop, the daily loss limit). Errors clear after the
next run that works. Deep under the tower is the dungeon: every position has its own
trader, and one whose trade is down 5% or more is locked up there until the price
recovers, or for 7 days after a losing trade closes. Help has a 20-second drill that
shows all of it without touching any data.

### Running it with your computer off

**Free, on GitHub.** Create an empty **private** repo named `paper-agent`, add your
OpenAI key there as an Actions secret named `OPENAI_API_KEY`, then:

```
scripts/github/private-repo.sh setup    # upload code, limits and history; the Mac keeps trading
scripts/github/private-repo.sh test     # trial run on GitHub; saves no trades
scripts/github/private-repo.sh switch   # stop the Mac's schedule, let GitHub trade
```

The dashboard stays on your Mac and downloads the latest history; sells and the kill
switch are sent to GitHub. `status` shows recent runs and `back` returns trading to the
Mac. The scripts refuse to upload to a public repo, and no key is ever uploaded.

GitHub's timer skips most runs, so the main timer is a free Google Apps Script in
your own Google account that starts the workflow every hour (`scripts/github/google-timer.gs`):

1. On GitHub: Settings > Developer settings > Fine-grained tokens > Generate. Pick
   only the `paper-agent` repo, give it **Actions: Read and write** and nothing else,
   and copy the token.
2. At script.google.com: New project, replace the code with `google-timer.gs`, then
   Project Settings > Script properties > add `GITHUB_TOKEN` with that token.
3. In the editor choose `setup` and press Run, then allow it. Executions shows each try.

While your Mac is on, the dashboard service also notices a missed window after 35
minutes and starts that run on GitHub itself.

**Paid, on a server.** Runs start on time and don't depend on GitHub. You need
Ubuntu 24.04, 2 GB of memory, with your SSH key added. Then, from your Mac:

```
scripts/cloud/deploy.sh setup     root@SERVER_IP   # install; the Mac keeps trading
scripts/cloud/deploy.sh switch    root@SERVER_IP   # move the history, stop the Mac, start the server
scripts/cloud/deploy.sh dashboard root@SERVER_IP   # open the dashboard over SSH
```

`status` and `backup` work the same way, and running `setup` again updates the
code and settings. It stays paper-only: wallet keys are never copied. The
dashboard has no login, so it listens only on the server itself and is reached
through SSH.

## Architecture

The Polymarket Agents architecture features modular components that can be maintained and extended by individual community members.

### APIs

Polymarket Agents connectors standardize data sources and order types.

- `Chroma.py`: chroma DB for vectorizing news sources and other API data. Developers are able to add their own vector database implementations.

- `Gamma.py`: defines `GammaMarketClient` class, which interfaces with the Polymarket Gamma API to fetch and parse market and event metadata. Methods to retrieve current and tradable markets, as well as defined information on specific markets and events.

- `Polymarket.py`: defines a Polymarket class that interacts with the Polymarket API to retrieve and manage market and event data, and to execute orders on the Polymarket DEX. It includes methods for API key initialization, market and event data retrieval, and trade execution. The file also provides utility functions for building and signing orders, as well as examples for testing API interactions.

- `Objects.py`: data models using Pydantic; representations for trades, markets, events, and related entities.

### Scripts

Files for managing your local environment, server set-up to run the application remotely, and cli for end-user commands.

`cli.py` is the primary user interface for the repo. Users can run various commands to interact with the Polymarket API, retrieve relevant news articles, query local data, send data/prompts to LLMs, and execute trades in Polymarkets.

Commands should follow this format:

`python scripts/python/cli.py command_name [attribute value] [attribute value]`

Example:

`get-all-markets`
Retrieve and display a list of markets from Polymarket, sorted by volume.

   ```
   python scripts/python/cli.py get-all-markets --limit <LIMIT> --sort-by <SORT_BY>
   ```

- limit: The number of markets to retrieve (default: 5).
- sort_by: The sorting criterion, either volume (default) or another valid attribute.

# Contributing

If you would like to contribute to this project, please follow these steps:

1. Fork the repository.
2. Create a new branch.
3. Make your changes.
4. Submit a pull request.

Please run pre-commit hooks before making contributions. To initialize them:

   ```
   pre-commit install
   ```

# Related Repos

- [py-clob-client](https://github.com/Polymarket/py-clob-client): Python client for the Polymarket CLOB
- [python-order-utils](https://github.com/Polymarket/python-order-utils): Python utilities to generate and sign orders from Polymarket's CLOB
- [Polymarket CLOB client](https://github.com/Polymarket/clob-client): Typescript client for Polymarket CLOB
- [Langchain](https://github.com/langchain-ai/langchain): Utility for building context-aware reasoning applications
- [Chroma](https://docs.trychroma.com/getting-started): Chroma is an AI-native open-source vector database

# Prediction markets reading

- Prediction Markets: Bottlenecks and the Next Major Unlocks, Mikey 0x: https://mirror.xyz/1kx.eth/jnQhA56Kx9p3RODKiGzqzHGGEODpbskivUUNdd7hwh0
- The promise and challenges of crypto + AI applications, Vitalik Buterin: https://vitalik.eth.limo/general/2024/01/30/cryptoai.html
- Superforecasting: How to Upgrade Your Company's Judgement, Schoemaker and Tetlock: https://hbr.org/2016/05/superforecasting-how-to-upgrade-your-companys-judgment

# License

This project is licensed under the MIT License. See the [LICENSE](https://github.com/Polymarket/agents/blob/main/LICENSE.md) file for details.

# Contact

For any questions or inquiries, please contact liam@polymarket.com or reach out at www.greenestreet.xyz

Enjoy using the CLI application! If you encounter any issues, feel free to open an issue on the repository.

# Terms of Service

[Terms of Service](https://polymarket.com/tos) prohibit US persons and persons from certain other jurisdictions from trading on Polymarket (via UI & API and including agents developed by persons in restricted jurisdictions), although data and information is viewable globally.


<!-- LINKS -->
[contributors-shield]: https://img.shields.io/github/contributors/polymarket/agents?style=for-the-badge
[contributors-url]: https://github.com/polymarket/agents/graphs/contributors
[forks-shield]: https://img.shields.io/github/forks/polymarket/agents?style=for-the-badge
[forks-url]: https://github.com/polymarket/agents/network/members
[stars-shield]: https://img.shields.io/github/stars/polymarket/agents?style=for-the-badge
[stars-url]: https://github.com/polymarket/agents/stargazers
[issues-shield]: https://img.shields.io/github/issues/polymarket/agents?style=for-the-badge
[issues-url]: https://github.com/polymarket/agents/issues
[license-shield]: https://img.shields.io/github/license/polymarket/agents?style=for-the-badge
[license-url]: https://github.com/polymarket/agents/blob/master/LICENSE.md
