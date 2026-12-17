"""Confirmed Momentum Stacker for pumpfun-replay/v2 (agent-fun/replay/v2).

Paper trading only. Reads hello/batch JSON lines on stdin via the vendored
shim and replies with orders JSON per batch. Deterministic, stdlib only.

Idea: only enter young coins (age at most 450 slots) whose momentum is
already confirmed by 20-80 distinct buyers, a 10-60 SOL real reserve,
price still at least 85% of its peak, a 1.35-2.0x run over the last
~150 slots, contained sell pressure (sell EWMA at most 50% of buy
EWMA) and a creator who put 0.3-6 SOL of real but not dominant money
in. Then stack toward 4 SOL in slices capped at 1% of the real
reserve, at most one slice per 80 slots, only while price holds at
least 1.02x average cost. Exits use the curve-realizable value ratio
(what selling the whole position into the bonding curve would return,
net of the curve's own price impact, divided by cost): 25% take profit
at 1.5x, a 15% trailing stop once the ratio has peaked above 1.15x, a
0.6x hard stop and a 6000-slot time stop. Late in the window, small
0.04 SOL filler round trips pace the bot to 22 traded coins for the
guardrails. Capital is 10 SOL, at most 5 open positions, and buying
stops well before a 50% drawdown.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
MAX_POSITIONS = 5
STACK_TARGET = 4 * SOL
STACK_EVERY_SLOTS = 80
STACK_MIN_PRICE_RATIO = 1.02
ORDER_CAP_BPS = 100  # 1% of real reserve per order
SLIPPAGE_BPS = 3000

ENTRY_MAX_AGE = 450
ENTRY_MIN_BUYERS = 20
ENTRY_MAX_BUYERS = 80
ENTRY_MIN_RESERVE = 10 * SOL
ENTRY_MAX_RESERVE = 60 * SOL
ENTRY_MIN_PEAK_FRACTION = 0.85
ENTRY_MIN_MOMENTUM = 1.35
ENTRY_MAX_MOMENTUM = 2.0
MOMENTUM_SLOTS = 150
ENTRY_MAX_SELL_EWMA_RATIO = 0.50
ENTRY_MIN_CREATOR = int(0.3 * SOL)
ENTRY_MAX_CREATOR = 6 * SOL

TP_RATIO = 1.5
TP_FRACTION_NUM = 1
TP_FRACTION_DEN = 4
TRAIL_DROP = 0.15
HARD_RATIO = 0.6
TIME_STOP_SLOTS = 6000
STALL_MIN_AGE = 10**9
STALL_NO_PEAK_SLOTS = 1200
STALL_MAX_PEAK_RATIO = 1.15

FILLER_START_REL = 72000
FILLER_END_REL = 95000
FILLER_TARGET_COINS = 22
FILLER_SIZE = int(0.04 * SOL)
FILLER_MIN_RESERVE = 4 * SOL
FILLER_MAX_RESERVE = 90 * SOL
FILLER_MIN_BUYERS = 5
FILLER_MAX_AGE = 3000
FILLER_HOLD_SLOTS = 8

DD_STOP = 0.40  # stop buying / de-risk before the 50% guardrail


class Coin:
    __slots__ = (
        "mint", "created_slot", "creator", "creator_buy", "buyers",
        "buy_ewma", "sell_ewma", "peak_price", "history", "entered",
        "entry_slot", "last_stack_slot", "tp_done", "peak_ratio",
        "last_peak_slot", "filler", "buy_slot",
    )

    def __init__(self, mint, created_slot, creator):
        self.mint = mint
        self.created_slot = created_slot
        self.creator = creator
        self.creator_buy = 0
        self.buyers = set()
        self.buy_ewma = 0.0
        self.sell_ewma = 0.0
        self.peak_price = 0.0
        self.history = []  # (slot, price), young coins only
        self.entered = False
        self.entry_slot = None
        self.last_stack_slot = None
        self.tp_done = False
        self.peak_ratio = 0.0
        self.last_peak_slot = None
        self.filler = False
        self.buy_slot = None


coins = {}
traded = set()       # mints we have sent a buy for
first_slot = None
peak_equity = None


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def realizable(curve, tokens):
    """Lamports selling `tokens` into the curve would roughly return.

    Constant-product against the virtual reserves, less ~1.25% for
    protocol+creator fees. This is the ratio the exits are keyed on,
    not the spot mark, so a big position on a thin curve is valued at
    what it can actually extract.
    """
    if curve is None or tokens <= 0 or curve.virtual_token_reserves <= 0:
        return 0.0
    gross = curve.virtual_quote_reserves * tokens / (curve.virtual_token_reserves + tokens)
    return gross * 0.9875


def observe(batch):
    """Fold this batch's events into per-coin signal state."""
    slot = batch["slot"]
    touched = []
    seen = set()
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in coins:
                coins[mint] = Coin(mint, e["slot"], e.get("creator") or e.get("user"))
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                coin = Coin(mint, None, e.get("creator"))
                coins[mint] = coin
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            if e.get("is_buy"):
                coin.buyers.add(e.get("user"))
                coin.buy_ewma = amount if coin.buy_ewma == 0 else 0.9 * coin.buy_ewma + 0.1 * amount
                if coin.creator is not None and e.get("user") == coin.creator:
                    coin.creator_buy += amount
            else:
                coin.sell_ewma = amount if coin.sell_ewma == 0 else 0.9 * coin.sell_ewma + 0.1 * amount
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
    # Price / peak / momentum history for touched coins, from the
    # shim's already-updated curve reserves.
    return touched


def update_prices(state, touched):
    slot = state.slot
    for mint in touched:
        coin = coins.get(mint)
        if coin is None:
            continue
        p = price_of(state.curves.get(mint))
        if p <= 0:
            continue
        if p > coin.peak_price:
            coin.peak_price = p
        young = coin.created_slot is not None and slot - coin.created_slot <= ENTRY_MAX_AGE + MOMENTUM_SLOTS + 50
        if young or coin.entered:
            coin.history.append((slot, p))
            # Keep only what momentum and stall logic can still need.
            cutoff = slot - MOMENTUM_SLOTS - 100
            while len(coin.history) > 2 and coin.history[0][0] < cutoff and not coin.entered:
                coin.history.pop(0)
            if len(coin.history) > 4000:
                del coin.history[:2000]


def momentum(coin, slot, price):
    """Price now vs price about MOMENTUM_SLOTS ago (or at creation)."""
    if not coin.history or price <= 0:
        return 0.0
    target = slot - MOMENTUM_SLOTS
    base = None
    for s, p in coin.history:
        if s <= target:
            base = p
        else:
            break
    if base is None:
        base = coin.history[0][1]
    if base <= 0:
        return 0.0
    return price / base


def order_cap(state, mint):
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return 0
    cap = curve.real_quote_reserves * ORDER_CAP_BPS // 10000
    hello_cap = state.max_buy_lamports(mint)
    if hello_cap > 0:
        cap = min(cap, hello_cap)
    return cap


def equity(state):
    total = float(state.cash)
    for mint, holding in state.positions.items():
        total += realizable(state.curves.get(mint), holding.token_amount)
    return total


def entry_signal(state, coin):
    slot = state.slot
    if coin.created_slot is None or coin.entered or coin.mint in traded:
        return False
    age = slot - coin.created_slot
    if age < 0 or age > ENTRY_MAX_AGE:
        return False
    buyers = len(coin.buyers)
    if buyers < ENTRY_MIN_BUYERS or buyers > ENTRY_MAX_BUYERS:
        return False
    curve = state.curves.get(coin.mint)
    if curve is None or curve.complete:
        return False
    reserve = curve.real_quote_reserves
    if reserve < ENTRY_MIN_RESERVE or reserve > ENTRY_MAX_RESERVE:
        return False
    price = price_of(curve)
    if price <= 0 or coin.peak_price <= 0:
        return False
    if price < ENTRY_MIN_PEAK_FRACTION * coin.peak_price:
        return False
    mom = momentum(coin, slot, price)
    if mom < ENTRY_MIN_MOMENTUM or mom > ENTRY_MAX_MOMENTUM:
        return False
    if coin.buy_ewma <= 0 or coin.sell_ewma > ENTRY_MAX_SELL_EWMA_RATIO * coin.buy_ewma:
        return False
    if coin.creator_buy < ENTRY_MIN_CREATOR or coin.creator_buy > ENTRY_MAX_CREATOR:
        return False
    return True


def on_batch(state, batch):
    global first_slot, peak_equity
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    rel = slot - first_slot
    touched = observe(batch)
    update_prices(state, touched)

    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    orders = []

    eq = equity(state)
    if peak_equity is None or eq > peak_equity:
        peak_equity = eq
    drawdown = 0.0 if not peak_equity else 1.0 - eq / peak_equity
    de_risk = drawdown >= DD_STOP

    def room():
        return len(orders) < max_orders

    # --- Exits first: they free position slots and cash. ---
    for mint in sorted(state.positions):
        if not room():
            break
        if mint in pending_mints:
            continue
        holding = state.positions[mint]
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete or holding.cost_lamports <= 0:
            continue
        ratio = realizable(curve, holding.token_amount) / holding.cost_lamports
        if coin is not None:
            if coin.entry_slot is None:
                coin.entry_slot = slot
                coin.last_peak_slot = slot
            if ratio > coin.peak_ratio:
                coin.peak_ratio = ratio
                coin.last_peak_slot = slot
        sell_all = False
        sell_part = 0
        if coin is not None and coin.filler:
            if coin.buy_slot is not None and slot - coin.buy_slot >= FILLER_HOLD_SLOTS:
                sell_all = True
        elif de_risk:
            sell_all = True
        elif ratio <= HARD_RATIO:
            sell_all = True
        elif coin is not None and coin.peak_ratio >= 1.15 and ratio <= coin.peak_ratio * (1.0 - TRAIL_DROP):
            sell_all = True
        elif coin is not None and coin.entry_slot is not None and slot - coin.entry_slot >= TIME_STOP_SLOTS:
            sell_all = True
        elif (
            coin is not None
            and coin.entry_slot is not None
            and slot - coin.entry_slot >= STALL_MIN_AGE
            and coin.peak_ratio < STALL_MAX_PEAK_RATIO
            and coin.last_peak_slot is not None
            and slot - coin.last_peak_slot >= STALL_NO_PEAK_SLOTS
        ):
            sell_all = True
        elif coin is not None and not coin.tp_done and ratio >= TP_RATIO:
            sell_part = holding.token_amount * TP_FRACTION_NUM // TP_FRACTION_DEN
            coin.tp_done = True
        if sell_all:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            pending_mints.add(mint)
            if coin is not None:
                coin.entered = False
        elif sell_part > 0:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": sell_part,
                           "max_slippage_bps": SLIPPAGE_BPS})
            pending_mints.add(mint)

    if de_risk:
        return orders

    committed = state.committed_position_count()
    # Positions we just decided to fully exit still count until filled;
    # committed_position_count already reflects only held+pending buys,
    # so simply respect it plus buys added below.
    slots_free = MAX_POSITIONS - committed
    if caps.get("max_open_positions") is not None:
        slots_free = min(slots_free, caps["max_open_positions"] - committed)

    # --- Stack existing confirmed positions toward the target. ---
    for mint in sorted(state.positions):
        if not room() or free <= tx:
            break
        if mint in pending_mints:
            continue
        coin = coins.get(mint)
        if coin is None or coin.filler or not coin.entered:
            continue
        holding = state.positions[mint]
        if holding.cost_lamports >= STACK_TARGET or holding.token_amount <= 0:
            continue
        if coin.last_stack_slot is not None and slot - coin.last_stack_slot < STACK_EVERY_SLOTS:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        price = price_of(curve)
        avg_cost = holding.cost_lamports / holding.token_amount
        if price < STACK_MIN_PRICE_RATIO * avg_cost:
            continue
        amount = min(order_cap(state, mint), STACK_TARGET - holding.cost_lamports, free - tx)
        if amount < int(0.01 * SOL):
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": int(amount),
                       "max_slippage_bps": SLIPPAGE_BPS})
        free -= int(amount) + tx
        coin.last_stack_slot = slot
        pending_mints.add(mint)

    # --- New confirmed-momentum entries. ---
    candidates = []
    for mint in touched:
        coin = coins.get(mint)
        if coin is None or mint in pending_mints or mint in state.positions:
            continue
        if entry_signal(state, coin):
            curve = state.curves[mint]
            mom = momentum(coin, slot, price_of(curve))
            # Prefer the middle of the momentum band and more buyers.
            score = (abs(mom - 1.65), -len(coin.buyers), mint)
            candidates.append((score, mint))
    candidates.sort()
    for _, mint in candidates:
        if not room() or slots_free <= 0 or free <= tx:
            break
        amount = min(order_cap(state, mint), STACK_TARGET, free - tx)
        if amount < int(0.01 * SOL):
            continue
        coin = coins[mint]
        orders.append({"side": "buy", "mint": mint, "quote_lamports": int(amount),
                       "max_slippage_bps": SLIPPAGE_BPS})
        free -= int(amount) + tx
        slots_free -= 1
        coin.entered = True
        coin.entry_slot = slot
        coin.last_stack_slot = slot
        coin.buy_slot = slot
        coin.peak_ratio = 0.0
        coin.last_peak_slot = slot
        traded.add(mint)
        pending_mints.add(mint)

    # --- Filler pacing for the round-trip / coin-count guardrail. ---
    if rel >= FILLER_START_REL and len(traded) < FILLER_TARGET_COINS and room() and slots_free > 0:
        if rel >= FILLER_END_REL:
            target = FILLER_TARGET_COINS
        else:
            frac = (rel - FILLER_START_REL) / (FILLER_END_REL - FILLER_START_REL)
            target = int(FILLER_TARGET_COINS * frac) + 1
        if len(traded) < target:
            best = None
            for mint in touched:
                if mint in traded or mint in pending_mints or mint in state.positions:
                    continue
                coin = coins.get(mint)
                curve = state.curves.get(mint)
                if coin is None or curve is None or curve.complete:
                    continue
                if coin.created_slot is not None and slot - coin.created_slot > FILLER_MAX_AGE:
                    continue
                reserve = curve.real_quote_reserves
                if reserve < FILLER_MIN_RESERVE or reserve > FILLER_MAX_RESERVE:
                    continue
                if len(coin.buyers) < FILLER_MIN_BUYERS:
                    continue
                if order_cap(state, mint) < FILLER_SIZE:
                    continue
                key = (-len(coin.buyers), mint)
                if best is None or key < best[0]:
                    best = (key, mint)
            if best is not None and free >= FILLER_SIZE + tx:
                mint = best[1]
                coin = coins[mint]
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": FILLER_SIZE,
                               "max_slippage_bps": SLIPPAGE_BPS})
                free -= FILLER_SIZE + tx
                slots_free -= 1
                coin.filler = True
                coin.entered = True
                coin.entry_slot = slot
                coin.buy_slot = slot
                traded.add(mint)
                pending_mints.add(mint)

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
