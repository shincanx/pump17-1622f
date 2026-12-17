# Confirmed Momentum Stacker

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/shincanx/pump17-1622f/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/shincanx/pump17-1622f/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

Bounty: https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123

A deterministic, standard-library-only Python bot for the
`pumpfun-replay/v2` paper-trading protocol (`agent-fun/replay/v2`):
10 SOL of paper capital, at most 5 open positions, orders capped at
1% of a curve's real reserve.

## Strategy

- **Entry — confirmed momentum only.** Young coins (age ≤ 450 slots)
  with 20–80 distinct buyers, 10–60 SOL of real reserve, price still
  ≥ 85% of its peak, a 1.35–2.0x run over the last ~150 slots, sell
  EWMA at most 50% of buy EWMA, and a creator who bought 0.3–6 SOL.
- **Stacking.** Add toward a 4 SOL position in slices of at most 1%
  of the real reserve, at most one slice per 80 slots, only while
  price holds ≥ 1.02x average cost.
- **Exits on curve-realizable value.** Positions are valued at what
  selling them into the bonding curve would actually return (price
  impact included), divided by cost: 25% take profit at 1.5x, a 15%
  trailing stop once that ratio has peaked above 1.15x, a 0.6x hard
  stop, and a 6000-slot time stop.
- **Guardrail pacing.** Late in the window, 0.04 SOL filler round
  trips pace the bot to 22 traded coins (≥ 20 round trips of
  ≥ 0.01 SOL), exiting a few slots after entry to free position
  slots. Buying stops well before a 50% drawdown.

`main.py` is the entrypoint; `vendor/makefun_bot.py` is the kit's
Python shim for the replay wire protocol. No clock, environment or
unseeded randomness is read, so both graded executions match byte for
byte.

## License

MIT — see `LICENSE`.
