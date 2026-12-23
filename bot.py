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
(fsync + backup), the order counter and a write-ahead pending record are
persisted *before* an order is sent, an order whose outcome is unknown
(network error, timeout, venue 5xx, or a malformed success payload) is
resolved by querying its client_order_id and is only declared "never
accepted" after a grace period (never blindly resent, and no new buys
while any outcome is unresolved), unreadable/malformed account or
positions mean no new buys, flatten never duplicates an already-open or
unresolved closing order and splits oversized closes under the venue's
per-order cap, dry-run never mutates persisted state, the clock override
is honoured only in dry-run, and every race order is tagged
mf1.<commit8>.<n>.

Environment:
  MF_CREDS     path to credentials JSON (default ~/.makefun/predicted-stocks-week-01.json)
  MF_STATE     path to state JSON (default: bot-state.json next to this file's
               parent directory layout used by the operator; see README)
  MF_COMMIT8   8-hex commit prefix used in client_order_id tags (required
               for live buys)
  MF_DRY_RUN   "1" = read-only: print the plan, send no orders, persist nothing
  MF_NOW_UTC   optional ISO timestamp override, honoured only with MF_DRY_RUN=1

Standard library only. Python 3.11+.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path

API_BASE = "https://predicted.gg"
USER_AGENT = "nusantara-week-compass/1.0"

# --- Strategy parameters -------------------------------------------------
BASKET = {"SPY": 0.35, "QQQ": 0.30, "IWM": 0.20, "DIA": 0.15}  # of target
TARGET_EXPOSURE = 0.70          # fraction of equity at full build
MAX_EXPOSURE = 0.80             # hard cap on long market value / equity
MAX_ORDER_FRACTION = 0.12       # per-order cap (venue cap is 25% of equity)
VENUE_VOLUME_FRACTION = 0.10    # venue per-order cap: 10% of session volume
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
QUOTE_MAX_AGE_SEC = 15 * 60     # 5m bars: older than this is a stale tape
PENDING_GRACE_SEC = 180         # unknown order: not-found is only believed
                                # after this long (venue query lag guard)
OPEN_ORDERS_LIMIT = 200         # page size; a full page means unverifiable

# The five regular NYSE sessions inside the race window (UTC):
# Wed 23 Dec full session, Thu 24 Dec early close, Fri 25 Dec closed
# (Christmas), Sat 26 / Sun 27 Dec weekend (closed), then Mon 28,
# Tue 29 and Wed 30 Dec full sessions. Exactly five sessions; there is
# deliberately no 26 Dec entry — a Saturday window would let a stale
# Friday tape look tradeable and would corrupt the day baseline/halt
# bookkeeping for the real Monday session.
SESSIONS = [
    ("2026-12-23", "14:30", "21:00"),
    ("2026-12-24", "14:30", "18:00"),  # early close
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


def effective_now(dry_run: bool) -> datetime:
    """Wall clock, except MF_NOW_UTC which is honoured in dry-run only.

    A stray MF_NOW_UTC left in a live cron environment must never make the
    live bot trade against a fictional clock.
    """
    override = os.environ.get("MF_NOW_UTC", "").strip()
    if override and dry_run:
        return datetime.fromisoformat(override.replace("Z", "+00:00")).astimezone(
            timezone.utc
        )
    if override:
        log("WARNING: MF_NOW_UTC set but ignored outside dry-run")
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


def _finite_float(value):
    """float(value) if it is a real, finite number, else None."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


# --- State ---------------------------------------------------------------
class State:
    """Persisted bot state: counter, day baseline/peak/halt, pending orders.

    In dry-run the state is read-only: save() is a no-op, so a simulated
    tick can never roll the persisted day forward, set a halt, or burn
    buy-gap timestamps that a later live tick would then trust.
    """

    def __init__(self, path: Path, read_only: bool = False):
        self.path = path
        self.read_only = read_only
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
            loaded = self._load_json(path)
            if loaded is None:
                backup = path.with_suffix(path.suffix + ".bak")
                log(f"state unreadable; trying backup {backup}")
                loaded = self._load_json(backup)
                if loaded is None:
                    raise RuntimeError(
                        f"state and backup both unreadable ({path}); "
                        "refusing to trade with unknown counter/halt"
                    )
            self.data.update(loaded)
        self._sanitize()

    @staticmethod
    def _load_json(path: Path):
        try:
            loaded = json.loads(path.read_text())
        except Exception:
            return None
        return loaded if isinstance(loaded, dict) else None

    def _sanitize(self) -> None:
        """Coerce persisted fields to safe types; never crash mid-tick on
        a hand-edited or partially-written state file."""
        counter = self.data.get("counter")
        self.data["counter"] = (
            int(counter)
            if isinstance(counter, (int, float))
            and not isinstance(counter, bool)
            and math.isfinite(counter)
            and counter > 0
            else 0
        )
        for key in ("day", "halted_day"):
            if not isinstance(self.data.get(key), str):
                self.data[key] = None
        for key in ("day_start_equity", "day_peak_equity"):
            value = _finite_float(self.data.get(key))
            self.data[key] = value if value is not None and value > 0 else None
        last_buy = self.data.get("last_buy_at")
        self.data["last_buy_at"] = (
            {
                str(sym): clean_ts
                for sym, raw_ts in last_buy.items()
                if (clean_ts := _finite_float(raw_ts)) is not None and clean_ts > 0
            }
            if isinstance(last_buy, dict)
            else {}
        )
        pending = self.data.get("pending")
        self.data["pending"] = (
            {
                str(cid): rec
                for cid, rec in pending.items()
                if isinstance(rec, dict) and isinstance(rec.get("body"), dict)
            }
            if isinstance(pending, dict)
            else {}
        )

    def save(self) -> None:
        if self.read_only:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Only back up a main file that still parses: copying a corrupt
        # main over a good backup would destroy the recovery copy.
        if self.path.exists() and self._load_json(self.path) is not None:
            shutil.copyfile(self.path, self.path.with_suffix(self.path.suffix + ".bak"))
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with open(tmp, "w") as fh:
            fh.write(json.dumps(self.data, indent=2, sort_keys=True))
            fh.flush()
            os.fsync(fh.fileno())  # counter must survive a power loss
        os.replace(tmp, self.path)
        try:  # fsync the directory so the rename itself is durable
            dir_fd = os.open(self.path.parent, os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass


# --- Venue API -----------------------------------------------------------
class Venue:
    def __init__(self, api_key: str):
        self.api_key = api_key

    def call(self, method: str, path: str, body=None, timeout=20):
        """Return (status, parsed_json_or_None). Network errors raise.

        GETs are retried with backoff on connection drops and on
        429/5xx (honouring a capped Retry-After); POSTs are never
        blindly retried — an unknown POST outcome is resolved by
        querying its client_order_id instead.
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
                    payload = json.loads(raw)
                except Exception:
                    payload = {"code": "http_error", "message": raw[:300]}
                retryable = exc.code == 429 or exc.code >= 500
                if method == "GET" and retryable and attempt + 1 < attempts:
                    delay = 1.5 * (attempt + 1)
                    retry_after = _finite_float(
                        exc.headers.get("Retry-After") if exc.headers else None
                    )
                    if retry_after is not None:
                        delay = min(max(retry_after, delay), 10.0)
                    log(f"GET {path} HTTP {exc.code}; retrying in {delay:.1f}s")
                    time.sleep(delay)
                    continue
                return exc.code, payload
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
        items = payload.get("items")
        if not isinstance(items, list):
            raise RuntimeError(f"positions malformed: {payload!r:.200}")
        return items

    def open_orders(self):
        status, payload = self.call(
            "GET", f"/v1/orders?status=open&limit={OPEN_ORDERS_LIMIT}"
        )
        if status != 200 or not isinstance(payload, dict):
            raise RuntimeError(f"open orders unreadable: HTTP {status} {payload}")
        items = payload.get("items")
        if not isinstance(items, list):
            raise RuntimeError(f"open orders malformed: {payload!r:.200}")
        return items

    def find_order(self, client_order_id: str):
        query = urllib.parse.urlencode({"client_order_id": client_order_id})
        status, payload = self.call("GET", f"/v1/orders?{query}")
        if status != 200 or not isinstance(payload, dict):
            return None
        items = payload.get("items", [])
        return items[0] if items else None


# --- Public quotes (Yahoo chart; venue returns no quotes) ----------------
def fetch_intraday(symbol: str):
    """Return dict(open, last, vwap, last_bar_ts, day_return,
    dollar_volume) from 5-minute bars, or None.

    Bars with non-finite or non-positive prices are dropped outright:
    a NaN close would otherwise slip past every `<` comparison in the
    trend/per-symbol gates and authorise a buy on garbage data.
    """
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
        bars = []
        for ts, o, h, l, c, v in zip(
            stamps,
            quote["open"],
            quote["high"],
            quote["low"],
            quote["close"],
            quote["volume"],
        ):
            prices = [_finite_float(x) for x in (o, h, l, c)]
            ts_f = _finite_float(ts)
            if ts_f is None or any(p is None or p <= 0 for p in prices):
                continue
            vol = _finite_float(v)
            bars.append((ts_f, *prices, vol if vol is not None and vol > 0 else 0.0))
        bars.sort(key=lambda b: b[0])
        if not bars:
            return None
        day_open = bars[0][1]
        last = bars[-1][4]
        pv = sum(((h + l + c) / 3.0) * v for _, _, h, l, c, v in bars)
        vol = sum(v for *_, v in bars)
        vwap = pv / vol if vol else last
        return {
            "open": day_open,
            "last": last,
            "vwap": vwap,
            "first_bar_ts": bars[0][0],
            "last_bar_ts": bars[-1][0],
            "day_return": last / day_open - 1.0,
            "dollar_volume": pv,
        }
    except Exception as exc:
        log(f"quote fetch failed for {symbol}: {exc}")
        return None


def quote_fresh(quote, now: datetime, session_day: str) -> bool:
    """Live-quote validity: finite prices, bars from *this* session day
    (14:30–21:00 UTC shares the ET calendar date), and a last bar no
    older than QUOTE_MAX_AGE_SEC and not from the future."""
    if not quote:
        return False
    if any(
        _finite_float(quote.get(k)) is None or quote[k] <= 0
        for k in ("open", "last", "vwap")
    ):
        return False
    last_ts = _finite_float(quote.get("last_bar_ts"))
    if last_ts is None:
        return False
    bar_day = datetime.fromtimestamp(last_ts, timezone.utc).strftime("%Y-%m-%d")
    if bar_day != session_day:
        return False
    age = now.timestamp() - last_ts
    return -5 * 60 <= age <= QUOTE_MAX_AGE_SEC


def trend_gate(quotes: dict, now: datetime, dry_run: bool, session_day: str = ""):
    """(ok, reason). Basket = SPY/QQQ average day return vs open and VWAP."""
    core = [quotes[s] for s in ("SPY", "QQQ") if quotes.get(s)]
    if len(core) < 2:
        return False, "core quotes unavailable"
    if not dry_run and not all(quote_fresh(q, now, session_day) for q in core):
        return False, "core quotes stale or from another session day"
    if any(_finite_float(q.get("day_return")) is None for q in core):
        return False, "core quote day_return non-finite"
    basket_ret = sum(q["day_return"] for q in core) / len(core)
    above_vwap = all(q["last"] >= q["vwap"] * 0.999 for q in core)
    if basket_ret < TREND_MAX_RED:
        return False, f"basket red {basket_ret:+.3%} vs open"
    if basket_ret <= 0:
        return False, f"basket not above open ({basket_ret:+.3%})"
    if not above_vwap:
        return False, "basket below VWAP proxy"
    return True, f"basket {basket_ret:+.3%} vs open, above VWAP proxy"


def estimate_day_start(cash: float, positions: list, quotes: dict):
    """Reconstruct session-open equity: cash + holdings valued at their
    session open. Exact when no trade has happened yet today (the only
    situation in which the baseline is being set with positions held,
    e.g. a flatten failed yesterday or the bot starts mid-session);
    returns None if any holding cannot be valued at its open."""
    total = cash
    for pos in positions:
        qty = _finite_float(pos.get("qty"))
        quote = quotes.get(pos.get("symbol"))
        if qty is None or not quote or _finite_float(quote.get("open")) is None:
            return None
        total += qty * quote["open"]
    return total if total > 0 else None


def split_qty(qty_str: str, value_usd, cap_usd: float) -> list:
    """Split a closing quantity into chunks whose estimated value is at
    most cap_usd, preserving the exact Decimal total (the final chunk
    is the exact remainder). A single unsplit chunk returns the venue's
    original qty string untouched."""
    try:
        total = Decimal(str(qty_str))
    except InvalidOperation:
        return [str(qty_str)]
    value = _finite_float(value_usd)
    if (
        total <= 0
        or value is None
        or value <= cap_usd
        or cap_usd <= 0
    ):
        return [str(qty_str)]
    chunks_n = math.ceil(value / cap_usd)
    each = (total / chunks_n).quantize(Decimal("0.000000001"), rounding=ROUND_DOWN)
    if each <= 0:
        return [str(qty_str)]
    parts = [each] * (chunks_n - 1)
    remainder = total - each * (chunks_n - 1)
    if remainder <= 0:
        return [str(qty_str)]
    parts.append(remainder)
    return [format(p.normalize(), "f") for p in parts]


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
        """Send one order. Returns accepted|refused|unknown|dry-run.

        Live orders are write-ahead logged: the pending record (with the
        full body) is persisted before the POST, so a crash at any point
        after allocation leaves a resolvable record instead of an
        untracked possibly-accepted order. Definitive outcomes (accepted,
        or a 4xx refusal) clear the record; anything ambiguous — network
        error, timeout, venue 5xx/429, or a success status without an
        order payload — keeps it for resolution by client_order_id.
        """
        client_order_id = self.next_client_order_id()
        body = {"client_order_id": client_order_id, **body}
        label = (
            f"{body['side']} {body['symbol']} "
            f"{body.get('notional') or body.get('qty')} [{client_order_id}]"
        )
        if self.dry_run:
            log(f"DRY-RUN would place {label}: {json.dumps(body)}")
            return "dry-run"
        self.state.data.setdefault("pending", {})[client_order_id] = {
            "body": body,
            "sent_at": time.time(),
        }
        self.state.save()
        try:
            status, payload = self.venue.call("POST", "/v1/orders", body)
        except Exception as exc:
            log(f"order outcome UNKNOWN {label}: {exc}")
            return "unknown"
        if status in (200, 202) and isinstance(payload, dict) and "order" in payload:
            order = payload["order"] if isinstance(payload["order"], dict) else {}
            log(
                f"order accepted {label}: id={order.get('id')} "
                f"status={order.get('status')} filled_qty={order.get('filled_qty')}"
            )
            self._clear_pending(client_order_id)
            return "accepted"
        if 400 <= status < 500 and status != 429:
            log(f"order refused {label}: HTTP {status} {json.dumps(payload)[:400]}")
            self._clear_pending(client_order_id)
            return "refused"
        # 5xx / 429 / malformed success: the venue may or may not hold
        # this order. Keep the write-ahead record; resolve, don't resend.
        log(
            f"order outcome UNKNOWN {label}: HTTP {status} "
            f"{json.dumps(payload)[:400]}"
        )
        return "unknown"

    def _clear_pending(self, client_order_id: str) -> None:
        if self.state.data.get("pending", {}).pop(client_order_id, None) is not None:
            self.state.save()

    def resolve_pending(self, now_ts: float = None) -> dict:
        """Resolve write-ahead/unknown orders by client_order_id.

        Returns {symbol: {sides}} still unresolved. A not-found answer
        is only believed once the order is older than PENDING_GRACE_SEC:
        a venue query issued seconds after a timed-out POST may lag the
        acceptance, and believing it early would let the strategy place
        a duplicate. Until resolved, the caller blocks new buys.
        """
        now_ts = time.time() if now_ts is None else now_ts
        pending = self.state.data.get("pending", {})
        changed = False
        for client_order_id in list(pending):
            rec = pending[client_order_id]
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
                del pending[client_order_id]
                changed = True
                continue
            sent_at = _finite_float(rec.get("sent_at"))
            if sent_at is None:  # legacy/corrupt record: start the clock now
                rec["sent_at"] = now_ts
                sent_at = now_ts
                changed = True
            age = now_ts - sent_at
            if age >= PENDING_GRACE_SEC:
                log(
                    f"pending {client_order_id} not found at venue after "
                    f"{age:.0f}s; treating as never accepted, "
                    "strategy will re-decide"
                )
                del pending[client_order_id]
                changed = True
            else:
                log(
                    f"pending {client_order_id} not found yet "
                    f"(age {age:.0f}s < {PENDING_GRACE_SEC}s grace); "
                    "keeping unresolved, no new buys"
                )
        if changed:
            self.state.save()
        return self.pending_symbols()

    def pending_symbols(self) -> dict:
        """{symbol: {sides}} for every unresolved order in state."""
        out = {}
        for rec in self.state.data.get("pending", {}).values():
            body = rec.get("body", {})
            symbol, side = body.get("symbol"), body.get("side")
            if symbol and side:
                out.setdefault(symbol, set()).add(side)
        return out


def sanitize_positions(positions: list):
    """Split venue positions into (valid, malformed_count). A position
    without a usable symbol/qty makes total exposure unknowable, so the
    caller blocks new buys while still flattening the valid ones."""
    valid, malformed = [], 0
    for pos in positions:
        if (
            isinstance(pos, dict)
            and isinstance(pos.get("symbol"), str)
            and pos["symbol"]
            and _finite_float(pos.get("qty")) is not None
        ):
            valid.append(pos)
        else:
            malformed += 1
            log(f"malformed position record ignored for trading: {pos!r:.200}")
    return valid, malformed


def flatten(
    trader: Trader,
    positions: list,
    reason: str,
    open_orders=None,
    equity=None,
    quotes=None,
    pending=None,
) -> None:
    """Close every non-zero position (longs sell, shorts buy-to-close).

    Never duplicates a close that is already working: a symbol with an
    open closing order, or an unresolved (pending) closing order, is
    skipped this tick and retried next tick if still held — re-sending
    the full quantity every tick while a sell rests unfilled could
    overshoot into a short. (The resting bind order is a *buy*, so any
    open sell counts for a long; for a short only our tagged mf1. buys
    count, so the bind order can never block a buy-to-close.) Oversized
    closes are split so no single order exceeds MAX_ORDER_FRACTION of
    equity — a position that appreciated past the venue's 25% cap must
    still be exitable in full.
    """
    open_orders = open_orders or []
    quotes = quotes or {}
    pending = pending or {}
    held = [p for p in positions if _finite_float(p.get("qty")) not in (None, 0.0)]
    if not held:
        log(f"flatten ({reason}): already flat")
        return
    log(f"flatten ({reason}): closing {len(held)} position(s)")
    cap_usd = MAX_ORDER_FRACTION * equity if equity and equity > 0 else None
    for pos in held:
        symbol = pos["symbol"]
        qty = float(pos["qty"])
        close_side = "sell" if qty > 0 else "buy"
        if close_side in pending.get(symbol, set()):
            log(f"flatten: {symbol} close already pending/unresolved; skipping")
            continue
        working = any(
            isinstance(o, dict)
            and o.get("symbol") == symbol
            and o.get("side") == close_side
            and (
                close_side == "sell"
                or str(o.get("client_order_id", "")).startswith("mf1.")
            )
            for o in open_orders
        )
        if working:
            log(f"flatten: {symbol} close already open at venue; skipping")
            continue
        value = _finite_float(pos.get("market_value"))
        if value is None and quotes.get(symbol):
            value = abs(qty) * quotes[symbol]["last"]
        elif value is not None:
            value = abs(value)
        qty_str = str(abs(Decimal(str(pos["qty"])))) if qty < 0 else str(pos["qty"])
        chunks = (
            split_qty(qty_str, value, cap_usd) if cap_usd else [qty_str]
        )
        if len(chunks) > 1:
            log(
                f"flatten: {symbol} value ~{value:.0f} split into "
                f"{len(chunks)} closes under the per-order cap"
            )
        for chunk in chunks:
            trader.place(
                {
                    "symbol": symbol,
                    "asset_class": "stock",
                    "side": close_side,
                    "qty": chunk,  # exact (sub-)quantity, Decimal-preserved
                    "type": "market",
                    "time_in_force": "day",
                    "position_effect": "close",
                }
            )


def main() -> int:
    dry_run = os.environ.get("MF_DRY_RUN", "") == "1"
    now = effective_now(dry_run)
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

    try:
        state = State(state_path, read_only=dry_run)
    except RuntimeError as exc:
        log(f"{exc}; no orders")
        return 1
    try:
        creds = json.loads(creds_path.read_text())
        api_key = creds["api_key"]
    except Exception as exc:
        log(f"credentials unreadable at {creds_path}: {exc}; no orders")
        return 1
    venue = Venue(api_key)
    trader = Trader(venue, state, commit8, dry_run)

    pending = trader.pending_symbols()
    if not dry_run and pending:
        pending = trader.resolve_pending()

    try:
        account = venue.account()
        raw_positions = venue.positions()
    except Exception as exc:
        log(f"account/positions unreadable ({exc}); no new buys, exiting")
        return 1
    positions, malformed_positions = sanitize_positions(raw_positions)

    equity = _finite_float(account.get("equity"))
    cash = _finite_float(account.get("cash"))
    long_mv = _finite_float(account.get("long_market_value")) or 0.0
    if equity is None or equity <= 0 or cash is None:
        log(
            f"account values implausible (equity={account.get('equity')!r} "
            f"cash={account.get('cash')!r}); no new buys, exiting"
        )
        return 1
    log(
        f"equity={equity:.2f} cash={cash:.2f} long_mv={long_mv:.2f} "
        f"positions={[(p['symbol'], p['qty']) for p in positions]}"
    )

    # Day rollover bookkeeping. The baseline is session-open equity and
    # is persisted, so bank/stop/trailing measure the whole day even
    # across restarts. Flat in cash, current equity *is* open equity;
    # with positions already held (failed flatten yesterday, or first
    # start mid-session) reconstruct it from session-open prices rather
    # than silently rebasing the day's P&L to zero.
    if state.data.get("day") != day:
        baseline = equity
        source = "flat cash at first tick"
        if any(float(p["qty"]) != 0 for p in positions):
            rollover_quotes = {
                p["symbol"]: fetch_intraday(p["symbol"])
                for p in positions
                if float(p["qty"]) != 0
            }
            estimated = estimate_day_start(cash, positions, rollover_quotes)
            if estimated is not None:
                baseline, source = estimated, "cash + holdings at session open"
            else:
                source = "current equity (open-price reconstruction unavailable)"
        state.data.update(
            day=day,
            day_start_equity=baseline,
            day_peak_equity=max(baseline, equity),
            halted_day=None,
            last_buy_at={},
        )
        state.save()
        log(f"new session day {day}: day_start_equity={baseline:.2f} ({source})")
    day_start = state.data.get("day_start_equity") or equity
    peak = max(state.data.get("day_peak_equity") or equity, equity)
    if peak != state.data.get("day_peak_equity"):
        state.data["day_peak_equity"] = peak
        state.save()
    day_ret = equity / day_start - 1.0
    peak_ret = peak / day_start - 1.0
    halted = state.data.get("halted_day") == day
    log(f"day_ret={day_ret:+.3%} peak_ret={peak_ret:+.3%} halted={halted}")

    # Risk exits first: close, bank, stop, trailing lock. A halted day
    # that is somehow not flat (a close was refused/unresolved earlier)
    # keeps flattening instead of sitting on the position until the
    # pre-close window.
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
    elif halted and any(float(p["qty"]) != 0 for p in positions):
        exit_reason = "halted for today but not flat; retrying flatten"
    if exit_reason:
        try:
            open_orders = venue.open_orders()
        except Exception as exc:
            # Stranded overnight is worse than a possibly-duplicate
            # close; pending records still guard unresolved closes.
            log(f"open orders unreadable ({exc}); flattening anyway")
            open_orders = []
        flatten(
            trader, positions, exit_reason,
            open_orders=open_orders, equity=equity, pending=pending,
        )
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
    if malformed_positions:
        log("malformed position record(s): exposure unknowable, no new buys")
        return 1
    if pending:
        log(f"unresolved order outcome(s) for {sorted(pending)}; no new buys")
        return 0

    quotes = {symbol: fetch_intraday(symbol) for symbol in BASKET}
    ok, reason = trend_gate(quotes, now, dry_run, session_day=day)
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
    if len(open_orders) >= OPEN_ORDERS_LIMIT:
        log("open-orders page full; cannot verify working orders, no new buys")
        return 1
    symbols_with_open = {
        o["symbol"]
        for o in open_orders
        if isinstance(o, dict)
        and str(o.get("client_order_id", "")).startswith("mf1.")
        and o.get("symbol")
    }
    held_value = {}
    unvalued_held = False
    for pos in positions:
        mv = _finite_float(pos.get("market_value"))
        if mv is None and quotes.get(pos["symbol"]):
            mv = float(pos["qty"]) * quotes[pos["symbol"]]["last"]
        if mv is None and float(pos["qty"]) != 0:
            unvalued_held = True
        held_value[pos["symbol"]] = held_value.get(pos["symbol"], 0.0) + (mv or 0.0)
    if unvalued_held:
        log("a held position cannot be valued; exposure unknowable, no new buys")
        return 1
    # Projected exposure starts from the larger of the venue's long
    # market value and the sum of valued holdings, and every accepted
    # slice this tick adds to it, so the 80% cap binds across symbols
    # and across slices — not just per symbol.
    projected_exposure = max(long_mv, sum(v for v in held_value.values() if v > 0))
    cash_buffer = max(100.0, 0.001 * equity)

    for symbol, weight in BASKET.items():
        quote = quotes.get(symbol)
        if not quote:
            log(f"{symbol}: no quote, skipping")
            continue
        if not dry_run and not quote_fresh(quote, now, day):
            log(f"{symbol}: quote stale or from another session day, skipping")
            continue
        if _finite_float(quote.get("day_return")) is None:
            log(f"{symbol}: quote day_return non-finite, skipping")
            continue
        if quote["day_return"] < SYMBOL_MAX_RED:
            log(f"{symbol}: down {quote['day_return']:+.3%} vs open, skipping")
            continue
        if symbol in symbols_with_open:
            log(f"{symbol}: tagged order already open, skipping")
            continue
        last_buy = float(state.data.get("last_buy_at", {}).get(symbol, 0))
        if now.timestamp() - last_buy < MIN_BUY_GAP_SEC and not dry_run:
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
        notional = min(
            deficit,
            MAX_ORDER_FRACTION * equity,
            max(cash - cash_buffer, 0.0),
            max(MAX_EXPOSURE * equity - projected_exposure, 0.0),
        )
        dollar_volume = _finite_float(quote.get("dollar_volume"))
        if dollar_volume is not None and dollar_volume > 0:
            volume_cap = VENUE_VOLUME_FRACTION * dollar_volume
            if notional > volume_cap:
                log(
                    f"{symbol}: notional capped by 10%-of-volume guard "
                    f"({notional:.0f} -> {volume_cap:.0f})"
                )
                notional = volume_cap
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
            if not dry_run:
                state.data.setdefault("last_buy_at", {})[symbol] = now.timestamp()
                state.save()
            cash -= notional
            projected_exposure += notional
    return 0


if __name__ == "__main__":
    sys.exit(main())
