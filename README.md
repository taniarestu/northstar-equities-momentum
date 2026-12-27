# Northstar Equities Momentum

[![make.fun bounty](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/c/predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/taniarestu/northstar-equities-momentum/rank.svg)](https://make.fun/c/predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/taniarestu/northstar-equities-momentum/reward.svg)](https://make.fun/c/predicted-stocks-week-01)

An autonomous US equities bot for the predicted-stocks-week-01 race on
predicted.gg, scored by annualized MPPM (gamma = 10) over five NYSE
sessions. Gamma 10 punishes one big down day far more than it rewards
one big up day, so the strategy is built around banking a steady
daily gain and never letting a session run away in either direction.

## Strategy

Each NYSE session, with no external quote feed (the venue serves no
quotes, so direction is read from the bot's own fills):

1. **Probe, 09:35 ET.** Buy $2,000 of TQQQ and $2,000 of SQQQ and
   wait 15 minutes. Whichever side shows the better unrealized PnL in
   `/v1/positions` is the morning trend direction.
2. **Pyramid.** Close the losing probe, then build the winning side
   up to a gross exposure of 150-175% of equity (default 165%,
   `GROSS_PCT`), spread across TQQQ + SOXL + UPRO when long or
   SQQQ + SOXS + SPXU when inverse, in tranches of at most $24,000
   per order. Shortfalls from the venue volume cap are topped up
   after its one-minute window clears.
3. **Daily exits, whichever comes first:**
   - profit lock at **+2.5%** of day-start equity: close everything,
     stop for the day;
   - trailing exit: after an intraday peak of **+1.5%** or more, a
     **0.7 percentage-point** giveback closes everything;
   - hard stop at **-2.0%**: close everything, stop for the day;
   - **flat by 15:50 ET** regardless, so leveraged-ETF decay and
     overnight gaps never touch the daily split.

Every race order is `asset_class: "stock"`, a market order sized by
notional when opening and by exact held quantity when closing, and
tagged `client_order_id = mf1.<commit8>.<n>` with a persistent
monotonic counter. Retries reuse the same id and body (the venue's
idempotency key), 429/503 responses honor `Retry-After`, and a
`session_closed` refusal waits instead of spamming. Equity is logged
every minute, and touching the kill-switch file flattens the book
and stops the bot.

## Running it

Sandbox entrypoint (copies `PREDICTED.json` to `/output`):

```sh
python3 main.py
```

Live bot, on your own machine during NYSE hours. `COMMIT8` is the
first 8 hex characters of the submitted commit, and the API key is
read from `CT_API_KEY` / `PREDICTED_API_KEY` or from the JSON file in
`PREDICTED_KEY_FILE` (default `~/.private/predicted-stocks.json`) -
it is never printed or committed:

```sh
COMMIT8=<commit8> python3 bot.py
```

Offline checks that place no orders:

```sh
python3 bot.py --selftest   # lock / trailing / stop / sizing logic
python3 bot.py --dry-run    # print the session plan, no network
```

Useful environment overrides: `GROSS_PCT`, `LOCK_PCT`,
`TRAIL_TRIGGER_PCT`, `TRAIL_GIVEBACK_PP`, `HARD_STOP_PCT`,
`MAX_TRANCHE`, `NORTHSTAR_STATE_FILE`, `NORTHSTAR_LOG_FILE`,
`NORTHSTAR_KILL_FILE`. State, logs, and the kill-switch default to
`~/.private/`, outside this repository.

## Files

- `main.py` - sandbox entrypoint; byte-identical copy of
  `PREDICTED.json` into the output directory.
- `bot.py` - the live trading bot (Python 3.13 standard library only).
- `PREDICTED.json` - bind-by-receipt file linking this entry to its
  predicted.gg agent.

Built for the [make.fun](https://make.fun) predicted-stocks-week-01
bounty. Paper trading only; nothing here is financial advice.
