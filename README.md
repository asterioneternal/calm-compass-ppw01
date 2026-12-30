[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/asterioneternal/calm-compass-ppw01/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/asterioneternal/calm-compass-ppw01/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

Entry for [predicted-predictions-week-01](https://make.fun/bounty/predicted-predictions-week-01) on make.fun — $100, top 25 paid places.

# Calm Compass

Calm Compass is a Python 3.13 standard-library-only live bot for the
`predicted-predictions-week-01` Witnessed Ghost League window. It targets a
diversified basket of prediction contracts whose prices already imply a
near-certain outcome.

## Strategy

The bot paginates open, tradable, binary prediction contracts. For each
contract it reads the market, derives bid/ask mid and spread, and keeps only
contracts with a high-side mid in `[0.90, 0.985]`, spread at most `0.03`,
liquidity at least `5000`, and no severe recent collapse. It pairs both sides
of an event, selects the expensive market-consensus side, keeps at most one
side per event, and ranks nearer expiries higher.

The portfolio targets the top 18 events at up to 3.5% of equity each and a
maximum 65% deployed. Orders are marketable GTC limits at the ask, rounded to
the instrument increment, and require the exchange minimum quantity. Existing
positions can be laddered toward target notional when price has risen. Every
order is checked against the 25%-of-equity single-order cap before submission.

Risk controls include a persistent peak-equity drawdown pause, conservative
skips for close-only or extreme-decline markets, open-order checks with a
2-cent replace threshold, retries for transient HTTP failures, 30-second
timeouts, and a catch-all tick loop.

## Gates

- Prediction asset class only.
- One order at most 25% of equity.
- Total deployment target at most 65% of equity.
- At most one side per event.
- At least 80% of accepted orders use `mf1.<commit8>.<n>`.
- Monotonic counter persisted atomically and protected by `fcntl` where available.
- Drawdown guard pauses all buying.
- Dry-run gates all order mutations and logs intended actions.

## Run

Required environment variables:

- `CT_API_KEY`: Predicted API key. Never commit this value.
- `RACE_COMMIT8`: Eight-character race identifier used in order tags.

Common environment variables:

- `POLL_SECONDS`: Poll interval; default `600`.
- `MAX_DD`: Drawdown threshold; default `0.05`.
- `TOP_MARKETS`: Ranked event count; default `18`.
- `PER_MARKET_PCT`: Target notional per event; default `0.035`.
- `DEPLOY_PCT`: Maximum deployed equity fraction; default `0.65`.
- `ONCE`: Set to `1` for one tick.
- `STATE_DIR`: State directory; default `/tmp/calm-compass-ahfx`.
- `ORDER_COUNTER_FILE`: Counter file; defaults under `STATE_DIR`.
- `PREDICTED_API_BASE`: API base URL override.

Run one live tick:

```sh
CT_API_KEY=... RACE_COMMIT8=... ONCE=1 python3 strategy/bot.py
```

Run a read-only smoke tick:

```sh
DRY_READ_ONLY=1 ONCE=1 python3 strategy/bot.py
```

## Monitoring

The window snapshot is available at:

<https://api.predicted.gg/v1/instruments?asset_class=prediction&resolution_status=open>

The bot writes decisions to:

```sh
tail -f /tmp/calm-compass-ahfx/bot.log
```

The latest account/position snapshot is:

```sh
cat /tmp/calm-compass-ahfx/positions-snapshot.json
```

Set `STATE_DIR` to inspect another run. State files are JSON and written via
temporary files plus atomic rename.

## Submission Notes

TODO: add final submission notes before the race closes.
