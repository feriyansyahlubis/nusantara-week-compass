#!/usr/bin/env python3
"""Nusantara Week Compass — autonomous US equities basket bot for predicted.gg.

Strategy (built for a gamma=10 MPPM score over five NYSE sessions, where a
negative day is punished far more than a positive day is rewarded):

* Diversified liquid ETF basket (SPY/QQQ/IWM/DIA), long only, target
  exposure ~70% of equity, entered in staged slices so the book is never
  committed all at once at the open.
* Intraday trend gate from public quotes (the venue returns no quotes):
  only enter/add while the basket trades above its session open and at or
  above a VWAP proxy. Never chase a deep-red basket.
* Daily profit bank: flatten and sit in cash for the rest of the session
  once equity is up ~+0.7% on the day. Daily stop: flatten and stop for
  the day at ~-0.5%. Trailing lock once the day has been up enough.
* Flat before every close (flatten starts ~15 minutes before the bell),
  so no overnight gap risk is carried between scored sessions.

Fail-safes: an flock prevents double ticks, state is persisted atomically
with a backup, the order counter is persisted *before* an order is sent,
an order whose outcome is unknown is resolved by querying its
client_order_id (never blindly resent), unreadable account/positions mean
no new buys, and every race order is tagged mf1.<commit8>.<n>.

Environment:
  MF_CREDS     path to credentials JSON (default ~/.makefun/predicted-stocks-week-01.json)
  MF_STATE     path to state JSON (default: bot-state.json next to this file's
               parent directory layout used by the operator; see README)
  MF_COMMIT8   8-hex commit prefix used in client_order_id tags (required
               for live buys)
  MF_DRY_RUN   "1" = read-only: print the plan, send no orders
  MF_NOW_UTC   optional ISO timestamp override, for dry-run testing only

Standard library only. Python 3.11+.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_BASE = "https://predicted.gg"
USER_AGENT = "nusantara-week-compass/1.0"

# --- Strategy parameters -------------------------------------------------
BASKET = {"SPY": 0.35, "QQQ": 0.30, "IWM": 0.20, "DIA": 0.15}  # of target
TARGET_EXPOSURE = 0.70          # fraction of equity at full build
MAX_EXPOSURE = 0.82             # hard cap on long market value / equity
MAX_ORDER_FRACTION = 0.12       # per-order cap (venue cap is 25% of equity)
MIN_ORDER_USD = 500.0
ENTRY_START_MIN = 10            # wait this long after the open for a trend
# Staged build: (minutes after open, fraction of target exposure desired)
BUILD_STEPS = [(10, 0.25), (35, 0.50), (60, 0.75), (90, 1.00)]
NO_NEW_ENTRY_MIN_TO_CLOSE = 35
FLATTEN_MIN_TO_CLOSE = 15
BANK_DAY_RETURN = 0.007         # +0.7% day -> bank it, cash rest of day
STOP_DAY_RETURN = -0.005        # -0.5% day -> flatten, stop for the day
TRAIL_ARM_RETURN = 0.004        # trailing lock arms after +0.4% day peak
TRAIL_GIVEBACK = 0.0035         # ...and fires on a 0.35% giveback from peak
TREND_MAX_RED = -0.0035         # basket below -0.35% vs open: no entries
SYMBOL_MAX_RED = -0.006         # skip a symbol down more than -0.6% vs open
MIN_BUY_GAP_SEC = 12 * 60       # per-symbol minimum gap between buys

# Regular NYSE sessions inside the race window (UTC). 2026-12-26 is a
# Saturday and 2026-12-28 the following Monday; both are listed and the
# fresh-quote gate decides which one is a real trading day, so the bot
# trades whichever sessions actually open and never trades a stale tape.
SESSIONS = [
    ("2026-12-23", "14:30", "21:00"),
    ("2026-12-24", "14:30", "18:00"),  # early close
    ("2026-12-26", "14:30", "21:00"),
    ("2026-12-28", "14:30", "21:00"),
    ("2026-12-29", "14:30", "21:00"),
    ("2026-12-30", "14:30", "21:00"),
]


def log(msg: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {msg}", flush=True)


def parse_hm(day: str, hm: str) -> datetime:
    return datetime.strptime(f"{day} {hm}", "%Y-%m-%d %H:%M").replace(
        tzinfo=timezone.utc
    )


def effective_now() -> datetime:
    override = os.environ.get("MF_NOW_UTC", "").strip()
    if override:
        return datetime.fromisoformat(override.replace("Z", "+00:00")).astimezone(
            timezone.utc
        )
    return datetime.now(timezone.utc)


def current_session(now: datetime):
    """Return (day, open_dt, close_dt) if now is inside a session window.

    A 60-minute tail after the close is included so a missed flatten can
    still be attempted; entries are separately gated by minutes-to-close.
    """
    for day, open_hm, close_hm in SESSIONS:
        open_dt, close_dt = parse_hm(day, open_hm), parse_hm(day, close_hm)
        if open_dt <= now <= close_dt + timedelta(minutes=60):
            return day, open_dt, close_dt
    return None


# --- State ---------------------------------------------------------------
class State:
    def __init__(self, path: Path):
        self.path = path
        self.data = {
            "counter": 0,
            "day": None,
            "day_start_equity": None,
            "day_peak_equity": None,
            "halted_day": None,
            "last_buy_at": {},
            "pending": {},  # client_order_id -> {body, sent_at}
        }
        if path.exists():
            try:
                loaded = json.loads(path.read_text())
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except Exception as exc:  # corrupt state: fall back to backup
                backup = path.with_suffix(path.suffix + ".bak")
                log(f"state unreadable ({exc}); trying backup {backup}")
                if backup.exists():
                    self.data.update(json.loads(backup.read_text()))
                else:
                    raise

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            shutil.copyfile(self.path, self.path.with_suffix(self.path.suffix + ".bak"))
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True))
        os.replace(tmp, self.path)


# --- Venue API -----------------------------------------------------------
class Venue:
    def __init__(self, api_key: str):
        self.api_key = api_key

    def call(self, method: str, path: str, body=None, timeout=20):
        """Return (status, parsed_json_or_None). Network errors raise.

        GETs are retried with backoff (the venue intermittently drops
        connections); POSTs are never blindly retried — an unknown POST
        outcome is resolved by querying its client_order_id instead.
        """
        data = json.dumps(body).encode() if body is not None else None
        attempts = 4 if method == "GET" else 1
        last_exc = None
        for attempt in range(attempts):
            req = urllib.request.Request(
                API_BASE + path,
                data=data,
                method=method,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": USER_AGENT,
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode()
                    return resp.status, (json.loads(raw) if raw else None)
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode(errors="replace")
                try:
                    return exc.code, json.loads(raw)
                except Exception:
                    return exc.code, {"code": "http_error", "message": raw[:300]}
            except Exception as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    time.sleep(1.5 * (attempt + 1))
        raise last_exc

    def account(self):
        status, payload = self.call("GET", "/v1/account")
        if status != 200 or not isinstance(payload, dict):
            raise RuntimeError(f"account unreadable: HTTP {status} {payload}")
        return payload

    def positions(self):
        status, payload = self.call("GET", "/v1/positions")
        if status != 200 or not isinstance(payload, dict):
            raise RuntimeError(f"positions unreadable: HTTP {status} {payload}")
        return payload.get("items", [])

    def open_orders(self):
        status, payload = self.call("GET", "/v1/orders?status=open&limit=200")
        if status != 200 or not isinstance(payload, dict):
            raise RuntimeError(f"open orders unreadable: HTTP {status} {payload}")
        return payload.get("items", [])

    def find_order(self, client_order_id: str):
        query = urllib.parse.urlencode({"client_order_id": client_order_id})
        status, payload = self.call("GET", f"/v1/orders?{query}")
        if status != 200 or not isinstance(payload, dict):
            return None
        items = payload.get("items", [])
        return items[0] if items else None


# --- Public quotes (Yahoo chart; venue returns no quotes) ----------------
def fetch_intraday(symbol: str):
    """Return dict(open, last, vwap, last_bar_ts) from 5-minute bars, or None."""
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        "?interval=5m&range=1d&includePrePost=false"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode())
        result = payload["chart"]["result"][0]
        stamps = result["timestamp"]
        quote = result["indicators"]["quote"][0]
        bars = [
            (ts, o, h, l, c, v)
            for ts, o, h, l, c, v in zip(
                stamps,
                quote["open"],
                quote["high"],
                quote["low"],
                quote["close"],
                quote["volume"],
            )
            if None not in (o, h, l, c)
        ]
        if not bars:
            return None
        day_open = bars[0][1]
        last = bars[-1][4]
        pv = sum(((h + l + c) / 3.0) * (v or 0) for _, _, h, l, c, v in bars)
        vol = sum(v or 0 for *_, v in bars)
        vwap = pv / vol if vol else last
        return {
            "open": day_open,
            "last": last,
            "vwap": vwap,
            "last_bar_ts": bars[-1][0],
            "day_return": last / day_open - 1.0,
        }
    except Exception as exc:
        log(f"quote fetch failed for {symbol}: {exc}")
        return None


def trend_gate(quotes: dict, now: datetime, dry_run: bool):
    """(ok, reason). Basket = SPY/QQQ average day return vs open and VWAP."""
    core = [quotes[s] for s in ("SPY", "QQQ") if quotes.get(s)]
    if len(core) < 2:
        return False, "core quotes unavailable"
    fresh_cutoff = now.timestamp() - 20 * 60
    if not dry_run and any(q["last_bar_ts"] < fresh_cutoff for q in core):
        return False, "core quotes stale"
    basket_ret = sum(q["day_return"] for q in core) / len(core)
    above_vwap = all(q["last"] >= q["vwap"] * 0.999 for q in core)
    if basket_ret < TREND_MAX_RED:
        return False, f"basket red {basket_ret:+.3%} vs open"
    if basket_ret <= 0:
        return False, f"basket not above open ({basket_ret:+.3%})"
    if not above_vwap:
        return False, "basket below VWAP proxy"
    return True, f"basket {basket_ret:+.3%} vs open, above VWAP proxy"


# --- Order placement -----------------------------------------------------
class Trader:
    def __init__(self, venue: Venue, state: State, commit8: str, dry_run: bool):
        self.venue = venue
        self.state = state
        self.commit8 = commit8
        self.dry_run = dry_run
        self._dry_counter = int(state.data.get("counter", 0))

    def next_client_order_id(self) -> str:
        if self.dry_run:
            self._dry_counter += 1
            return f"mf1.{self.commit8}.{self._dry_counter}"
        self.state.data["counter"] = int(self.state.data.get("counter", 0)) + 1
        # Persist the counter BEFORE sending so a crash can never reuse an id.
        self.state.save()
        return f"mf1.{self.commit8}.{self.state.data['counter']}"

    def place(self, body: dict) -> str:
        """Send one order. Returns accepted|refused|unknown|dry-run."""
        client_order_id = self.next_client_order_id()
        body = {"client_order_id": client_order_id, **body}
        label = (
            f"{body['side']} {body['symbol']} "
            f"{body.get('notional') or body.get('qty')} [{client_order_id}]"
        )
        if self.dry_run:
            log(f"DRY-RUN would place {label}: {json.dumps(body)}")
            return "dry-run"
        try:
            status, payload = self.venue.call("POST", "/v1/orders", body)
        except Exception as exc:
            # Outcome unknown: record and resolve by query next tick.
            self.state.data["pending"][client_order_id] = {
                "body": body,
                "sent_at": time.time(),
                "error": str(exc),
            }
            self.state.save()
            log(f"order outcome UNKNOWN {label}: {exc}")
            return "unknown"
        if status in (200, 202) and isinstance(payload, dict) and "order" in payload:
            order = payload["order"]
            log(
                f"order accepted {label}: id={order.get('id')} "
                f"status={order.get('status')} filled_qty={order.get('filled_qty')}"
            )
            return "accepted"
        log(f"order refused {label}: HTTP {status} {json.dumps(payload)[:400]}")
        return "refused"

    def resolve_pending(self) -> None:
        pending = self.state.data.get("pending", {})
        for client_order_id in list(pending):
            try:
                found = self.venue.find_order(client_order_id)
            except Exception as exc:
                log(f"pending resolve failed for {client_order_id}: {exc}")
                continue
            if found:
                log(
                    f"pending {client_order_id} resolved: venue order "
                    f"{found.get('id')} status={found.get('status')}"
                )
            else:
                log(
                    f"pending {client_order_id} not found at venue; "
                    "treating as never accepted, strategy will re-decide"
                )
            del pending[client_order_id]
        if pending is not self.state.data.get("pending"):
            self.state.data["pending"] = pending
        self.state.save()


def flatten(trader: Trader, positions: list, reason: str) -> None:
    longs = [p for p in positions if float(p.get("qty", 0)) > 0]
    if not longs:
        log(f"flatten ({reason}): already flat")
        return
    log(f"flatten ({reason}): selling {len(longs)} position(s)")
    for pos in longs:
        trader.place(
            {
                "symbol": pos["symbol"],
                "asset_class": "stock",
                "side": "sell",
                "qty": str(pos["qty"]),  # exact qty string from the venue
                "type": "market",
                "time_in_force": "day",
                "position_effect": "close",
            }
        )


def main() -> int:
    dry_run = os.environ.get("MF_DRY_RUN", "") == "1"
    now = effective_now()
    session = current_session(now)
    if session is None:
        log(f"outside session windows ({now.isoformat()}); no orders")
        return 0
    day, open_dt, close_dt = session
    minutes_after_open = (now - open_dt).total_seconds() / 60.0
    minutes_to_close = (close_dt - now).total_seconds() / 60.0
    log(
        f"session {day}: {minutes_after_open:.0f}m after open, "
        f"{minutes_to_close:.0f}m to close, dry_run={dry_run}"
    )

    creds_path = Path(
        os.environ.get(
            "MF_CREDS", str(Path.home() / ".makefun" / "predicted-stocks-week-01.json")
        )
    ).expanduser()
    state_path = Path(
        os.environ.get(
            "MF_STATE",
            str(
                Path.home()
                / "workspace/makefun/predicted-stocks-week-01/bot-state.json"
            ),
        )
    ).expanduser()
    commit8 = os.environ.get("MF_COMMIT8", "").strip().lower()
    commit8_ok = bool(re.fullmatch(r"[0-9a-f]{8}", commit8))
    if not commit8_ok:
        log("WARNING: MF_COMMIT8 missing/invalid; live buys are disabled")
        commit8 = commit8 if commit8 else "00000000"

    # Anti double-tick lock for the whole run.
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = open(state_path.with_suffix(state_path.suffix + ".lock"), "a+")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another tick holds the lock; exiting")
        return 0

    state = State(state_path)
    try:
        creds = json.loads(creds_path.read_text())
        api_key = creds["api_key"]
    except Exception as exc:
        log(f"credentials unreadable at {creds_path}: {exc}; no orders")
        return 1
    venue = Venue(api_key)
    trader = Trader(venue, state, commit8, dry_run)

    if not dry_run:
        trader.resolve_pending()

    try:
        account = venue.account()
        positions = venue.positions()
    except Exception as exc:
        log(f"account/positions unreadable ({exc}); no new buys, exiting")
        return 1

    equity = float(account["equity"])
    cash = float(account["cash"])
    long_mv = float(account.get("long_market_value", 0) or 0)
    log(
        f"equity={equity:.2f} cash={cash:.2f} long_mv={long_mv:.2f} "
        f"positions={[(p['symbol'], p['qty']) for p in positions]}"
    )

    # Day rollover bookkeeping.
    if state.data.get("day") != day:
        state.data.update(
            day=day,
            day_start_equity=equity,
            day_peak_equity=equity,
            halted_day=None,
            last_buy_at={},
        )
        state.save()
        log(f"new session day {day}: day_start_equity={equity:.2f}")
    day_start = float(state.data["day_start_equity"] or equity)
    peak = max(float(state.data.get("day_peak_equity") or equity), equity)
    state.data["day_peak_equity"] = peak
    state.save()
    day_ret = equity / day_start - 1.0 if day_start else 0.0
    peak_ret = peak / day_start - 1.0 if day_start else 0.0
    halted = state.data.get("halted_day") == day
    log(f"day_ret={day_ret:+.3%} peak_ret={peak_ret:+.3%} halted={halted}")

    # Risk exits first: close, bank, stop, trailing lock.
    exit_reason = None
    if minutes_to_close <= FLATTEN_MIN_TO_CLOSE:
        exit_reason = f"pre-close flatten ({minutes_to_close:.0f}m to close)"
    elif day_ret >= BANK_DAY_RETURN:
        exit_reason = f"daily profit bank hit ({day_ret:+.3%})"
    elif day_ret <= STOP_DAY_RETURN:
        exit_reason = f"daily stop hit ({day_ret:+.3%})"
    elif peak_ret >= TRAIL_ARM_RETURN and day_ret <= peak_ret - TRAIL_GIVEBACK:
        exit_reason = (
            f"trailing lock (peak {peak_ret:+.3%}, now {day_ret:+.3%})"
        )
    if exit_reason:
        flatten(trader, positions, exit_reason)
        if minutes_to_close > FLATTEN_MIN_TO_CLOSE:
            state.data["halted_day"] = day  # bank/stop/trail: done for today
            state.save()
        return 0
    if halted:
        log("halted for today (bank/stop/trail earlier); staying in cash")
        return 0
    if minutes_after_open < ENTRY_START_MIN:
        log("waiting for opening trend to form; no entries yet")
        return 0
    if minutes_to_close < NO_NEW_ENTRY_MIN_TO_CLOSE:
        log("too close to the close for new entries")
        return 0
    if not commit8_ok and not dry_run:
        log("MF_COMMIT8 invalid: refusing live buys (tag ratio protection)")
        return 1

    quotes = {symbol: fetch_intraday(symbol) for symbol in BASKET}
    ok, reason = trend_gate(quotes, now, dry_run)
    log(f"trend gate: {'OPEN' if ok else 'CLOSED'} — {reason}")
    if not ok:
        return 0

    desired_fraction = 0.0
    for step_min, fraction in BUILD_STEPS:
        if minutes_after_open >= step_min:
            desired_fraction = fraction
    if desired_fraction <= 0:
        return 0
    if long_mv >= MAX_EXPOSURE * equity:
        log("exposure cap reached; no adds")
        return 0

    try:
        open_orders = venue.open_orders()
    except Exception as exc:
        log(f"open orders unreadable ({exc}); no new buys")
        return 1
    symbols_with_open = {
        o["symbol"]
        for o in open_orders
        if str(o.get("client_order_id", "")).startswith("mf1.")
    }
    held_value = {}
    for pos in positions:
        mv = pos.get("market_value")
        if mv is None and quotes.get(pos["symbol"]):
            mv = float(pos["qty"]) * quotes[pos["symbol"]]["last"]
        held_value[pos["symbol"]] = float(mv or 0)

    for symbol, weight in BASKET.items():
        quote = quotes.get(symbol)
        if not quote:
            log(f"{symbol}: no quote, skipping")
            continue
        if quote["day_return"] < SYMBOL_MAX_RED:
            log(f"{symbol}: down {quote['day_return']:+.3%} vs open, skipping")
            continue
        if symbol in symbols_with_open:
            log(f"{symbol}: tagged order already open, skipping")
            continue
        last_buy = float(state.data.get("last_buy_at", {}).get(symbol, 0))
        if time.time() - last_buy < MIN_BUY_GAP_SEC and not dry_run:
            log(f"{symbol}: buy gap not elapsed, skipping")
            continue
        desired = equity * TARGET_EXPOSURE * weight * desired_fraction
        deficit = desired - held_value.get(symbol, 0.0)
        if deficit < max(MIN_ORDER_USD, 0.008 * equity):
            log(
                f"{symbol}: held {held_value.get(symbol, 0):.0f} vs desired "
                f"{desired:.0f}; no slice needed"
            )
            continue
        notional = min(deficit, MAX_ORDER_FRACTION * equity, max(cash - 100.0, 0.0))
        if notional < MIN_ORDER_USD:
            log(f"{symbol}: notional {notional:.0f} below minimum, skipping")
            continue
        result = trader.place(
            {
                "symbol": symbol,
                "asset_class": "stock",
                "side": "buy",
                "notional": f"{notional:.2f}",
                "type": "market",
                "time_in_force": "day",
                "position_effect": "open",
            }
        )
        if result in ("accepted", "unknown", "dry-run"):
            state.data.setdefault("last_buy_at", {})[symbol] = time.time()
            state.save()
            cash -= notional
    return 0


if __name__ == "__main__":
    sys.exit(main())
