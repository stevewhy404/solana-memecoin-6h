"""Solana memecoin 6h paper-trading bot (agent-fun/replay/v2).

Strategy, in one paragraph: with a two-slot fill latency, chasing a vertical
pump means paying the price two slots later, so this bot only buys strength
that has paused. A coin becomes a candidate once its real quote reserves are
deep enough for a meaningful order, several distinct buyers have traded it,
sell volume is still a minority of buy volume, and the price has come off
its peak a little. Buys carry a tight slippage cap, so a fill only happens
when the price did not run away during the latency window; a rejected buy
costs nothing and the coin is retried after a short cooldown while the
signal lasts. Exits are deliberately quick: a trailing stop once the trade
is in profit, a hard stop, a maximum holding time, and a stale-position
exit when a coin stops trading, because in this market most of the damage
comes from holding a dead coin while better candidates pass by. One
add-on buy is allowed shortly after entry, while the price is still close
to the entry, to build a position larger than the per-batch size cap.

Everything is deterministic: no clock, no environment, no randomness, and
candidate ties break on the mint address.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry -------------------------------------------------------------
MIN_REAL_LAMPORTS = 15 * SOL         # real quote reserves before we look
MAX_AGE_SLOTS = 900                  # only young coins, unless reviving
MIN_BUYERS = 10                      # distinct buyers seen
MAX_SELL_RATIO = 0.35                # sell volume / buy volume ceiling
PEAK_PULLBACK = 0.08                 # price at least this far off its peak
BUY_SLIPPAGE_BPS = 75                # tight: fill only if price paused
RETRY_COOLDOWN_SLOTS = 25            # wait after a rejected buy
MAX_STAKE_LAMPORTS = 300_000_000     # 0.30 SOL first buy
MIN_STAKE_LAMPORTS = 10_000_000      # 0.01 SOL, the guardrail round trip

# --- add-on ------------------------------------------------------------
ADDON_WINDOW_SLOTS = 120
ADDON_MAX_RISE = 0.10                # only while near the entry price
ADDON_TARGET_LAMPORTS = 450_000_000  # build toward 0.45 SOL total cost

# --- exit --------------------------------------------------------------
STOP_LOSS = 0.18
TRAIL_ARM = 1.18                     # arm trailing once up 18%
TRAIL_GIVEBACK = 0.18                # sell on an 18% fall from the peak
MAX_HOLD_SLOTS = 450
STALE_SLOTS = 350                    # no trades for this long: leave
SELL_SLIPPAGE_BPS = 10_000
TAKE_PROFIT = 1.60                   # sell half at +60%


class Coin:
    """Per-mint bookkeeping built from the event stream."""

    __slots__ = (
        "created_slot", "buyers", "buy_volume", "sell_volume", "peak_price",
        "last_trade_slot", "complete", "traded", "cooldown_until",
    )

    def __init__(self, slot):
        self.created_slot = slot
        self.buyers = set()
        self.buy_volume = 0
        self.sell_volume = 0
        self.peak_price = 0.0
        self.last_trade_slot = slot
        self.complete = False
        self.traded = False        # we already round-tripped this coin
        self.cooldown_until = -1


class Position:
    """Our view of an open position: entry reference and peak price."""

    __slots__ = ("entry_price", "peak_price", "opened_slot", "added_on", "took_profit")

    def __init__(self, entry_price, slot):
        self.entry_price = entry_price
        self.peak_price = entry_price
        self.opened_slot = slot
        self.added_on = False
        self.took_profit = False


coins = {}
positions = {}
first_slot = None
round_trips = 0


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(state, batch):
    """Fold this batch's events into the per-coin bookkeeping."""
    global first_slot, round_trips
    if first_slot is None:
        first_slot = state.slot
    for fill in batch["fills"]:
        if fill["side"] == "sell" and fill["status"] == "filled":
            if fill["mint"] not in state.positions:
                # Fully closed (a partial take-profit leaves tokens behind).
                if not fill["client_id"].startswith("_"):
                    round_trips += 1
                coin = coins.get(fill["mint"])
                if coin is not None:
                    coin.traded = True
                positions.pop(fill["mint"], None)
        elif fill["side"] == "buy" and fill["status"] == "rejected":
            coin = coins.get(fill["mint"])
            if coin is not None:
                coin.cooldown_until = state.slot + RETRY_COOLDOWN_SLOTS
    for event in batch["events"]:
        mint = event["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(event["slot"])
        kind = event["event"]
        if kind == "CreateEvent":
            coin.created_slot = event["slot"]
        elif kind == "TradeEvent":
            amount = int(event["quote_amount"])
            if event["is_buy"]:
                coin.buyers.add(event["user"])
                coin.buy_volume += amount
            else:
                coin.sell_volume += amount
            coin.last_trade_slot = event["slot"]
            price = curve_price(state.curves.get(mint))
            if price > coin.peak_price:
                coin.peak_price = price
        else:  # CompleteEvent
            coin.complete = True


def pending_mints(state, side):
    return {p.order["mint"] for p in state.pending.values() if p.order["side"] == side}


def exit_orders(state):
    """Sell orders for positions that hit a stop, trail, time or stale rule."""
    orders = []
    selling = pending_mints(state, "sell")
    for mint in sorted(state.positions):
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        price = curve_price(curve)
        pos = positions.get(mint)
        if pos is None:
            # First sight of the fill: reference price from cost per token.
            entry = holding.cost_lamports / max(holding.token_amount, 1)
            pos = positions[mint] = Position(entry, state.slot)
        if price > pos.peak_price:
            pos.peak_price = price
        if mint in selling or curve is None or curve.complete or price <= 0:
            continue
        coin = coins.get(mint)
        ratio = price / pos.entry_price if pos.entry_price > 0 else 1.0
        stale = coin is not None and state.slot - coin.last_trade_slot >= STALE_SLOTS
        reason = (
            ratio <= 1.0 - STOP_LOSS
            or (pos.peak_price >= pos.entry_price * TRAIL_ARM
                and price <= pos.peak_price * (1.0 - TRAIL_GIVEBACK))
            or state.slot - pos.opened_slot >= MAX_HOLD_SLOTS
            or stale
        )
        if reason:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
        elif ratio >= TAKE_PROFIT and not pos.took_profit:
            # Bank half into strength; the rest rides the trailing stop.
            pos.took_profit = True
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount // 2,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
    return orders


def pacing(state):
    """Entry thresholds, relaxed late if round trips are behind schedule.

    The guardrails want round trips on at least 20 coins. A 6-hour window
    is roughly 54,000 slots; if we are well into it with too few completed
    or open trades, selectivity is worth less than meeting the minimum.
    """
    elapsed = state.slot - (first_slot or state.slot)
    done_or_open = round_trips + len(state.positions)
    if elapsed > 35_000 and done_or_open < 22:
        return 12 * SOL // 10, 3, 0.60
    if elapsed > 15_000 and done_or_open < 25:
        return 25 * SOL // 10, 3, 0.50
    return MIN_REAL_LAMPORTS, MIN_BUYERS, MAX_SELL_RATIO


def entry_candidates(state):
    """Coins passing the entry filters, best first (score, then mint)."""
    min_real, min_buyers, max_sell_ratio = pacing(state)
    buying = pending_mints(state, "buy")
    scored = []
    for mint, coin in coins.items():
        if coin.complete or coin.traded or mint in state.positions or mint in buying:
            continue
        if state.slot < coin.cooldown_until:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if curve.real_quote_reserves < min_real:
            continue
        if state.slot - coin.created_slot > MAX_AGE_SLOTS:
            continue
        if len(coin.buyers) < min_buyers:
            continue
        if coin.sell_volume > max_sell_ratio * max(coin.buy_volume, 1):
            continue
        price = curve_price(curve)
        if price <= 0 or coin.peak_price <= 0:
            continue
        if price > coin.peak_price * (1.0 - PEAK_PULLBACK):
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_STAKE_LAMPORTS:
            continue
        score = len(coin.buyers) + curve.real_quote_reserves / (10 * SOL)
        scored.append((-score, mint, cap))
    scored.sort()
    return scored


def on_batch(state, batch):
    observe(state, batch)
    caps = state.hello["caps"]
    orders = exit_orders(state)
    room = caps["max_orders_per_batch"] - len(orders)
    if room <= 0:
        return orders
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    # Add-on: one extra buy per position, shortly after entry and only
    # while the price is still close to it, to beat the per-batch cap.
    buying = pending_mints(state, "buy")
    for mint in sorted(state.positions):
        if room <= 0:
            break
        pos = positions.get(mint)
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if pos is None or pos.added_on or mint in buying:
            continue
        if curve is None or curve.complete:
            continue
        if state.slot - pos.opened_slot > ADDON_WINDOW_SLOTS:
            continue
        price = curve_price(curve)
        if price <= 0 or price > pos.entry_price * (1.0 + ADDON_MAX_RISE):
            continue
        want = ADDON_TARGET_LAMPORTS - holding.cost_lamports
        amount = min(state.max_buy_lamports(mint), want)
        if amount < MIN_STAKE_LAMPORTS or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        pos.added_on = True
        free -= amount + tx
        room -= 1
    slots = caps["max_open_positions"] - state.committed_position_count()
    for _score, mint, cap in entry_candidates(state):
        if slots <= 0 or room <= 0:
            break
        amount = min(cap, MAX_STAKE_LAMPORTS)
        if amount < MIN_STAKE_LAMPORTS or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        free -= amount + tx
        slots -= 1
        room -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
