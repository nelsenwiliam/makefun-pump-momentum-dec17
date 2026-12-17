"""Momentum paper-trading bot for the pumpfun-replay/v2 harness.

Wire shape: the harness sends one hello line, then one batch per slot; this
bot answers every batch with its orders for that slot (see vendor shim).
Strategy, in one breath: watch each new coin's bonding curve, buy only when
real reserves, trade count and recent buy pressure all say the move is
broad rather than one whale, size at the harness cap, and leave fast --
take-profit, stop-loss, a trailing stop once in profit, and a time stop,
because most pump.fun coins dump within minutes of their first spike.
Deterministic: no clock, no randomness, no environment reads.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = 1_000_000_000

# Tuned on the dev window with a local replay simulator, then checked with
# grade-local; chosen from a plateau of nearby values, not a single spike.
PARAMS = {
    "min_real_sol": 6.0,        # real quote reserves needed before entry
    "max_real_sol": 45.0,       # too close to completion: no room left
    "max_age_slots": 4000,      # only young coins
    "min_trades": 50,
    "min_buys": 35,
    "recent_n": 20,             # trades in the buy-pressure window
    "min_buy_share": 0.73,      # buy SOL / all SOL in that window
    "min_net_buy_sol": 1.0,     # net buy SOL in that window
    "min_window_gain": -0.05,    # price gain across the window
    "max_window_gain": 0.15,    # beyond this it is a vertical spike
    "max_peak_drawdown": 0.12,  # price vs its own peak at entry
    "max_whale_share": 0.26,    # biggest recent buy / recent buy SOL
    "stake_cap_sol": 0.5,      # our own ceiling; harness cap usually binds
    "cap_fraction": 0.92,       # stay under the 1%-of-real-reserve cap
    "min_stake_sol": 0.03,
    "buy_slippage_bps": 1200,
    "sell_slippage_bps": 2500,
    "take_profit": 1.2,         # sell at +20% vs fill price
    "stop_loss": 0.65,          # wide stop; the time stop does the cutting
    "trail_arm": 1.25,          # trailing stop arms at +25%
    "trail_drop": 0.88,         # ...and fires 12% under the peak
    "time_stop_slots": 220,
    "dead_slots": 600,          # no trade this long: leave
    "fade_after_slots": 200,    # momentum-fade exit only after this age
    "fade_price": 0.95,         # fade exit needs price under entry*this
    "fade_sell_share": 0.65,    # ...and sellers dominating recent flow
    "loose_after_slots": 30000,  # guardrail filler: loosen filters after
    "loose_until_entered": 22,   # this many slots until this many entered
}


class Coin:
    __slots__ = (
        "created_slot", "trades", "buys", "price", "peak_price", "real_sol",
        "last_trade_slot", "complete", "recent", "entered",
    )

    def __init__(self, slot, recent_n=20):
        self.created_slot = slot
        self.trades = 0
        self.buys = 0
        self.price = 0.0
        self.peak_price = 0.0
        self.real_sol = 0.0
        self.last_trade_slot = slot
        self.complete = False
        self.recent = deque(maxlen=recent_n)
        self.entered = False


class Strategy:
    """Stateful strategy core; on_batch(state, batch) -> list of orders."""

    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.coins = {}
        self.positions = {}   # mint -> {entry_slot, entry_price, peak_price, stake}
        self.pending_buy = {}  # mint -> decided slot
        self.pending_sell = {}  # mint -> decided slot
        self.first_slot = None
        self.entered_count = 0

    # -- event intake -----------------------------------------------------
    def _observe(self, batch):
        for e in batch["events"]:
            mint = e["mint"]
            slot = int(e["slot"])
            kind = e["event"]
            coin = self.coins.get(mint)
            if coin is None:
                coin = Coin(slot if kind == "CreateEvent" else None,
                            self.p["recent_n"])
                self.coins[mint] = coin
            if kind == "CreateEvent":
                coin.created_slot = slot
                vq = int(e["virtual_quote_reserves"])
                vt = int(e["virtual_token_reserves"])
                if vt > 0:
                    coin.price = vq / vt
                    coin.peak_price = coin.price
                coin.real_sol = 0.0  # CreateEvent carries no real quote yet
            elif kind == "TradeEvent":
                vq = int(e["virtual_quote_reserves"])
                vt = int(e["virtual_token_reserves"])
                if vt > 0:
                    coin.price = vq / vt
                    if coin.price > coin.peak_price:
                        coin.peak_price = coin.price
                coin.real_sol = int(e["real_quote_reserves"]) / SOL
                coin.trades += 1
                is_buy = bool(e["is_buy"])
                if is_buy:
                    coin.buys += 1
                coin.last_trade_slot = slot
                coin.recent.append((slot, is_buy, int(e["sol_amount"]) / SOL, coin.price))
                pos = self.positions.get(mint)
                if pos is not None and coin.price > pos["peak_price"]:
                    pos["peak_price"] = coin.price
            else:  # CompleteEvent
                coin.complete = True

    def _observe_fills(self, batch):
        for f in batch["fills"]:
            mint = f["mint"]
            if f["side"] == "buy":
                self.pending_buy.pop(mint, None)
                if f["status"] == "filled":
                    quote = int(f["quote_lamports"])
                    tokens = int(f["token_amount"])
                    price = quote / tokens if tokens > 0 else 0.0
                    coin = self.coins.get(mint)
                    self.positions[mint] = {
                        "entry_slot": int(f["slot"]),
                        "entry_price": price,
                        "peak_price": max(price, coin.price if coin else price),
                        "stake": quote,
                    }
            else:
                self.pending_sell.pop(mint, None)
                if f["status"] == "filled":
                    self.positions.pop(mint, None)

    # -- entry ------------------------------------------------------------
    def _entry_ok(self, coin, slot, loose):
        p = self.p
        if coin.complete or coin.entered or coin.created_slot is None:
            return False
        if slot - coin.created_slot > p["max_age_slots"]:
            return False
        min_real = p["min_real_sol"] * (0.45 if loose else 1.0)
        if not (min_real <= coin.real_sol <= p["max_real_sol"]):
            return False
        if coin.trades < p["min_trades"] * (0.5 if loose else 1.0):
            return False
        if coin.buys < p["min_buys"] * (0.5 if loose else 1.0):
            return False
        if coin.peak_price <= 0 or coin.price < coin.peak_price * (1.0 - p["max_peak_drawdown"]):
            return False
        recent = list(coin.recent)
        if len(recent) < p["recent_n"]:
            return False
        buy_sol = sum(r[2] for r in recent if r[1])
        sell_sol = sum(r[2] for r in recent if not r[1])
        total = buy_sol + sell_sol
        if total <= 0 or buy_sol / total < p["min_buy_share"] - (0.08 if loose else 0.0):
            return False
        if buy_sol - sell_sol < p["min_net_buy_sol"] * (0.4 if loose else 1.0):
            return False
        biggest = max((r[2] for r in recent if r[1]), default=0.0)
        whale_cap = p["max_whale_share"] + (0.15 if loose else 0.0)
        if buy_sol > 0 and biggest / buy_sol > whale_cap:
            return False
        start_price = recent[0][3]
        if start_price <= 0:
            return False
        gain = coin.price / start_price - 1.0
        gain_cap = p["max_window_gain"] + (0.07 if loose else 0.0)
        return p["min_window_gain"] <= gain <= gain_cap

    # -- exit -------------------------------------------------------------
    def _exit_reason(self, mint, pos, slot):
        p = self.p
        coin = self.coins.get(mint)
        if coin is None or pos["entry_price"] <= 0:
            return None
        price = coin.price
        if price <= 0:
            return None
        ratio = price / pos["entry_price"]
        age = slot - pos["entry_slot"]
        if ratio >= p["take_profit"]:
            return "take_profit"
        if ratio <= p["stop_loss"]:
            return "stop_loss"
        if pos["peak_price"] >= pos["entry_price"] * p["trail_arm"] \
                and price <= pos["peak_price"] * p["trail_drop"]:
            return "trailing"
        if age >= p["time_stop_slots"]:
            return "time_stop"
        if slot - coin.last_trade_slot >= p["dead_slots"]:
            return "dead"
        if age >= p["fade_after_slots"] and ratio < p["fade_price"]:
            recent = list(coin.recent)
            buy_sol = sum(r[2] for r in recent if r[1])
            sell_sol = sum(r[2] for r in recent if not r[1])
            if buy_sol + sell_sol > 0 and sell_sol / (buy_sol + sell_sol) >= p["fade_sell_share"]:
                return "fade"
        return None

    # -- main callback ------------------------------------------------------
    def on_batch(self, state, batch):
        slot = int(batch["slot"])
        if self.first_slot is None:
            self.first_slot = slot
        self._observe_fills(batch)
        self._observe(batch)
        # Drop stale pending markers (rejected fills already cleared them;
        # this only guards against a fill we somehow missed).
        for pend in (self.pending_buy, self.pending_sell):
            for mint in [m for m, s in pend.items() if slot - s > 60]:
                del pend[mint]
        # Sync with the account: a position the harness closed for us
        # (completion / flatten) disappears from state.positions.
        for mint in list(self.positions):
            if mint not in state.positions and mint not in self.pending_buy:
                del self.positions[mint]

        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]
        orders = []

        # Exits first: freeing a slot matters more than a new entry.
        for mint in sorted(self.positions):
            if len(orders) >= max_orders:
                break
            if mint in self.pending_sell or mint not in state.positions:
                continue
            coin = self.coins.get(mint)
            if coin is not None and coin.complete:
                continue
            if self._exit_reason(mint, self.positions[mint], slot):
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": state.positions[mint].token_amount,
                    "max_slippage_bps": self.p["sell_slippage_bps"],
                })
                self.pending_sell[mint] = slot

        # Entries: only mints that traded in this batch can newly qualify.
        slots_free = caps["max_open_positions"] - state.committed_position_count()
        slots_free -= sum(1 for o in orders if o["side"] == "buy")
        # Guardrail insurance: if we are far into the window with too few
        # distinct coins entered, loosen the filters so the round-trip
        # minimum is met even in a quiet final window.
        elapsed = slot - self.first_slot
        loose = elapsed > self.p["loose_after_slots"] \
            and self.entered_count < self.p["loose_until_entered"]
        if slots_free > 0 and len(orders) < max_orders:
            free_cash = state.free_cash_lamports()
            tx = state.tx_fee_lamports()
            seen = set()
            for e in batch["events"]:
                if slots_free <= 0 or len(orders) >= max_orders:
                    break
                mint = e["mint"]
                if mint in seen or e["event"] != "TradeEvent":
                    continue
                seen.add(mint)
                if mint in self.positions or mint in self.pending_buy \
                        or mint in self.pending_sell:
                    continue
                coin = self.coins.get(mint)
                if coin is None or not self._entry_ok(coin, slot, loose):
                    continue
                cap = state.max_buy_lamports(mint)
                stake = min(int(cap * self.p["cap_fraction"]),
                            int(self.p["stake_cap_sol"] * SOL))
                if stake < int(self.p["min_stake_sol"] * SOL):
                    continue
                if free_cash < stake + tx:
                    continue
                orders.append({
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": stake,
                    "max_slippage_bps": self.p["buy_slippage_bps"],
                })
                coin.entered = True
                self.entered_count += 1
                self.pending_buy[mint] = slot
                free_cash -= stake + tx
                slots_free -= 1
        return orders


_strategy = Strategy()


def on_batch(state, batch):
    return _strategy.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
