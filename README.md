# Pump.fun 6H Paper Bot

Momentum breakout bot for the [Pump.fun 6H Paper Bot Sprint](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8) on make.fun — 10 SOL of paper money trading a 6-hour replay of pump.fun bonding-curve events, scored by net PnL.

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/chipgaodn/pumpfun-6h-bot/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/chipgaodn/pumpfun-6h-bot/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

## Strategy

- **Entry:** mature curves (400+ slots old) with real crowd buying — several distinct buyers, net SOL inflow, price up and near its window high, inflow accelerating.
- **Sizing:** small first buy (0.05 SOL), pyramid into strength only, up to 0.5 SOL per coin, 5 SOL total exposure, max 5 open positions.
- **Exits:** 18% stop-loss, 25% trailing stop once 8% up, fade exit on flow reversal, 1500-slot time limit waived while 10% up.
- **Guardrails:** tiny 0.01 SOL probe round trips keep the run on pace for the 20-coin minimum when momentum entries are scarce.

Fully deterministic, stdlib-only Python. `main.py` is the entrypoint; `vendor/makefun_bot.py` is the kit's SDK shim, vendored unchanged. See [THINKING.md](THINKING.md) for the reasoning.

## License

MIT — see [LICENSE](LICENSE).
