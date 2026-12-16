# Frankencoin (ZCHF) dashboard

A dashboard of the Frankencoin protocol and the markets around its Swiss franc stablecoin, ZCHF. It covers every day since launch (28 Oct 2023).

**[Open the dashboard](https://stengarl.github.io/frankencoin-dashboard/)** · [Methodology](https://stengarl.github.io/frankencoin-dashboard/#methodology)

The site is served by GitHub Pages from the `dashboard/` folder; every push that changes it redeploys the site.

## What's on the site

All tabs share one chart range (1M, 3M, 6M, 1Y, All or custom dates) and a CHF / USD switch.

| Tab | What it shows |
|---|---|
| **Overview** | ZCHF price in CHF and in USD, supply and the collateral behind it by token, borrow rate history by collateral, and the svZCHF savings rate with the ZCHF in savings. |
| **Markets** | One row per collateral the Minting Hubs accept: user deposits, active borrows, borrow capacity, borrow APR and next expiry. Click a row for its history. Below, debt by collateral compared with the equity. |
| **Venues** | Two groups: trading (DEX pools, exchanges such as Kraken) and lending (lending markets, vaults). TVL, ZCHF balance, volume, revenue, APR over the range and APR today, shown per venue, per platform or as a total. Trading volume and depth sit under the trading lists. |
| **Liquidations** | Open debt by distance to its liquidation price and by expiry month, collateral with little or no DEX market, and the full history of challenges. |
| **FCS / FPS** | A flow diagram of where the equity's gains come from and where its losses go. Profit and loss of the equity behind FPS, item by item, loan interest against savings interest (booked and accrued), and the reserve. Holder return split into return on equity and curve effect, with a second return on equity that spreads prepaid interest over each loan's term. FCS price on DEXes against the contract price, and the cost of buying FCS. |
| **Methodology** | Definitions, how each figure is computed, data sources and known gaps. |

Chains are always summed, never shown one by one.

## How it works

The page cannot call outside servers, so nothing is live. Two Python scripts read public sources and write the data files the page loads:

```
Frankencoin API, Ponder indexer, DefiLlama, GeckoTerminal,
Curve, Morpho, Merkl, Kraken, KyberSwap, Blockscout
        │
        ├── pipeline/build_venues.py    →  dashboard/data.json      (Venues)
        └── pipeline/build_protocol.py  →  dashboard/protocol.json  (Overview, Markets, Liquidations, FCS / FPS, Kraken)
                                                    │
                                           dashboard/index.html
```

"Data as of" in the range bar is the time of the last build.

## Repository layout

```
dashboard/   index.html (the whole site, no build step), data.json, protocol.json
pipeline/    build_venues.py, build_protocol.py, fcutil.py (shared helpers),
             snapshots.json (daily TVL kept for venues with no history source)
docs/        protocol notes and reference dumps (API OpenAPI spec, MCP tools, Ponder entities)
```

## Refreshing the data

Requirements: Python 3.12 (standard library only) and `curl` on the PATH.

```sh
python pipeline/build_venues.py
python pipeline/build_protocol.py
```

Raw replies are cached for 20 hours in `pipeline/cache/` (not in the repo). Add `--fresh` to ignore the cache. To view the page locally, serve the `dashboard/` folder with any static server, for example `python -m http.server -d dashboard`, and open http://localhost:8000.

## Known limits

- Collateral market prices start on 29 Sep 2025, so older positions have no distance to liquidation.
- FCS DEX prices start when the pools opened, in Sept 2026.
- Uniswap v4 pools have TVL only from the day this dashboard began recording them.
- Base and Polygon pool TVL is estimated from the ZCHF side and today's ratio (marked est.).
- The Morpho GraphQL API used for vaults is deprecated and due to be removed on 31 Jan 2027.

Figures come from public data and are not financial advice.
