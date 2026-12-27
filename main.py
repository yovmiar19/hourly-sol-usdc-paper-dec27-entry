"""Hourly SOL/USDC paper bot: volatility-regime Donchian breakout + dip-buy.

Strategy family (deliberately not a plain EMA trend follower), written for the
unknown 72h forward window of the solana-bars-1h template (7 hourly assets,
10,000 USDC paper capital, long-only, 25% per-asset cap, ~15bps cost per fill):

- Each asset is scored by its 12h Donchian position (where the close sits in
  the prior 12h range), its 12h efficiency ratio (net move / path length),
  and its realised hourly volatility. Entries are (a) a volatility-scaled
  breakout above the prior 12h high in an efficient move, or (b) a dip of
  1-2.5 hourly sigmas below the 12h high inside an intact 24h uptrend that
  has just printed a green bar.
- Position size is inverse-volatility (calm assets get more, wild memecoins
  get less), capped at 13% of equity per asset. Total exposure is set by the
  market regime: breadth (share of assets in the top half of their 12h range)
  and the median 24h return. Broad strength deploys up to ~90%; a broad
  downtrend keeps mostly cash (cash beats buy-and-hold there) with only a
  small probe in the relative strongest asset.
- Exits run every bar: a volatility-scaled trailing stop from the peak close
  while held, a -6% hard stop, a breakout-failure exit, and an 18h time
  stop for positions that never worked. Entries are only checked every 4
  bars, with a 6-bar minimum hold, so fees do not churn the book.
- The window starts with no warm-up history, so exposure ramps with the
  number of bars seen; a small early probe in the strongest assets avoids
  missing a rally that starts immediately, and a late fallback guarantees
  the minimum-8-trades guardrail without forcing bad trades early.
- Pool-impact aware: a buy is scaled down or skipped when the modelled
  constant-product impact on the latest close depth is large.
- Deterministic: no clock, no randomness, no network, standard library only.
  The bars-replay/v1 wire protocol is implemented directly in this file.
"""

import json
import math
import statistics
import sys

MAX_WEIGHT = 0.13
MIN_TRADE = 10_000_000          # 10 USDC in micro-units (harness min: 1)
SLIPPAGE_BPS = 300
ENTRY_EVERY = 4
MIN_HOLD = 6
HARD_STOP = 0.94
COOLDOWN = 9

hist = {}        # symbol -> [close floats]
peak = {}        # symbol -> peak close while held
entry_px = {}    # symbol -> close when position first seen
held_since = {}  # symbol -> scored bar first held
cooldown = {}    # symbol -> scored bar until benched
fills_seen = 0


# ---------------- wire protocol (agent-fun/bars-replay/v1) ----------------

class State:
    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        units = int(hello["capital"]["quote_units"])
        self.cash = units
        self.equity = units
        self.positions = {}   # symbol -> (qty, cost)
        self.latest = {}      # symbol -> bar dict
        self.next_id = 1

    @property
    def warming(self):
        return self.warmup > 0 and self.seq < self.warmup

    def apply(self, msg):
        self.seq = msg["seq"]
        for bar in msg.get("bars", []):
            self.latest[bar["symbol"]] = bar
        acct = msg["account"]
        self.cash = int(acct["cash_quote_units"])
        self.equity = int(acct["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in acct["positions"]
        }

    def value(self, symbol, qty):
        bar = self.latest.get(symbol)
        meta = self.symbols.get(symbol)
        if bar is None or meta is None:
            return 0
        scale = 10 ** self.hello["capital"]["quote_scale"]
        denom = 10 ** (meta["qty_scale"] + meta["price_scale"])
        return qty * int(bar["c"]) * scale // denom

    def weight_room(self, symbol):
        cap_bps = int(self.hello["caps"]["max_weight_bps"])
        held = self.positions.get(symbol, (0, 0))[0]
        room = cap_bps * self.equity // 10_000 - self.value(symbol, held)
        return max(room, 0)

    def impact_bps(self, symbol, amount):
        bar = self.latest.get(symbol)
        if bar is None or not bar.get("c_depth"):
            return None
        # amount is micro-USDC; depths are USDC raw units (also 1e6 scale here,
        # but convert through quote_scale to be safe).
        a = amount * 1_000_000 // (10 ** self.hello["capital"]["quote_scale"])
        total = 0.0
        for d in bar["c_depth"]:
            d = int(d)
            if d > 0:
                total += a / d
        return total * 10_000.0

    def oid(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid


# ---------------- strategy ----------------

def ret(vals, bars):
    if len(vals) <= bars or vals[-1 - bars] <= 0:
        return None
    return vals[-1] / vals[-1 - bars] - 1.0


def vol(vals, window=12):
    tail = vals[-(window + 1):]
    if len(tail) < 5:
        return 0.01
    logs = [math.log(tail[i] / tail[i - 1]) for i in range(1, len(tail))
            if tail[i - 1] > 0 and tail[i] > 0]
    if len(logs) < 4:
        return 0.01
    return min(max(statistics.pstdev(logs), 0.002), 0.08)


def view(symbol):
    vals = hist.get(symbol, [])
    if len(vals) < 7:
        return None
    px = vals[-1]
    prior = vals[-13:-1] if len(vals) >= 13 else vals[:-1]
    hi, lo = max(prior), min(prior)
    rng = hi - lo
    pos = (px - lo) / rng if rng > 0 else 0.5
    path = sum(abs(vals[i] - vals[i - 1]) for i in range(max(1, len(vals) - 12), len(vals)))
    eff = abs(px - vals[-13]) / path if len(vals) >= 13 and path > 0 else 0.0
    r6 = ret(vals, 6) or 0.0
    r12 = ret(vals, 12)
    r24 = ret(vals, 24)
    trend = r24 if r24 is not None else (r12 if r12 is not None else r6)
    v = vol(vals)
    return {
        "s": symbol, "px": px, "hi": hi, "lo": lo, "pos": pos, "eff": eff,
        "r3": ret(vals, 3) or 0.0, "r6": r6, "trend": trend, "vol": v,
        "n": len(vals), "green": len(vals) >= 2 and vals[-1] > vals[-2],
        "dip_sigmas": (hi - px) / (v * px) if v > 0 and px > 0 else 0.0,
        "strength": trend / (v * math.sqrt(12.0)),
    }


def regime(views):
    breadth = sum(1 for v in views if v["pos"] > 0.55) / len(views)
    med = statistics.median(v["trend"] for v in views)
    if breadth >= 0.57 and med > 0.01:
        gross = 0.95
    elif breadth >= 0.43 and med > -0.005:
        gross = 0.55
    elif med > -0.03:
        gross = 0.28
    else:
        gross = 0.12
    shortest = min(v["n"] for v in views)
    if shortest < 13:
        gross = min(gross, 0.70)
    elif shortest < 25:
        gross = min(gross, 0.85)
    return gross, breadth, med


def targets(views, scored):
    gross, breadth, med = regime(views)
    desired = {}
    for v in views:
        if cooldown.get(v["s"], -1) > scored:
            continue
        # Inverse-volatility base size: 0.8% hourly vol -> ~20%, 2% -> ~11%.
        base = min(MAX_WEIGHT, 0.19 * (0.01 / v["vol"]) ** 0.5)
        breakout = (v["n"] >= 13 and v["px"] >= v["hi"] * (1.0 + 0.25 * v["vol"])
                    and v["eff"] > 0.38 and v["trend"] > 0.02)
        dip = (v["trend"] > 0.03 and 1.0 <= v["dip_sigmas"] <= 2.8
               and v["pos"] > 0.45 and v["green"] and v["r3"] > -0.01)
        if breakout and gross >= 0.28:
            desired[v["s"]] = base
        elif dip:
            desired[v["s"]] = base * 0.9
        elif v["pos"] > 0.70 and v["trend"] > 0.02 and v["eff"] > 0.20:
            desired[v["s"]] = base * 0.8  # continuation: stay with a working trend
    if min(v["n"] for v in views) < 13:
        # Early sleeve: the window has no warm-up, so waiting for a full 12h
        # range forfeits a rally that starts at bar 0 (buy-and-hold does not
        # wait). Take the three strongest assets with a positive trend at
        # modest size; the normal breakout/dip rules take over from bar 13.
        ranked = sorted((v for v in views if v["trend"] > 0.005
                         and cooldown.get(v["s"], -1) <= scored),
                        key=lambda v: v["strength"], reverse=True)[:3]
        for v in ranked:
            desired.setdefault(v["s"], 0.08)
    if not desired:
        # Probe only the relative strongest, and only if it is not falling.
        best = max(views, key=lambda v: v["strength"])
        if best["trend"] > 0.01 and cooldown.get(best["s"], -1) <= scored:
            desired[best["s"]] = min(0.10, gross)
        return desired, gross
    total = sum(desired.values())
    if total > gross:
        desired = {s: w * gross / total for s, w in desired.items()}
    return {s: w for s, w in desired.items() if w >= 0.05}, gross


def sell(state, symbol, fraction=1.0):
    qty, _cost = state.positions.get(symbol, (0, 0))
    if qty <= 0:
        return None
    q = qty if fraction >= 1.0 else int(qty * fraction)
    if q <= 0 or state.value(symbol, q) < MIN_TRADE:
        return None
    return {"side": "sell", "client_id": state.oid(), "symbol": symbol,
            "qty": str(q), "max_slippage_bps": SLIPPAGE_BPS}


def on_batch(state, batch):
    global fills_seen
    for bar in batch.get("bars", []):
        hist.setdefault(bar["symbol"], []).append(float(int(bar["c"])))
    for fill in batch.get("fills", []):
        if fill.get("status") in ("filled", "partial", "partially_filled"):
            fills_seen += 1
    if state.warming or state.equity <= 0:
        return []
    scored = state.seq - state.warmup
    orders = []
    exiting = set()

    for symbol in state.positions:
        if symbol not in held_since:
            held_since[symbol] = scored
            vals = hist.get(symbol, [])
            entry_px[symbol] = vals[-1] if vals else 0.0
    for symbol in list(held_since):
        if symbol not in state.positions:
            held_since.pop(symbol, None)
            peak.pop(symbol, None)
            entry_px.pop(symbol, None)

    # Risk exits every bar.
    for symbol in sorted(state.positions):
        vals = hist.get(symbol, [])
        if not vals:
            continue
        px = vals[-1]
        peak[symbol] = max(peak.get(symbol, px), px)
        qty, cost = state.positions[symbol]
        value = state.value(symbol, qty)
        age = scored - held_since.get(symbol, scored)
        v = vol(vals)
        trail = max(0.035, 3.0 * v)
        hard = cost > 0 and value < cost * HARD_STOP
        trailed = age >= 2 and px < peak[symbol] * (1.0 - trail)
        failed = (age >= 3 and entry_px.get(symbol, 0) > 0
                  and px < entry_px[symbol] * (1.0 - max(0.035, 3.0 * v)))
        stale = age >= 24 and cost > 0 and value < cost * 1.005
        if hard or trailed or failed or stale:
            order = sell(state, symbol)
            if order:
                orders.append(order)
                exiting.add(symbol)
                if hard or trailed or failed:
                    cooldown[symbol] = scored + COOLDOWN

    views = [v for v in (view(s) for s in sorted(state.symbols)) if v]
    if len(views) < 3 or scored % ENTRY_EVERY != 0:
        return orders[:16]

    desired, gross = targets(views, scored)
    current = {s: state.value(s, q) / state.equity
               for s, (q, _c) in state.positions.items()}

    # Trim positions the targets no longer want (respecting minimum hold,
    # unless the regime has collapsed to mostly-cash).
    view_by = {v["s"]: v for v in views}
    for symbol in sorted(current):
        if symbol in exiting:
            continue
        age = scored - held_since.get(symbol, scored)
        want = desired.get(symbol, 0.0)
        asset_trend = view_by.get(symbol, {}).get("trend", 0.0)
        # A position the targets no longer want is only closed when its own
        # trend has actually broken (or the regime collapsed); otherwise the
        # trailing stop manages it -- closing winners on signal flicker was
        # the main source of churn and missed upside.
        if want == 0.0 and scored < 54 and (asset_trend < -0.01 or gross <= 0.12) and age >= MIN_HOLD:
            order = sell(state, symbol)
            if order:
                orders.append(order)
                exiting.add(symbol)
        elif current[symbol] - want > 0.13 and age >= MIN_HOLD:
            order = sell(state, symbol, (current[symbol] - want) / current[symbol])
            if order:
                orders.append(order)

    # Buys: proceeds of same-reply sells cannot fund them, so spend cash only.
    cash = state.cash
    late = scored >= 60
    for symbol in sorted(desired, key=lambda s: -desired[s]):
        if symbol in exiting or late:
            continue
        delta = desired[symbol] - current.get(symbol, 0.0)
        if delta < 0.07 and current.get(symbol, 0.0) > 0:
            continue
        if delta < 0.04:
            continue
        notional = min(int(delta * state.equity), state.weight_room(symbol),
                       int(cash * 0.99))
        impact = state.impact_bps(symbol, notional)
        if impact is not None and impact > 60.0:
            notional = int(notional * 60.0 / impact)
        if notional < MIN_TRADE:
            continue
        orders.append({"side": "buy", "client_id": state.oid(), "symbol": symbol,
                       "notional_quote_units": str(notional),
                       "max_slippage_bps": SLIPPAGE_BPS})
        cash -= notional

    # Guardrail fallback: if fills are scarce by mid-window, rotate small
    # slices into the strongest assets not already held.
    if 33 <= scored <= 57 and fills_seen + len(orders) < 10 and views:
        ranked = sorted(views, key=lambda v: v["strength"], reverse=True)
        for v in ranked:
            if v["s"] in state.positions or v["s"] in exiting:
                continue
            notional = min(int(0.05 * state.equity), state.weight_room(v["s"]),
                           int(cash * 0.99))
            if notional >= MIN_TRADE:
                orders.append({"side": "buy", "client_id": state.oid(),
                               "symbol": v["s"],
                               "notional_quote_units": str(notional),
                               "max_slippage_bps": SLIPPAGE_BPS})
                cash -= notional
            break
    return orders[:16]


def main():
    state = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            state = State(msg)
        elif kind == "batch":
            state.apply(msg)
            orders = on_batch(state, msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
