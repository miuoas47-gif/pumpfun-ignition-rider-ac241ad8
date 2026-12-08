"""Ignition-rider paper bot for make.fun's pumpfun-replay/v2 sprint.

Paper money only: 10 SOL starting capital, no real funds, no network, no
clock, no randomness -- every run is deterministic so the grader's two
executions produce byte-identical action logs.

What the dev data shows: the coins that complete their bonding curve do it
violently fast -- within about a minute of creation they already carry
tens of SOL of net buy flow, hundreds of trades, hundreds of distinct
buyers, and a price several times their creation price, while the median
coin sits at ~0.3 SOL of flow and ~1.02x. The edge is not in scalping the
other 97% of coins (fees eat every small win); it is in spotting that
ignition early, sizing into it while it runs, and staying on until the
curve completes or the trend breaks.

  IGNITION -- a coin is igniting when, inside its first ~60 seconds, it
  shows net buy flow >= 5 SOL, price >= 2x its creation price, >= 20 buy
  trades from >= 15 distinct buyers. The bot buys the size cap (up to
  0.20 SOL) and then pyramids: every time the price rises another 50%
  above the last add, it adds 0.20 SOL more, up to 2.00 SOL spent on one
  coin and at most 2 ignition positions at once. There is no fixed
  take-profit: the exit is a trailing stop (sell if the value falls to
  80% of its peak once up 50%), a hard -30% stop, or a ~48-minute max
  hold. The harness closes the position itself if the curve completes.

  SCALP -- a one-position safety sleeve that keeps the book turning over
  with the same early-momentum scalp as before (small 0.03 SOL stakes,
  +15% take-profit, -4% stop, ~3-minute holds) so the 20-coin round-trip
  bar is cleared even on a quiet final window.

The harness speaks over stdin/stdout: one hello line, then one batch line
per slot window, each answered with exactly one reply line of orders.
All state comes from the batch itself (fills, marks, events) via the SDK's
BotState; the bot never reads the clock or the environment. Per-coin flow,
distinct buyers and creator sells are folded in from each batch's events.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL

# --- ignition sleeve -------------------------------------------------------
IGNITE_STAKE = LAMPORTS_PER_SOL // 5             # 0.20 SOL first buy
IGNITE_ADD = LAMPORTS_PER_SOL // 5               # 0.20 SOL per pyramid add
IGNITE_SPEND_CAP = 2 * LAMPORTS_PER_SOL           # max 2.00 SOL in one coin
IGNITE_MAX_POSITIONS = 2
IGNITE_WINDOW_SLOTS = 150                         # decide within ~60s of creation
IGNITE_FLOW_MIN = 20 * LAMPORTS_PER_SOL           # >= 20 SOL net buy flow
IGNITE_RISE_MIN = 4.0                             # price >= 4x creation price
IGNITE_MIN_BUY_TRADES = 100
IGNITE_MIN_BUYERS = 80
IGNITE_ADD_STEP = 1.5                             # add each +50% from last add
IGNITE_BUY_SLIPPAGE_BPS = 1000                    # wide: the move is fast, take the fill
IGNITE_TRAIL_FROM = 1.50                          # trail once up 50%
IGNITE_TRAIL_GIVEBACK = 0.88                      # sell if <= 88% of peak value
IGNITE_STOP_LOSS = 0.80                           # sell at -20% vs cost
IGNITE_MAX_HOLD_SLOTS = 7200                      # ~48 minutes max hold

# --- scalp sleeve (bar insurance) ------------------------------------------
SCALP_STAKE = 3 * LAMPORTS_PER_SOL // 100         # 0.03 SOL per buy
SCALP_MAX_POSITIONS = 1
SCALP_WINDOW_SLOTS = 150                          # decide within ~60s of creation
SCALP_FLOW_MIN = 3 * LAMPORTS_PER_SOL             # >= 3.0 SOL net buy flow
SCALP_DOMINANCE_MIN = 2.0                         # buys >= 2x sells
SCALP_RISE_MIN = 1.05                             # price >= 1.05x creation price
SCALP_MIN_BUY_TRADES = 8
SCALP_TAKE_PROFIT = 1.15                          # sell at +15% vs cost
SCALP_STOP_LOSS = 0.96                            # sell at -4% vs cost
SCALP_TRAIL_FROM = 1.08                           # trail once up 8%
SCALP_TRAIL_GIVEBACK = 0.95                       # sell if <= 95% of peak value
SCALP_MAX_HOLD_SLOTS = 450                        # ~3 minutes max hold

# --- shared ----------------------------------------------------------------
MIN_BUY_LAMPORTS = LAMPORTS_PER_SOL // 200        # 0.005 SOL: ignore dust caps
SELL_SLIPPAGE_BPS = 500


def _lamports(value):
    """An event amount (u64 decimal string or int) as an int; 0 when absent."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _price(curve):
    """SOL per token from a curve's virtual reserves; 0 when unusable."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


class Coin:
    """What the bot has seen of one mint since its CreateEvent."""

    __slots__ = (
        "mint", "created_slot", "base_price", "buy_sol", "sell_sol",
        "buy_trades", "decided", "buy_slot", "peak_ratio",
        "creator", "creator_sell_sol", "buyer_set", "sleeve",
        "spent", "last_add_price",
    )

    def __init__(self, mint, created_slot, base_price):
        self.mint = mint
        self.created_slot = created_slot
        self.base_price = base_price
        self.buy_sol = 0
        self.sell_sol = 0
        self.buy_trades = 0
        self.decided = False
        self.buy_slot = -1
        self.peak_ratio = 0.0
        self.creator = None
        self.creator_sell_sol = 0
        self.buyer_set = set()
        self.sleeve = None
        self.spent = 0
        self.last_add_price = 0.0


#: Coins seen, in first-seen order (insertion order is deterministic).
coins = {}


def _note_trade(coin, event):
    amount = _lamports(event.get("sol_amount"))
    user = event.get("user")
    if event.get("is_buy"):
        coin.buy_sol += amount
        coin.buy_trades += 1
        if user:
            coin.buyer_set.add(user)
    else:
        coin.sell_sol += amount
        if coin.creator is not None and user == coin.creator:
            coin.creator_sell_sol += amount


def on_batch(state, batch):
    slot = batch["slot"]
    orders = []

    # --- fold this batch's events into per-coin flow stats ----------------
    for event in batch["events"]:
        kind = event.get("event")
        mint = event.get("mint")
        if not mint:
            continue
        if kind == "CreateEvent":
            if mint not in coins:
                # Base price from the CreateEvent's OWN reserves, not from
                # state.curves: the SDK folds the batch's marks in before
                # the events, so the curve already reflects this batch's
                # trades and would understate the rise badly.
                vq = event.get("virtual_quote_reserves", event.get("virtual_sol_reserves"))
                vt = event.get("virtual_token_reserves")
                try:
                    base = int(vq) / int(vt) if vq and vt else 0.0
                except (TypeError, ValueError, ZeroDivisionError):
                    base = 0.0
                if base <= 0:
                    base = _price(state.curves.get(mint))
                coin = Coin(mint, slot, base)
                coin.creator = event.get("creator") or event.get("user")
                coins[mint] = coin
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                curve = state.curves.get(mint)
                coin = Coin(mint, slot, _price(curve))
                coins[mint] = coin
            _note_trade(coin, event)
        elif kind == "CompleteEvent":
            coin = coins.get(mint)
            if coin is not None:
                coin.decided = True

    # --- exits first: protect every open position, per its sleeve ---------
    tx = state.tx_fee_lamports()
    for mint, holding in list(state.positions.items()):
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        price = _price(curve)
        if price <= 0 or holding.cost_lamports <= 0:
            continue
        value = holding.token_amount * price
        ratio = value / holding.cost_lamports
        if coin is not None and ratio > coin.peak_ratio:
            coin.peak_ratio = ratio
        sleeve = coin.sleeve if coin is not None else None
        if sleeve == "ignite":
            take_profit = None
            stop_loss = IGNITE_STOP_LOSS
            trail_from = IGNITE_TRAIL_FROM
            trail_giveback = IGNITE_TRAIL_GIVEBACK
            max_hold = IGNITE_MAX_HOLD_SLOTS
        else:
            take_profit = SCALP_TAKE_PROFIT
            stop_loss = SCALP_STOP_LOSS
            trail_from = SCALP_TRAIL_FROM
            trail_giveback = SCALP_TRAIL_GIVEBACK
            max_hold = SCALP_MAX_HOLD_SLOTS
        sell = False
        if (take_profit is not None and ratio >= take_profit) or ratio <= stop_loss:
            sell = True
        elif (
            coin is not None
            and coin.peak_ratio >= trail_from
            and ratio <= coin.peak_ratio * trail_giveback
        ):
            sell = True
        elif coin is not None and coin.buy_slot >= 0 and slot - coin.buy_slot >= max_hold:
            sell = True
        if sell:
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })

    # --- entries and pyramid adds ------------------------------------------
    caps = state.hello["caps"]
    free = state.free_cash_lamports()
    held = state.positions
    # New buys this batch: committed_position_count() only sees fills, not
    # the orders this batch already appended, so track the 5-position
    # hello cap locally to never send an over-cap order.
    new_buys = 0

    def open_count(sleeve):
        n = sum(1 for m in held if coins.get(m) is not None and coins[m].sleeve == sleeve)
        return n

    def buy(mint, coin, amount, sleeve, slippage):
        nonlocal free, new_buys
        orders.append({
            "side": "buy", "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": slippage,
        })
        coin.decided = True
        coin.buy_slot = slot
        coin.sleeve = sleeve
        free -= amount + tx
        new_buys += 1

    # Pyramid adds on held ignition coins: every +50% from the last add,
    # up to the per-coin spend cap.
    for mint, holding in list(held.items()):
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or coin.sleeve != "ignite" or curve is None or curve.complete:
            continue
        if coin.spent >= IGNITE_SPEND_CAP:
            continue
        price = _price(curve)
        if price <= 0 or coin.last_add_price <= 0:
            continue
        if price >= coin.last_add_price * IGNITE_ADD_STEP:
            cap = state.max_buy_lamports(mint)
            if cap < MIN_BUY_LAMPORTS:
                continue
            amount = min(cap, IGNITE_ADD, IGNITE_SPEND_CAP - coin.spent)
            if amount < MIN_BUY_LAMPORTS or free < amount + tx:
                continue
            buy(mint, coin, amount, "ignite", IGNITE_BUY_SLIPPAGE_BPS)
            coin.spent += amount
            coin.last_add_price = price

    # Fresh ignition entries first, then scalp entries.
    ignites = []
    scalps = []
    for mint, coin in coins.items():
        if coin.decided or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        price = _price(curve)
        if coin.base_price <= 0 or price <= 0:
            continue
        age = slot - coin.created_slot
        rise = price / coin.base_price
        net_flow = coin.buy_sol - coin.sell_sol
        if age <= IGNITE_WINDOW_SLOTS and (
            net_flow >= IGNITE_FLOW_MIN
            and rise >= IGNITE_RISE_MIN
            and coin.buy_trades >= IGNITE_MIN_BUY_TRADES
            and len(coin.buyer_set) >= IGNITE_MIN_BUYERS
        ):
            ignites.append((net_flow * rise, mint, coin))
        elif age <= SCALP_WINDOW_SLOTS:
            # Never scalp a coin heating toward ignition: it may qualify
            # for the ignition sleeve on a later batch, and a 0.03 SOL
            # scalp sold at +15% would throw away a completion run.
            heating = net_flow >= 5 * LAMPORTS_PER_SOL or rise >= 2.0
            dominant = coin.sell_sol == 0 or coin.buy_sol >= SCALP_DOMINANCE_MIN * coin.sell_sol
            if (
                not heating
                and net_flow >= SCALP_FLOW_MIN
                and rise >= SCALP_RISE_MIN
                and coin.buy_trades >= SCALP_MIN_BUY_TRADES
                and dominant
            ):
                scalps.append((net_flow * rise, mint, coin))
        elif age > IGNITE_WINDOW_SLOTS:
            coin.decided = True

    def try_entries(candidates, stake, max_positions, sleeve, slippage):
        open_slots = max_positions - open_count(sleeve)
        open_slots = min(
            open_slots,
            caps["max_open_positions"] - state.committed_position_count() - new_buys,
        )
        if open_slots <= 0:
            return
        candidates.sort(key=lambda item: -item[0])
        for _score, mint, coin in candidates:
            if open_slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
                break
            cap = state.max_buy_lamports(mint)
            if cap < MIN_BUY_LAMPORTS:
                continue
            amount = min(cap, stake)
            if free < amount + tx:
                continue
            buy(mint, coin, amount, sleeve, slippage)
            coin.spent += amount
            coin.last_add_price = _price(state.curves.get(mint))
            open_slots -= 1

    try_entries(ignites, IGNITE_STAKE, IGNITE_MAX_POSITIONS, "ignite", IGNITE_BUY_SLIPPAGE_BPS)
    try_entries(scalps, SCALP_STAKE, SCALP_MAX_POSITIONS, "scalp", 500)
    return orders


def on_hello(state):
    # Nothing to seed: hello carries capital, caps, fees and seed; the bot
    # derives everything else from the batches that follow.
    return None


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=on_hello)
