"""Balanced momentum bot for pump.fun replay sprint.

Strategy:
  - Track each curve from its CreateEvent with a rolling tape of trades
  - Buy only mature curves (>=200 slots after creation) showing accelerating buy pressure:
    positive net SOL inflow, >=3 distinct buyers, newer window half stronger than older,
    price within 95% of window high
  - First stake ~0.05 SOL (capped by max_buy_lamports), pyramid into strength while price
    holds >= last buy price and inflow stays positive, up to 3 SOL total per coin
  - Exit whole position on first of: stop loss -25% from avg cost, 20% trailing stop from best
    value, or 300-slot holding limit
  - Keep cash reserve for fees; favour capital preservation over chasing

Deterministic: no clock, env, or unseeded randomness. Iteration order over strings is always
sorted. random.Random seeded from int(state.hello["seed"]) at hello.
"""

import json
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = makefun_bot.BPS

# ── Strategy parameters ────────────────────────────────────────────────────────
MIN_AGE_SLOTS = 200          # minimum slots after CreateEvent before entry
WINDOW_SLOTS = 100           # lookback window for momentum analysis
MIN_BUYERS = 3               # minimum distinct buyers in window
MIN_NET_SOL = 0.1           # minimum net SOL inflow (positive) for entry
ACCELERATION = 1.0          # newer-half net must exceed older-half by this factor
NEAR_HIGH = 0.95            # current price must be within 95% of window max price
MAX_HOLD_SLOTS = 300         # maximum slots held per position
MAX_TOTAL_STAKE_SOL = 3.0   # maximum total stake per coin (SOL)
MIN_BUY_SOL = 0.03          # minimum initial buy size (SOL)
# ─────────────────────────────────────────────────────────────────────────────


class CurveInfo:
    """Per-curve state tracked by the bot."""

    __slots__ = (
        "mint", "created_slot", "trades", "real_quote_reserves",
        "virtual_quote_reserves", "virtual_token_reserves", "real_token_reserves",
        "complete",
    )

    def __init__(self, mint, created_slot):
        self.mint = mint
        self.created_slot = created_slot
        # list of (slot, is_buy, sol_amount, token_amount, user, price)
        self.trades = []
        self.real_quote_reserves = 0
        self.real_token_reserves = 0
        self.virtual_quote_reserves = 0
        self.virtual_token_reserves = 0
        self.complete = False


class Position:
    """Enhanced position tracking beyond state.positions."""

    __slots__ = (
        "mint", "token_amount", "cost_lamports", "first_buy_price",
        "last_buy_price", "peak_value", "best_price", "entry_slot",
        "last_buy_slot", "invested_sol",
    )

    def __init__(self, mint, token_amount, cost_lamports, first_buy_price, entry_slot):
        self.mint = mint
        self.token_amount = token_amount
        self.cost_lamports = cost_lamports
        self.first_buy_price = first_buy_price
        self.last_buy_price = first_buy_price
        self.peak_value = 0.0
        self.best_price = first_buy_price if first_buy_price else 0
        self.entry_slot = entry_slot
        self.last_buy_slot = entry_slot
        self.invested_sol = 0.0  # SOL invested at cost


# Module-level state that persists across batches
_curves = {}
_positions = {}
_hello_state = None


def on_hello(state, batch=None):
    """Initialise bot state once, before the first batch."""
    global _curves, _positions, _hello_state
    
    seed = int(state.hello["seed"])
    random.seed(seed)
    
    _curves = {}
    _positions = {}
    _hello_state = state.hello


def on_batch(state, batch):
    """Called for each batch; return list of order dicts or [].

    The shim has already called state.apply_batch(msg), so state is up-to-date.
    """

    global _curves, _positions, _hello_state

    current_slot = batch["slot"]
    caps = state.hello["caps"]
    tx_fee = state.tx_fee_lamports()

    # ── Mirror shim curves and positions (refresh from shim state) ───────────────
    for mint, shim_curve in state.curves.items():
        if mint not in _curves:
            _curves[mint] = CurveInfo(mint, shim_curve.created_slot)
        c = _curves[mint]
        c.real_quote_reserves = shim_curve.real_quote_reserves
        c.virtual_quote_reserves = shim_curve.virtual_quote_reserves
        c.virtual_token_reserves = shim_curve.virtual_token_reserves
        c.complete = shim_curve.complete
        c.created_slot = shim_curve.created_slot

    for mint, holding in state.positions.items():
        if mint not in _positions:
            # New position from shim - we don't have price info, estimate from cost
            if holding.token_amount > 0 and holding.cost_lamports > 0:
                estimated_price = int(holding.cost_lamports) / holding.token_amount / LAMPORTS_PER_SOL
                _positions[mint] = Position(
                    mint, int(holding.token_amount), int(holding.cost_lamports),
                    estimated_price, current_slot
                )
            else:
                _positions[mint] = Position(
                    mint, int(holding.token_amount), int(holding.cost_lamports), None, current_slot
                )
        else:
            _positions[mint].token_amount = int(holding.token_amount)
            _positions[mint].cost_lamports = int(holding.cost_lamports)
            if holding.token_amount <= 0:
                # Position was closed externally
                del _positions[mint]

    # ── Process batch events ───────────────────────────────────────────────────
    for event in batch.get("events", []):
        mint = event["mint"]
        kind = event["event"]

        if kind == "CreateEvent":
            if mint not in _curves:
                _curves[mint] = CurveInfo(mint, event["slot"])
            _curves[mint].created_slot = event["slot"]
            _curves[mint].virtual_token_reserves = int(event.get("virtual_token_reserves", 0))
            _curves[mint].virtual_quote_reserves = int(event.get("virtual_quote_reserves", 0))
            _curves[mint].real_token_reserves = int(event.get("real_token_reserves", 0))
            _curves[mint].real_quote_reserves = 0
            _curves[mint].complete = False

        elif kind == "TradeEvent":
            if mint not in _curves:
                _curves[mint] = CurveInfo(mint, None)

            c = _curves[mint]
            sol_amount = int(event.get("sol_amount", "0"))
            token_amount = int(event.get("token_amount", "0"))
            is_buy = event.get("is_buy", False)
            user = event.get("user", "")

            # Compute price from reserves
            vq = int(event.get("virtual_quote_reserves", c.virtual_quote_reserves))
            vt = int(event.get("virtual_token_reserves", c.virtual_token_reserves))
            price = vq / vt if vt > 0 else 0.0

            # Store trade with all needed info: (slot, is_buy, sol_sol, token_amount, user, price)
            sol_sol = sol_amount / LAMPORTS_PER_SOL
            c.trades.append((current_slot, is_buy, sol_sol, token_amount, user, price))

            # Update reserves
            c.virtual_token_reserves = vt
            c.virtual_quote_reserves = vq
            c.real_token_reserves = int(event.get("real_token_reserves", c.real_token_reserves))
            c.real_quote_reserves = int(event.get("real_quote_reserves", c.real_quote_reserves))

        elif kind == "CompleteEvent":
            if mint in _curves:
                _curves[mint].complete = True

    # ── Trim old trades to keep tapes bounded ───────────────────────────────────
    trim_slot = current_slot - WINDOW_SLOTS - 50
    for c in _curves.values():
        c.trades = [t for t in c.trades if t[0] > trim_slot]

    # ── Helper: current price from reserves ───────────────────────────────────────
    def price_of(mint):
        c = _curves.get(mint)
        if c is None or c.virtual_token_reserves == 0:
            return None
        return c.virtual_quote_reserves / c.virtual_token_reserves

    # ── Helper: calculate window high from trades ─────────────────────────────────
    def calc_window_high(mint, window_start):
        """Compute the max price in the window from trade prices."""
        c = _curves.get(mint)
        if c is None or not c.trades:
            return 0.0
        high = 0.0
        for t in c.trades:
            slot, is_buy, sol, token, user, price = t
            if slot > window_start and price > high:
                high = price
        return high

    # ── Exit existing positions ────────────────────────────────────────────────
    exit_mints = []

    for mint in sorted(_positions.keys()):
        pos = _positions[mint]
        if pos.token_amount <= 0:
            del _positions[mint]
            continue

        # Current price
        cur_price = price_of(mint)
        if cur_price is None:
            continue

        # Cost per token in SOL
        cost_per_token = pos.cost_lamports / LAMPORTS_PER_SOL / pos.token_amount if pos.token_amount > 0 else 0

        # Current value in SOL
        current_value_sol = cur_price * pos.token_amount

        # Update peak value
        if current_value_sol > pos.peak_value:
            pos.peak_value = current_value_sol

        # PnL percentage from average cost
        if cost_per_token > 0:
            avg_cost = pos.cost_lamports / LAMPORTS_PER_SOL  # total cost in SOL
            pnl_pct = (current_value_sol - avg_cost) / avg_cost if avg_cost > 0 else 0
        else:
            pnl_pct = 0

        # Calculate slots held (time since entry)
        slots_held = current_slot - pos.entry_slot

        # 1. Stop loss: -25% from average cost
        if pnl_pct <= -0.25:
            exit_mints.append(mint)
            continue

        # 2. Trailing stop: 20% from peak value
        # Trail arm: 5% above cost, then trail 20% from peak
        if pos.peak_value > 0 and cost_per_token > 0:
            initial_value = pos.token_amount * cost_per_token
            if pos.peak_value >= initial_value * 1.05:  # trail arm at 5% up
                trailing_pct = (pos.peak_value - current_value_sol) / pos.peak_value
                if trailing_pct >= 0.20:
                    exit_mints.append(mint)
                    continue

        # 3. Max holding time
        if slots_held >= MAX_HOLD_SLOTS:
            exit_mints.append(mint)
            continue

    # Place exit orders (sell all tokens for each exiting mint)
    orders = []
    pending_mints = set()
    for p in state.pending.values():
        if p.order["side"] == "buy":
            pending_mints.add(p.order["mint"])

    for mint in sorted(exit_mints):
        if mint not in _positions:
            continue
        pos = _positions[mint]
        if pos.token_amount <= 0:
            continue
        orders.append({
            "side": "sell",
            "mint": mint,
            "token_amount": str(pos.token_amount),
            "max_slippage_bps": 10_000,
        })
        del _positions[mint]

    # ── New entries and pyramid adds ───────────────────────────────────────────
    # Get candidate mints: not complete, not held, not pending buy
    candidate_mints = []
    for mint in sorted(_curves.keys()):
        c = _curves[mint]
        if c.complete:
            continue
        if mint in _positions:
            continue
        if mint in pending_mints:
            continue
        if c.created_slot is None:
            continue
        if (current_slot - c.created_slot) <= MIN_AGE_SLOTS:
            continue
        candidate_mints.append(mint)

    # Analyze each candidate for momentum signal
    from_slot = current_slot - WINDOW_SLOTS

    for mint in candidate_mints:
        if len(orders) >= caps["max_orders_per_batch"]:
            break

        c = _curves.get(mint)
        if c is None:
            continue

        # Get window trades
        window_trades = [t for t in c.trades if t[0] > from_slot]
        if len(window_trades) < 3:
            continue

        # Sort by slot
        window_trades.sort(key=lambda t: t[0])

        # Split into older and newer halves
        mid_idx = len(window_trades) // 2
        older = window_trades[:mid_idx]
        newer = window_trades[mid_idx:]

        # Compute net SOL for each half
        net_old = 0.0
        for t in older:
            slot, is_buy, sol, token, user, price = t
            net_old += sol if is_buy else -sol

        net_new = 0.0
        buyers_new = set()
        for t in newer:
            slot, is_buy, sol, token, user, price = t
            net_new += sol if is_buy else -sol
            if is_buy:
                buyers_new.add(user)

        # Check: several distinct buyers
        if len(buyers_new) < MIN_BUYERS:
            continue

        # Check: positive net inflow
        if net_new <= MIN_NET_SOL:
            continue

        # Check: acceleration (newer half stronger than older half)
        # If older is negative, we want newer positive (acceleration from red to green)
        # If both are positive, newer should be >= acceleration * older
        if net_old < 0 and net_new > 0:
            pass  # Good: accelerating from negative to positive
        elif net_old >= 0:
            if net_new <= net_old:
                continue
            if net_new < ACCELERATION * net_old:
                continue
        else:
            continue  # Both negative - no acceleration

        # Check: price near window high
        high_price = calc_window_high(mint, from_slot)
        cur_price = price_of(mint)
        if cur_price is None:
            continue
        if high_price > 0 and cur_price < NEAR_HIGH * high_price:
            continue

        # Check: current price > 0 (basic sanity)
        if cur_price <= 0:
            continue

        # ── Entry logic ───────────────────────────────────────────────────────────
        # Check max buy lamports for this mint
        max_buy_lamports = state.max_buy_lamports(mint)
        if max_buy_lamports <= 0:
            continue

        # First buy: min(MIN_BUY_SOL, max_buy_sol) minus fees
        free_lamports = state.free_cash_lamports()
        if free_lamports <= tx_fee:
            continue

        desired_sol = min(MIN_BUY_SOL, max_buy_lamports / LAMPORTS_PER_SOL)
        quote_lamports = int(desired_sol * LAMPORTS_PER_SOL)

        # Respect the cap
        if max_buy_lamports > 0 and quote_lamports > max_buy_lamports:
            quote_lamports = max_buy_lamports

        if quote_lamports <= 0:
            continue

        # Check we have enough free cash
        if quote_lamports + tx_fee > free_lamports:
            continue

        # Check we're under max open positions
        committed = state.committed_position_count()
        if committed >= caps["max_open_positions"]:
            continue

        # Place buy order
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": str(quote_lamports),
            "max_slippage_bps": 500,  # 5% slippage
        })

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=on_hello)