#!/usr/bin/env python3
"""BTC Ledger bot: selective trend following in BTC terms.

Reads one candle line per asset on stdin (agent-fun/btc-ledger/v1) and
answers each line with exactly one decision line on stdout:
{"action":"hold"} or {"action":"buy","pct":N} / {"action":"sell","pct":N}
with N a whole percent from 20 to 100 of total holdings.

Score is final BTC times (1 - worst drawdown), so capital preservation
matters as much as return: cash (BTC) never draws down in BTC terms.
The bot therefore stays in BTC by default and only risks a capped slice
on a clear uptrend, exiting when the trend breaks or a stop is hit.
Deterministic: no randomness, no network, no wall-clock decisions.
"""

import json
import sys

FEE_KEEP = 0.997  # 0.3% fee on every fill
SCALE = 1e12  # prices arrive as pBTC integers; BTC per unit = p / 1e12

FAST_N = 8  # 8 x 15m = 2h
SLOW_N = 32  # 32 x 15m = 8h
BUY_BUFFER = 1.003  # fast must beat slow by 0.3% to enter (covers the fee)
SELL_BUFFER = 0.999  # fast below slow x 0.999 exits
STOP_LOSS = 0.94  # exit if close falls 6% below average entry
BUY_PCT = 30
SELL_PCT = 100  # harness caps a sell at the position held
MAX_TOTAL_EXPOSURE = 0.60  # alts together at most 60% of holdings
MAX_ASSET_EXPOSURE = 0.40  # one asset at most 40% of holdings
COOLDOWN_LINES = 24  # lines to wait per asset after an order (~8 steps)
FALLBACK_AFTER_LINES = 600  # force one eligibility trade late if none yet


class Ledger:
    """Approximate portfolio mirror so decisions know what is held.

    The harness gives no portfolio feedback, so fills are simulated the
    way the rules state them: an order decided on one candle fills at
    the next candle's open for the same asset, less the 0.3% fee.
    """

    def __init__(self):
        self.btc = 1.0
        self.qty = {}  # asset -> units held
        self.cost = {}  # asset -> average entry price (BTC per unit)
        self.latest = {}  # asset -> latest close (BTC per unit)
        self.pending = []  # dicts: asset, side, spend (buy) or qty (sell)
        self.trades = 0  # filled orders of our own (closing sale excluded)

    def equity(self):
        total = self.btc
        for asset, q in self.qty.items():
            if q > 0:
                total += q * self.latest.get(asset, 0.0)
        return total

    def exposure(self, asset=None):
        eq = self.equity()
        if eq <= 0:
            return 0.0
        if asset is not None:
            return self.qty.get(asset, 0.0) * self.latest.get(asset, 0.0) / eq
        held = 0.0
        for a, q in self.qty.items():
            if q > 0:
                held += q * self.latest.get(a, 0.0)
        return held / eq

    def pending_spend(self):
        return sum(p["spend"] for p in self.pending if p["side"] == "buy")

    def fill_pending(self, asset, open_btc):
        """Fill queued orders for this asset at its new candle open."""
        still = []
        for order in self.pending:
            if order["asset"] != asset or open_btc <= 0:
                still.append(order)
                continue
            if order["side"] == "buy":
                spend = order["spend"]
                if spend <= 0 or spend > self.btc:
                    continue  # rejected: not enough BTC left
                got = spend * FEE_KEEP / open_btc
                if got <= 0:
                    continue
                old_q = self.qty.get(asset, 0.0)
                old_c = self.cost.get(asset, open_btc)
                new_q = old_q + got
                self.cost[asset] = (old_q * old_c + got * open_btc) / new_q
                self.qty[asset] = new_q
                self.btc -= spend
                self.trades += 1
            else:
                have = self.qty.get(asset, 0.0)
                sell_q = min(order["qty"], have)
                if sell_q <= 0:
                    continue
                self.btc += sell_q * open_btc * FEE_KEEP
                self.qty[asset] = have - sell_q
                if self.qty[asset] <= 0:
                    self.qty[asset] = 0.0
                    self.cost.pop(asset, None)
                self.trades += 1
        self.pending = still


def mean(values):
    return sum(values) / len(values) if values else 0.0


class Bot:
    def __init__(self):
        self.ledger = Ledger()
        self.history = {}  # asset -> list of closes (BTC per unit)
        self.cooldown = {}  # asset -> lines remaining before next order
        self.lines_seen = 0
        self.fallback_done = False

    def decide(self, asset, open_btc, close_btc):
        led = self.ledger
        # Fills land at this candle's open, before its decision is made.
        led.fill_pending(asset, open_btc)
        led.latest[asset] = close_btc
        hist = self.history.setdefault(asset, [])
        hist.append(close_btc)
        if len(hist) > 400:
            del hist[:-400]
        self.lines_seen += 1
        if self.cooldown.get(asset, 0) > 0:
            self.cooldown[asset] -= 1

        held = led.qty.get(asset, 0.0) > 0
        # Stop-loss first: cap the damage any one position can do.
        if held and asset in led.cost and close_btc < led.cost[asset] * STOP_LOSS:
            return self._sell(asset)
        if len(hist) < SLOW_N:
            return self._maybe_fallback(asset, hist)
        fast = mean(hist[-FAST_N:])
        slow = mean(hist[-SLOW_N:])
        if slow <= 0:
            return {"action": "hold"}
        # Exit when the uptrend that justified entry has broken.
        if held and fast < slow * SELL_BUFFER:
            return self._sell(asset)
        # Enter only on a clear uptrend with room under both caps.
        # Size scales with trend strength: a marginal cross risks the
        # 20% minimum, a strong one up to 40% of holdings.
        if fast > slow * BUY_BUFFER and close_btc > slow:
            if self.cooldown.get(asset, 0) > 0:
                return {"action": "hold"}
            if led.exposure() >= MAX_TOTAL_EXPOSURE:
                return {"action": "hold"}
            if led.exposure(asset) >= MAX_ASSET_EXPOSURE:
                return {"action": "hold"}
            strength = fast / slow
            if strength >= 1.015:
                pct = 40
            elif strength >= 1.005:
                pct = BUY_PCT
            else:
                pct = 20
            spend = led.equity() * pct / 100.0
            if spend > led.btc - led.pending_spend():
                return {"action": "hold"}
            return self._buy(asset, pct)
        return self._maybe_fallback(asset, hist)

    def _buy(self, asset, pct):
        led = self.ledger
        spend = led.equity() * pct / 100.0
        led.pending.append({"asset": asset, "side": "buy", "spend": spend})
        self.cooldown[asset] = COOLDOWN_LINES
        return {"action": "buy", "pct": pct}

    def _sell(self, asset):
        led = self.ledger
        eq = led.equity()
        close_btc = led.latest.get(asset, 0.0)
        qty = eq * SELL_PCT / 100.0 / close_btc if close_btc > 0 else 0.0
        led.pending.append({"asset": asset, "side": "sell", "qty": qty})
        self.cooldown[asset] = COOLDOWN_LINES
        return {"action": "sell", "pct": SELL_PCT}

    def _maybe_fallback(self, asset, hist):
        """An entry with no filled trade takes no prize. If the trend
        rules never fired, place one minimum-size buy late in the run
        on the asset with the strongest slow-window momentum."""
        if self.fallback_done or self.ledger.trades > 0 or self.ledger.pending:
            return {"action": "hold"}
        if self.lines_seen < FALLBACK_AFTER_LINES or len(hist) < SLOW_N:
            return {"action": "hold"}
        best_asset, best_mom = None, None
        for other, other_hist in self.history.items():
            if len(other_hist) < SLOW_N:
                continue
            base = mean(other_hist[-SLOW_N:])
            if base <= 0:
                continue
            mom = other_hist[-1] / base
            if best_mom is None or mom > best_mom:
                best_asset, best_mom = other, mom
        if best_asset != asset:
            return {"action": "hold"}
        self.fallback_done = True
        return self._buy(asset, 20)


def parse_price(raw):
    try:
        return int(raw) / SCALE
    except (TypeError, ValueError):
        return 0.0


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        decision = {"action": "hold"}
        try:
            msg = json.loads(line)
            asset = msg.get("asset", "")
            open_btc = parse_price(msg.get("open", "0"))
            close_btc = parse_price(msg.get("close", "0"))
            if asset and close_btc > 0:
                decision = bot.decide(asset, open_btc, close_btc)
        except Exception:
            decision = {"action": "hold"}
        out.write(json.dumps(decision) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
