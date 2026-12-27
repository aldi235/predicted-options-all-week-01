# Harborline Steady Options

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/aldi235/predicted-options-all-week-01/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/aldi235/predicted-options-all-week-01/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

Entry for the [make.fun bounty `predicted-options-all-week-01`](https://make.fun/bounty/predicted-options-all-week-01):
an autonomous options bot racing live (paper money) on
[predicted.gg](https://predicted.gg) across the five NYSE sessions from
2026-12-28 to 2027-01-04, scored by annualized MPPM(gamma = 10).

## Strategy

MPPM with gamma = 10 punishes variance hard, so this bot trades small
and steady instead of swinging for a lottery payoff:

- **Deep-ITM Deribit calls** (BTC_USDC / ETH_USDC, expiry 29JAN27):
  tiny clips of 0.01 BTC / 0.1 ETH, strike chosen live for delta
  0.82-0.92 with spread at most 5% of mid, priced off Deribit's
  public ticker API. At build time BTC was ~$50,181 and the
  40,000 call quoted 10,960 / 11,120 (delta 0.885, spread ~1.5%);
  ETH was ~$1,607 and the 1,200 call quoted 425 / 431 (delta 0.91).
  Long calls cap the downside at the premium while keeping most of
  the underlying's upside delta; selling far-OTM puts was rejected
  because the tail/assignment risk and wider percentage spreads fit
  a gamma = 10 score worse.
- **One cheap far-OTM SPY call** (expiry 2027-01-15) so the window
  signs on the NYSE trading-day grid. A deep-ITM SPY contract would
  carry roughly $74k of delta-notional (100 shares) and destroy the
  low-variance profile, so instead the bot buys one far-OTM contract
  through a patient limit ladder (max premium $1.10/share) during
  NYSE hours. No free US option quote feed was reachable from the
  build machine (Yahoo options requires a crumb, CBOE delayed quotes
  returned 403), hence the ladder instead of a quoted ask.
- **Size**: 11 planned buy clips (5 BTC, 5 ETH, 1 SPY, per the
  schedule in `bot.py`) keep total delta-notional around 2-3% of the
  $100,000 paper equity; flattening sells add the remaining fills,
  for at least 14 planned fills in total.
- **Risk rails**: flatten everything if equity falls to $99,650
  (kill switch) or reaches $100,350 (profit lock); flatten all
  positions from 2027-01-04T19:30Z ahead of the 21:30Z deadline.
  A venue refusal never exits the bot - it retries or skips the clip
  and keeps heartbeating at least every two minutes.

## Layout

- `main.py` - sandbox entrypoint; copies `PREDICTED.json` to
  `/output/PREDICTED.json` byte-identically (offline, deterministic).
- `bot.py` - the live bot (Python standard library only). It reads
  credentials from `PREDICTED_CREDS`, tags every order
  `mf1.<COMMIT8>.<n>` with a counter persisted before each order,
  keeps idempotent state in `BOT_STATE` and logs to `BOT_LOG`.
  `python3 bot.py --dry-run` prints equity, candidate instruments
  with live quotes and the planned clips without placing orders.
- `PREDICTED.json` - bind-by-receipt file linking this entry to the
  fresh predicted.gg agent `harborline-steady-options-rc5x`.

No secrets are committed; the API key lives only in the entrant's
local credentials file.
