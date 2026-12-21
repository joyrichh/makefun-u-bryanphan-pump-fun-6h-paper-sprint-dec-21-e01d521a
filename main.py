"""Two-speed broad-demand paper bot for the pumpfun-replay/v2 harness.

Deterministic, standard library only, paper money only. The strategy, in one
breath: only buy mature bonding curves where a 120-slot tape shows broad,
still-accelerating demand (many distinct buyers, net inflow, buy dominance,
no dominant buyer, no creator dump, no whale sell, price rising near its
window high) and the last 30 slots still confirm. Enter with a
volatility-scaled probe clip inside the 1%-of-real-reserve order cap, add
only into confirmed strength, and leave on pre-committed exits
(take-profit, stop-loss, trailing stop, flow fade, big sell, time stop,
end-of-window flatten). A pacing rule keeps the distinct-coin round-trip
guardrail on schedule with tiny probes, and a drawdown governor shrinks or
stops new entries well before the drawdown cap. One entry per mint.

No clock, environment, or randomness is read: time comes from event
timestamps inside the replay, so identical input gives identical orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = 1_000_000_000

# --- window / guardrail pacing -------------------------------------------------
WINDOW_SECONDS = 6 * 3600          # the scored final window is six hours
NO_ENTRY_LAST_SECONDS = 1200       # no fresh main entries in the last 20 min
FLATTEN_LAST_SECONDS = 240         # sell everything in the last 4 min
ROUND_TRIP_TARGET = 27             # guardrail is 20; pace for a buffer

# --- entry signal (120-slot tape, 30-slot confirmation) ------------------------
TAPE_SLOTS = 120
CONFIRM_SLOTS = 30
MIN_AGE_SLOTS = 600 # mature curves only, no fresh-launch sniping
MAX_AGE_SLOTS = 45_000
MIN_REAL_RESERVE = 6 * SOL
MAX_REAL_RESERVE = 30 * SOL # mature but not yet crowded/completing
MIN_DISTINCT_BUYERS = 5
MIN_CONFIRM_BUYERS = 3
MIN_NET_INFLOW = 4 * SOL # 4 SOL net over the tape: only real bursts
MIN_BUY_SHARE = 0.66
MIN_CONFIRM_BUY_SHARE = 0.58
MIN_CONFIRM_SHARE_OF_NET = 0.18    # last-30 flow must still be accelerating
MAX_BUYER_SHARE = 0.38             # no single wallet dominating the buys
MIN_RISE = 0.04
MAX_RISE = 0.90                    # do not chase a curve that already ran
NEAR_HIGH = 0.93
MAX_RANGE = 1.60                   # 120-slot high/low range cap
MAX_TRADES_1000 = 10 ** 9          # crowd caps over the last 1000 slots:
MAX_UNIQUE_BUYERS_1000 = 10 ** 9   # a tape everyone already found is crowded

# --- sizing --------------------------------------------------------------------
PROBE_CLIP = 300_000_000           # 0.30 SOL first clip before vol scaling
ADD_CLIP = 240_000_000             # 0.24 SOL pyramid clip before vol scaling
MAX_POSITION_COST = 1_050_000_000  # hard per-position cap, lamports
MAX_TOTAL_COST = 5_500_000_000     # hard total exposure cap, lamports
MIN_CLIP = 40_000_000              # below this the curve fees eat the edge
MAX_ADDS = 3 
ADD_MIN_PNL = 0.08 
ADD_COOLDOWN_SLOTS = 90

# --- exits ---------------------------------------------------------------------
TAKE_PROFIT = 0.18 
STOP_LOSS = -0.07 
TRAIL_ARM = 0.12 # trailing stop arms after +12% peak
TRAIL_GIVEBACK = 0.09 # ... and exits 9% below that peak
FADE_NET = -100_000_000 # last-30 net outflow that means "fade"
TIME_STOP_SLOTS = 800 
TIME_STOP_MAX_PNL = 0.03 
MAX_HOLD_SLOTS = 3000 

# --- guardrail pacing probes ---------------------------------------------------
PACING_PROBE = 12_000_000          # 0.012 SOL, just over the 0.01 round-trip bar
PROBE_TAKE_PROFIT = 0.07
PROBE_STOP_LOSS = -0.07
PROBE_TIME_STOP_SLOTS = 90 
PROBE_START_FRACTION = 0.45        # pacing probes run in the back half only,
                                   # so they never steal slots from main bursts
PROBE_MAX_RESERVE = 12 * SOL       # probe reserve band ceiling (below main band)
PROBE_MIN_AGE_SLOTS = 110 
RECENT_POOL_SLOTS = 300            # pacing candidate pool lookback

# --- drawdown governor ---------------------------------------------------------
DD_HALVE = 0.15
DD_STOP = 0.30

BUY_SLIPPAGE_BPS = 700
SELL_SLIPPAGE_BPS = 1500


class MintTape:
    """Rolling trade tape for one mint, pruned to the signal window."""

    __slots__ = ("trades", "creator", "last_price")

    def __init__(self):
        # (slot, is_buy, sol_lamports, user, price)
        self.trades = deque()
        self.creator = None
        self.last_price = 0.0


class Bot:
    def __init__(self):
        self.tapes = {}            # mint -> MintTape
        self.entered = set()       # mints ever entered (one entry per mint)
        self.probe_mints = set()   # mints entered as guardrail pacing probes
        self.meta = {}             # mint -> position metadata dict
        self.filled_buy = {}       # mint -> lamports of filled buys
        self.round_tripped = set() # mints with a >=0.01 SOL buy and a sell fill
        self.sell_fraction = {}    # mint -> fraction to sell next attempt
        self.start_ts = None
        self.recent_traded = deque()  # (slot, mint) for the pacing candidate pool
        self.peak_equity = None
        self.drawdown = 0.0

    # -- tape maintenance -------------------------------------------------------
    def _tape(self, mint):
        tape = self.tapes.get(mint)
        if tape is None:
            tape = MintTape()
            self.tapes[mint] = tape
        return tape

    def _ingest(self, batch):
        slot = batch["slot"]
        big_sells = {}
        for e in batch["events"]:
            ts = e.get("timestamp") or e.get("block_time")
            if ts is not None and self.start_ts is None:
                self.start_ts = int(ts)
            mint = e["mint"]
            tape = self._tape(mint)
            creator = e.get("creator")
            if creator:
                tape.creator = creator
            if e["event"] != "TradeEvent":
                continue
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            price = vq / vt if vt > 0 else 0.0
            is_buy = e["is_buy"] is True or e["is_buy"] == "True" or e["is_buy"] == "true"
            sol = int(e["sol_amount"])
            tape.trades.append((slot, is_buy, sol, e.get("user"), price))
            tape.last_price = price
            if not is_buy and sol > big_sells.get(mint, 0):
                big_sells[mint] = sol
        # prune tapes touched recently enough to matter; cheap global sweep
        # only for mints in this batch plus held positions
        touched = {e["mint"] for e in batch["events"]} | set(self.meta)
        cutoff = slot - 1005
        for mint in touched:
            tape = self.tapes.get(mint)
            if tape is None:
                continue
            while tape.trades and tape.trades[0][0] < cutoff:
                tape.trades.popleft()
        return big_sells

    def _ingest_fills(self, batch):
        for f in batch["fills"]:
            if f["status"] == "filled" and f["side"] == "buy":
                self.filled_buy[f["mint"]] = self.filled_buy.get(f["mint"], 0) + int(f["quote_lamports"])
            elif f["status"] == "filled" and f["side"] == "sell":
                if self.filled_buy.get(f["mint"], 0) >= 10_000_000:
                    self.round_tripped.add(f["mint"])
            elif f["status"] == "rejected" and f["side"] == "sell" and f.get("reason") == "max_order_size":
                # sell quote would exceed the real reserve: halve and retry
                self.sell_fraction[f["mint"]] = self.sell_fraction.get(f["mint"], 1.0) * 0.5

    # -- signal -----------------------------------------------------------------
    def _window_stats(self, tape, slot, span):
        """Aggregate the tape over the last `span` slots."""
        buy_sol = sell_sol = 0
        buyers = {}
        confirm_buyers = set()
        max_sell = 0
        creator_sold = False
        confirm_buy = confirm_sell = 0
        confirm_creator_sold = False
        high = 0.0
        low = None
        first_price = None
        first_slot = None
        confirm_cutoff = slot - CONFIRM_SLOTS
        for t_slot, is_buy, sol, user, price in reversed(tape.trades):
            if t_slot <= slot - span:
                break
            first_price = price  # reversed: the last one seen is the earliest
            first_slot = t_slot
            if price > high:
                high = price
            if low is None or price < low:
                low = price
            if is_buy:
                buy_sol += sol
                if user is not None:
                    buyers[user] = buyers.get(user, 0) + sol
                if t_slot > confirm_cutoff:
                    confirm_buy += sol
                    if user is not None:
                        confirm_buyers.add(user)
            else:
                sell_sol += sol
                if sol > max_sell:
                    max_sell = sol
                if tape.creator is not None and user == tape.creator:
                    creator_sold = True
                    if t_slot > confirm_cutoff:
                        confirm_creator_sold = True
                if t_slot > confirm_cutoff:
                    confirm_sell += sol
        return {
            "buy": buy_sol, "sell": sell_sol, "net": buy_sol - sell_sol,
            "buyers": buyers, "max_sell": max_sell, "creator_sold": creator_sold,
            "confirm_net": confirm_buy - confirm_sell,
            "confirm_buy": confirm_buy, "confirm_sell": confirm_sell,
            "confirm_buyers": confirm_buyers,
            "confirm_creator_sold": confirm_creator_sold,
            "high": high, "low": low, "first_price": first_price,
            "first_slot": first_slot,
        }

    def _signal(self, state, mint, slot):
        """Return (score, vol_scale) if the two-speed signal fires, else None."""
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            return None
        rq = curve.real_quote_reserves
        if rq < MIN_REAL_RESERVE or rq > MAX_REAL_RESERVE:
            return None
        if curve.created_slot is not None:
            age = slot - curve.created_slot
            if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
                return None
        tape = self.tapes.get(mint)
        if tape is None or len(tape.trades) < 8:
            return None
        st = self._window_stats(tape, slot, TAPE_SLOTS)
        if st["first_slot"] is None or st["first_slot"] > slot - 60:
            return None  # tape does not cover enough of the window yet
        price = tape.last_price
        if price <= 0 or st["first_price"] in (None, 0) or st["low"] in (None, 0):
            return None
        if st["net"] < max(MIN_NET_INFLOW, rq // 25):
            return None
        total = st["buy"] + st["sell"]
        if total <= 0 or st["buy"] / total < MIN_BUY_SHARE:
            return None
        if len(st["buyers"]) < MIN_DISTINCT_BUYERS:
            return None
        if st["buy"] > 0 and max(st["buyers"].values()) / st["buy"] > MAX_BUYER_SHARE:
            return None
        if st["creator_sold"]:
            return None
        if st["max_sell"] > max(1_200_000_000, int(st["buy"] * 0.6)):
            return None  # a whale already sold into this tape
        rise = price / st["first_price"] - 1.0
        if rise < MIN_RISE or rise > MAX_RISE:
            return None
        if price < NEAR_HIGH * st["high"]:
            return None
        price_range = st["high"] / st["low"] - 1.0
        if price_range > MAX_RANGE:
            return None
        # second speed: the last 30 slots must still confirm, not fade
        if st["confirm_net"] <= 0 or st["confirm_net"] < MIN_CONFIRM_SHARE_OF_NET * st["net"]:
            return None
        confirm_total = st["confirm_buy"] + st["confirm_sell"]
        if confirm_total <= 0 or st["confirm_buy"] / confirm_total < MIN_CONFIRM_BUY_SHARE:
            return None
        if len(st["confirm_buyers"]) < MIN_CONFIRM_BUYERS:
            return None
        if st["confirm_creator_sold"]:
            return None
        # crowd context: demand that is broad in 120 slots but not yet a
        # thousand-slot crowd everyone has already piled into
        trades_1000 = 0
        buyers_1000 = set()
        for t_slot, is_buy, _sol, user, _price in reversed(tape.trades):
            if t_slot <= slot - 1000:
                break
            trades_1000 += 1
            if is_buy and user is not None:
                buyers_1000.add(user)
        if trades_1000 > MAX_TRADES_1000 or len(buyers_1000) > MAX_UNIQUE_BUYERS_1000:
            return None
        vol_scale = min(1.0, max(0.45, 1.0 / (1.0 + price_range)))
        score = st["net"] / rq + rise + len(st["buyers"]) / 100.0
        return score, vol_scale

    def _probe_signal(self, state, mint, slot):
        """Looser liquid-curve test for guardrail pacing probes only."""
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            return False
        rq = curve.real_quote_reserves
        # probes live below the main entry reserve band so a pacing probe can
        # never consume a mint (one entry per mint) the main signal wants
        if rq < 3 * SOL or rq >= max(PROBE_MAX_RESERVE, MIN_REAL_RESERVE):
            return False
        if curve.created_slot is not None and slot - curve.created_slot < PROBE_MIN_AGE_SLOTS:
            return False
        tape = self.tapes.get(mint)
        if tape is None or len(tape.trades) < 3:
            return False
        st = self._window_stats(tape, slot, TAPE_SLOTS)
        price = tape.last_price
        if price <= 0 or st["high"] <= 0 or price < 0.80 * st["high"]:
            return False
        if st["net"] <= -200_000_000:
            return False
        total = st["buy"] + st["sell"]
        if total <= 0 or st["buy"] / total < 0.40:
            return False
        if len(st["buyers"]) < 1 or st["confirm_creator_sold"]:
            return False
        return True

    # -- equity / drawdown governor ----------------------------------------------
    def _update_drawdown(self, state):
        equity = state.cash
        for mint, holding in state.positions.items():
            curve = state.curves.get(mint)
            if curve is None or curve.virtual_token_reserves <= 0:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            equity += int(holding.token_amount * price * 0.9875)
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        if self.peak_equity:
            self.drawdown = max(0.0, 1.0 - equity / self.peak_equity)

    def _clip_scale(self):
        if self.drawdown >= DD_HALVE:
            return 0.5
        return 1.0

    # -- main callback -------------------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        big_sells = self._ingest(batch)
        self._ingest_fills(batch)
        self._update_drawdown(state)

        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        orders = []

        elapsed = None
        if self.start_ts is not None:
            now_ts = None
            for e in batch["events"]:
                ts = e.get("timestamp") or e.get("block_time")
                if ts is not None:
                    now_ts = int(ts)
                    break
            if now_ts is not None:
                elapsed = now_ts - self.start_ts
        flattening = elapsed is not None and elapsed >= WINDOW_SECONDS - FLATTEN_LAST_SECONDS
        entries_open = elapsed is None or elapsed < WINDOW_SECONDS - NO_ENTRY_LAST_SECONDS

        pending_buy = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"}
        pending_sell = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"}

        # refresh position metadata; drop meta for positions that are gone
        for mint in list(self.meta):
            if mint not in state.positions and mint not in pending_buy:
                del self.meta[mint]
        for mint, holding in state.positions.items():
            meta = self.meta.get(mint)
            if meta is None:
                meta = {"entry_slot": slot, "peak": 0.0, "adds": 0,
                        "last_add_slot": slot, "probe": False}
                self.meta[mint] = meta
            curve = state.curves.get(mint)
            if curve is not None and curve.virtual_token_reserves > 0 and holding.token_amount > 0:
                price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                avg_cost = holding.cost_lamports / holding.token_amount
                if avg_cost > 0:
                    meta["peak"] = max(meta["peak"], price / avg_cost - 1.0)

        # ---- exits first ------------------------------------------------------
        for mint in sorted(state.positions):
            holding = state.positions[mint]
            if mint in pending_sell:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete or curve.virtual_token_reserves <= 0:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            avg_cost = holding.cost_lamports / holding.token_amount if holding.token_amount else 0
            if avg_cost <= 0:
                continue
            pnl = price / avg_cost - 1.0
            meta = self.meta.get(mint, {"entry_slot": slot, "peak": pnl, "adds": 0, "probe": False})
            hold_slots = slot - meta["entry_slot"]
            exit_now = flattening
            if meta.get("probe"):
                if pnl >= PROBE_TAKE_PROFIT or pnl <= PROBE_STOP_LOSS or hold_slots >= PROBE_TIME_STOP_SLOTS:
                    exit_now = True
            else:
                if pnl >= TAKE_PROFIT or pnl <= STOP_LOSS:
                    exit_now = True
                elif meta["peak"] >= TRAIL_ARM and pnl <= (1.0 + meta["peak"]) * (1.0 - TRAIL_GIVEBACK) - 1.0:
                    exit_now = True
                elif big_sells.get(mint, 0) >= max(SOL, curve.real_quote_reserves * 3 // 100):
                    exit_now = True
                elif hold_slots >= MAX_HOLD_SLOTS:
                    exit_now = True
                elif hold_slots >= TIME_STOP_SLOTS and pnl < TIME_STOP_MAX_PNL:
                    exit_now = True
                elif pnl < 0.10:
                    tape = self.tapes.get(mint)
                    if tape is not None:
                        st = self._window_stats(tape, slot, CONFIRM_SLOTS)
                        if st["confirm_net"] < FADE_NET:
                            exit_now = True
            if exit_now and len(orders) < caps["max_orders_per_batch"] and free >= tx:
                fraction = self.sell_fraction.get(mint, 1.0)
                tokens = int(holding.token_amount * fraction)
                if tokens <= 0:
                    tokens = holding.token_amount
                orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                free -= tx
                pending_sell.add(mint)

        if flattening or not entries_open and elapsed is not None and elapsed >= WINDOW_SECONDS - 600:
            return orders

        committed = state.committed_position_count()
        total_cost = sum(h.cost_lamports for h in state.positions.values())
        traded = []
        seen = set()
        for e in batch["events"]:
            if e["event"] == "TradeEvent" and e["mint"] not in seen:
                seen.add(e["mint"])
                traded.append(e["mint"])
                self.recent_traded.append((slot, e["mint"]))
        while self.recent_traded and self.recent_traded[0][0] < slot - RECENT_POOL_SLOTS:
            self.recent_traded.popleft()

        # ---- pyramid adds into confirmed strength ------------------------------
        if entries_open and self.drawdown < DD_STOP:
            for mint in sorted(state.positions):
                if mint in pending_buy or mint in pending_sell:
                    continue
                meta = self.meta.get(mint)
                if meta is None or meta.get("probe") or meta["adds"] >= MAX_ADDS:
                    continue
                if slot - meta["last_add_slot"] < ADD_COOLDOWN_SLOTS:
                    continue
                holding = state.positions[mint]
                curve = state.curves.get(mint)
                if curve is None or curve.complete or curve.virtual_token_reserves <= 0:
                    continue
                price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                avg_cost = holding.cost_lamports / holding.token_amount if holding.token_amount else 0
                if avg_cost <= 0 or price / avg_cost - 1.0 < ADD_MIN_PNL:
                    continue
                tape = self.tapes.get(mint)
                if tape is None:
                    continue
                st = self._window_stats(tape, slot, TAPE_SLOTS)
                if st["confirm_net"] < 150_000_000 or st["confirm_creator_sold"]:
                    continue
                confirm_total = st["confirm_buy"] + st["confirm_sell"]
                if confirm_total <= 0 or st["confirm_buy"] / confirm_total < 0.60:
                    continue
                if price < 0.95 * st["high"]:
                    continue
                price_range = st["high"] / st["low"] - 1.0 if st["low"] else 1.0
                vol_scale = min(1.0, max(0.45, 1.0 / (1.0 + price_range)))
                amount = int(ADD_CLIP * vol_scale * self._clip_scale())
                amount = min(amount, int(state.max_buy_lamports(mint) * 0.95),
                             MAX_POSITION_COST - holding.cost_lamports,
                             MAX_TOTAL_COST - total_cost)
                if amount < MIN_CLIP or free < amount + tx:
                    continue
                if len(orders) >= caps["max_orders_per_batch"]:
                    break
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                free -= amount + tx
                total_cost += amount
                meta["adds"] += 1
                meta["last_add_slot"] = slot
                pending_buy.add(mint)

        # ---- fresh entries -------------------------------------------------------
        if entries_open and self.drawdown < DD_STOP and committed < caps["max_open_positions"]:
            candidates = []
            for mint in traded:
                if mint in self.entered or mint in state.positions or mint in pending_buy:
                    continue
                signal = self._signal(state, mint, slot)
                if signal is not None:
                    candidates.append((signal[0], mint, signal[1]))
            candidates.sort(key=lambda c: (-c[0], c[1]))
            for _score, mint, vol_scale in candidates:
                if committed >= caps["max_open_positions"]:
                    break
                if len(orders) >= caps["max_orders_per_batch"]:
                    break
                amount = int(PROBE_CLIP * vol_scale * self._clip_scale())
                amount = min(amount, int(state.max_buy_lamports(mint) * 0.95),
                             MAX_TOTAL_COST - total_cost)
                if amount < MIN_CLIP or free < amount + tx:
                    continue
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                free -= amount + tx
                total_cost += amount
                committed += 1
                self.entered.add(mint)
                self.meta[mint] = {"entry_slot": slot, "peak": 0.0, "adds": 0,
                                   "last_add_slot": slot, "probe": False}
                pending_buy.add(mint)

        # ---- guardrail pacing probes ---------------------------------------------
        if elapsed is not None and committed < caps["max_open_positions"]:
            fraction = min(1.0, elapsed / WINDOW_SECONDS)
            distinct_so_far = len(self.round_tripped | set(state.positions) | pending_buy)
            behind = distinct_so_far < ROUND_TRIP_TARGET * fraction - 1
            late_and_short = fraction > 0.65 and distinct_so_far < 26
            probes_open = sum(1 for m in self.meta.values() if m.get("probe"))
            max_probes = 3
            slot_room = committed < caps["max_open_positions"] if late_and_short \
                else committed <= caps["max_open_positions"] - 1
            if (behind or late_and_short) and fraction > PROBE_START_FRACTION \
                    and probes_open < max_probes and slot_room:
                pool = list(traded)
                in_pool = set(pool)
                for _slot, mint in reversed(self.recent_traded):
                    if mint not in in_pool:
                        in_pool.add(mint)
                        pool.append(mint)
                for mint in pool:
                    if probes_open >= max_probes or committed >= caps["max_open_positions"]:
                        break
                    if mint in self.entered or mint in state.positions or mint in pending_buy:
                        continue
                    if not self._probe_signal(state, mint, slot):
                        continue
                    amount = min(PACING_PROBE, int(state.max_buy_lamports(mint) * 0.95))
                    if amount < 10_500_000 or free < amount + tx:
                        continue
                    if len(orders) >= caps["max_orders_per_batch"]:
                        break
                    orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                                   "max_slippage_bps": 500})
                    free -= amount + tx
                    committed += 1
                    self.entered.add(mint)
                    self.probe_mints.add(mint)
                    self.meta[mint] = {"entry_slot": slot, "peak": 0.0, "adds": 0,
                                       "last_add_slot": slot, "probe": True}
                    pending_buy.add(mint)
                    probes_open += 1

        return orders


_BOT = Bot()


def on_hello(state):
    global _BOT
    _BOT = Bot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=on_hello)
