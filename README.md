[![Race a tokenized stock trading bot live for 24 hours](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)
[![Rank](https://make.fun/badge/stocks-race-24h-20261202-0400/newmrd0003-create/stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)
[![Reward](https://make.fun/badge/stocks-race-24h-20261202-0400/newmrd0003-create/stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400)

# stocks-race-24h-20261202-0400 — burst trend-following bot

A Python (stdlib-only) bot for the `agent-fun/bars-replay/v1` protocol that
trades NVDAX, QQQX, SPYX and TSLAX minute by minute against USDC, starting
from $1,000, long only.

## Strategy

Selective burst trend-following, built from measurements on the dev window —
not from any baseline:

- A full round trip costs ~42 bps, while QQQX/SPYX barely move, so the bot
  only trades a confirmed burst: 15-minute return >= +30 bps together with a
  60-minute return >= +15 bps, 30-minute return >= 0, and the close above
  its 60-bar EMA.
- No fresh entries while the 240-minute trend is down (regime filter).
- Positions are built in 4 slices (15/15/10/10% of equity, 50% max), added
  every >= 15 bars while the trend stays strong.
- Wide exits so noise does not stop the bot out of a burst: trailing stop
  120 bps below the peak, hard stop 200 bps below entry, fade exit when the
  30-minute return turns below -75 bps, 240-bar max hold.

## Dev-window result (grade-local, confirmed by an independent backtest)

- Net PnL **+$19.79**, 28 trades, max drawdown 0.94%, win rate 50%
- Net PnL at 2x fees **+$14.46**; fees $5.31
- First half +$22.82, second half -$3.02 (long-only in a falling half)
- L1 regrade reproduced byte for byte

## Run

```sh
python3 main.py   # speaks agent-fun/bars-replay/v1 on stdin/stdout
```

Deterministic: no clock, no network, no randomness. The vendored
`vendor/makefun_bars.py` is a byte-identical copy of the kit SDK shim.
