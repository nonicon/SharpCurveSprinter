"""SharpCurve Sprinter: a capital-preserving bot for pump.fun bonding curves.

The replay gives this bot a 10 SOL paper portfolio, at most five open
positions, orders capped at 1% of a curve's real SOL reserve, two slots of
latency, and roughly 1.25% of curve fees on every round trip. It is ranked
by net PnL over a six-hour window, must finish above holding cash to take a
paid place, must round-trip at least 0.01 SOL on twenty distinct coins,
and must keep its drawdown under 50%.

On the kit's development window almost every coin loses money for a buyer
who arrives after the first slots: momentum bought near the high is mostly
exit liquidity for earlier wallets, and churn compounds the fee drag. So
this bot trades rarely and small, in three sleeves:

- Core: curves already carrying 45+ SOL of real reserve with fresh net buy
  flow and broad participation, pressing toward graduation. These are the
  only positions allowed real size, and they are trailed tightly.
- Sniper: very young curves with strong, broad early demand and a creator
  who has not sold, taken in tiny size with a fast take-profit, a hard
  stop, and a short clock. Most fail; the stake keeps each failure cheap.
- Probe: minimum-size round trips on liquid curves, paced across the
  window only as needed to clear the twenty-coin guardrail.

A risk governor watches estimated equity: after a defined loss budget only
probes trade, and after a defined gain the bot de-risks to protect a
finish above cash. Exits are mechanical and checked on every batch.

Everything is a pure function of the batches received: no clock, no
randomness, no network, and iteration only over insertion-ordered dicts or
explicitly sorted candidates, so the two graded executions agree byte for
byte.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# Strategy parameters. Amounts are lamports unless the name says slots, bps,
# or a plain ratio. Values were selected on the kit's development window,
# split into six-hour quarters, and kept round to avoid fitting one
# window's particular coins.
PARAMS = {
    # Core sleeve: near-graduation momentum. Backtests on the dev window
    # split into six-hour quarters showed entries below ~45 SOL of real
    # reserve, or with slow exits, reliably bought the top; the tight
    # trailing stop and short stale clock below are what made this sleeve
    # pay, by banking the graduation push and leaving the reversal.
    "core_min_rq": 45 * SOL,
    "core_max_rq": 80 * SOL,
    "core_min_age": 45,
    "core_min_net120": 40 * SOL // 100,
    "core_min_buyers120": 8,
    "core_max_sell_share": 0.35,
    "core_near_high": 0.94,
    "core_max_up120": 0.80,
    "core_stake_cap": 60 * SOL // 100,
    "core_add_cap": 25 * SOL // 100,
    "core_max_cost": 90 * SOL // 100,
    "core_max_adds": 2,
    "core_add_gap": 30,
    "core_add_min_ratio": 1.08,
    "core_stop_loss": 0.90,
    "core_trail_arm": 1.08,
    "core_trail_keep": 0.94,
    "core_take_profit": 1.30,
    "core_stale_slots": 150,
    "core_max_hold": 600,
    # Sniper sleeve: young, broad, creator still holding.
    "sniper_min_age": 3,
    "sniper_max_age": 45,
    "sniper_min_rq": 15 * SOL // 10,
    "sniper_max_rq": 14 * SOL,
    "sniper_min_net30": 80 * SOL // 100,
    "sniper_min_buys30": 6,
    "sniper_min_buyers30": 8,
    "sniper_max_sell_share": 0.20,
    "sniper_max_buyer_share": 0.50,
    "sniper_max_up30": 1.50,
    "sniper_stake_cap": 25 * SOL // 1000,
    "sniper_stop_loss": 0.88,
    "sniper_take_profit": 1.18,
    "sniper_trail_arm": 1.15,
    "sniper_trail_keep": 0.90,
    "sniper_stale_slots": 60,
    "sniper_max_hold": 120,
    # Probe sleeve: guardrail pacing at minimum size.
    "probe_stake": 115 * SOL // 10000,   # 0.0115 SOL
    "probe_min_rq": 25 * SOL // 10,
    "probe_min_net30": 30 * SOL // 100,
    "probe_min_buys30": 5,
    "probe_max_age": 3000,
    "probe_take_profit": 1.06,
    "probe_stop_loss": 0.90,
    "probe_hold_slots": 50,
    "probe_target_coins": 26,
    "probe_pace_slots": 45000,           # reach the target by here
    # Shared risk controls.
    "min_buy": 11 * SOL // 1000,         # above the 0.01 round-trip bar
    "buy_slippage_bps": 1000,
    "max_exposure": 15 * SOL // 10,      # total position cost cap
    "loss_budget": 45 * SOL // 100,      # then probes only
    "lock_gain": 70 * SOL // 100,        # then de-risk
    "cooldown_slots": 600,
    "max_new_per_batch": 2,
}

FEE_KEEP = 1.0 - 125 / 10000.0  # liquidation value after ~1.25% curve fees


class Coin:
    """Rolling per-curve tape and launch facts, built from batch events."""

    __slots__ = ("created_slot", "creator", "creator_sold", "tape",
                 "peak_price", "trades", "cooldown_until", "traded")

    def __init__(self, slot):
        self.created_slot = slot
        self.creator = None
        self.creator_sold = False
        self.tape = deque()  # (slot, is_buy, quote_lamports, user, price)
        self.peak_price = 0.0
        self.trades = 0
        self.cooldown_until = -1
        self.traded = False


class PositionMeta:
    """What the account snapshot does not say about an open position."""

    __slots__ = ("entry_slot", "peak_ratio", "adds", "last_buy_slot",
                 "partial_taken", "kind")

    def __init__(self, slot, kind):
        self.entry_slot = slot
        self.peak_ratio = 0.0
        self.adds = 0
        self.last_buy_slot = slot
        self.partial_taken = False
        self.kind = kind


coins = {}
positions_meta = {}
bought_mints = set()
first_slot = None
start_cash = None


def _price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def _liquidation(state, mint):
    """Estimated sell proceeds for the whole position, after fees."""
    holding = state.positions.get(mint)
    curve = state.curves.get(mint)
    if holding is None or curve is None:
        return 0.0
    t = holding.token_amount
    quote = t * curve.virtual_quote_reserves // (curve.virtual_token_reserves + t)
    return quote * FEE_KEEP - state.tx_fee_lamports()


def _ratio(state, mint):
    holding = state.positions.get(mint)
    if holding is None or holding.cost_lamports <= 0:
        return 0.0
    return _liquidation(state, mint) / holding.cost_lamports


def _observe(state, batch):
    slot = batch["slot"]
    for fill in batch["fills"]:
        if fill.get("side") == "buy" and fill.get("status") == "filled":
            bought_mints.add(fill["mint"])
    for event in batch["events"]:
        mint = event["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(event["slot"])
            coins[mint] = coin
        kind = event["event"]
        if kind == "CreateEvent":
            coin.created_slot = event["slot"]
            coin.creator = event.get("creator")
            continue
        if kind != "TradeEvent":
            continue
        price = _price(state.curves.get(mint))
        if price > coin.peak_price:
            coin.peak_price = price
        coin.trades += 1
        if not event["is_buy"] and coin.creator is not None \
                and event.get("user") == coin.creator:
            coin.creator_sold = True
        coin.tape.append((event["slot"], bool(event["is_buy"]),
                          int(event["quote_amount"]), event.get("user"), price))
        horizon = slot - 400
        while coin.tape and coin.tape[0][0] < horizon:
            coin.tape.popleft()


def _tape_stats(coin, slot, window):
    """Demand summary over the last `window` slots of the tape."""
    horizon = slot - window
    net = buy_vol = sell_vol = buys = 0
    per_buyer = {}
    first_price = last_price = 0.0
    for t_slot, is_buy, quote, user, price in coin.tape:
        if t_slot < horizon:
            continue
        if first_price == 0.0:
            first_price = price
        last_price = price
        if is_buy:
            buys += 1
            buy_vol += quote
            net += quote
            per_buyer[user] = per_buyer.get(user, 0) + quote
        else:
            sell_vol += quote
            net -= quote
    largest = max(per_buyer.values()) if per_buyer else 0
    return {
        "net": net, "buy_vol": buy_vol, "sell_vol": sell_vol, "buys": buys,
        "buyers": len(per_buyer),
        "largest_share": (largest / buy_vol) if buy_vol else 1.0,
        "sell_share": (sell_vol / buy_vol) if buy_vol else 1.0,
        "price_up": (last_price / first_price - 1.0) if first_price else 0.0,
    }


def _pending_sides(state):
    buys, sells = set(), set()
    for pending in state.pending.values():
        target = buys if pending.order["side"] == "buy" else sells
        target.add(pending.order["mint"])
    return buys, sells


def _exit_orders(state, slot, pending_sells):
    orders, sold = [], set()
    for mint in sorted(state.positions):
        if mint in pending_sells:
            continue
        meta = positions_meta.get(mint)
        if meta is None:
            meta = PositionMeta(slot, "core")
            positions_meta[mint] = meta
        ratio = _ratio(state, mint)
        meta.peak_ratio = max(meta.peak_ratio, ratio)
        coin = coins.get(mint)
        held = slot - meta.entry_slot
        kind = meta.kind
        reason = None
        if kind == "probe":
            if ratio >= PARAMS["probe_take_profit"] \
                    or ratio <= PARAMS["probe_stop_loss"] \
                    or held >= PARAMS["probe_hold_slots"]:
                reason = "probe done"
        elif kind == "sniper":
            if coin is not None and coin.creator_sold:
                reason = "creator sold"
            elif ratio >= PARAMS["sniper_take_profit"]:
                reason = "take profit"
            elif ratio <= PARAMS["sniper_stop_loss"]:
                reason = "stop loss"
            elif meta.peak_ratio >= PARAMS["sniper_trail_arm"] \
                    and ratio <= meta.peak_ratio * PARAMS["sniper_trail_keep"]:
                reason = "trailing stop"
            elif held >= PARAMS["sniper_max_hold"]:
                reason = "max hold"
            elif held >= PARAMS["sniper_stale_slots"] and ratio < 1.02:
                reason = "stale"
        else:  # core
            if ratio <= PARAMS["core_stop_loss"]:
                reason = "stop loss"
            elif meta.peak_ratio >= PARAMS["core_trail_arm"] \
                    and ratio <= meta.peak_ratio * PARAMS["core_trail_keep"]:
                reason = "trailing stop"
            elif held >= PARAMS["core_max_hold"]:
                reason = "max hold"
            elif held >= PARAMS["core_stale_slots"] and ratio < 1.03:
                reason = "stale"
            elif coin is not None and coin.creator_sold and ratio < 1.0:
                reason = "creator sold"
        if reason is not None:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": state.positions[mint].token_amount,
                           "max_slippage_bps": 10000})
            sold.add(mint)
            if coin is not None:
                coin.cooldown_until = slot + PARAMS["cooldown_slots"]
            continue
        if kind == "core" and not meta.partial_taken \
                and ratio >= PARAMS["core_take_profit"]:
            amount = state.positions[mint].token_amount // 2
            if amount > 0:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": amount,
                               "max_slippage_bps": 10000})
                meta.partial_taken = True
                sold.add(mint)
    return orders, sold


def _classify(state, slot, mint, probe_needed):
    """Return (kind, score) if the curve qualifies for a sleeve, else None."""
    coin = coins.get(mint)
    curve = state.curves.get(mint)
    if coin is None or curve is None or curve.complete or coin.traded:
        return None
    if slot < coin.cooldown_until:
        return None
    age = slot - coin.created_slot
    rq = curve.real_quote_reserves
    # Core first: the only sleeve allowed size.
    if PARAMS["core_min_rq"] <= rq <= PARAMS["core_max_rq"] \
            and age >= PARAMS["core_min_age"]:
        stats = _tape_stats(coin, slot, 120)
        price = _price(curve)
        if stats["net"] >= PARAMS["core_min_net120"] \
                and stats["buyers"] >= PARAMS["core_min_buyers120"] \
                and stats["sell_share"] <= PARAMS["core_max_sell_share"] \
                and stats["price_up"] <= PARAMS["core_max_up120"] \
                and (coin.peak_price == 0
                     or price >= PARAMS["core_near_high"] * coin.peak_price):
            return "core", stats["net"] / max(rq, 1) + 0.01 * stats["buyers"]
    # Sniper: young and broad, creator still in.
    if PARAMS["sniper_min_age"] <= age <= PARAMS["sniper_max_age"] \
            and PARAMS["sniper_min_rq"] <= rq <= PARAMS["sniper_max_rq"] \
            and not coin.creator_sold:
        stats30 = _tape_stats(coin, slot, 30)
        stats120 = _tape_stats(coin, slot, 120)
        if stats30["net"] >= PARAMS["sniper_min_net30"] \
                and stats30["buys"] >= PARAMS["sniper_min_buys30"] \
                and stats30["buyers"] >= PARAMS["sniper_min_buyers30"] \
                and stats120["sell_share"] <= PARAMS["sniper_max_sell_share"] \
                and stats120["largest_share"] <= PARAMS["sniper_max_buyer_share"] \
                and stats30["price_up"] <= PARAMS["sniper_max_up30"]:
            return "sniper", stats30["net"] / max(rq, 1)
    # Probe: liquid enough, mild demand, only while pacing needs coins.
    if probe_needed and age <= PARAMS["probe_max_age"] \
            and rq >= PARAMS["probe_min_rq"] and not coin.creator_sold:
        stats30 = _tape_stats(coin, slot, 30)
        if stats30["net"] >= PARAMS["probe_min_net30"] \
                and stats30["buys"] >= PARAMS["probe_min_buys30"]:
            return "probe", stats30["net"] / max(rq, 1)
    return None


def on_batch(state, batch):
    global first_slot, start_cash
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
        start_cash = int(state.hello["capital"]["lamports"])
    _observe(state, batch)
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint in list(positions_meta):
        if mint not in state.positions and mint not in pending_mints:
            del positions_meta[mint]

    caps = state.hello["caps"]
    tx_fee = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    pending_buys, pending_sells = _pending_sides(state)

    orders, sold = _exit_orders(state, slot, pending_sells)
    orders = orders[:caps["max_orders_per_batch"]]

    # Risk governor on estimated equity.
    equity = state.cash + sum(_liquidation(state, m) for m in state.positions)
    pnl_est = equity - start_cash
    probes_only = pnl_est <= -PARAMS["loss_budget"]
    de_risk = pnl_est >= PARAMS["lock_gain"]

    exposure = sum(h.cost_lamports for h in state.positions.values())

    # Pyramid core winners only.
    if not probes_only:
        for mint in sorted(state.positions):
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            if mint in sold or mint in pending_buys or mint in pending_sells:
                continue
            meta = positions_meta.get(mint)
            coin = coins.get(mint)
            if meta is None or meta.kind != "core" or coin is None:
                continue
            if meta.adds >= PARAMS["core_max_adds"] \
                    or slot - meta.last_buy_slot < PARAMS["core_add_gap"]:
                continue
            holding = state.positions[mint]
            if holding.cost_lamports >= PARAMS["core_max_cost"] \
                    or exposure >= PARAMS["max_exposure"]:
                continue
            if _ratio(state, mint) < PARAMS["core_add_min_ratio"]:
                continue
            if _tape_stats(coin, slot, 120)["net"] <= 0:
                continue
            amount = min(state.max_buy_lamports(mint), PARAMS["core_add_cap"],
                         PARAMS["core_max_cost"] - holding.cost_lamports,
                         PARAMS["max_exposure"] - exposure)
            if amount < PARAMS["min_buy"] or free < amount + tx_fee:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": PARAMS["buy_slippage_bps"]})
            meta.adds += 1
            meta.last_buy_slot = slot
            exposure += amount
            free -= amount + tx_fee

    # Guardrail pacing: probes only while the distinct-coin count lags the
    # pace needed to reach the target well before the window ends.
    elapsed = slot - first_slot
    pace_needed = PARAMS["probe_target_coins"] * min(
        elapsed, PARAMS["probe_pace_slots"]) / PARAMS["probe_pace_slots"]
    probe_needed = len(bought_mints) < max(pace_needed,
                                           PARAMS["probe_target_coins"]
                                           if elapsed > PARAMS["probe_pace_slots"]
                                           else 0)

    candidates = []
    seen = set()
    for event in batch["events"]:
        mint = event["mint"]
        if mint in seen or event["event"] != "TradeEvent":
            continue
        seen.add(mint)
        if mint in state.positions or mint in positions_meta \
                or mint in pending_buys:
            continue
        found = _classify(state, slot, mint, probe_needed)
        if found is not None:
            kind, score = found
            if probes_only and kind != "probe":
                continue
            if de_risk and kind == "sniper":
                continue
            candidates.append((kind, score, mint))
    # Core before sniper before probe; demand score inside each sleeve.
    rank = {"core": 0, "sniper": 1, "probe": 2}
    candidates.sort(key=lambda item: (rank[item[0]], -item[1], item[2]))

    committed = state.committed_position_count()
    new_entries = 0
    for kind, _score, mint in candidates:
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        if new_entries >= PARAMS["max_new_per_batch"]:
            break
        if committed >= caps["max_open_positions"]:
            break
        if exposure >= PARAMS["max_exposure"] and kind != "probe":
            continue
        cap = state.max_buy_lamports(mint)
        if kind == "core":
            stake = PARAMS["core_stake_cap"] // 2 if de_risk \
                else PARAMS["core_stake_cap"]
            amount = min(cap, stake, PARAMS["max_exposure"] - exposure)
        elif kind == "sniper":
            amount = min(cap, PARAMS["sniper_stake_cap"])
        else:
            amount = min(cap, PARAMS["probe_stake"])
        if amount < PARAMS["min_buy"] or free < amount + tx_fee:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": PARAMS["buy_slippage_bps"]})
        coins[mint].traded = True
        positions_meta[mint] = PositionMeta(slot, kind)
        committed += 1
        new_entries += 1
        exposure += amount
        free -= amount + tx_fee
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
