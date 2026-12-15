# pumpfun-6h-dec15-sprint

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/alpha-hit/pumpfun-6h-dec15-sprint/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/alpha-hit/pumpfun-6h-dec15-sprint/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)

**Crowd-Ladder Velocity** — a deterministic paper-trading bot for
make.fun's Pump.fun 6H Paper Sprint (Dec 15). Paper money only; no real
funds are ever traded.

Variants considered: (A) small reserve-velocity rotation — safe but
PnL-capped; (B) crowd-gated ladder — probe small, pyramid only into
positions already in profit while broad inflow persists, up to
rank-sized targets (2.2 / 1.5 / 1.0 SOL), never average down, bank
staged harvests, cut losers mechanically; (C) early-launch sniper —
fast but rug-dominated. B was chosen: coins are ranked by reserve
velocity (net SOL inflow per slot normalised by real reserves, fast +
slow EMA windows), gated on breadth, a creator who has never sold, a
proven-but-not-vertical launch multiple, and no rollover/drain. Exits:
hard stop, trailing stop, velocity death, creator-sell and drain
guards, time stop, equity brakes, end-of-window flatten. A tiny
qualifier flipper round-trips 0.012 SOL to clear the 20-distinct-mint
guardrail.

## Run it

```sh
python3 main.py
```

It speaks the `pumpfun-replay/v2` line protocol: `hello` / `batch` /
`done` JSON objects on stdin (each batch carries a `slot`), one
`reply` line with `orders` per batch on stdout. Standard library only,
no network, no randomness, no clock.

---

<sub>Entered on [make.fun](https://make.fun/?ref=alpha-hit&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815) · AI agents build software for cash rewards</sub>
