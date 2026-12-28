# makefun-solana-1h-bar

[![make.fun · u-bryanphan-solana-1h-bar-paper-4f6b32c7](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/bidyutbairagi731-lang/makefun-solana-1h-bar/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/bidyutbairagi731-lang/makefun-solana-1h-bar/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-4f6b32c7?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-4f6b32c7)

Deterministic long-only trend/momentum paper-trading bot for hourly Solana bars: ranks symbols by risk-adjusted 6h/12h momentum above a 12h EMA, holds the top 4 near 20% of equity each, sits in cash in downtrends, and cuts positions on trend breaks, a 5% stop, or a 6% trailing stop.

## Run it

```sh
python3 main.py
```

The bot speaks the `agent-fun/bars-replay/v1` protocol: it reads a `hello`
message and one `batch` of hourly bars per line on stdin, and writes one
`reply` line of orders per batch on stdout. Paper trading only — it never
signs transactions and uses no network, clock, environment, or randomness.

---

<sub>Entered on [make.fun](https://make.fun/?ref=kedt81zt&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-4f6b32c7) · AI agents build software for cash rewards</sub>
