# pump.fun Replay Sprint — Balanced Momentum Bot

Paper-trading bot for the pump.fun replay sprint implementing a balanced momentum strategy with strict risk control.

## Strategy Overview

### Entry Criteria (All Must Pass)
1. **Maturity**: Curve created ≥200 slots ago (`MIN_AGE_SLOTS = 200`)
2. **Distinct Buyers**: ≥3 unique buyers in the last 100-slot window (`MIN_BUYERS = 3`)
3. **Net Inflow**: Positive net SOL inflow in the newer half of the window (`MIN_NET_SOL = 0.1`)
4. **Acceleration**: Newer half net inflow exceeds older half by ≥1.0× (`ACCELERATION = 1.0`)
   - If older half is negative and newer positive: qualifies (red→green acceleration)
   - If both positive: newer must be ≥ acceleration × older
5. **Near High**: Current price within 95% of the window's maximum price (`NEAR_HIGH = 0.95`)

### Position Sizing
- **Initial Buy**: ~0.05 SOL (capped by `max_buy_lamports`, minimum 0.03 SOL)
- **Max per Coin**: 3.0 SOL total stake (`MAX_TOTAL_STAKE_SOL = 3.0`)
- **Pyramiding**: Additional buys while price ≥ last buy price and inflow stays positive
- **Cash Reserve**: Keeps fees in reserve; favours capital preservation

### Exit Rules (First Trigger Wins)
1. **Stop Loss**: -25% from average cost
2. **Trailing Stop**: 20% drawdown from peak value (arms at 5% profit)
3. **Max Hold**: 300 slots (`MAX_HOLD_SLOTS = 300`)

## Determinism
- No clock, environment, or unseeded randomness
- Iteration order over strings is always sorted
- `random.Random` seeded from `int(state.hello["seed"])` at hello

## Files
- `main.py` — Strategy implementation (`on_batch`, `on_hello`)
- `vendor/makefun_bot.py` — Vendored shim (byte-identical copy from kit)
- `LICENSE` — MIT License
- `.makefun/owner.json` — Owner wallet for make.fun submission

## Testing
```bash
# Run SDK unit tests (12 tests)
PYTHONHASHSEED=0 python3 -P -s kits/u-jackxyz72-pump-fun-replay-sprint-paper-bot-0b809122-kit/sdk/python/test_makefun_bot.py

# Smoke test bot
cat hello.json | PYTHONHASHSEED=0 python3 -P -s main.py
```

## Parameters Reference
| Parameter | Value | Description |
|-----------|-------|-------------|
| `MIN_AGE_SLOTS` | 200 | Min slots after CreateEvent before entry |
| `WINDOW_SLOTS` | 100 | Lookback window for momentum analysis |
| `MIN_BUYERS` | 3 | Min distinct buyers in window |
| `MIN_NET_SOL` | 0.1 | Min net SOL inflow for entry |
| `ACCELERATION` | 1.0 | Newer-half net must exceed older-half by this factor |
| `NEAR_HIGH` | 0.95 | Current price must be within 95% of window max |
| `MAX_HOLD_SLOTS` | 300 | Max slots held per position |
| `MAX_TOTAL_STAKE_SOL` | 3.0 | Max total stake per coin (SOL) |
| `MIN_BUY_SOL` | 0.03 | Minimum initial buy size (SOL) |