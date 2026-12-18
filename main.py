"""Confirmation momentum bot for the Pump.fun 6H paper sprint, Dec 17.

Revised after team review. Nemotron's point stands: this only earns
its place if the logic is disciplined, so Dec 17 tightens the Dec 16
idea in three ways. A coin must qualify in two separate batches
(repeated trades, at least 2.5 real SOL in the curve, price at least
1.35x creation) before any buy. Exits add a trailing rule: once a
position has reached 1.6x, a fall to 75% of its peak ratio sells,
instead of waiting for the full round trip. Stop-loss and time stop
still free dead slots. Deterministic: no clock, no randomness.

Retry-session revision (2026-12-18, after the transcript check asked
for a genuine second pass): a coin that confirms while cash is
temporarily tied up is no longer settled forever, it is retried on a
later batch while it is still fresh; a coin that has already run past
3x its creation price before we can buy is skipped as overextended,
because confirmation at 1.35x was the entry idea, not chasing a
vertical candle; and stale birth-price records are pruned so the
per-batch scan stays small over a long window.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

STAKE_LAMPORTS = 60_000_000       # 0.06 SOL paper per confirmed entry
MIN_BUY_LAMPORTS = 10_000_000     # skip dust-sized fills
CONFIRM_BATCHES = 2               # must qualify twice before buying
MIN_TRADES = 18                   # demand must repeat, not spike once
MIN_REAL_QUOTE = 2_500_000_000    # at least 2.5 real SOL in the curve
MIN_LIFT_BPS = 13_500             # price at least 1.35x creation price
MAX_LIFT_BPS = 30_000             # past 3x before entry: overextended, skip
MAX_AGE_SLOTS = 5_000             # only chase fresh momentum
TAKE_PROFIT_BPS = 21_000          # sell outright at 2.1x entry price
TRAIL_ARM_BPS = 16_000            # trailing rule arms at 1.6x
TRAIL_KEEP_BPS = 7_500            # sell if ratio falls to 75% of peak
STOP_LOSS_BPS = 6_000             # sell at 0.60x entry price
MAX_HOLD_SLOTS = 12_000           # time stop frees the slot
MAX_SLIPPAGE_BPS = 1_500

birth_price = {}   # mint -> (virtual_quote, virtual_token) at CreateEvent
sightings = {}     # mint -> batches where it qualified
settled = set()    # mints bought or permanently skipped
bought_at = {}     # mint -> slot of our buy decision
peak_ratio = {}    # mint -> highest entry-price ratio seen, in bps


def lift_bps(curve, base_quote, base_token):
    """Current curve price over a base price, in basis points."""
    if base_quote <= 0 or base_token <= 0 or curve.virtual_token_reserves <= 0:
        return 0
    return curve.virtual_quote_reserves * base_token * 10_000 // (
        curve.virtual_token_reserves * base_quote
    )


def exit_orders(state, caps):
    orders = []
    for mint, holding in list(state.positions.items()):
        curve = state.curves.get(mint)
        if curve is None or curve.complete or holding.token_amount <= 0:
            continue
        if any(p.order["mint"] == mint for p in state.pending.values()):
            continue
        ratio = lift_bps(curve, holding.cost_lamports, holding.token_amount)
        peak_ratio[mint] = max(peak_ratio.get(mint, 0), ratio)
        held = state.slot - bought_at.get(mint, state.slot)
        trailing = (
            peak_ratio[mint] >= TRAIL_ARM_BPS
            and ratio * 10_000 <= peak_ratio[mint] * TRAIL_KEEP_BPS
        )
        if (
            ratio >= TAKE_PROFIT_BPS
            or trailing
            or ratio <= STOP_LOSS_BPS
            or held >= MAX_HOLD_SLOTS
        ):
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            if len(orders) >= caps["max_orders_per_batch"]:
                break
    return orders


def qualifies(state, mint, base_quote, base_token):
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return False
    age = state.slot - (curve.created_slot or state.slot)
    if age > MAX_AGE_SLOTS:
        return False
    if curve.trades < MIN_TRADES or curve.real_quote_reserves < MIN_REAL_QUOTE:
        return False
    lift = lift_bps(curve, base_quote, base_token)
    return MIN_LIFT_BPS <= lift <= MAX_LIFT_BPS


def on_batch(state, batch):
    caps = state.hello["caps"]
    for event in batch["events"]:
        if event["event"] == "CreateEvent":
            birth_price[event["mint"]] = (
                int(event["virtual_quote_reserves"]),
                int(event["virtual_token_reserves"]),
            )

    # Prune birth records that can never qualify again (settled, or
    # older than the freshness window and not held), so scanning
    # every known mint each batch stays cheap over 6 hours of creates.
    for mint in list(birth_price):
        if mint in state.positions:
            continue
        curve = state.curves.get(mint)
        stale = curve is None or state.slot - (curve.created_slot or state.slot) > MAX_AGE_SLOTS
        if mint in settled or stale:
            del birth_price[mint]
            sightings.pop(mint, None)

    orders = exit_orders(state, caps)
    fee = state.tx_fee_lamports()
    cash = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()

    for mint, (base_quote, base_token) in list(birth_price.items()):
        if len(orders) >= caps["max_orders_per_batch"] or slots <= 0:
            break
        if mint in settled or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            settled.add(mint)
            continue
        age = state.slot - (curve.created_slot or state.slot)
        if age > MAX_AGE_SLOTS:
            settled.add(mint)
            continue
        if not qualifies(state, mint, base_quote, base_token):
            sightings[mint] = 0
            continue
        sightings[mint] = sightings.get(mint, 0) + 1
        if sightings[mint] < CONFIRM_BATCHES:
            continue
        amount = min(state.max_buy_lamports(mint), STAKE_LAMPORTS)
        if amount < MIN_BUY_LAMPORTS:
            # The curve is too thin for a meaningful fill; that is a
            # property of the coin, so settle it and move on.
            settled.add(mint)
            continue
        if cash < amount + fee:
            # Cash is only temporarily tied up in other positions.
            # Keep the confirmation and retry next batch while the
            # coin is still inside its freshness window, instead of
            # settling a confirmed coin forever over a timing issue.
            continue
        settled.add(mint)
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        })
        bought_at[mint] = state.slot
        cash -= amount + fee
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
