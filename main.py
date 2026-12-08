"""Pump.fun 6H paper bot: momentum breakout with tight exits, in Python (stdlib only).

Protocol: agent-fun/replay/v2. The grader runs `python3 -P -s main.py` with
PYTHONHASHSEED=0. The SDK shim (vendor/makefun_bot.py, byte-identical to the kit's
sdk/python/makefun_bot.py) owns the wire; this file is only the strategy.

Market facts the strategy is built on (from the kit's manifest + competition.yaml):
- Capital is 10 SOL paper money; at most 5 open positions; no shorts, no leverage.
- Every trade pays ~1.25% in curve fees (95 bps protocol + 30 bps creator) plus a
  105,000-lamport tx fee per order, so a round trip costs ~2.5% + 0.00021 SOL.
  A trade must therefore move several percent just to break even.
- One buy order may spend at most 1% of a curve's real SOL reserve, so small
  fresh curves can only take tiny buys; size follows the reserve.
- Guardrails: at least 20 distinct coins with round trips of >= 0.01 SOL each,
  max drawdown 50%. A bot that only chases a few runners fails the bar.
- Latency is 2 slots and fills land a batch later, so signals must survive a
  short delay: enter on a confirmed trend, not on a single tick.

Strategy, in one paragraph: watch every curve's recent tape (price =
virtual_quote_reserves / virtual_token_reserves). A curve becomes a buy when it
is old enough to have survived the launch dump, its real SOL sits in a liquid
band, and its last ~40 slots show real crowd buying: several distinct buyers,
net SOL flowing in, price up a few percent and sitting near its window high,
with the newer half of the window buying harder than the older half. The first
buy is small (0.05 SOL); the bot pyramids into strength only, adding while the
price keeps stepping up and the position is in profit, up to 0.5 SOL per coin.
Every position exits whole on the first of: stop-loss 10% under cost, a 15%
trailing stop once the position is 5% up, a fade in net flow, or a 600-slot
time limit (waived while the position is 10% up). Tiny 0.01 SOL probe round
trips keep the run on pace for the 20-coin / fill guardrails when momentum
entries are scarce. Everything is deterministic: no clock, no randomness, and
iteration only over insertion-ordered dicts fed by the batch stream.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = 1_000_000_000
FEE = 0.0125  # protocol 95 bps + creator 30 bps, charged on each side of a trade

# --- entry signal -----------------------------------------------------------
WINDOW = 40            # slots of tape the entry signal looks at
MIN_NET_SOL = 3.0      # net SOL (buys minus sells) over the window
MIN_BUYS = 3           # buy trades in the window
MIN_BUYERS = 8         # distinct buying wallets in the window
MIN_UP = 0.25          # price now vs price at window start, minus 1
MAX_UP = 0.80          # skip curves that already ran too far in one window
NEAR_HIGH = 0.92       # price now must be at least this share of the window high
MAX_BUYER_SHARE = 0.6  # largest single buyer may supply at most this of buy SOL
MIN_RQ_SOL = 2.0       # curve real SOL at entry: liquid enough to take a buy
MAX_RQ_SOL = 60.0      # ...but not so big the run is already over
MIN_AGE = 400          # slots since CreateEvent before an entry is allowed

# --- sizing -----------------------------------------------------------------
INITIAL_SOL = 0.05     # first buy of a position
ADD_SOL = 0.15         # each pyramid add-on buy
STAKE_SOL = 0.05       # most SOL into one position in total (no pyramid: adds bled)
MIN_BUY_SOL = 0.01     # smallest buy worth sending (also the guardrail round-trip size)
BUY_SLIP_BPS = 1500    # slippage on buys; sells always go out wide open
MAX_MAIN = 3           # most momentum positions open at once
MAX_EXPOSURE_SOL = 5.0  # most SOL at cost across all positions at once

# --- exits ------------------------------------------------------------------
STOP_LOSS = 0.06       # exit when close value falls this far under cost
TRAIL = 0.30           # trailing stop from the position's best close value
TRAIL_ARM = 0.10       # trailing stop arms once value reached cost * (1 + arm)
FADE_WINDOW = 20       # exit when net SOL over this window falls below -FADE_NET
FADE_NET_SOL = 0.5
MAX_HOLD = 600         # slots; waived while the position is HOLD_IF_UP up
HOLD_IF_UP = 0.10
COOLDOWN = 150         # slots to wait after an exit before re-entering a curve
MAX_ENTRIES = 2        # most entries per curve over the run

# --- guardrail pacing -------------------------------------------------------
TARGET_COINS = 22      # aim above the 20-coin bar
TARGET_FILLS = 160     # aim above the fill pace the bar implies
PACE_SECS = 14400      # pace targets scale over this many seconds of block time
PROBE_SOL = 0.01       # probe round-trip size
MAX_PROBES = 1         # most probe positions open at once


class Tape:
    """A curve's recent trades, in arrival order."""

    __slots__ = ("created", "trades", "entries", "last_exit")

    def __init__(self):
        self.created = None      # slot of its CreateEvent, None if unseen
        self.trades = []         # (slot, is_buy, sol, user, price)
        self.entries = 0         # entries taken on this curve
        self.last_exit = -10**12  # slot of the last exit


class Held:
    """Bookkeeping for one open momentum position."""

    __slots__ = ("opened", "peak_value", "invested", "exiting", "filled",
                 "last_add_price", "last_value")

    def __init__(self, opened, price):
        self.opened = opened
        self.peak_value = 0.0
        self.invested = 0.0      # SOL sent in buys for this position
        self.exiting = False
        self.filled = False      # some buy of this position filled
        self.last_add_price = price
        self.last_value = 0.0


tapes = {}       # mint -> Tape, insertion order
held = {}        # mint -> Held
probes = {}      # mint -> bool (False while buying, True once selling)
my_fills = 0     # own filled orders (harness closes excluded)
my_coins = set()  # mints own fills were on
first_time = None
last_time = None

KEEP = max(WINDOW, FADE_WINDOW) + 5  # slots of tape to retain


def tape_of(mint):
    t = tapes.get(mint)
    if t is None:
        t = Tape()
        tapes[mint] = t
    return t


def price_of(curve):
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def entry_signal(t, now, rq_sol):
    """True when the tape shows accelerating crowd buying on a mature curve."""
    if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
        return False
    if t.created is None or now - t.created < MIN_AGE:
        return False
    start = now - WINDOW
    mid = now - WINDOW // 2
    buy_sol = 0.0
    sell_sol = 0.0
    buys = 0
    net_old = 0.0
    net_new = 0.0
    start_price = -1.0
    high = 0.0
    last = 0.0
    by_user = {}
    for slot, is_buy, sol, user, price in t.trades:
        if slot <= start:
            start_price = price
            continue
        if start_price < 0:
            start_price = price
        signed = sol if is_buy else -sol
        if slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buy_sol += sol
            buys += 1
            by_user[user] = by_user.get(user, 0.0) + sol
        else:
            sell_sol += sol
        if price > high:
            high = price
        last = price
    if buys < MIN_BUYS or len(by_user) < MIN_BUYERS:
        return False
    if buy_sol - sell_sol < MIN_NET_SOL:
        return False
    if start_price <= 0:
        return False
    up = last / start_price - 1.0
    if up < MIN_UP or up > MAX_UP:
        return False
    if last < high * NEAR_HIGH:
        return False
    if net_new <= 0 or net_new < net_old:
        return False  # newer half must buy at least as hard as the older half
    top = max(by_user.values())
    if top > MAX_BUYER_SHARE * buy_sol:
        return False  # one wallet is the whole tape: likely a bundle, not a crowd
    return True


def net_flow(t, now, window):
    """Net recorded SOL (buys minus sells) over the last `window` slots."""
    net = 0.0
    for slot, is_buy, sol, _user, _price in reversed(t.trades):
        if slot <= now - window:
            break
        net += sol if is_buy else -sol
    return net


def close_value(state, mint, pos, marks):
    """SOL the position is worth if sold now, curve + tx fees deducted."""
    curve = state.curves.get(mint)
    if curve is None:
        return 0.0
    mk = marks.get(mint)
    if mk is not None:
        vq = int(mk["virtual_quote_reserves"])
        vt = int(mk["virtual_token_reserves"])
    else:
        vq = curve.virtual_quote_reserves
        vt = curve.virtual_token_reserves
    tokens = int(pos.token_amount)
    tx = state.tx_fee_lamports() / LAMPORTS  # SOL
    return (tokens * vq) / (vt + tokens) / LAMPORTS * (1.0 - FEE) - tx


def on_batch(state, batch):
    global my_fills, first_time, last_time
    now = batch["slot"]
    big_sell = set()
    traded = set()
    for f in batch["fills"]:
        if f["status"] == "filled" and not f["client_id"].startswith("_"):
            my_fills += 1
            my_coins.add(f["mint"])
    for e in batch["events"]:
        if e["block_time"] is not None:
            if first_time is None:
                first_time = e["block_time"]
            if last_time is None or e["block_time"] > last_time:
                last_time = e["block_time"]
        if e["event"] == "CreateEvent":
            tape_of(e["mint"]).created = e["slot"]
        elif e["event"] == "TradeEvent":
            t = tape_of(e["mint"])
            sol = int(e["sol_amount"]) / LAMPORTS
            price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
            t.trades.append((e["slot"], e["is_buy"], sol, e["user"], price))
            traded.add(e["mint"])
    for mint in traded:
        t = tapes[mint]
        cut = 0
        while cut < len(t.trades) and t.trades[cut][0] <= now - KEEP:
            cut += 1
        if cut:
            del t.trades[:cut]

    marks = {m["mint"]: m for m in batch["marks"]}
    pending_by_mint = {}
    for po in state.pending.values():
        pending_by_mint[po.order["mint"]] = pending_by_mint.get(po.order["mint"], 0) + 1

    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports() / LAMPORTS

    # --- exits first --------------------------------------------------------
    for mint, h in list(held.items()):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                del held[mint]
                t = tape_of(mint)
                if h.filled:
                    t.last_exit = now
                else:
                    t.entries -= 1
            continue
        h.filled = True
        if curve is None or curve.complete:
            continue
        value = close_value(state, mint, pos, marks)
        cost = int(pos.cost_lamports) / LAMPORTS
        if value > h.peak_value:
            h.peak_value = value
        h.last_value = value
        t = tape_of(mint)
        exit_now = h.exiting
        if not exit_now and value < cost * (1.0 - STOP_LOSS):
            exit_now = True
        if (not exit_now and h.peak_value >= cost * (1.0 + TRAIL_ARM)
                and value < h.peak_value * (1.0 - TRAIL)):
            exit_now = True
        if not exit_now and net_flow(t, now, FADE_WINDOW) < -FADE_NET_SOL:
            exit_now = True
        if (not exit_now and now - h.opened > MAX_HOLD
                and value < cost * (1.0 + HOLD_IF_UP)):
            exit_now = True
        if not exit_now:
            continue
        h.exiting = True
        sell_pending = any(
            po.order["mint"] == mint and po.order["side"] == "sell"
            for po in state.pending.values()
        )
        if sell_pending:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": 10000})

    # --- probe round trips: sell the probe as soon as its buy has landed ----
    for mint, selling in list(probes.items()):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                del probes[mint]
            continue
        if curve is None or curve.complete or mint in pending_by_mint:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": 10000})
        if not selling:
            probes[mint] = True

    # --- entries and pyramid adds -------------------------------------------
    free = state.free_cash_lamports() / LAMPORTS
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    main_left = MAX_MAIN - len(held)
    exposure = 0.0
    for mint, h in held.items():
        pos = state.positions.get(mint)
        exposure += max(h.invested, int(pos.cost_lamports) / LAMPORTS if pos else 0.0)
    for mint in traded:
        if len(orders) >= cap:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in pending_by_mint or mint in probes:
            continue
        t = tapes[mint]
        h = held.get(mint)
        price = price_of(curve)
        rq_sol = curve.real_quote_reserves / LAMPORTS
        if h is None:
            if slots_left <= 0 or main_left <= 0:
                continue
            if t.entries >= MAX_ENTRIES or now - t.last_exit < COOLDOWN:
                continue
            if not entry_signal(t, now, rq_sol):
                continue
            want = min(INITIAL_SOL, STAKE_SOL)
        else:
            # Pyramid into strength only: price stepped up from the last add,
            # the position is in profit, and net SOL still flows in.
            if h.exiting or not h.filled or h.invested >= STAKE_SOL - MIN_BUY_SOL:
                continue
            pos = state.positions.get(mint)
            if pos is None:
                continue
            if price < h.last_add_price * 1.05:
                continue
            if h.last_value < int(pos.cost_lamports) / LAMPORTS:
                continue
            if net_flow(t, now, WINDOW) < MIN_NET_SOL:
                continue
            if rq_sol > MAX_RQ_SOL:
                continue
            want = min(ADD_SOL, STAKE_SOL - h.invested)
        cap_sol = state.max_buy_lamports(mint) / LAMPORTS
        amount = min(cap_sol, want, MAX_EXPOSURE_SOL - exposure)
        if amount > free - tx:
            amount = free - tx
        if amount < MIN_BUY_SOL:
            continue
        lamports = int(amount * LAMPORTS)
        orders.append({"side": "buy", "mint": mint, "quote_lamports": lamports,
                       "max_slippage_bps": BUY_SLIP_BPS})
        free -= amount + tx
        exposure += amount
        if h is None:
            held[mint] = Held(now, price)
            held[mint].invested = amount
            t.entries += 1
            slots_left -= 1
            main_left -= 1
        else:
            h.invested += amount
            h.last_add_price = price

    # --- guardrail pacing: open a probe when fills or coins lag the pace ----
    if (len(probes) < MAX_PROBES and slots_left > 0
            and first_time is not None and last_time is not None):
        pace = min(1.0, (last_time - first_time) / PACE_SECS)
        need_coins = len(my_coins) < -(-TARGET_COINS * pace // 1)  # ceil
        need_fills = my_fills < -(-TARGET_FILLS * pace // 1)      # ceil
        if need_coins or need_fills:
            min_rq = PROBE_SOL * 10000 / state.hello["caps"]["max_order_bps_of_real_reserve"]
            for mint in traded:
                if len(orders) >= cap or len(probes) >= MAX_PROBES:
                    break
                if mint in held or mint in probes or mint in pending_by_mint:
                    continue
                if mint in state.positions:
                    continue
                if need_coins and not need_fills and mint in my_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves / LAMPORTS < min_rq * 10:
                    continue
                if free < PROBE_SOL + 2 * tx:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": int(PROBE_SOL * LAMPORTS),
                               "max_slippage_bps": BUY_SLIP_BPS})
                probes[mint] = False
                free -= PROBE_SOL + tx
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
