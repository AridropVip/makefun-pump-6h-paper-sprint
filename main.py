#!/usr/bin/env python3
"""Deterministic pump.fun paper-trading bot (agent-fun/replay/v2).

Protocol: newline-delimited JSON on stdin (hello, batch..., done); one
{"type":"reply","seq":<seq>,"orders":[...]} line per batch on stdout.

Strategy ("validated momentum, quick exits"):
- Track every mint's trade flow: unique buyers, net buy volume, price path
  (virtual quote / virtual token reserves), real quote reserves, age.
- Enter only coins that have already attracted several distinct buyers with
  clearly positive net flow and a rising-but-not-exhausted price. This skips
  the vast majority of launches that die immediately.
- Size small (a fraction of a SOL, capped by the harness order cap of 1% of
  real reserves), at most 5 open positions, so a rug costs little.
- Exit fast: take profit, hard stop, trailing stop after a good run, a time
  stop, or immediately on creator selling / heavy sell pressure.
- Keep trading fresh coins through the window so the distinct-mint
  guardrail (>=20 round trips of >=0.01 SOL) is comfortably met; relax the
  entry bar late in the window if activity is behind schedule.
No randomness, no network, standard library only.
"""
import sys
import json
import math

SOL = 1_000_000_000


class Coin:
    __slots__ = ("mint", "first_slot", "last_slot", "creator", "price",
                 "first_price", "peak_price", "buyers", "buy_vol", "sell_vol",
                 "trades", "real_sol", "recent", "creator_sold", "entered",
                 "entry_slot", "entry_price", "peak_since_entry", "closed")

    def __init__(self, mint, slot, creator=""):
        self.mint = mint
        self.first_slot = slot
        self.last_slot = slot
        self.creator = creator
        self.price = 0.0
        self.first_price = 0.0
        self.peak_price = 0.0
        self.buyers = set()
        self.buy_vol = 0.0
        self.sell_vol = 0.0
        self.trades = 0
        self.real_sol = 0.0
        self.recent = []          # (slot, signed sol) recent flow window
        self.creator_sold = False
        self.entered = 0
        self.entry_slot = -1
        self.entry_price = 0.0
        self.peak_since_entry = 0.0
        self.closed = False


def main():
    out = sys.stdout
    capital = 10 * SOL
    max_open = 5
    max_orders = 16
    max_order_bps = 100
    coins = {}
    positions = {}                # mint -> token_amount (int)
    cash = capital
    first_slot = None
    order_no = 0
    distinct_traded = set()
    pending_buy = set()
    pending_sell = set()

    def new_id(prefix):
        nonlocal order_no
        order_no += 1
        return "%s-%d" % (prefix, order_no)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mtype = msg.get("type")
        if mtype == "hello":
            capital = int(msg.get("capital", {}).get("lamports", capital))
            cash = capital
            caps = msg.get("caps", {})
            max_open = int(caps.get("max_open_positions", max_open))
            max_orders = int(caps.get("max_orders_per_batch", max_orders))
            max_order_bps = int(caps.get("max_order_bps_of_real_reserve",
                                         max_order_bps))
            continue
        if mtype == "done":
            break
        if mtype != "batch":
            continue

        seq = msg.get("seq", 0)
        slot = int(msg.get("slot", 0))
        if first_slot is None:
            first_slot = slot
        # 6 hours of Solana slots is roughly 54,000 slots.
        progress = min(1.0, max(0.0, (slot - first_slot) / 54000.0))

        account = msg.get("account", {})
        cash = int(account.get("cash_lamports", cash))
        positions = {}
        for pos in account.get("positions", []):
            amt = int(pos.get("token_amount", 0))
            if amt > 0:
                positions[pos["mint"]] = amt

        for fill in msg.get("fills", []):
            mint = fill.get("mint")
            if fill.get("status") == "filled":
                distinct_traded.add(mint)
                coin = coins.get(mint)
                if coin is not None and fill.get("side") == "buy":
                    coin.entered += 1
                    coin.entry_slot = slot
                    coin.entry_price = coin.price
                    coin.peak_since_entry = coin.price
            pending_buy.discard(mint)
            pending_sell.discard(mint)

        # ---- ingest events -------------------------------------------------
        touched = []
        for ev in msg.get("events", []):
            kind = ev.get("event")
            mint = ev.get("mint")
            if not mint:
                continue
            coin = coins.get(mint)
            if coin is None:
                coin = Coin(mint, slot, ev.get("creator", ""))
                coins[mint] = coin
            coin.last_slot = slot
            if kind == "CreateEvent":
                coin.creator = ev.get("creator", coin.creator)
                vs = float(ev.get("virtual_sol_reserves") or
                           ev.get("virtual_quote_reserves") or 0)
                vt = float(ev.get("virtual_token_reserves") or 0)
                if vs > 0 and vt > 0:
                    coin.price = vs / vt
                    if not coin.first_price:
                        coin.first_price = coin.price
                touched.append(coin)
            elif kind == "TradeEvent":
                vs = float(ev.get("virtual_sol_reserves") or
                           ev.get("virtual_quote_reserves") or 0)
                vt = float(ev.get("virtual_token_reserves") or 0)
                if vs > 0 and vt > 0:
                    coin.price = vs / vt
                    if not coin.first_price:
                        coin.first_price = coin.price
                    if coin.price > coin.peak_price:
                        coin.peak_price = coin.price
                coin.real_sol = float(ev.get("real_sol_reserves") or
                                      ev.get("real_quote_reserves") or 0) / SOL
                sol_amt = float(ev.get("sol_amount") or
                                ev.get("quote_amount") or 0) / SOL
                coin.trades += 1
                if ev.get("is_buy"):
                    coin.buy_vol += sol_amt
                    user = ev.get("user")
                    if user:
                        coin.buyers.add(user)
                    coin.recent.append((slot, sol_amt))
                else:
                    coin.sell_vol += sol_amt
                    coin.recent.append((slot, -sol_amt))
                    if coin.creator and ev.get("user") == coin.creator:
                        coin.creator_sold = True
                # keep only the last ~150 slots of flow
                while coin.recent and coin.recent[0][0] < slot - 150:
                    coin.recent.pop(0)
                touched.append(coin)
            elif kind == "CompleteEvent":
                coin.closed = True

        for mark in msg.get("marks", []):
            coin = coins.get(mark.get("mint"))
            if coin is None:
                continue
            vq = float(mark.get("virtual_quote_reserves") or 0)
            vt = float(mark.get("virtual_token_reserves") or 0)
            if vq > 0 and vt > 0:
                coin.price = vq / vt
            coin.real_sol = float(mark.get("real_quote_reserves") or 0) / SOL

        orders = []

        # ---- exits ---------------------------------------------------------
        for mint, amt in list(positions.items()):
            coin = coins.get(mint)
            if coin is None or mint in pending_sell:
                continue
            if coin.price > coin.peak_since_entry:
                coin.peak_since_entry = coin.price
            entry = coin.entry_price or coin.price
            if entry <= 0 or coin.price <= 0:
                continue
            ret = coin.price / entry - 1.0
            peak_ret = coin.peak_since_entry / entry - 1.0
            age = slot - coin.entry_slot if coin.entry_slot >= 0 else 0
            recent_net = sum(v for _, v in coin.recent)
            reason = None
            if coin.creator_sold and ret < 0.15:
                reason = "creator"
            elif ret >= 0.45:
                reason = "take-profit"
            elif ret <= -0.22:
                reason = "stop"
            elif peak_ret >= 0.25 and coin.price <= coin.peak_since_entry * 0.82:
                reason = "trailing"
            elif age > 1200:
                reason = "time"
            elif age > 250 and ret < 0.03 and recent_net < -0.5:
                reason = "flow"
            elif progress > 0.97:
                reason = "end"
            if reason and len(orders) < max_orders:
                orders.append({
                    "side": "sell",
                    "client_id": new_id("s"),
                    "mint": mint,
                    "token_amount": str(amt),
                    "max_slippage_bps": 3000,
                })
                pending_sell.add(mint)

        # ---- entries -------------------------------------------------------
        open_count = len(positions) + len(pending_buy)
        # Activity schedule: aim for >=30 distinct coins by the end.
        behind = len(distinct_traded) < 30 * progress
        min_buyers = 5 if behind else 8
        if progress > 0.85 and len(distinct_traded) < 22:
            min_buyers = 3

        candidates = []
        seen = set()
        for coin in touched:
            if coin.mint in seen:
                continue
            seen.add(coin.mint)
            if (coin.mint in positions or coin.mint in pending_buy
                    or coin.closed or coin.creator_sold):
                continue
            if coin.entered >= 2:
                continue
            age = slot - coin.first_slot
            if age < 3 or age > 6000:
                continue
            if len(coin.buyers) < min_buyers:
                continue
            if coin.price <= 0 or coin.first_price <= 0:
                continue
            multiple = coin.price / coin.first_price
            if multiple < 1.15 or multiple > 6.0:
                continue
            if coin.real_sol < 2.0 or coin.real_sol > 75.0:
                continue
            net = coin.buy_vol - coin.sell_vol
            if net < 1.0:
                continue
            recent_net = sum(v for _, v in coin.recent)
            recent_buy = sum(v for _, v in coin.recent if v > 0)
            recent_sell = -sum(v for _, v in coin.recent if v < 0)
            if recent_net <= 0 or recent_buy < 0.3:
                continue
            # A fresh sell burst inside the flow window is distribution,
            # not momentum: skip even if lifetime flow still looks fine.
            if recent_sell > 0.45 * recent_buy:
                continue
            # Sell pressure must be modest relative to buying.
            if coin.sell_vol > 0.55 * coin.buy_vol:
                continue
            # Not already collapsing from its peak.
            if coin.peak_price > 0 and coin.price < 0.75 * coin.peak_price:
                continue
            score = (math.log1p(len(coin.buyers))
                     + 0.7 * math.log1p(max(net, 0.0))
                     + 0.9 * math.log1p(max(recent_net, 0.0))
                     + 0.4 * math.log(max(multiple, 1.0)))
            if coin.mint not in distinct_traded:
                score += 0.5
            candidates.append((score, coin))

        candidates.sort(key=lambda item: (-item[0], item[1].mint))
        for score, coin in candidates:
            if open_count >= max_open or len(orders) >= max_orders:
                break
            if progress > 0.96:
                break
            # Size: 0.08-0.30 SOL by score, capped by cash and by the
            # harness cap (max_order_bps of real reserves).
            size_sol = 0.08 + 0.05 * min(score, 4.4)
            cap_sol = coin.real_sol * max_order_bps / 10000.0
            size_sol = min(size_sol, cap_sol, cash / SOL * 0.08)
            lamports = int(size_sol * SOL)
            if lamports < 20_000_000:      # >=0.02 SOL, above the 0.01 floor
                continue
            if lamports > cash:
                continue
            orders.append({
                "side": "buy",
                "client_id": new_id("b"),
                "mint": coin.mint,
                "quote_lamports": str(lamports),
                "max_slippage_bps": 2000,
            })
            pending_buy.add(coin.mint)
            cash -= lamports
            open_count += 1

        out.write(json.dumps({"type": "reply", "seq": seq,
                              "orders": orders}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
