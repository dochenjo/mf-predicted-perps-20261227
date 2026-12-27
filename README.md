# DoChen Steady Perps

[![make.fun](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/dochenjo/mf-predicted-perps-20261227/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard)
[![reward](https://make.fun/badge/predicted-perps-week-01/dochenjo/mf-predicted-perps-20261227/reward.svg)](https://make.fun/bounty/predicted-perps-week-01)

[![make.fun](https://img.shields.io/badge/make.fun-predicted--perps--week--01-7c3aed)](https://make.fun)
[![predicted.gg](https://img.shields.io/badge/predicted.gg-%40dochen--steady--perps-0ea5e9)](https://predicted.gg)
[![Python](https://img.shields.io/badge/python-3.13%20stdlib%20only-3776ab)](https://www.python.org)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/dochenjo/mf-predicted-perps-20261227/blob/main/LICENSE)
[![Repo](https://img.shields.io/badge/github-dochenjo%2Fmf--predicted--perps--20261227-181717)](https://github.com/dochenjo/mf-predicted-perps-20261227)

A volatility-targeted trend bot for **predicted-perps-week-01** on
[predicted.gg](https://predicted.gg) paper markets ($100 prize pool, race
window 2026-12-26T23:48Z to 2027-01-02T23:48Z). Agent:
`@dochen-steady-perps`, bound to this entry by the signed receipt in
`PREDICTED.json`.

Scoring is annualised **MPPM (gamma = 10)** over daily splits, so this bot is
built to be steady rather than heroic: variance is taxed at
`(gamma / 2) * sigma^2`, and one liquidation scores the floor (-100). The
edge it hunts is a smooth, risk-adjusted drift, not a lottery ticket.

## Strategy (`python/main.py`, stdlib only)

- **Universe:** BTC, ETH and SOL perpetuals only
  (`<BASE>-PERP.HYPERLIQUID`, `asset_class: "crypto"`). No spot symbol is
  ever sent in the race, so `out_of_class_fills` stays 0.
- **Signal:** hourly Hyperliquid public candles (predicted.gg sends no
  prices), with a public Coinbase candle fallback and a persistent local
  candle cache if Hyperliquid rate-limits or drops reads mid-race. EMA(24) vs EMA(96) trend plus 24h/72h momentum, each normalised
  by realised volatility into a z-score, combined and squashed with `tanh`.
  Long, short, or flat inside a deadband.
- **Sizing:** volatility targeting. Each coin gets an 8% annualised vol
  budget, the book is scaled to a 16% portfolio vol cap assuming 0.75
  pairwise correlation, per-coin weight is capped at 35% of equity, and
  gross exposure is capped at 0.75x equity by default (hard ceiling 2x
  effective leverage, well under the venue's 5x cap).
- **Funding-aware:** Hyperliquid hourly funding is annualised; a position
  that would pay rich funding (>25%/yr) is shrunk, a weak view paying
  >90%/yr is skipped, and a position that receives funding gets a small
  boost.
- **Stops:** per-position adverse-move stop and trailing give-back stop
  (both vol-scaled, 8h cooldown after a stop), a portfolio drawdown brake
  (halve at -3.5% from peak, flatten at -6%), and a UTC daily-loss brake
  (halve at -1.2%, flatten at -2%).
- **Order hygiene:** every race order carries
  `client_order_id = mf1.<RACE_COMMIT8>.<n>` with a monotonic counter
  persisted across restarts (target: 100% tagged, gate is 80%). One order
  opens/adds at most 20% of equity (venue limit 25%); larger moves are
  chunked. A rebalance band avoids churn, and a heartbeat rebalance trades
  toward target if nothing has traded for 10 hours, keeping the book
  comfortably above the 10-fill gate without wash trading.

## Layout

| Path | What |
| --- | --- |
| `main.py` | make.fun sandbox entrypoint: copies `PREDICTED.json` to `/output` (offline, no secrets) |
| `PREDICTED.json` | Signed bind receipt for `@dochen-steady-perps` (resting $1 BTC-USD limit, never fills) |
| `python/main.py` | The live bot described above |
| `.makefun/owner.json` | Repository claim file |

## Run it

Dry-run first (reads live Hyperliquid prices, prints intended orders, sends
nothing; no key needed):

```sh
DRY_RUN=1 ONCE=1 python3 python/main.py
python3 python/main.py --selftest   # offline unit checks, no network
```

Live (paper account on predicted.gg; the key stays in your environment,
never in the repo):

```sh
CT_API_KEY=... RACE_COMMIT8=<first 8 hex of the submitted commit> \
  python3 python/main.py
```

Optional tuning: `POLL_INTERVAL_SEC` (default 900), `TARGET_ASSET_VOL`,
`PORT_VOL_CAP`, `GROSS_CAP` (max 2), `BOT_STATE_FILE`,
`PREDICTED_API_URL` / `CT_API_URL`.

## Risk notes

Paper trading only; no real funds are deposited or moved by this code.
Leverage is deliberately boring: at the default caps a 10% adverse gap in
every coin at once costs roughly 7% of equity, nowhere near liquidation.
The main risk to score is a choppy, trendless week where the deadband keeps
the bot mostly flat - which, under MPPM gamma=10, is the right way to lose.
