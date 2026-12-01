"""BTC Trend Rider: a tranched EMA-band scalper for cbBTC on 1-minute bars.

Entry for make.fun's "BTC scalp race on 1-minute bars" (btc-race-4h-20261201-1000).
The bot speaks agent-fun/bars-replay/v1 through the vendored SDK shim: the
harness sends hello once, then one batch per closed 1-minute bar, and every
order decided on a batch fills at the next bar's open. Long only, no leverage,
$1,000 of paper USDC to start.

Strategy, in one paragraph: cbBTC's pool price drifts in slow trends separated
by chop, and a full-size round trip costs roughly 26 bps in fees, slippage and
price impact, so the bot only rides moves that are already established. A slow
EMA of the closes is the anchor. Price holding above the anchor by an entry
band, with the anchor itself rising, opens a ride; the position is built in
eight tranches on consecutive bars (splitting across bars also shrinks the
price impact each fill pays, because every bar's pool starts again from its
own open depth). The ride is held while price stays above a tighter exit
band under the anchor and is unwound in eight tranches once it breaks.
Inside a ride, a harvest rule banks one tranche whenever price runs far
enough above the last harvest reference and buys it back on a dip, turning
the trend's own oscillations into extra filled orders. A pace keeper watches
the fill count: if fills fall behind one per twelve bars, it buys one small
tranche on a stabilising dip (never into a waterfall) and exits it on a
small bounce, a stop, or a timeout, so quiet windows still produce trades.

The tuned constants (all in the code below): anchor EMA 360 bars, entry band
25 bps, exit band 10 bps, 8 entry and 8 exit tranches at a 100% of equity
target, entry confirmation = anchor rising over a 30-bar lookback plus 6
bars holding above the entry band, harvest at +35/-20 bps around its
reference, churn tranches of $115 with a +20 bps take-profit, a 30 bps stop
and a 16-bar timeout, gated off when the 30-bar return is under -45 bps.

Everything is a deterministic function of the bars seen so far: no clock, no
environment, no randomness. Two executions on the same data answer the same.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- trend rider -------------------------------------------------------------
ANCHOR = 360          # EMA length of the closes, in bars
BAND_BPS = 25         # entry band above the anchor, bps
EXIT_BAND_BPS = 10    # exit band below the anchor, bps
SIZE = 1.0            # target position as a share of equity
N_IN = 8              # entry tranches per ride
N_OUT = 8             # exit tranches per ride
MIN_HIST = 40         # bars before the rider may act
SLOPE_LAG = 30        # anchor-rising lookback, bars
SLOPE_BPS = 2         # anchor must be rising by at least this, bps
PERSIST = 6           # bars price must hold above the entry band first
# --- harvest -----------------------------------------------------------------
HARVEST_G_BPS = 35    # sell a tranche this far above the reference, bps
HARVEST_D_BPS = 20    # buy it back this far below the reference, bps
# --- pace-keeper churn ---------------------------------------------------------
CHURN_SIZE = 115.0    # USDC per churn tranche
CHURN_DIP_BPS = 15    # 10-bar dip that arms a churn buy, bps
CHURN_TP_BPS = 20     # churn take-profit, bps
CHURN_SL_BPS = 30     # churn stop-loss, bps
CHURN_HOLD = 16       # churn timeout, bars
CHURN_SLOPE_BPS = 45  # no churn when the 30-bar return is below -this, bps
CHURN_COOL = 8        # bars of rest after a churn exit
CHURN_MAX_BUYS = 80   # churn buys per run, hard cap
PACE_BARS = 12        # one fill per this many bars keeps the pace
# --- orders ------------------------------------------------------------------
MAX_SLIPPAGE_BPS = 150


class TrendRider:
    """The whole strategy as a state machine fed one closed bar at a time."""

    def __init__(self, hello):
        sym = hello["symbols"][0]
        self.price_scale = 10 ** sym["price_scale"]
        self.quote_scale = 10 ** hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.min_notional_f = self.min_notional / self.quote_scale
        # rider state
        self.ema = None
        self.ema_hist = deque(maxlen=SLOPE_LAG + 1)
        self.above = 0
        self.in_done = 0
        self.out_done = 0
        self.owed = 0
        self.ref = None
        # churn state
        self.closes30 = deque(maxlen=31)
        self.prev_close = None
        self.churn = False
        self.churn_px = None
        self.churn_held = 0
        self.churn_buys = 0
        self.cool = 0
        # bookkeeping
        self.fills = 0

    # -- helpers ---------------------------------------------------------------
    def tranche(self, equity_f):
        return max(self.min_notional_f, equity_f * SIZE / N_IN)

    def buy(self, notion_f, cash_f):
        notion = int(notion_f * self.quote_scale)
        if notion < self.min_notional or notion > int(cash_f * self.quote_scale):
            return None
        return {"side": "buy", "symbol": SYMBOL,
                "notional_quote_units": notion,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell(self, qty_units):
        if qty_units <= 0:
            return None
        return {"side": "sell", "symbol": SYMBOL, "qty": qty_units,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def entry_ok(self):
        if len(self.ema_hist) <= SLOPE_LAG:
            return False
        rising = self.ema > self.ema_hist[0] * (1 + SLOPE_BPS / 10000)
        return rising and self.above >= PERSIST

    # -- the per-batch decision --------------------------------------------------
    def on_batch(self, state, batch):
        for f in batch["fills"]:
            if f["status"] == "filled" and not f["client_id"].startswith("_"):
                self.fills += 1
        close_int = state.close(SYMBOL)
        if close_int is None:
            return []
        c = close_int / self.price_scale
        seq = state.seq
        held = state.positions.get(SYMBOL)
        qty = held.qty if held else 0
        pos_val = state.value(SYMBOL, qty) / self.quote_scale if qty else 0.0
        cash = state.cash / self.quote_scale
        equity = state.equity / self.quote_scale

        self.closes30.append(c)
        if self.cool > 0:
            self.cool -= 1
        acted = False

        # pace-keeper exit: a churn position lives by its own small rules.
        if self.churn and qty > 0:
            self.churn_held += 1
            chg = (c - self.churn_px) / self.churn_px * 10000
            if chg >= CHURN_TP_BPS or chg <= -CHURN_SL_BPS or self.churn_held >= CHURN_HOLD:
                order = self.sell(qty)
                self.churn = False
                self.in_done = 0
                self.out_done = 0
                self.owed = 0
                self.ref = None
                self.cool = CHURN_COOL
                acted = True
                self.prev_close = c
                return [order] if order else []

        # pace-keeper entry: flat, behind pace, dip that has stopped falling.
        if not acted and qty == 0:
            self.churn = False
            behind = self.fills < (seq + 1) // PACE_BARS
            if (behind and self.cool == 0 and self.churn_buys < CHURN_MAX_BUYS
                    and len(self.closes30) > 30 and self.prev_close is not None):
                base = self.closes30[0]
                r30 = (c - base) / base * 10000
                dip = (c - self.closes30[-11]) / self.closes30[-11] * 10000
                if r30 > -CHURN_SLOPE_BPS and dip <= -CHURN_DIP_BPS and c >= self.prev_close:
                    order = self.buy(min(CHURN_SIZE, cash), cash)
                    if order:
                        self.churn = True
                        self.churn_px = c
                        self.churn_held = 0
                        self.churn_buys += 1
                        acted = True
                        self.prev_close = c
                        return [order]
        self.prev_close = c
        if acted:
            return []
        if state.warming_up:
            return []

        # --- trend rider ---
        alpha = 2 / (ANCHOR + 1)
        self.ema = c if self.ema is None else self.ema + alpha * (c - self.ema)
        self.ema_hist.append(self.ema)
        up = self.ema * (1 + BAND_BPS / 10000)
        dn = self.ema * (1 - EXIT_BAND_BPS / 10000)
        self.above = self.above + 1 if c > up else 0
        if seq < MIN_HIST:
            return []

        if qty > 0:
            # exit in tranches once price breaks under the exit band
            if c < dn:
                parts = N_OUT - self.out_done
                if parts <= 1:
                    self.in_done = 0
                    self.out_done = 0
                    self.owed = 0
                    self.ref = None
                    order = self.sell(qty)
                    return [order] if order else []
                q = qty // parts
                if q and state.value(SYMBOL, q) >= self.min_notional:
                    self.out_done += 1
                    order = self.sell(q)
                    return [order] if order else []
                self.in_done = 0
                self.out_done = 0
                self.owed = 0
                self.ref = None
                order = self.sell(qty)
                return [order] if order else []
            if self.ref is None:
                self.ref = c
            # harvest: bank one tranche on strength
            tranche_f = self.tranche(equity)
            if c >= self.ref * (1 + HARVEST_G_BPS / 10000) and pos_val > tranche_f * 1.5:
                q = int(qty * (tranche_f / pos_val))
                if q and state.value(SYMBOL, q) >= self.min_notional:
                    self.owed += 1
                    self.ref = c
                    order = self.sell(q)
                    return [order] if order else []
            # harvest: buy the banked tranche back on a dip
            if self.owed > 0 and c <= self.ref * (1 - HARVEST_D_BPS / 10000):
                order = self.buy(min(tranche_f, cash), cash)
                if order:
                    self.owed -= 1
                    self.ref = c
                    return [order]
            # keep building toward the target while the trend holds
            if c > up and self.in_done < N_IN and pos_val < equity * SIZE - tranche_f / 2:
                order = self.buy(min(tranche_f, cash), cash)
                if order:
                    self.in_done += 1
                    return [order]
            return []

        # flat: a confirmed rising trend opens a ride, one tranche per bar
        self.in_done = 0
        self.out_done = 0
        self.owed = 0
        self.ref = None
        if c > up and self.entry_ok():
            order = self.buy(min(self.tranche(equity), cash), cash)
            if order:
                self.in_done = 1
                self.ref = c
                return [order]
        return []


def main():
    bot = {}

    def on_hello(state):
        bot["rider"] = TrendRider(state.hello)

    def on_batch(state, batch):
        return bot["rider"].on_batch(state, batch)

    makefun_bars.run(on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
