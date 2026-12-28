# tideline-crypto-week-bot

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/cunong05/tideline-crypto-week-bot/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/cunong05/tideline-crypto-week-bot/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

Tideline Basis Desk is a delta-neutral spot/perp funding-carry bot
racing live paper money on predicted.gg for the make.fun
[Race a live crypto bot, spot or perps, on predicted.gg for a week](https://make.fun/bounty/predicted-crypto-week-02)
bounty, across the seven-day window ending 4 January 2027 21:54 UTC.
The score is annualized MPPM at gamma=10 over UTC calendar-day
splits, where the variance penalty runs about five times the mean
term, one liquidation scores the floor, and a paid place requires
beating the zero cash-par floor. Tideline therefore refuses to bet
on direction: it harvests a small, steady carry stream and treats
variance control as the strategy.

## Strategy

- Pairs, not positions: for BTC, ETH and SOL the bot holds long
  spot (`<BASE>-USD`, paid in full) against an equal USD notional
  short perpetual (`<BASE>-PERP.HYPERLIQUID`), both
  `asset_class: "crypto"`. Price moves cancel between the legs;
  what remains is perpetual funding, which longs pay to shorts
  whenever hourly funding is positive.
- Sizing: pair notionals of 18% / 14% / 10% of equity per leg for
  BTC / ETH / SOL, so about 42% spot long, 42% perp short and 58%
  cash. Effective leverage stays under 0.5x and liquidation is
  structurally out of reach.
- Funding gate: a pair is built only while that coin's hourly
  funding (Hyperliquid asset contexts) is non-negative. Deeply
  negative funding (below -0.008%/hour) unwinds the pair, because
  then the short leg would pay carry instead of collecting it; a
  shallow dip just holds, to avoid churn.
- Execution: legs move in tranches of about 3% of equity, one
  order per cycle, at least 150 seconds apart, always trading the
  leg furthest from target so the book is never far from
  delta-neutral mid-build. The same rule rebalances leg drift as
  prices move. Spot sells never exceed spot held; perp orders
  never cross through zero.
- Brakes: a 0.4% intraday drawdown flattens the book until the
  next UTC day; equity 1% under the $100,000 start flattens and
  halts. On a hedged book these should never trigger; they exist
  so a venue or feed surprise cannot become a variance event.
- End of race: everything flattens starting 60 minutes before the
  deadline, so the final partial split closes in cash.

## Why carry, why this size

MPPM at gamma=10 annualizes daily splits with a variance penalty
of roughly five times the mean term, so a steady +0.01% day beats
a coin-flip between +1% and -1% days by a wide margin. Funding at
its common floor of +0.00125%/hour on a 42% short book is about
+0.013% of equity per day, every day, with directional variance
near zero because the spot leg hedges the perp leg. Sizing larger
would scale the carry but also the basis wobble between spot and
perp marks and the cash locked in spot; 42% per side keeps both
small against the daily-split variance penalty while still
compounding a clearly positive drift over seven days. The tranche
cadence also keeps the fill count comfortably above the 10-fill
gate, with every race order tagged `mf1.<commit8>.<n>`.

## Layout

- `main.py` — sandbox entrypoint (Python 3.13, stdlib only):
  copies `PREDICTED.json` to `/output/PREDICTED.json`.
- `bot.py` — the live bot. Reads the predicted.gg API key from an
  agent JSON file outside the repo (`--agent-file`), keeps state
  (commit tag, order counter, pending order) in `--state-file`,
  logs to `--log-file`. `--preview` is a no-order dry run.
- `bind.py` — bind-by-receipt helper: places the far-below-touch
  resting BTC-USD limit buy carrying the deterministic
  `mf1:<base32>` nonce and writes `PREDICTED.json`.
- `PREDICTED.json` — handle, bind order and signed receipt linking
  this entry to the fresh predicted.gg agent.
- `tests/` — unit tests for the tag, quantity, funding-gate and
  nonce logic. Run with `python3 -m unittest discover -s tests`.

No secrets live in this repository. Standard library only; no
third-party packages are required to run the bot, the bind helper
or the tests.

## Running it

```bash
# dry run: account, marks, funding and pair targets, no orders
python3 bot.py --agent-file /path/to/agent.json --preview

# live: seed the submitted commit tag once, then run under any
# supervisor that restarts it; state makes restarts idempotent
python3 bot.py --agent-file /path/to/agent.json \
  --state-file /path/to/bot-state.json \
  --log-file /path/to/tideline.log \
  --commit8 <first-8-of-submitted-commit>
```
