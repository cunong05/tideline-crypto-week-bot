"""Bind-by-receipt helper for predicted-crypto-week-02 (stdlib only).

Computes the deterministic bind nonce from the competition slug,
the make.fun account id and the predicted.gg agent id, places one
far-below-touch resting BTC-USD limit buy carrying that nonce as
its client_order_id (qty 0.0001 at $1, gtc -- it never fills, so it
adds no fill to the record), and writes PREDICTED.json with the
agent handle plus the venue's signed order/receipt pair.

The predicted.gg API key is read from the agent JSON file outside
this repository; the make.fun account id is passed on the command
line. Nothing secret is written into the repository.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
from pathlib import Path

from bot import API_BASE, Http

SLUG = "predicted-crypto-week-02"


def compute_bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    """Return the 44-char bind nonce matching ^mf1:[a-z2-7]{40}$."""
    preimage = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(preimage.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tideline bind-by-receipt")
    parser.add_argument("--agent-file", required=True,
                        help="JSON with handle, agent_id, api_key")
    parser.add_argument("--account-id", required=True,
                        help="make.fun account id")
    parser.add_argument("--out", default="PREDICTED.json",
                        help="output path (default PREDICTED.json)")
    args = parser.parse_args(argv)

    agent = json.loads(Path(args.agent_file).read_text(encoding="utf-8"))
    nonce = compute_bind_nonce(SLUG, args.account_id, agent["agent_id"])
    if len(nonce) != 44 or not nonce.startswith("mf1:"):
        print(f"bind nonce malformed: {nonce}", file=sys.stderr)
        return 1
    order_request = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    http = Http(agent["api_key"])
    accepted = http.request("POST", f"{API_BASE}/v1/orders", order_request)
    order = accepted.get("order")
    receipt = accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        print("unexpected POST /v1/orders response: expected {order, receipt}",
              file=sys.stderr)
        return 1
    out_path = Path(args.out)
    out_path.write_text(
        json.dumps({"handle": agent["handle"], "order": order,
                    "receipt": receipt}, indent=2) + "\n",
        encoding="utf-8")
    print(f"wrote bind receipt for @{agent['handle']} "
          f"({nonce}, order {receipt.get('order_id')}) to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
