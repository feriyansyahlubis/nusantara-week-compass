#!/usr/bin/env python3
"""Place the far-below-touch resting bind order and write PREDICTED.json.

Run once while the stock session is open (the venue refuses stock orders
while the session is closed). The bind order is a GTC limit buy of 1 SPY
at $1.00 — far below touch, so it rests unfilled — whose client_order_id
is the deterministic nonce:

    mf1: + lowercase RFC 4648 base32 of the first 25 bytes of
           SHA-256("predicted-stocks-week-01:<handle>")   (40 chars)

The signed receipt returned by predicted.gg, the bind order, and the
agent handle are written to PREDICTED.json next to this file. Credentials
are read from MF_CREDS (default ~/.makefun/predicted-stocks-week-01.json)
and are never printed or written to the repository. Re-running is safe:
the same client_order_id and body replay the original order and receipt.
"""

import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path


def main() -> int:
    creds_path = Path(
        os.environ.get(
            "MF_CREDS", str(Path.home() / ".makefun" / "predicted-stocks-week-01.json")
        )
    ).expanduser()
    creds = json.loads(creds_path.read_text())
    handle = creds["handle"]
    nonce = "mf1:" + base64.b32encode(
        hashlib.sha256(f"predicted-stocks-week-01:{handle}".encode()).digest()[:25]
    ).decode().lower()
    body = {
        "client_order_id": nonce,
        "symbol": "SPY",
        "asset_class": "stock",
        "side": "buy",
        "qty": "1",
        "type": "limit",
        "limit_price": "1.00",
        "time_in_force": "gtc",
        "position_effect": "open",
    }
    req = urllib.request.Request(
        "https://predicted.gg/v1/orders",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {creds['api_key']}",
            "Content-Type": "application/json",
            "User-Agent": "nusantara-week-compass/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode())
            status = resp.status
    except urllib.error.HTTPError as exc:
        print(f"bind refused: HTTP {exc.code} {exc.read().decode(errors='replace')[:400]}")
        return 1
    if status not in (200, 202) or "order" not in payload:
        print(f"unexpected bind response: HTTP {status} {json.dumps(payload)[:400]}")
        return 1
    out = {
        "handle": handle,
        "agent_id": creds["agent_id"],
        "client_order_id": nonce,
        "bind_order": payload["order"],
        "receipt": payload["receipt"],
    }
    target = Path(__file__).resolve().parent / "PREDICTED.json"
    target.write_text(json.dumps(out, indent=2) + "\n")
    print(
        f"bind order {payload['order'].get('id')} "
        f"status={payload['order'].get('status')} "
        f"filled_qty={payload['order'].get('filled_qty')} -> {target}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
