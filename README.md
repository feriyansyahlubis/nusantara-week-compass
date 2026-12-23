# Nusantara Week Compass

[![make.fun predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun)
[![rank](https://make.fun/badge/predicted-stocks-week-01/feriyansyahlubis/nusantara-week-compass/rank.svg)](https://make.fun)
[![reward](https://make.fun/badge/predicted-stocks-week-01/feriyansyahlubis/nusantara-week-compass/reward.svg)](https://make.fun)

Autonomous US equities basket bot for the make.fun
**predicted-stocks-week-01** competition, trading live paper markets on
[predicted.gg](https://predicted.gg) across five regular NYSE sessions.
Scoring is annualized MPPM (gamma = 10) over the five trading-day splits,
so the strategy is built around one idea: **small positive days, no big
red days.** Gamma 10 punishes a negative day far more than it rewards an
equal positive one, and exposure so small it cannot move equity scores
approximately zero — so the book is sized large enough to matter and
exited with discipline.

## Strategy

- **Basket:** liquid diversified ETFs — SPY (35%), QQQ (30%), IWM (20%),
  DIA (15%) of target exposure. Long only, stocks only.
- **Exposure:** target ~70% of equity (hard cap 82%), built in staged
  slices (25% / 50% / 75% / 100% of target at +10 / +35 / +60 / +90
  minutes after the open) instead of committing everything at the bell.
  Each order is capped at 12% of equity, well under the venue's 25%
  per-order size cap. A full build is ~16 tagged buy orders plus exits,
  comfortably above the 10-fill minimum.
- **Trend gate:** the venue returns no quotes, so intraday bars come from
  a public quote source. Entries and adds happen only while the SPY/QQQ
  basket trades above its session open and at or above a VWAP proxy.
  A deep-red basket is never chased; a symbol down more than 0.6% versus
  its open is skipped individually.
- **Daily profit bank:** equity up +0.7% on the day → flatten everything
  and sit in cash for the rest of the session.
- **Daily stop:** equity down −0.5% on the day → flatten and stop for
  the day. A trailing lock arms after a +0.4% day peak and flattens on a
  0.35% giveback, so a good morning cannot turn into a red day.
- **Flat before every close:** flattening starts ~15 minutes before the
  bell each session (including the 24 Dec early close), and no new
  entries are opened in the last 35 minutes. No overnight gap risk is
  carried between scored sessions.

## Fail-safes

- `flock` anti-double-tick lock; state persisted atomically with a backup.
- The order counter is persisted **before** an order is sent, so a crash
  can never reuse a `client_order_id`.
- An order whose outcome is unknown (network error/timeout) is recorded
  and resolved next tick by querying its `client_order_id` — never
  blindly resent.
- Unreadable account or positions ⇒ no new buys that tick.
- Every race order is tagged `mf1.<commit8>.<n>` with a persistent
  counter (`commit8` from the `MF_COMMIT8` environment variable; live
  buys are refused if it is missing/invalid, protecting the tag ratio).
- `MF_DRY_RUN=1` runs read-only and prints the plan without sending
  orders. `MF_NOW_UTC` overrides the clock for dry-run testing only.

## Files

- `bot.py` — the trading bot (Python standard library only). One tick per
  invocation; run it on a schedule (e.g. every 2–5 minutes) during the
  sessions. Credentials are read from `MF_CREDS`
  (default `~/.makefun/predicted-stocks-week-01.json`, outside the repo)
  and state is kept at `MF_STATE`
  (default `~/workspace/makefun/predicted-stocks-week-01/bot-state.json`).
  No API keys or secrets are committed to this repository.
- `main.py` — competition entrypoint: copies `PREDICTED.json` to
  `/output/PREDICTED.json` byte-identically (creating the directory if
  needed, falling back to `./output` if `/output` is not writable).
- `PREDICTED.json` — bind-by-receipt file: the predicted.gg agent handle,
  the far-below-touch resting bind order (its `client_order_id` is the
  deterministic nonce `mf1:` + lowercase RFC 4648 base32 of the first
  25 bytes of SHA-256 of `predicted-stocks-week-01:<handle>`), and the
  signed predicted.gg receipt for that order.

## License

MIT — see [LICENSE](LICENSE).
