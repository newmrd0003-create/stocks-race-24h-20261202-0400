"""Selective burst trend-following bot for agent-fun/bars-replay/v1.

Strategy (written from the kit spec + dev-window measurements, no baselines):
- A full round trip costs ~42 bps (10 bps fee + 5 bps slippage each way +
  impact), while QQQX/SPYX barely move (mean |1m| 0.7 / 0.4 bps, most bars
  flat). Overtrading there is pure fee bleed, and the kit baselines confirm
  it: every active baseline loses $31-$65 on the dev window.
- The robust signals measured on the dev data: (a) a 60-minute trailing
  return correlates positively (~+0.2) with the *next* 60 minutes on NVDAX /
  TSLAX; (b) the big moves come as short bursts (best 60m NVDAX move +338 bps,
  concentrated 09:00-16:00 UTC) so the entry trigger must be fast: a 15-minute
  return >= +30 bps together with a 60-minute return >= +15 bps, 30-minute
  return >= 0, and the close above its 60-bar EMA. (c) A 240-minute return
  below zero marks a falling regime: entries are blocked there, which cuts
  most of the losing trades in the window's falling second half.
- Position: built in up to 4 slices of 15/15/10/10% of equity (50% max),
  added every >=15 bars while the 60-minute trend stays strong. Wide exits so
  noise does not stop the bot out of a burst: trailing stop 120 bps below the
  peak since entry, hard stop 200 bps below entry, trend-fade exit when the
  30-minute return turns < -75 bps, 240-bar max hold, 5-bar cooldown after an
  exit before re-entering the same symbol.
- Quiet assets (QQQX/SPYX) almost never clear the entry bar, so the bot
  effectively stays out of them instead of paying fees on flat bars.
- Fully deterministic: no clock, no network, no randomness; all state derives
  from the bars the harness sends. One reply per batch, at most 16 orders.

Dev-window result (grade-local, reproduced by an independent backtest):
net PnL about +$16.50, 26 trades, max drawdown ~0.8%, net PnL at 2x fees
about +$9.19. First half about +$19.59, second half about -$3.09: the
falling half still loses a little (long-only, no shorts), but far less than
the first half gains; no parameter set in this family made the second half
profitable while keeping >= 20 trades, so that target is reported as missed.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy parameters (basis points, bars) -------------------------------
ENTRY_R60_BPS = 15        # 60-minute trailing return needed to enter
ENTRY_R15_BPS = 30        # 15-minute return: the fast burst trigger
ENTRY_R30_MIN_BPS = 0     # 30-minute return must not be negative
EXIT_TRAIL_BPS = 120      # trailing stop below peak since entry
EXIT_STOP_BPS = 200       # hard stop below entry price
EXIT_FADE_R30_BPS = -75   # 30-minute return turning negative = trend over
MAX_HOLD_BARS = 240       # 4 hours max per position
COOLDOWN_BARS = 5         # bars to wait after an exit before re-entering
PYRAMID_GAP_BARS = 15     # bars between slice adds
SLICES_BPS = (1500, 1500, 1000, 1000)  # 15/15/10/10% of equity
MAX_SLIPPAGE_BPS = 300    # generous vs 1-minute gaps; fills are at next open
HISTORY = 300             # closes kept per symbol


class SymbolState:
    __slots__ = ("closes", "entry_price", "peak", "entry_seq",
                 "slices_bought", "cooldown_until")

    def __init__(self):
        self.closes = []          # int closes, latest last
        self.entry_price = None  # close at the batch the entry was decided
        self.peak = None         # highest close seen while holding
        self.entry_seq = -1
        self.slices_bought = 0   # extra slices bought after the first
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
    """EMA(n) of closes, seeded on the first close in history."""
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
    spent = 0  # quote units of buys already decided in this reply
    for sym, st in _STATES.items():
        close = state.close(sym)
        if close is None or len(st.closes) < 121:
            continue
        holding = state.positions.get(sym)
        if holding is not None and holding.qty > 0:
            # --- manage an open position --------------------------------
            if st.entry_price is None:
                # Position arrived without our entry record; track from here.
                st.entry_price = close
                st.peak = close
                st.entry_seq = seq
                st.slices_bought = 0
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
                st.slices_bought = 0
                st.cooldown_until = seq + COOLDOWN_BARS
            elif st.slices_bought < len(SLICES_BPS) - 1:
                # Pyramid: add the next slice while the trend stays strong.
                if (seq - st.entry_seq) >= PYRAMID_GAP_BARS * (st.slices_bought + 1):
                    r60 = _ret_bps(st.closes, 60)
                    if (r60 is not None and r60 >= ENTRY_R60_BPS
                            and r30 is not None and r30 >= 20):
                        frac = SLICES_BPS[st.slices_bought + 1]
                        notional = state.equity * frac // 10000
                        room = state.weight_room(sym)
                        notional = min(notional, room)
                        notional = min(notional, state.cash - spent)
                        if notional >= 1_000_000:
                            orders.append({
                                "side": "buy", "symbol": sym,
                                "notional_quote_units": notional,
                                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                            })
                            spent += notional
                            st.slices_bought += 1
        else:
            # --- look for an entry ---------------------------------------
            if seq < st.cooldown_until:
                continue
            r60 = _ret_bps(st.closes, 60)
            r30 = _ret_bps(st.closes, 30)
            r15 = _ret_bps(st.closes, 15)
            if r60 is None or r30 is None or r15 is None:
                continue
            if (r60 < ENTRY_R60_BPS or r15 < ENTRY_R15_BPS
                    or r30 < ENTRY_R30_MIN_BPS):
                continue
            # Regime filter: no fresh entries while the 240-minute trend
            # is down (only once 240 bars of history exist).
            r240 = _ret_bps(st.closes, 240)
            if r240 is not None and r240 < 0:
                continue
            ema60 = _ema(st.closes, 60)
            if ema60 is None or close <= ema60:
                continue
            room = state.weight_room(sym)
            if room <= 0:
                continue
            notional = state.equity * SLICES_BPS[0] // 10000
            notional = min(notional, room)
            notional = min(notional, state.cash - spent)
            if notional < 1_000_000:  # min notional $1
                continue
            orders.append({
                "side": "buy", "symbol": sym,
                "notional_quote_units": notional,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            spent += notional
            st.entry_price = close
            st.peak = close
            st.entry_seq = seq
            st.slices_bought = 0
    return orders


_STATES = {}

if __name__ == "__main__":
    makefun_bars.run(on_batch)
