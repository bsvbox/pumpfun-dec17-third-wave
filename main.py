"""Third Wave: an aggressive deterministic Pump.fun paper-trading bot.

Winners of recent 6-hour sprints return +37 to +262 percent with 24 to
47 mints, 184 to 360 fills and 11 to 25 percent drawdown, so this bot
trades far more often and sizes far bigger than a defensive wave bot.
It buys confirmed repricing: a curve holding 8 to 80 SOL of real
reserves whose price is up at least 45% over 25 slots and still above
5 slots ago, staking 0.60 SOL trimmed by the 1%-of-reserves order cap.
A weaker 32% rise is a 0.10 SOL filler taken only while entries run
behind a pace of 42 per 54,000 slots. On the published dev window
this measured +0.22 SOL over 345 fills with a 20.9% maximum drawdown;
a looser first version (35% entries at 0.80 SOL, no pace limit) lost
2.39 SOL over 636 fills with 56% drawdown, so selectivity is the edge.

Winners get pyramided, not trimmed: while a position is up at least
50% and still rising over 10 slots, the bot adds 0.30 SOL up to twice,
so the right tail carries the book. Exits stay mechanical: an 18%
stop, a 375-slot maximum hold, and no take-profit. The same coin can
be re-entered after 2,000 slots, because later waves on one mint are
where the fills and the PnL both come from.

Everything is a pure function of the hello, batch and orders messages:
no clock, no environment, no randomness, so both grader runs produce
byte-identical orders for every slot.
"""

import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

LOOKBACK = 25              # slots over which the wave is measured
CONFIRM = 5                # price must still be above this many slots back
WAVE_STRONG = 0.45         # +45% in 25 slots: full-size entry
WAVE_WEAK = 0.32           # +32% in 25 slots: filler, only behind pace
RESERVES_MIN = 8 * SOL     # skip curves too thin to exit
RESERVES_MAX = 80 * SOL    # skip curves already near graduation
STAKE_STRONG = 60 * SOL // 100   # 0.60 SOL on a confirmed wave
STAKE_WEAK = 10 * SOL // 100     # 0.10 SOL on a filler
STAKE_ADD = 30 * SOL // 100      # 0.30 SOL pyramid add
MIN_BUY = SOL // 100       # 0.01 SOL round-trip minimum
STOP_LOSS = 0.18           # cut losers at -18%
HOLD_MAX = 375             # slots, about two and a half minutes
COOLDOWN = 2000            # slots before re-entering the same coin
ADD_GAIN = 0.50            # pyramid only into +50% winners
ADD_MAX = 2                # at most two adds per position
ADD_GAP = 90               # slots between adds on one coin
BUY_SLIPPAGE_BPS = 2_500   # waves move fast; allow 25% slippage
SELL_SLIPPAGE_BPS = 5_000  # exits must fill; allow 50% slippage

history = defaultdict(list)
last_entry = {}
opened = {}
adds = {}
last_add = {}
start_slot = None
entries = 0


def curve_price(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def price_at(hist, target_slot):
    found = None
    for hist_slot, hist_price in hist:
        if hist_slot > target_slot:
            break
        found = hist_price
    return found


def on_batch(state, batch):
    global start_slot, entries
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    caps = state.hello["caps"]
    fee = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    traded = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        if mint not in seen:
            seen.add(mint)
            traded.append(mint)
    for mint in traded:
        curve = state.curves.get(mint)
        if curve is None or curve.real_quote_reserves < 3 * SOL:
            continue
        price = curve_price(curve)
        if price <= 0:
            continue
        hist = history[mint]
        hist.append((slot, price))
        while hist and hist[0][0] < slot - 300:
            hist.pop(0)

    selling = {p.order["mint"] for p in state.pending.values()
               if p.order["side"] == "sell"}
    buying = {p.order["mint"] for p in state.pending.values()
              if p.order["side"] == "buy"}

    # Exits first, so a freed slot can be reused in the same batch.
    for mint, holding in list(state.positions.items()):
        if mint in selling:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or holding.token_amount <= 0:
            continue
        entry_price = holding.cost_lamports / holding.token_amount / 1.0125
        gain = curve_price(curve) / entry_price - 1 if entry_price > 0 else 0.0
        age = slot - opened.get(mint, slot)
        if gain <= -STOP_LOSS or age >= HOLD_MAX:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            free -= fee
            opened.pop(mint, None)
            adds.pop(mint, None)

    # Pyramid into winners that are still rising.
    for mint, holding in list(state.positions.items()):
        if mint in selling or mint in buying:
            continue
        if adds.get(mint, 0) >= ADD_MAX:
            continue
        if slot - last_add.get(mint, -10**9) < ADD_GAP:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or holding.token_amount <= 0:
            continue
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        entry_price = holding.cost_lamports / holding.token_amount / 1.0125
        now = curve_price(curve)
        gain = now / entry_price - 1 if entry_price > 0 else 0.0
        hist = history.get(mint) or []
        recent = price_at(hist, slot - 10)
        if gain < ADD_GAIN or not recent or now <= recent:
            continue
        amount = min(state.max_buy_lamports(mint), STAKE_ADD)
        if amount < MIN_BUY or free < amount + fee:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        adds[mint] = adds.get(mint, 0) + 1
        last_add[mint] = slot
        free -= amount + fee

    # Entries: strongest confirmed waves first.
    committed = state.committed_position_count()
    candidates = []
    for mint in traded:
        if mint in state.positions or mint in buying:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if slot - last_entry.get(mint, -10**9) < COOLDOWN:
            continue
        if not RESERVES_MIN <= curve.real_quote_reserves <= RESERVES_MAX:
            continue
        hist = history.get(mint) or []
        base = price_at(hist, slot - LOOKBACK)
        recent = price_at(hist, slot - CONFIRM)
        now = curve_price(curve)
        if not base or not recent or now <= recent:
            continue
        wave = now / base - 1
        behind_pace = entries * 54_000 < 42 * (slot - start_slot)  # 42 entries per 6h pace
        if wave >= WAVE_STRONG:
            candidates.append((2, wave, mint))
        elif behind_pace and wave >= WAVE_WEAK:
            candidates.append((1, wave, mint))
    candidates.sort(reverse=True)

    for tier, wave, mint in candidates:
        if committed >= caps["max_open_positions"]:
            break
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        stake = STAKE_STRONG if tier == 2 else STAKE_WEAK
        amount = min(state.max_buy_lamports(mint), stake)
        if amount < MIN_BUY or free < amount + fee:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        last_entry[mint] = slot
        opened[mint] = slot
        adds[mint] = 0
        entries += 1
        committed += 1
        free -= amount + fee
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
