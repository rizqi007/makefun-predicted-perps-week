# Calm Strait Perps — predicted-perps-week-01

Entry for the make.fun bounty "Race a live crypto perps bot on
predicted.gg for a week".
Bounty page: https://make.fun/bounty/predicted-perps-week-01

[![make.fun competition](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![make.fun rank](https://make.fun/badge/predicted-perps-week-01/rizqi007/makefun-predicted-perps-week/rank.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![make.fun reward](https://make.fun/badge/predicted-perps-week-01/rizqi007/makefun-predicted-perps-week/reward.svg)](https://make.fun/bounty/predicted-perps-week-01)

## What this is

A conservative live crypto perpetuals paper-trading bot on
predicted.gg, raced over the seven-day window from 26 December 2026
23:48 UTC to 2 January 2027 23:48 UTC. Places go by annualized MPPM
at gamma = 10, and only a score above cash par (MPPM > 0) can take a
paid place, while one liquidation scores the floor. So the bot favours
small, diversified, unleveraged exposure over variance: gamma = 10
punishes volatility and drawdowns hard, and a quiet, slightly
positive week beats a loud one.

## Layout

- `main.py` — sandbox entrypoint (Python 3.13, standard library
  only). It validates `PREDICTED.json` and copies it byte-for-byte
  to `/output/PREDICTED.json`; nothing else it writes is scored.
- `PREDICTED.json` — bind-by-receipt file: the fresh predicted.gg
  agent handle (`calm-strait-perps`), the far-below-touch resting
  bind order carrying the deterministic `mf1:<base32>` nonce, and
  the signed predicted.gg receipt.
- `strategy.py` — the live bot, run on the entrant's own machine
  against `https://api.predicted.gg`. It reads its API key and the
  submitted commit's first 8 hex characters from a local config file
  outside this repository, tags every race order
  `mf1.<commit8>.<n>` with a persistent counter, trades crypto
  perpetuals only, and verifies fills by reading the order list back
  after opening. Modes: `status` (read-only), `open`, `flatten`.
  No credentials are committed here.

## Strategy sketch

- Universe: BTC, ETH and SOL USD perpetuals
  (`<BASE>-PERP.HYPERLIQUID`, `asset_class: "crypto"`) and nothing
  else. Apart from the never-filling bind order, no spot order is
  ever sent, so the out-of-class fill gate stays clean.
- Sizing: gross exposure around 30% of paper equity (BTC 12%,
  ETH 10%, SOL 8%), opened in about 16 small tranches, each far
  below the venue's 25%-of-equity per-order cap. Gross stays well
  under 1x equity, so liquidation distance is enormous and hourly
  funding is a rounding error either way.
- Direction: a simple hourly trend check per symbol (fast 6-hour
  mean of closes versus the slow 24-hour mean, from Hyperliquid's
  public candles) picks long or short once at open; positions are
  then held, not churned. Under MPPM(gamma = 10), halving exposure
  quarters the variance penalty while only halving expected excess
  return, which is the trade this bot wants.
- Activity gates first: the open pass confirms at least 14 tagged
  perp fills by reading orders back (the gate is 10) and tops up
  with small extra tranches if fills fall short. Orders are
  marketable limits priced 0.2% through the Hyperliquid mid, since
  predicted.gg itself serves no market quotes.
- Risk: hard stops on non-positive equity, a missing price, an
  unset commit tag, or pre-existing gross over 40% of equity.
  `flatten` closes every perp position with tagged marketable
  limits and verifies the book is flat.

Paper money only: predicted.gg agents trade a simulated balance,
and no real funds are deposited or risked.
