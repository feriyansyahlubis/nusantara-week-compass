#!/usr/bin/env python3
"""Offline unit tests for bot.py fail-safes. No network, no credentials.

Run: python3 -m unittest discover -s tests -v
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot  # noqa: E402


def quote(day_return=0.002, last=101.0, open_=100.0, vwap=100.5,
          last_bar_ts=None, dollar_volume=1e9):
    return {
        "open": open_,
        "last": last,
        "vwap": vwap,
        "first_bar_ts": (last_bar_ts or 0) - 3600,
        "last_bar_ts": last_bar_ts,
        "day_return": day_return,
        "dollar_volume": dollar_volume,
    }


class FakeVenue:
    """Scripted venue: call() pops (status, payload) or raises."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def call(self, method, path, body=None, timeout=20):
        self.calls.append((method, path, body))
        resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp

    def find_order(self, client_order_id):
        resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


class SessionsTest(unittest.TestCase):
    def test_exactly_five_sessions_no_saturday(self):
        days = [d for d, _, _ in bot.SESSIONS]
        self.assertEqual(
            days,
            ["2026-12-23", "2026-12-24", "2026-12-28",
             "2026-12-29", "2026-12-30"],
        )
        self.assertNotIn("2026-12-26", days)  # Saturday, closed
        self.assertNotIn("2026-12-25", days)  # Christmas, closed

    def test_session_windows(self):
        def at(s):
            return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)

        self.assertIsNone(bot.current_session(at("2026-12-26T15:00:00")))
        self.assertIsNone(bot.current_session(at("2026-12-25T15:00:00")))
        self.assertEqual(
            bot.current_session(at("2026-12-28T15:00:00"))[0], "2026-12-28"
        )
        # 24 Dec early close 18:00 UTC (+60m flatten tail, no entries).
        day, _, close = bot.current_session(at("2026-12-24T17:50:00"))
        self.assertEqual((day, close.hour), ("2026-12-24", 18))
        self.assertIsNone(bot.current_session(at("2026-12-24T19:30:00")))

    def test_clock_override_only_in_dry_run(self):
        with mock.patch.dict(os.environ, {"MF_NOW_UTC": "2026-12-28T15:00:00Z"}):
            self.assertEqual(
                bot.effective_now(dry_run=True).strftime("%Y-%m-%d"), "2026-12-28"
            )
            live = bot.effective_now(dry_run=False)
            self.assertNotEqual(live.strftime("%Y-%m-%d %H"), "2026-12-28 15")


class StateTest(unittest.TestCase):
    def test_dry_run_state_is_read_only(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            path.write_text(json.dumps({"counter": 7, "day": "2026-12-23"}))
            before = path.read_bytes()
            state = bot.State(path, read_only=True)
            state.data.update(day="2026-12-30", halted_day="2026-12-30")
            state.data["last_buy_at"]["SPY"] = 123.0
            state.save()
            self.assertEqual(path.read_bytes(), before)

    def test_corrupt_main_recovers_backup_and_backup_survives_save(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            backup = Path(str(path) + ".bak")
            backup.write_text(json.dumps({"counter": 41, "day": "2026-12-23"}))
            path.write_text("{corrupt")
            state = bot.State(path)
            self.assertEqual(state.data["counter"], 41)
            state.save()  # must not copy the corrupt main over the backup
            self.assertEqual(json.loads(backup.read_text())["counter"], 41)
            self.assertEqual(json.loads(path.read_text())["counter"], 41)

    def test_sanitize_rejects_garbage_types(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            path.write_text(json.dumps({
                "counter": "nine",
                "day_start_equity": float("nan"),
                "last_buy_at": {"SPY": "soon", "QQQ": 100.0},
                "pending": {"mf1.x.1": {"body": {"symbol": "SPY", "side": "buy"}},
                            "junk": 3},
            }))
            state = bot.State(path)
            self.assertEqual(state.data["counter"], 0)
            self.assertIsNone(state.data["day_start_equity"])
            self.assertEqual(state.data["last_buy_at"], {"QQQ": 100.0})
            self.assertEqual(list(state.data["pending"]), ["mf1.x.1"])


class TraderTest(unittest.TestCase):
    def make_trader(self, venue, td):
        state = bot.State(Path(td) / "state.json")
        return bot.Trader(venue, state, "abcd1234", dry_run=False), state

    def buy_body(self):
        return {"symbol": "SPY", "asset_class": "stock", "side": "buy",
                "notional": "1000.00", "type": "market",
                "time_in_force": "day", "position_effect": "open"}

    def test_accepted_clears_write_ahead_pending(self):
        with tempfile.TemporaryDirectory() as td:
            venue = FakeVenue([(200, {"order": {"id": 1, "status": "filled"}})])
            trader, state = self.make_trader(venue, td)
            self.assertEqual(trader.place(self.buy_body()), "accepted")
            self.assertEqual(state.data["pending"], {})
            self.assertEqual(state.data["counter"], 1)
            sent = venue.calls[0][2]
            self.assertEqual(sent["client_order_id"], "mf1.abcd1234.1")

    def test_5xx_and_malformed_success_are_unknown_not_refused(self):
        for resp in [(503, {"code": "oops"}), (200, {"no_order": True}),
                     (429, {"code": "slow_down"})]:
            with tempfile.TemporaryDirectory() as td:
                venue = FakeVenue([resp])
                trader, state = self.make_trader(venue, td)
                self.assertEqual(trader.place(self.buy_body()), "unknown", resp)
                self.assertEqual(len(state.data["pending"]), 1, resp)

    def test_4xx_is_refused_and_clears_pending(self):
        with tempfile.TemporaryDirectory() as td:
            venue = FakeVenue([(422, {"code": "bad_order"})])
            trader, state = self.make_trader(venue, td)
            self.assertEqual(trader.place(self.buy_body()), "refused")
            self.assertEqual(state.data["pending"], {})

    def test_pending_not_found_believed_only_after_grace(self):
        with tempfile.TemporaryDirectory() as td:
            venue = FakeVenue([None, None])  # find_order: not found, twice
            trader, state = self.make_trader(venue, td)
            state.data["pending"]["mf1.abcd1234.1"] = {
                "body": {"symbol": "SPY", "side": "buy"}, "sent_at": 1000.0,
            }
            # 60s old: query lag possible, stay unresolved (blocks buys).
            still = trader.resolve_pending(now_ts=1060.0)
            self.assertEqual(still, {"SPY": {"buy"}})
            # Past grace: believe never-accepted.
            still = trader.resolve_pending(
                now_ts=1000.0 + bot.PENDING_GRACE_SEC + 1
            )
            self.assertEqual(still, {})


class FlattenTest(unittest.TestCase):
    def make_trader(self, td):
        state = bot.State(Path(td) / "state.json")
        venue = FakeVenue([(200, {"order": {"id": i, "status": "filled"}})
                           for i in range(20)])
        return bot.Trader(venue, state, "abcd1234", dry_run=False), venue

    def test_split_qty_preserves_exact_decimal_total(self):
        parts = bot.split_qty("10.123456789", value_usd=30_000, cap_usd=12_000)
        self.assertEqual(len(parts), 3)
        self.assertEqual(sum(Decimal(p) for p in parts), Decimal("10.123456789"))
        self.assertEqual(bot.split_qty("5", 100, 12_000), ["5"])

    def test_flatten_skips_open_and_pending_closes_and_closes_shorts(self):
        with tempfile.TemporaryDirectory() as td:
            trader, venue = self.make_trader(td)
            positions = [
                {"symbol": "SPY", "qty": "10", "market_value": 6000},
                {"symbol": "QQQ", "qty": "5", "market_value": 3000},
                {"symbol": "IWM", "qty": "-3", "market_value": -700},
            ]
            open_orders = [
                {"symbol": "SPY", "side": "sell", "client_order_id": "mf1.x.9"},
                # Resting bind buy must not block the IWM buy-to-close.
                {"symbol": "IWM", "side": "buy", "client_order_id": "mf1:bind"},
            ]
            bot.flatten(trader, positions, "test", open_orders=open_orders,
                        equity=100_000, pending={"QQQ": {"sell"}})
            sent = [(c[2]["symbol"], c[2]["side"], c[2]["qty"])
                    for c in venue.calls]
            self.assertEqual(sent, [("IWM", "buy", "3")])

    def test_flatten_splits_close_above_order_cap(self):
        with tempfile.TemporaryDirectory() as td:
            trader, venue = self.make_trader(td)
            # 30% of equity in one position: venue cap is 25%/order.
            bot.flatten(
                trader,
                [{"symbol": "SPY", "qty": "50", "market_value": 30_000}],
                "test", equity=100_000,
            )
            qtys = [Decimal(c[2]["qty"]) for c in venue.calls]
            self.assertGreater(len(qtys), 1)
            self.assertEqual(sum(qtys), Decimal("50"))


class QuoteGateTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 28, 16, 0, tzinfo=timezone.utc)
        self.fresh_ts = self.now.timestamp() - 300

    def test_fresh_same_day_quote_passes(self):
        q = quote(last_bar_ts=self.fresh_ts)
        self.assertTrue(bot.quote_fresh(q, self.now, "2026-12-28"))
        ok, _ = bot.trend_gate(
            {"SPY": q, "QQQ": quote(last_bar_ts=self.fresh_ts)},
            self.now, dry_run=False, session_day="2026-12-28",
        )
        self.assertTrue(ok)

    def test_stale_wrong_day_and_nan_quotes_rejected(self):
        stale = quote(last_bar_ts=self.now.timestamp() - 3600)
        self.assertFalse(bot.quote_fresh(stale, self.now, "2026-12-28"))
        friday = quote(
            last_bar_ts=datetime(2026, 12, 25, 20, 55,
                                 tzinfo=timezone.utc).timestamp()
        )
        self.assertFalse(bot.quote_fresh(friday, self.now, "2026-12-28"))
        nan_q = quote(last_bar_ts=self.fresh_ts, last=float("nan"),
                      day_return=float("nan"))
        self.assertFalse(bot.quote_fresh(nan_q, self.now, "2026-12-28"))
        ok, _ = bot.trend_gate(
            {"SPY": nan_q, "QQQ": quote(last_bar_ts=self.fresh_ts)},
            self.now, dry_run=False, session_day="2026-12-28",
        )
        self.assertFalse(ok)


class BaselineTest(unittest.TestCase):
    def test_day_start_reconstructed_from_open_prices(self):
        positions = [{"symbol": "SPY", "qty": "10"},
                     {"symbol": "QQQ", "qty": "5"}]
        quotes = {"SPY": quote(open_=600.0), "QQQ": quote(open_=500.0)}
        self.assertEqual(
            bot.estimate_day_start(90_000.0, positions, quotes),
            90_000.0 + 10 * 600.0 + 5 * 500.0,
        )
        self.assertIsNone(bot.estimate_day_start(90_000.0, positions, {}))


if __name__ == "__main__":
    unittest.main()
