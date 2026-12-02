"""Deterministic 1-minute cbBTC/USDC dual-horizon trading bot for the 24-hour live race.

Two complementary alpha engines sharing one clean position manager:
1. Signal A (Sharp Dislocation Rebound):
   Enters when cbBTC drops <= -70 bps below EMA-60 or <= -55 bps below EMA-30
   and prints a non-negative 1-minute stabilization bar. Harvests 30-150 minute
   mean-reversion rebounds with an armed trailing stop, and seamlessly upgrades
   into Signal B if a V-reversal builds into a confirmed 2-hour uptrend.
2. Signal B (Macro 2-Hour Uptrend Pullback Rider):
   Enters when trailing 120-bar return is >= +75 bps and price pulls back
   <= -20 bps below EMA-30 with a non-negative 1-minute tick. Rides multi-hour
   trend continuations with a wide trailing stop.
3. Execution & Risk:
   Scales entries and normal exits across 6 bars to minimize constant-product
   pool price impact, unwinds cleanly over the final 10 bars of the 24h window,
   and maintains a minimal compliance safeguard if no setup fires.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

SYMBOL = "CBBTC"
WINDOW_BARS = 1440
UNWIND_START_BAR = 1428
LAST_ACTION_BAR = 1438
LAST_NEW_ENTRY_BAR = 1360
COMPLIANCE_FALLBACK_BAR = 1430

# Indicator horizons
EMA_FAST_SPAN = 30
EMA_SLOW_SPAN = 60
MACRO_LOOKBACK = 120

# Signal A: sharp dislocation rebound
SIG_A_DEV60_BPS = -70.0
SIG_A_DEV30_BPS = -55.0
SIG_A_R1_MIN_BPS = 0.0
SIG_A_TRAIL_ARM_BPS = 55.0
SIG_A_TRAIL_DROP_BPS = 28.0
SIG_A_TP_CAP_BPS = 220.0
SIG_A_MAX_HOLD_BARS = 150
SIG_A_STOP_LOSS_BPS = 160.0
SIG_A_UPGRADE_PNL_BPS = 70.0

# Signal B: macro 2-hour uptrend pullback continuation
SIG_B_R120_MIN_BPS = 75.0
SIG_B_DEV30_MAX_BPS = -20.0
SIG_B_R1_MIN_BPS = 0.0
SIG_B_TRAIL_ARM_BPS = 85.0
SIG_B_TRAIL_DROP_BPS = 55.0
SIG_B_MAX_HOLD_BARS = 480
SIG_B_STOP_LOSS_BPS = 115.0

# Multi-bar execution and cooldowns
ENTRY_SLICES = 6
EXIT_SLICES = 6
URGENT_EXIT_SLICES = 2
LOSS_COOLDOWN_BARS = 45
WIN_COOLDOWN_BARS = 15
NORMAL_SLIP_BPS = 300
URGENT_SLIP_BPS = 600


class DualHorizonBot:
    def __init__(self):
        self.min_notional = 1_000_000
        self.price_scale_factor = 10_000_000
        self.ema30 = None
        self.ema60 = None
        self.closes = []
        self.filled_trades = 0

        self.mode = "flat"  # flat | entering | holding | exiting
        self.active_signal = None  # "A" | "B"
        self.slices_left = 0
        self.entry_bar = 0
        self.peak_close = 0.0
        self.cooldown = 0
        self.urgent = False

    def on_hello(self, state):
        self.min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        q_scale = int(state.hello["capital"]["quote_scale"])
        meta = state.symbols.get(SYMBOL)
        if meta is not None:
            exp = int(meta["qty_scale"]) + int(meta["price_scale"]) - q_scale
            self.price_scale_factor = 10 ** exp

    def _held_qty(self, state):
        h = state.positions.get(SYMBOL)
        return h.qty if h else 0

    def _held_cost(self, state):
        h = state.positions.get(SYMBOL)
        return h.cost if h else 0

    def _sell_slice(self, state, qty, parts_left, slip_bps):
        if qty <= 0:
            return []
        if parts_left <= 1:
            return [{"side": "sell", "symbol": SYMBOL, "qty": qty, "max_slippage_bps": slip_bps}]
        part = qty // parts_left
        # Never send a partial sell below min_notional or leave sub-min_notional dust
        if part <= 0 or state.value(SYMBOL, part) < self.min_notional:
            return [{"side": "sell", "symbol": SYMBOL, "qty": qty, "max_slippage_bps": slip_bps}]
        if state.value(SYMBOL, qty - part) < self.min_notional * 2:
            return [{"side": "sell", "symbol": SYMBOL, "qty": qty, "max_slippage_bps": slip_bps}]
        return [{"side": "sell", "symbol": SYMBOL, "qty": part, "max_slippage_bps": slip_bps}]

    def _buy_slice(self, state, parts_left, slip_bps):
        cash = state.cash
        if cash < self.min_notional:
            return []
        if parts_left <= 1:
            spend = cash
        else:
            spend = cash // parts_left
            if spend < self.min_notional or cash - spend < self.min_notional:
                spend = cash
        return [{
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": spend,
            "max_slippage_bps": slip_bps,
        }]

    def _start_entry(self, state, signal_tag, bar_idx, close_f):
        self.mode = "entering"
        self.active_signal = signal_tag
        self.entry_bar = bar_idx
        self.peak_close = close_f
        self.slices_left = ENTRY_SLICES
        orders = self._buy_slice(state, self.slices_left, NORMAL_SLIP_BPS)
        self.slices_left -= 1
        if self.slices_left <= 0 or (orders and int(orders[0]["notional_quote_units"]) >= state.cash):
            self.mode = "holding"
        return orders

    def _start_exit(self, state, qty, urgent, cooldown_bars):
        self.cooldown = max(self.cooldown, cooldown_bars)
        self.mode = "exiting"
        self.urgent = urgent
        self.slices_left = URGENT_EXIT_SLICES if urgent else EXIT_SLICES
        slip = URGENT_SLIP_BPS if urgent else NORMAL_SLIP_BPS
        orders = self._sell_slice(state, qty, self.slices_left, slip)
        self.slices_left -= 1
        if self.slices_left <= 0 or (orders and int(orders[0]["qty"]) >= qty):
            self.mode = "flat"
            self.urgent = False
        return orders

    def on_batch(self, state, batch):
        for fill in batch.get("fills", ()):
            if fill.get("status") == "filled":
                self.filled_trades += 1

        bar = None
        for item in batch.get("bars", ()):
            if item.get("symbol") == SYMBOL:
                bar = item
                break
        if bar is None:
            return []

        close_f = float(int(bar["c"]))
        self.closes.append(close_f)
        a30 = 2.0 / (EMA_FAST_SPAN + 1.0)
        a60 = 2.0 / (EMA_SLOW_SPAN + 1.0)
        self.ema30 = close_f if self.ema30 is None else a30 * close_f + (1.0 - a30) * self.ema30
        self.ema60 = close_f if self.ema60 is None else a60 * close_f + (1.0 - a60) * self.ema60

        if state.warming_up:
            return []

        if self.cooldown > 0:
            self.cooldown -= 1

        n = len(self.closes)
        bar_idx = state.seq - state.warmup_bars
        qty = self._held_qty(state)

        # Clean multi-bar end-of-window unwind (avoids single large flatten impact)
        if UNWIND_START_BAR <= bar_idx <= LAST_ACTION_BAR and qty > 0:
            rem = (LAST_ACTION_BAR + 1) - bar_idx
            return self._sell_slice(state, qty, rem, URGENT_SLIP_BPS)

        # Minimal compliance safeguard if zero setups triggered over the full 24h window
        # Uses a range rather than a single bar so a gap at 1430/1431 still guarantees a fill
        if COMPLIANCE_FALLBACK_BAR <= bar_idx <= LAST_ACTION_BAR and self.filled_trades == 0 and qty == 0:
            fallback_spend = max(self.min_notional, 2_000_000)
            if state.cash >= fallback_spend:
                return [{
                    "side": "buy",
                    "symbol": SYMBOL,
                    "notional_quote_units": fallback_spend,
                    "max_slippage_bps": URGENT_SLIP_BPS,
                }]

        # State-sync invariant in case a prior order was rejected on a gap or slippage spike
        if self.mode == "flat" and qty > 0:
            self.mode = "holding"
            if self.active_signal is None:
                self.active_signal = "A"
            if self.peak_close <= 0.0:
                self.peak_close = close_f
        elif self.mode in ("holding", "exiting") and qty == 0:
            self.mode = "flat"
            self.urgent = False

        if n < 2:
            return []

        r1 = (close_f / self.closes[-2] - 1.0) * 10_000.0
        dev30 = (close_f / self.ema30 - 1.0) * 10_000.0
        dev60 = (close_f / self.ema60 - 1.0) * 10_000.0
        r120 = (close_f / self.closes[-MACRO_LOOKBACK - 1] - 1.0) * 10_000.0 if n > MACRO_LOOKBACK else 0.0

        # 1. Continue sliced exit
        if self.mode == "exiting":
            slip = URGENT_SLIP_BPS if self.urgent else NORMAL_SLIP_BPS
            orders = self._sell_slice(state, qty, max(1, self.slices_left), slip)
            self.slices_left -= 1
            if self.slices_left <= 0 or (orders and int(orders[0]["qty"]) >= qty):
                self.mode = "flat"
                self.urgent = False
            return orders

        # 2. Continue sliced entry
        if self.mode == "entering":
            if state.cash < self.min_notional or self.slices_left <= 0:
                self.mode = "holding" if qty > 0 else "flat"
                self.peak_close = max(self.peak_close, close_f)
            else:
                orders = self._buy_slice(state, self.slices_left, NORMAL_SLIP_BPS)
                self.slices_left -= 1
                if self.slices_left <= 0 or (orders and int(orders[0]["notional_quote_units"]) >= state.cash):
                    self.mode = "holding"
                    self.peak_close = max(self.peak_close, close_f)
                return orders

        # 3. Manage open position
        if qty > 0 and self.mode == "holding":
            self.peak_close = max(self.peak_close, close_f)
            cost = self._held_cost(state)
            avg_price = (cost * self.price_scale_factor) / qty if qty > 0 else close_f
            pnl_bps = (close_f / avg_price - 1.0) * 10_000.0
            peak_pnl_bps = (self.peak_close / avg_price - 1.0) * 10_000.0
            draw_bps = (1.0 - close_f / self.peak_close) * 10_000.0 if self.peak_close > 0.0 else 0.0
            held_bars = bar_idx - self.entry_bar

            should_exit = False
            urgent = False
            if self.active_signal == "A":
                if n > MACRO_LOOKBACK and pnl_bps >= SIG_A_UPGRADE_PNL_BPS and r120 >= SIG_B_R120_MIN_BPS:
                    self.active_signal = "B"
                elif pnl_bps <= -SIG_A_STOP_LOSS_BPS:
                    should_exit = True
                    urgent = True
                elif peak_pnl_bps >= SIG_A_TRAIL_ARM_BPS and draw_bps >= SIG_A_TRAIL_DROP_BPS and r1 <= 1.0:
                    should_exit = True
                elif pnl_bps >= SIG_A_TP_CAP_BPS and r1 <= 0.0:
                    should_exit = True
                elif held_bars >= SIG_A_MAX_HOLD_BARS and r1 <= 0.0:
                    should_exit = True
            else:
                if pnl_bps <= -SIG_B_STOP_LOSS_BPS:
                    should_exit = True
                    urgent = True
                elif peak_pnl_bps >= SIG_B_TRAIL_ARM_BPS and draw_bps >= SIG_B_TRAIL_DROP_BPS and r1 <= 0.0:
                    should_exit = True
                elif held_bars >= SIG_B_MAX_HOLD_BARS and r1 <= 0.0:
                    should_exit = True

            if should_exit:
                cd = LOSS_COOLDOWN_BARS if pnl_bps < 0.0 else WIN_COOLDOWN_BARS
                return self._start_exit(state, qty, urgent, cd)
            return []

        # 4. Flat: evaluate Signal A (sharp dislocation) and Signal B (macro uptrend pullback)
        if qty == 0 and self.cooldown == 0 and state.cash >= self.min_notional and bar_idx <= LAST_NEW_ENTRY_BAR:
            if n >= EMA_FAST_SPAN and ((dev60 <= SIG_A_DEV60_BPS) or (dev30 <= SIG_A_DEV30_BPS)) and r1 >= SIG_A_R1_MIN_BPS:
                return self._start_entry(state, "A", bar_idx, close_f)
            if n > MACRO_LOOKBACK and r120 >= SIG_B_R120_MIN_BPS and dev30 <= SIG_B_DEV30_MAX_BPS and r1 >= SIG_B_R1_MIN_BPS:
                return self._start_entry(state, "B", bar_idx, close_f)

        return []


def main():
    bot = DualHorizonBot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
