# Broad-momentum scalper

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/nelsenwiliam/makefun-pump-momentum-dec17/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/nelsenwiliam/makefun-pump-momentum-dec17/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

A deterministic paper-trading bot for make.fun's `pumpfun-replay/v2`
harness (Python 3.13, standard library only).

## Strategy

Most pump.fun coins dump within minutes of their first spike, so this bot
only buys moves that look broad rather than whale-driven, and leaves fast:

- **Entry**: a young coin (age-capped in slots) with real quote reserves in
  a middle band, at least 50 trades, and a recent 20-trade window where
  buyers supply at least 73% of SOL flow, net buying is meaningful, no
  single buy dominates the window, and the price gain across the window is
  positive but not vertical. Entries are sized at 92% of the harness
  1%-of-real-reserve cap (own ceiling 0.5 SOL).
- **Exit**: take-profit at +20%, a wide stop-loss, a trailing stop once in
  profit, a 220-slot time stop, a dead-coin exit, and a momentum-fade exit
  when sellers take over the recent flow.
- **Guardrail filler**: if the window is well under way and fewer than 22
  distinct coins have been entered, the entry filters loosen so the
  20-coin round-trip minimum is met even in a quiet window.

Parameters were tuned with a local replay simulator over the dev window,
checking halves and quarters of the window to avoid fitting one stretch,
then verified with the kit's `grade-local`.

## Layout

- `main.py` — the strategy and entrypoint.
- `vendor/makefun_bot.py` — the kit's Python protocol shim (hello / batch /
  orders over stdin/stdout), copied as the SDK instructs.
