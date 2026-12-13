"""Velocity-and-survivor paper bot for the pump.fun replay harness.

Idea, in one paragraph: most fresh coins die, and the ones that bundle to
graduation in a slot or two are gone before a two-slot-latency order can
land, so this bot never chases a vertical move. It buys one kind of
strength instead, always with a tight buy-slippage cap so a fill only
happens near the price it decided on (a rejected order costs nothing):
older survivor coins still holding real reserves, well above their
launch price, drawing renewed inflow from several distinct buyers.
Early coins are only a late-window fallback, used in small size if
round trips are running short of the twenty-coin guardrail. Exits bank part of a win early, trail the rest, and cut
stalls and losers on a clock, because in this market time in a dead coin
is the scarcest resource: only five positions may be open at once.

Deterministic, standard library only, no network, no keys, paper only.
The reply to every batch is decided from that batch's slot, events,
orders and fills alone.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
MIN_BUY = 12_000_000          # above the 0.01 SOL round-trip guardrail
BUY_SLIPPAGE_BPS = 150        # fill near the decision price or not at all
SELL_SLIPPAGE_BPS = 4000      # exits should land; do not be precious
WINDOW = 300                  # slots of flow history kept per coin

# Early-momentum entry.
EARLY = dict(
    age_max=900, real_min=2.0, real_max=15.0, min_buys=10, min_buyers=8,
    gain_min=-0.10, gain_max=0.45, win_buy_min=1.0, win_ratio=2.0,
    peak_frac=0.85, stake=0.025,
)
# Survivor entry: older, liquid, above launch, inflow returning.
SURVIVOR = dict(
    age_min=1000, real_min=8.0, real_max=75.0, min_buys=50, min_buyers=30,
    gain_min=0.8, dd_max=-0.50, win_buy_min=0.3, win_ratio=1.5,
    win_buyers=4, stake=0.10,
)
# Exit rules per mode: (partial_tp, tp, stop, trail_arm, trail,
#                        max_hold_slots, stall_slots, stall_ret)
EXITS = {
    "early": (0.25, 0.35, 0.18, 0.15, 0.10, 1600, 800, 0.05),
    "survivor": (0.30, 0.45, 0.20, 0.22, 0.13, 3000, 1500, 0.0),
}
MAX_PER_COIN = 1
COOLDOWN_SLOTS = 1000
EARLY_POSITION_CAP = 0        # keep slots free for survivor entries


class Coin:
    __slots__ = (
        "created", "creator", "first_price", "peak_price", "peak_real",
        "buys", "buyers", "creator_sold", "flow", "win_buy", "win_sell",
        "entries", "cooldown_until", "complete",
    )

    def __init__(self, slot, creator, price):
        self.created = slot
        self.creator = creator
        self.first_price = price
        self.peak_price = price
        self.peak_real = 0
        self.buys = 0
        self.buyers = set()
        self.creator_sold = False
        self.flow = deque()       # (slot, signed lamports, user or "")
        self.win_buy = 0
        self.win_sell = 0
        self.entries = 0
        self.cooldown_until = 0
        self.complete = False

    def add_trade(self, slot, is_buy, lamports, user, price, real):
        if price > self.peak_price:
            self.peak_price = price
        if real > self.peak_real:
            self.peak_real = real
        if is_buy:
            self.buys += 1
            if len(self.buyers) < 400:
                self.buyers.add(user)
            self.win_buy += lamports
            self.flow.append((slot, lamports, user))
        else:
            if user == self.creator:
                self.creator_sold = True
            self.win_sell += lamports
            self.flow.append((slot, -lamports, ""))
        cutoff = slot - WINDOW
        while self.flow and self.flow[0][0] < cutoff:
            _, signed, _ = self.flow.popleft()
            if signed > 0:
                self.win_buy -= signed
            else:
                self.win_sell += signed

    def window_buyers(self, slot):
        cutoff = slot - WINDOW
        seen = set()
        for when, signed, user in self.flow:
            if when >= cutoff and signed > 0:
                seen.add(user)
        return len(seen)


coins = {}
held = {}          # mint -> dict(mode, entry_price, peak, slot, partial)
pending_buy = set()
pending_sell = set()
first_slot = None
round_trips = set()


def curve_price(state, mint):
    curve = state.curves.get(mint)
    if curve is None or not curve.virtual_token_reserves:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_fills(state, batch):
    for fill in batch["fills"]:
        mint = fill["mint"]
        if fill["side"] == "buy":
            pending_buy.discard(mint)
            if fill["status"] == "filled" and mint in held:
                price = curve_price(state, mint)
                if price:
                    held[mint]["entry_price"] = price
                    held[mint]["peak"] = max(held[mint]["peak"], price)
        else:
            pending_sell.discard(mint)
            if fill["status"] == "filled" and mint not in state.positions:
                info = held.pop(mint, None)
                if info is not None:
                    round_trips.add(mint)
                    coin = coins.get(mint)
                    if coin is not None:
                        coin.cooldown_until = batch["slot"] + COOLDOWN_SLOTS


def exit_orders(state, batch, orders, budget):
    slot = batch["slot"]
    for mint in list(held):
        if len(orders) >= budget:
            break
        if mint in pending_sell or mint not in state.positions:
            continue
        info = held[mint]
        price = curve_price(state, mint)
        if not price or not info["entry_price"]:
            continue
        if price > info["peak"]:
            info["peak"] = price
        ret = price / info["entry_price"] - 1.0
        age = slot - info["slot"]
        partial_tp, tp, stop, trail_arm, trail, max_hold, stall, stall_ret = (
            EXITS[info["mode"]]
        )
        tokens = state.positions[mint].token_amount
        if not info["partial"] and ret >= partial_tp:
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": max(1, tokens * 2 // 5),
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            info["partial"] = True
            pending_sell.add(mint)
            continue
        peak_ret = info["peak"] / info["entry_price"] - 1.0
        if (
            ret >= tp
            or ret <= -stop
            or (peak_ret >= trail_arm and price <= info["peak"] * (1.0 - trail))
            or age >= max_hold
            or (age >= stall and ret < stall_ret)
        ):
            orders.append({
                "side": "sell", "mint": mint, "token_amount": tokens,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            pending_sell.add(mint)


def qualifies(coin, mode, slot, real_sol, gain, price):
    age = slot - coin.created
    if mode == "early":
        q = EARLY
        return (
            age <= q["age_max"]
            and q["real_min"] <= real_sol <= q["real_max"]
            and coin.buys >= q["min_buys"]
            and len(coin.buyers) >= q["min_buyers"]
            and q["gain_min"] <= gain <= q["gain_max"]
            and not coin.creator_sold
            and coin.peak_real > 0
            and real_sol * SOL >= q["peak_frac"] * coin.peak_real
            and coin.win_buy >= q["win_buy_min"] * SOL
            and coin.win_buy >= q["win_ratio"] * max(coin.win_sell, 1)
        )
    q = SURVIVOR
    return (
        age >= q["age_min"]
        and q["real_min"] <= real_sol <= q["real_max"]
        and coin.buys >= q["min_buys"]
        and len(coin.buyers) >= q["min_buyers"]
        and gain >= q["gain_min"]
        and price / coin.peak_price - 1.0 >= q["dd_max"]
        and coin.win_buy >= q["win_buy_min"] * SOL
        and coin.win_buy >= q["win_ratio"] * max(coin.win_sell, 1)
        and coin.window_buyers(slot) >= q["win_buyers"]
    )


def entry_orders(state, batch, orders, budget):
    slot = batch["slot"]
    caps = state.hello["caps"]
    committed = state.committed_position_count()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    early_open = sum(1 for h in held.values() if h["mode"] == "early")
    # Late-window guardrail pressure: if round trips are still short of
    # twenty deep into the replay, accept smaller, simpler entries.
    elapsed = slot - (first_slot or slot)
    done_or_held = len(round_trips) + len(held)
    hungry = (elapsed > 25000 and done_or_held < 14) or (
        elapsed > 40000 and done_or_held < 22
    )

    for event in batch["events"]:
        if len(orders) >= budget or committed >= caps["max_open_positions"]:
            break
        if event["event"] != "TradeEvent" or not event["is_buy"]:
            continue
        mint = event["mint"]
        coin = coins.get(mint)
        if coin is None or coin.complete or mint in held or mint in pending_buy:
            continue
        if coin.entries >= MAX_PER_COIN or slot < coin.cooldown_until:
            continue
        curve = state.curves.get(mint)
        price = curve_price(state, mint)
        if curve is None or not price or not coin.first_price:
            continue
        real_sol = curve.real_quote_reserves / SOL
        gain = price / coin.first_price - 1.0
        mode = None
        if qualifies(coin, "survivor", slot, real_sol, gain, price):
            mode = "survivor"
        elif early_open < EARLY_POSITION_CAP and qualifies(
            coin, "early", slot, real_sol, gain, price
        ):
            mode = "early"
        elif hungry and real_sol >= 1.2 and coin.buys >= 4 and gain > -0.3:
            mode = "early"
        if mode is None:
            continue
        stake = int((SURVIVOR if mode == "survivor" else EARLY)["stake"] * SOL)
        if mode == "survivor":
            # Scale with liquidity: bigger curve, bigger (still capped) bet.
            stake = int(min(0.14, 0.025 + real_sol * 0.002) * SOL)
        amount = min(stake, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({
            "side": "buy", "mint": mint, "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        held[mint] = {
            "mode": mode, "entry_price": price, "peak": price,
            "slot": slot, "partial": False,
        }
        pending_buy.add(mint)
        coin.entries += 1
        committed += 1
        if mode == "early":
            early_open += 1
        free -= amount + tx


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    for event in batch["events"]:
        mint = event["mint"]
        kind = event["event"]
        if kind == "CreateEvent":
            vt = int(event["virtual_token_reserves"])
            vq = int(event["virtual_quote_reserves"])
            coins[mint] = Coin(slot, event.get("creator", ""), vq / vt if vt else 0)
        elif kind == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                continue
            vt = int(event["virtual_token_reserves"])
            vq = int(event["virtual_quote_reserves"])
            coin.add_trade(
                slot, bool(event["is_buy"]), int(event["sol_amount"]),
                event.get("user", ""), vq / vt if vt else 0,
                int(event["real_quote_reserves"]),
            )
        elif kind == "CompleteEvent":
            coin = coins.get(mint)
            if coin is not None:
                coin.complete = True
            if mint in held and mint not in state.positions:
                held.pop(mint, None)
                round_trips.add(mint)
    note_fills(state, batch)
    # A buy that was rejected leaves a held record with no position:
    # drop records whose buy resolved without filling.
    for mint in list(held):
        if mint not in state.positions and mint not in pending_buy:
            if slot - held[mint]["slot"] > 4:
                held.pop(mint, None)
    budget = state.hello["caps"]["max_orders_per_batch"]
    orders = []
    exit_orders(state, batch, orders, budget)
    entry_orders(state, batch, orders, budget)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
