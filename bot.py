"""Tideline Basis Desk: delta-neutral spot/perp funding-carry bot.

Races live paper money on predicted.gg in the make.fun
predicted-crypto-week-02 bounty, scored by annualized MPPM at
gamma=10 over UTC calendar-day splits of a seven-day window. At
gamma=10 the variance penalty is roughly five times the mean term,
so the winning shape is a small, steady positive drift with almost
no daily swing -- and a single liquidation scores the floor.

Tideline therefore does not bet on direction at all. For each of
BTC, ETH and SOL it holds a matched pair:

- long the spot coin (``<BASE>-USD``, paid in full, no leverage), and
- short the same USD notional of the perpetual
  (``<BASE>-PERP.HYPERLIQUID``),

both ``asset_class: "crypto"``. Price moves hit the two legs in
opposite directions and cancel; what remains is the perpetual
funding stream. While hourly funding is positive, longs pay shorts,
so the short leg collects carry every hour and the book drifts up
by roughly funding x short notional per day with near-zero
directional variance. That is exactly the return shape
MPPM(gamma=10) rewards, and beating the zero cash-par floor only
needs the carry to stay positive on average.

Rules that keep the shape clean:

- Pair notionals: BTC 22%, ETH 16%, SOL 12% of equity per leg
  (50% spot long, 50% perp short, ~50% cash). Effective leverage is
  about 0.5x, so liquidation is structurally out of reach.
- Funding gate: a pair is only built while that coin's hourly
  funding (Hyperliquid asset contexts) is >= 0. If funding turns
  deeply negative (< -0.008%/hour) the pair is unwound, because
  then the short leg would be paying carry instead of collecting.
  Between the two thresholds the pair simply holds.
- Execution: legs are built and unwound in tranches of about 3% of
  equity, one order per cycle, at least 150 seconds apart, always
  trading the leg furthest from its target so the book is never
  far from delta-neutral mid-build. A spot sell never exceeds the
  spot actually held; a perp order never crosses through zero.
- Rebalance: as prices move, leg notionals drift apart; the same
  furthest-from-target rule trims the drift back toward matched
  notionals whenever a leg is more than $1,800 from target -- a
  wide band, because every rebalance pays venue fees.
- Brakes: a 0.4% drawdown inside a UTC day flattens the book until
  the next day; equity 1% under the $100,000 start flattens and
  halts for the rest of the race. These should never trigger on a
  hedged book; they exist so a venue or feed surprise cannot turn
  into a variance event.
- End of race: the hedged pairs are held through the
  2027-01-04T21:54:00Z deadline instead of flattened. The rules
  score marked equity and require no flatten, and unwinding would
  pay a second round of venue fees (measured on the live account:
  about 10 bps on spot, 4.5 bps on perps) that would eat most of a
  week of floor-rate funding. The bot simply stops placing new
  orders 30 minutes before the deadline; the brakes above can
  still flatten at any time.

Every race order is tagged ``mf1.<commit8>.<n>``. The bot refuses
to order until its state file carries the real submitted commit
tag, and it keeps the pending order body in the state file so a
crash-and-restart resends the identical body: the client_order_id
idempotency key makes the venue replay the original receipt
instead of double-filling.

Prices and funding come from Hyperliquid's public info API
(mark price + hourly funding per coin, one call); predicted.gg
itself serves no market quotes. The predicted.gg API key is read
from a JSON file outside this repository (``--agent-file``).
Standard library only.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API_BASE = "https://api.predicted.gg"
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
RACE_END = "2027-01-04T21:54:00Z"
END_HOLD_LEAD_SEC = 30 * 60  # stop new orders this long before the end

COINS = ("BTC", "ETH", "SOL")
SPOT_SYMBOL = {coin: f"{coin}-USD" for coin in COINS}
PERP_SYMBOL = {coin: f"{coin}-PERP.HYPERLIQUID" for coin in COINS}
# Per-leg pair notional as a fraction of equity, per coin.
PAIR_WEIGHT = {"BTC": 0.22, "ETH": 0.16, "SOL": 0.12}
# Venue quantity steps mirror Hyperliquid szDecimals; a finer
# quantity is refused outright. Spot minimums are coarser than
# these steps for our tranche sizes, so one table serves both legs.
QTY_DECIMALS = {"BTC": 5, "ETH": 4, "SOL": 2}

START_EQUITY = 100000.0
TRANCHE_FRAC = 0.03       # one order moves at most this much equity
MIN_TRADE_USD = 1800.0    # ignore leg deltas smaller than this (fee churn)
ORDER_GAP_SEC = 150       # minimum spacing between race orders
FLATTEN_GAP_SEC = 60      # spacing while flattening / braking
MAX_ORDERS_TOTAL = 400
POLL_SEC = 45

FUNDING_BUILD_MIN = 0.0        # build a pair only at funding >= this
FUNDING_UNWIND = -0.00008      # unwind a pair below this hourly funding

DAY_BRAKE = 0.004         # intraday drawdown that flattens for the day
WEEK_FLOOR = 99000.0      # equity that halts the race for good

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def parse_ts(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc).timestamp()


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_day(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d")


def make_tag(commit8: str, n: int) -> str:
    if not COMMIT8_RE.match(commit8 or "") or commit8 == "00000000":
        raise ValueError("commit8 must be the real submitted commit prefix")
    if n < 1:
        raise ValueError("order counter starts at 1")
    return f"mf1.{commit8}.{n}"


def pair_target(coin: str, equity: float, funding: float) -> float:
    """Per-leg USD notional target for one coin's pair.

    Positive funding means the short perp leg collects carry, so
    the pair is built to its full weight. Deeply negative funding
    means the short would pay carry, so the target is flat. In the
    shallow-negative band the target is also flat for *building*
    purposes; the caller only unwinds an existing pair when
    funding is below FUNDING_UNWIND, so a brief dip to slightly
    negative funding holds the pair instead of churning it.
    """
    if equity <= 0 or funding < FUNDING_BUILD_MIN:
        return 0.0
    return PAIR_WEIGHT[coin] * equity


def format_qty(coin: str, qty: float) -> str:
    """Quantity floored to the venue step, as a decimal string.

    Flooring (never rounding up) keeps a closing order from asking
    for more than the position holds and an opening tranche from
    exceeding its USD budget. Unknown coins and non-finite
    quantities raise ValueError instead of producing a malformed
    order the venue would refuse (burning a tag in the process).
    """
    if coin not in QTY_DECIMALS:
        raise ValueError(f"unknown coin for quantity step: {coin!r}")
    if not math.isfinite(qty):
        raise ValueError(f"quantity must be finite, got {qty!r}")
    decimals = QTY_DECIMALS[coin]
    scale = 10 ** decimals
    floored = int(abs(qty) * scale + 1e-6) / scale
    return f"{floored:.{decimals}f}"


class Http:
    """JSON over HTTPS, with a curl fallback for flaky egress proxies."""

    def __init__(self, api_key: str = "") -> None:
        self.api_key = api_key

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json",
                   "User-Agent": "tideline-basis/1.0"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def request(self, method: str, url: str,
                payload: dict | None = None) -> dict | list:
        try:
            return self._via_urllib(method, url, payload)
        except urllib.error.HTTPError:
            raise
        except Exception:
            if shutil.which("curl"):
                return self._via_curl(method, url, payload)
            raise

    def _via_urllib(self, method: str, url: str,
                    payload: dict | None) -> dict | list:
        data = None if payload is None else json.dumps(payload).encode()
        headers = self._headers()
        if payload is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc

    def _via_curl(self, method: str, url: str,
                  payload: dict | None) -> dict | list:
        cmd = ["curl", "-s", "-m", "30", "-X", method]
        for key, value in self._headers().items():
            cmd += ["-H", f"{key}: {value}"]
        if payload is not None:
            cmd += ["-H", "Content-Type: application/json",
                    "-d", json.dumps(payload)]
        cmd.append(url)
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
        if out.returncode != 0:
            raise RuntimeError(f"curl failed for {url}: {out.stderr[:200]}")
        doc = json.loads(out.stdout)
        if isinstance(doc, dict) and doc.get("code") and "message" in doc:
            raise RuntimeError(f"API error {url}: {doc['code']} {doc['message']}")
        return doc


class Tideline:
    def __init__(self, agent_file: Path, state_file: Path,
                 log_file: Path) -> None:
        agent = json.loads(agent_file.read_text(encoding="utf-8"))
        self.handle = agent["handle"]
        self.http = Http(agent["api_key"])
        self.public = Http()
        self.state_file = state_file
        self.log_file = log_file

    def log(self, message: str) -> None:
        line = f"[{now_iso()}] {message}"
        print(line, flush=True)
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        with self.log_file.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def load_state(self) -> dict:
        if self.state_file.is_file():
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        return {"commit8": "", "counter": 0, "last_order_at": 0,
                "peak_equity": START_EQUITY, "halted": False,
                "day": "", "day_start_equity": START_EQUITY,
                "day_halted": False}

    def save_state(self, state: dict) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.state_file)

    # -- market data (Hyperliquid public API, no key) --------------------

    def tape(self) -> tuple[dict[str, float], dict[str, float]]:
        """Return (mark prices, hourly funding) per coin, one call.

        The public endpoint occasionally answers with an empty or
        truncated payload through some egress paths, so retry a few
        times before giving up on the cycle; a stale-but-real tape
        from seconds ago beats no tape at all.
        """
        doc = None
        for attempt in range(4):
            try:
                doc = self.public.request("POST", HL_INFO_URL,
                                          {"type": "metaAndAssetCtxs"})
            except Exception:
                doc = None
            if (isinstance(doc, list) and len(doc) == 2
                    and isinstance(doc[0], dict)
                    and doc[0].get("universe")):
                break
            doc = None
            if attempt < 3:
                time.sleep(3)
        if doc is None:
            raise RuntimeError("metaAndAssetCtxs unavailable after retries")
        marks: dict[str, float] = {}
        funding: dict[str, float] = {}
        for meta, ctx in zip(doc[0].get("universe", []), doc[1]):
            name = meta.get("name")
            if name in COINS:
                marks[name] = float(ctx.get("markPx") or 0.0)
                funding[name] = float(ctx.get("funding") or 0.0)
        return marks, funding

    # -- venue ------------------------------------------------------------

    def account_and_positions(self) -> tuple[dict, dict[str, dict]]:
        account = self.http.request("GET", f"{API_BASE}/v1/account")
        doc = self.http.request("GET", f"{API_BASE}/v1/positions")
        positions: dict[str, dict] = {}
        for item in doc.get("items", []):
            if item.get("asset_class") == "crypto":
                positions[str(item["symbol"])] = item
        return account, positions

    @staticmethod
    def equity_of(account: dict) -> float:
        for key in ("equity", "cash"):
            value = account.get(key)
            if value not in (None, ""):
                return float(value)
        return 0.0

    def place(self, state: dict, order: dict) -> bool:
        """Send one tagged order; the pending body makes retries idempotent."""
        state["pending_order"] = order
        self.save_state(state)
        try:
            accepted = self.http.request("POST", f"{API_BASE}/v1/orders",
                                         order)
        except RuntimeError as exc:
            if "order_refused" not in str(exc):
                raise
            # A refused order is not a fill and must not be resent
            # forever: burn the tag, clear the pending body, and let
            # the next cycle re-decide after a short pause.
            state["counter"] = int(state.get("counter", 0)) + 1
            state["last_order_at"] = time.time() - ORDER_GAP_SEC + 120
            state.pop("pending_order", None)
            self.save_state(state)
            self.log(f"order refused tag={order['client_order_id']}: {exc}")
            return True
        receipt = accepted.get("receipt") or {}
        placed = accepted.get("order") or {}
        state["counter"] = int(state.get("counter", 0)) + 1
        state["last_order_at"] = time.time()
        state.pop("pending_order", None)
        self.save_state(state)
        self.log(
            f"order {order['side']} {order['qty']} {order['symbol']} "
            f"tag={order['client_order_id']} "
            f"order_id={receipt.get('order_id') or placed.get('id')} "
            f"status={placed.get('status')} "
            f"filled={placed.get('filled_qty')}")
        return True

    def order_body(self, tag: str, symbol: str, side: str,
                   qty: str) -> dict:
        return {"client_order_id": tag, "symbol": symbol,
                "asset_class": "crypto", "side": side, "type": "market",
                "qty": qty, "time_in_force": "gtc"}

    # -- decision cycle ---------------------------------------------------

    def cycle(self) -> bool:
        """One decision cycle. Returns False once the race is over."""
        now = time.time()
        state = self.load_state()
        account, positions = self.account_and_positions()
        equity = self.equity_of(account)
        if equity <= 0:
            # A broken account read must never look like a drawdown
            # and trip the brakes; wait for a sane reading instead.
            self.log("account equity unreadable; waiting, no orders")
            return True
        peak = max(float(state.get("peak_equity") or START_EQUITY), equity)
        dirty = peak != state.get("peak_equity")
        state["peak_equity"] = peak

        day = utc_day(now)
        if state.get("day") != day:
            state["day"] = day
            state["day_start_equity"] = equity
            state["day_halted"] = False
            dirty = True
        if dirty:
            self.save_state(state)

        race_end = parse_ts(RACE_END)
        if now >= race_end + 300:
            self.log(f"race over; final equity={equity:.2f} "
                     f"orders={state.get('counter', 0)} "
                     f"held={sorted(positions)}")
            return False

        commit8 = str(state.get("commit8", "")).lower()
        if not COMMIT8_RE.match(commit8) or commit8 == "00000000":
            self.log(f"waiting: no real commit8 in state yet, no orders; "
                     f"equity={equity:.2f} handle=@{self.handle}")
            return True

        pending = state.get("pending_order")
        if isinstance(pending, dict) and pending.get("client_order_id"):
            self.log(f"resending pending order {pending['client_order_id']}")
            return self.place(state, pending)

        counter = int(state.get("counter", 0))
        if counter >= MAX_ORDERS_TOTAL:
            self.log(f"order budget reached ({counter}); holding")
            return True

        end_hold = now >= race_end - END_HOLD_LEAD_SEC
        day_start = float(state.get("day_start_equity") or START_EQUITY)
        if equity < day_start * (1.0 - DAY_BRAKE):
            if not state.get("day_halted"):
                self.log(f"day brake: equity={equity:.2f} "
                         f"day_start={day_start:.2f}; flat until tomorrow")
            state["day_halted"] = True
            self.save_state(state)
        if equity < WEEK_FLOOR:
            state["halted"] = True
            self.save_state(state)

        must_flat = state.get("halted") or state.get("day_halted")
        if end_hold and not must_flat:
            # Hold the hedged pairs through the deadline; see the
            # module docstring for the fee arithmetic.
            return True
        gap = now - float(state.get("last_order_at", 0))
        if gap < (FLATTEN_GAP_SEC if must_flat else ORDER_GAP_SEC):
            return True

        marks, funding = self.tape()
        # Leg notionals: spot long is +, perp short is -; targets are
        # +weight (spot) and -weight (perp) while funding pays us.
        legs: list[dict] = []
        notes = []
        for coin in COINS:
            price = marks.get(coin, 0.0)
            fund = funding.get(coin, 0.0)
            spot_pos = positions.get(SPOT_SYMBOL[coin]) or {}
            perp_pos = positions.get(PERP_SYMBOL[coin]) or {}
            spot_qty = float(spot_pos.get("qty") or 0)
            perp_qty = float(perp_pos.get("qty") or 0)
            spot_usd = spot_qty * price
            perp_usd = perp_qty * price  # negative when short
            target = pair_target(coin, equity, fund)
            held_pair = spot_qty > 0 or perp_qty != 0
            if must_flat or fund < FUNDING_UNWIND:
                target = 0.0
            elif held_pair and fund < FUNDING_BUILD_MIN:
                # Shallow-negative funding: hold the pair at its
                # current size instead of churning on a dip.
                target = max(spot_usd, abs(perp_usd))
            legs.append({"coin": coin, "leg": "spot", "symbol": SPOT_SYMBOL[coin],
                         "qty": spot_qty, "usd": spot_usd, "target": target,
                         "price": price})
            legs.append({"coin": coin, "leg": "perp", "symbol": PERP_SYMBOL[coin],
                         "qty": perp_qty, "usd": perp_usd, "target": -target,
                         "price": price})
            notes.append(f"{coin} mark={price:.2f} fund={fund:+.5f} "
                         f"spot={spot_usd:+.0f} perp={perp_usd:+.0f} "
                         f"tgt={target:.0f}")
        self.log(f"cycle equity={equity:.2f} counter={counter} "
                 f"must_flat={bool(must_flat)} | " + " ".join(notes))

        # Trade the leg furthest from target, one tranche per cycle,
        # so the book converges to delta-neutral and stays there.
        best = max(legs, key=lambda leg: abs(leg["target"] - leg["usd"]))
        delta = best["target"] - best["usd"]
        if abs(delta) < MIN_TRADE_USD or best["price"] <= 0:
            return True
        coin = best["coin"]
        step_usd = min(abs(delta), TRANCHE_FRAC * equity)
        qty = float(format_qty(coin, step_usd / best["price"]))
        if qty <= 0:
            return True
        if best["leg"] == "spot":
            if delta > 0:
                side = "buy"
            else:
                side = "sell"
                qty = min(qty, float(format_qty(coin, best["qty"])))
                if qty <= 0:
                    return True
        else:
            # Perp target is a short (or flat): sell to add to the
            # short, buy to cover toward flat; never cross zero.
            if delta < 0:
                side = "sell"
            else:
                side = "buy"
                qty = min(qty, float(format_qty(coin, abs(best["qty"]))))
                if qty <= 0:
                    return True
        tag = make_tag(commit8, counter + 1)
        return self.place(state, self.order_body(
            tag, best["symbol"], side, format_qty(coin, qty)))

    def preview(self) -> int:
        """Dry-run: read account, tape and state; place no orders."""
        state = self.load_state()
        account, positions = self.account_and_positions()
        equity = self.equity_of(account)
        marks, funding = self.tape()
        parts = []
        for coin in COINS:
            target = pair_target(coin, equity, funding.get(coin, 0.0))
            parts.append(f"{coin} mark={marks.get(coin, 0):.2f} "
                         f"fund={funding.get(coin, 0.0):+.5f} "
                         f"pair_target={target:.0f}")
        self.log(f"preview handle=@{self.handle} equity={equity:.2f} "
                 f"positions={sorted(positions)} "
                 f"counter={state.get('counter', 0)} "
                 f"commit8_set={bool(state.get('commit8'))} | " +
                 " ".join(parts))
        return 0

    def run(self, once: bool = False) -> int:
        self.log(f"Tideline Basis Desk starting for @{self.handle}; "
                 f"coins={list(COINS)} weights={PAIR_WEIGHT} "
                 f"race_end={RACE_END}")
        while True:
            try:
                keep_going = self.cycle()
            except Exception as exc:
                self.log(f"cycle error: {exc}")
                keep_going = True
            if once or not keep_going:
                return 0
            time.sleep(POLL_SEC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tideline Basis Desk race bot")
    parser.add_argument("--agent-file",
                        default=os.environ.get("TIDELINE_AGENT_FILE", ""))
    parser.add_argument("--state-file",
                        default=os.environ.get("TIDELINE_STATE_FILE",
                                               "bot-state.json"))
    parser.add_argument("--log-file",
                        default=os.environ.get("TIDELINE_LOG_FILE",
                                               "tideline.log"))
    parser.add_argument("--commit8", default="",
                        help="seed the submitted commit tag into state")
    parser.add_argument("--once", action="store_true",
                        help="run one cycle and exit")
    parser.add_argument("--preview", action="store_true",
                        help="dry-run: report equity/tape/targets, no orders")
    args = parser.parse_args(argv)
    if not args.agent_file:
        print("set --agent-file or TIDELINE_AGENT_FILE", file=sys.stderr)
        return 2
    bot = Tideline(Path(args.agent_file), Path(args.state_file),
                   Path(args.log_file))
    if args.commit8:
        commit8 = args.commit8.strip().lower()
        if not COMMIT8_RE.match(commit8) or commit8 == "00000000":
            print("--commit8 must be the real submitted commit prefix",
                  file=sys.stderr)
            return 2
        state = bot.load_state()
        if state.get("commit8") != commit8:
            state["commit8"] = commit8
            bot.save_state(state)
    if args.preview:
        return bot.preview()
    return bot.run(once=args.once)


if __name__ == "__main__":
    raise SystemExit(main())
