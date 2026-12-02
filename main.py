"""Selective 60-minute trend-following bot for agent-fun/bars-replay/v1.

Strategy (written from the kit spec + dev-window measurements, no baselines):
- The dev window shows 1-minute noise dominates: a full round trip costs ~42 bps
  (10 bps fee + 5 bps slippage each way + impact), while QQQX/SPYX barely move
  (mean |1m| 0.7 / 0.4 bps, most bars flat). Overtrading there is pure fee bleed.
- The one robust signal measured on the dev data: a 60-minute trailing return
  correlates positively (~+0.2) with the *next* 60-minute return on NVDAX, QQQX
  and TSLAX, while 15/30/120/240-minute trailing returns do not. So the bot only
  trades a confirmed 60-minute trend, on the assets that actually move.
- Entry: flat in the symbol, 60m log-return >= +50 bps, 30m return >= +20 bps
  (trend still building, not already fading), 15m return >= -5 bps, and the
  close above its 60-bar EMA. One entry risks 30% of equity.
- Exit: trailing stop 45 bps below the peak since entry, hard stop 70 bps below
  the entry price, trend-fade exit when the 30m return turns < -30 bps, or a
  360-bar max hold. After an exit, a 10-bar cooldown before re-entering the
  same symbol, so a whipsaw does not re-trigger immediately.
- Quiet assets (QQQX/SPYX) almost never clear the 50 bps bar, so the bot
  effectively stays out of them instead of paying fees on flat bars.
- Fully deterministic: no clock, no network, no randomness; all state derives
  from the bars the harness sends. One reply per batch, at most 16 orders.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy parameters (basis points, bars) -------------------------------
ENTRY_R60_BPS = 50        # 60-minute trailing return needed to enter
ENTRY_R30_BPS = 20        # 30-minute return must still be positive-ish
ENTRY_R15_MIN_BPS = -5    # 15-minute return must not already be fading
EXIT_TRAIL_BPS = 45       # trailing stop below peak since entry
EXIT_STOP_BPS = 70        # hard stop below entry price
EXIT_FADE_R30_BPS = -30   # 30-minute return turning negative = trend over
MAX_HOLD_BARS = 360       # 6 hours max per position
COOLDOWN_BARS = 10        # bars to wait after an exit before re-entering
SIZE_FRACTION_BPS = 3000  # 30% of equity per entry
MAX_SLIPPAGE_BPS = 300    # generous vs 1-minute gaps; fills are at next open
HISTORY = 300             # closes kept per symbol


class SymbolState:
    __slots__ = ("closes", "entry_price", "peak", "entry_seq", "cooldown_until")

    def __init__(self):
        self.closes = []          # int closes, latest last
        self.entry_price = None  # close at the batch the entry was decided
        self.peak = None         # highest close seen while holding
        self.entry_seq = -1
        self.cooldown_until = -1


def _ret_bps(closes, n):
    """Log-return over the last n bars, in basis points (float)."""
    if len(closes) <= n:
        return None
    a = closes[-1 - n]
    b = closes[-1]
    if a <= 0 or b <= 0:
        return None
    return math.log(b / a) * 10000.0


def _ema(closes, n):
    """Simple EMA(n) of closes, seeded on the first close in history."""
    if not closes:
        return None
    k = 2.0 / (n + 1)
    ema = float(closes[0])
    for c in closes[1:]:
        ema += k * (float(c) - ema)
    return ema


def on_batch(state, batch):
    if state.warming_up:
        return []
    orders = []
    seq = state.seq
    for bar in batch["bars"]:
        sym = bar["symbol"]
        st = _STATES.setdefault(sym, SymbolState())
        st.closes.append(int(bar["c"]))
        if len(st.closes) > HISTORY:
            del st.closes[: len(st.closes) - HISTORY]
    for sym, st in _STATES.items():
        close = state.close(sym)
        if close is None or len(st.closes) < 121:
            continue
        holding = state.positions.get(sym)
        if holding is not None and holding.qty > 0:
            # --- manage an open position --------------------------------
            if st.entry_price is None:
                # Position arrived without our entry record (should not happen,
                # but track from the account's cost basis instead of crashing).
                st.entry_price = close
                st.peak = close
                st.entry_seq = seq
            if close > st.peak:
                st.peak = close
            trail_hit = close <= st.peak * (10000 - EXIT_TRAIL_BPS) // 10000
            stop_hit = close <= st.entry_price * (10000 - EXIT_STOP_BPS) // 10000
            r30 = _ret_bps(st.closes, 30)
            fade_hit = r30 is not None and r30 < EXIT_FADE_R30_BPS
            aged = (seq - st.entry_seq) >= MAX_HOLD_BARS
            if trail_hit or stop_hit or fade_hit or aged:
                orders.append({
                    "side": "sell", "symbol": sym,
                    "qty": holding.qty, "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                st.entry_price = None
                st.peak = None
                st.cooldown_until = seq + COOLDOWN_BARS
        else:
            # --- look for an entry ---------------------------------------
            if seq < st.cooldown_until:
                continue
            r60 = _ret_bps(st.closes, 60)
            r30 = _ret_bps(st.closes, 30)
            r15 = _ret_bps(st.closes, 15)
            if r60 is None or r30 is None or r15 is None:
                continue
            if r60 < ENTRY_R60_BPS or r30 < ENTRY_R30_BPS or r15 < ENTRY_R15_MIN_BPS:
                continue
            ema60 = _ema(st.closes, 60)
            if ema60 is None or close <= ema60:
                continue
            room = state.weight_room(sym)
            if room <= 0:
                continue
            notional = state.equity * SIZE_FRACTION_BPS // 10000
            notional = min(notional, room)
            if notional < 1_000_000:  # min notional $1
                continue
            # Buys of one reply share the cash on hand; cap by cash left.
            spent = sum(int(o["notional_quote_units"]) for o in orders
                        if o["side"] == "buy")
            if spent + notional > state.cash:
                notional = state.cash - spent
                if notional < 1_000_000:
                    continue
            orders.append({
                "side": "buy", "symbol": sym,
                "notional_quote_units": notional,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            st.entry_price = close
            st.peak = close
            st.entry_seq = seq
    return orders


_STATES = {}

if __name__ == "__main__":
    makefun_bars.run(on_batch)
