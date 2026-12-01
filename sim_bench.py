import json, gzip, math, os, sys
from copy import deepcopy

KIT = "kit/stocks-race-24h-20261201-0400-kit"
SYMS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]
BPS = 10_000
QUOTE_SCALE = 6
PRICE_SCALE = 7
QTY_SCALE = 8
SCALE_NUM = 10 ** (QTY_SCALE + PRICE_SCALE)
SCALE_DEN = 10 ** QUOTE_SCALE

def load_dev_bars():
    bars = {}
    for s in SYMS:
        with gzip.open(f"{KIT}/dataset/bars/{s}.ndjson.gz", "rt") as fh:
            bars[s] = [json.loads(line) for line in fh if line.strip()]
    return bars

class ExactBarsSim:
    """Exact BigInt/integer replica of harness_src/sim/bars/engine.ts."""
    def __init__(self, bars_by_sym, fee_bps=10, slippage_bps=5, max_weight_bps=5000,
                 max_open_positions=10, max_orders_per_bar=16, min_notional=1_000_000,
                 start_cash=1_000_000_000):
        self.bars_by_sym = bars_by_sym
        self.fee_bps = fee_bps
        self.slippage_bps = slippage_bps
        self.max_weight_bps = max_weight_bps
        self.max_open_positions = max_open_positions
        self.max_orders_per_bar = max_orders_per_bar
        self.min_notional = min_notional
        self.start_cash = start_cash
        # Collect sorted unique timestamps
        ts_set = set()
        self.by_t = {}
        for s, rows in bars_by_sym.items():
            for r in rows:
                t = r["t"]
                ts_set.add(t)
                self.by_t.setdefault(t, {})[s] = r
        self.times = sorted(ts_set)
        self.hello = {
            "protocol": "agent-fun/bars-replay/v1",
            "seed": "42",
            "warmup_bars": 0,
            "capital": {"quote_units": str(start_cash)},
            "caps": {
                "max_open_positions": max_open_positions,
                "max_orders_per_bar": max_orders_per_bar,
                "max_weight_bps": max_weight_bps,
            },
            "fees": {
                "fee_bps": fee_bps,
                "slippage_bps": slippage_bps,
                "min_notional_quote_units": str(min_notional),
            },
            "symbols": [
                {"symbol": s, "price_scale": PRICE_SCALE, "qty_scale": QTY_SCALE}
                for s in SYMS
            ],
        }

    def run(self, bot_fn):
        cash = self.start_cash
        positions = {}  # sym -> [qty, cost]
        latest = {}     # sym -> bar dict
        pending_orders = []
        filled_trades = 0
        total_fees = 0
        rejected_count = 0
        peak_eq = self.start_cash
        max_dd = 0.0
        eq_curve = [self.start_cash]
        returns = []

        def mark_equity():
            eq = cash
            for s, (q, _) in positions.items():
                if q > 0 and s in latest:
                    c = int(latest[s]["c"])
                    eq += (q * c * SCALE_DEN) // SCALE_NUM
            return eq

        def fill_buy(sym, notional, max_slip_bps, open_p, depth_d, prev_close, pool_state):
            # pool_state: [cur_d_quote, cur_d_base_val] -> constant product in quote terms
            # On fresh pool of depth D: M_buy(spend) = (D + spend) / D; after fill D_q' = D_q + spend, D_b' = D_q*D_b / D_q'
            # Using exact constant product: effective price factor when buying spend into pool (Dq, Db):
            # Initial Dq = Db = D. After buying spend, pool gets spend quote, gives out_val = Db * spend / (Dq + spend)
            # So effective price factor M = spend / out_val = (Dq + spend) / Db!
            spend = (notional * (BPS - self.fee_bps)) // BPS
            fee = notional - spend
            if spend <= 0:
                return None, "zero_amount"
            dq, db = pool_state
            # price = open * (BPS + slip) * (dq + spend) // (BPS * db)
            price = (open_p * (BPS + self.slippage_bps) * (dq + spend)) // (BPS * db)
            # Check max_slippage vs prev_close
            if price * BPS > prev_close * (BPS + max_slip_bps):
                return None, "max_slippage"
            qty = (spend * SCALE_NUM) // (price * SCALE_DEN)
            if qty <= 0:
                return None, "zero_amount"
            # Update pool state
            new_dq = dq + spend
            new_db = (dq * db) // new_dq
            pool_state[0], pool_state[1] = new_dq, max(1, new_db)
            return (qty, price, notional, fee), "filled"

        def fill_sell(sym, qty, max_slip_bps, open_p, depth_d, prev_close, pool_state, check_slip=True):
            dq, db = pool_state
            val = (qty * open_p * SCALE_DEN) // SCALE_NUM
            # Selling val into constant product (dq, db):
            # quote out = dq * val / (db + val) -> factor M = val / quote_out = (db + val) / dq
            # price = max(1, open * (BPS - slip) * dq // (BPS * (db + val)))
            denom = BPS * (db + val)
            price = max(1, (open_p * (BPS - self.slippage_bps) * dq) // denom)
            if check_slip and price * BPS < prev_close * (BPS - max_slip_bps):
                return None, "max_slippage"
            gross = (qty * price * SCALE_DEN) // SCALE_NUM
            proceeds = (gross * (BPS - self.fee_bps)) // BPS
            fee = gross - proceeds
            new_db = db + val
            new_dq = (dq * db) // new_db
            pool_state[0], pool_state[1] = max(1, new_dq), new_db
            return (proceeds, price, gross, fee), "filled"

        state = {
            "hello": self.hello,
            "cash": cash,
            "equity": cash,
            "positions": positions,
            "latest": latest,
            "seq": -1,
            "t": -1,
            "filled_trades": 0,
        }

        for seq, t in enumerate(self.times):
            cur_bars = self.by_t[t]
            fills_out = []
            # Resolve pending_orders at cur_bars open
            pool_states = {}
            for s, b in cur_bars.items():
                d = int(b["o_depth"][0])
                pool_states[s] = [d, d]

            for ord_i, o in enumerate(pending_orders):
                side = o["side"]
                sym = o["symbol"]
                max_slip = int(o.get("max_slippage_bps", 100))
                if sym not in cur_bars:
                    fills_out.append({"symbol": sym, "side": side, "status": "rejected", "reason": "no_bar"})
                    rejected_count += 1
                    continue
                open_p = int(cur_bars[sym]["o"])
                prev_c = int(latest[sym]["c"]) if sym in latest else open_p
                if side == "buy":
                    notional = int(o["notional_quote_units"])
                    if notional < self.min_notional:
                        fills_out.append({"symbol": sym, "side": side, "status": "rejected", "reason": "below_min_notional"})
                        rejected_count += 1
                        continue
                    if notional > cash:
                        fills_out.append({"symbol": sym, "side": side, "status": "rejected", "reason": "insufficient_cash"})
                        rejected_count += 1
                        continue
                    res, st = fill_buy(sym, notional, max_slip, open_p, int(cur_bars[sym]["o_depth"][0]), prev_c, pool_states[sym])
                    if st != "filled":
                        fills_out.append({"symbol": sym, "side": side, "status": "rejected", "reason": st})
                        rejected_count += 1
                        continue
                    qty, price, notl, fee = res
                    cash -= notl
                    q0, c0 = positions.get(sym, [0, 0])
                    positions[sym] = [q0 + qty, c0 + notl]
                    filled_trades += 1
                    total_fees += fee
                    fills_out.append({"symbol": sym, "side": side, "status": "filled", "qty": str(qty), "price": str(price), "fee_quote_units": str(fee)})
                elif side == "sell":
                    qty = int(o["qty"])
                    q0, c0 = positions.get(sym, [0, 0])
                    if qty <= 0 or qty > q0:
                        fills_out.append({"symbol": sym, "side": side, "status": "rejected", "reason": "insufficient_position"})
                        rejected_count += 1
                        continue
                    res, st = fill_sell(sym, qty, max_slip, open_p, int(cur_bars[sym]["o_depth"][0]), prev_c, pool_states[sym], check_slip=True)
                    if st != "filled":
                        fills_out.append({"symbol": sym, "side": side, "status": "rejected", "reason": st})
                        rejected_count += 1
                        continue
                    proceeds, price, gross, fee = res
                    cash += proceeds
                    rem = q0 - qty
                    if rem == 0:
                        del positions[sym]
                    else:
                        new_c = (c0 * rem) // q0
                        positions[sym] = [rem, new_c]
                    filled_trades += 1
                    total_fees += fee
                    fills_out.append({"symbol": sym, "side": side, "status": "filled", "qty": str(qty), "price": str(price), "fee_quote_units": str(fee)})

            # Update latest bars
            for s, b in cur_bars.items():
                latest[s] = b

            eq = mark_equity()
            if eq > peak_eq:
                peak_eq = eq
            dd = (peak_eq - eq) / peak_eq if peak_eq > 0 else 0.0
            if dd > max_dd:
                max_dd = dd
            prev_eq = eq_curve[-1]
            returns.append((eq - prev_eq) / prev_eq if prev_eq > 0 else 0.0)
            eq_curve.append(eq)

            state["seq"] = seq
            state["t"] = t
            state["cash"] = cash
            state["equity"] = eq
            state["positions"] = positions
            state["latest"] = latest
            state["filled_trades"] = filled_trades

            batch = {"seq": seq, "t": t, "bars": cur_bars, "fills": fills_out}
            raw_orders = bot_fn(state, batch) or []

            # Decision-time checks (max_orders_per_bar, cash budget, max_weight)
            accepted_pending = []
            cash_budget = cash
            for o in raw_orders[:self.max_orders_per_bar]:
                side = o["side"]
                sym = o["symbol"]
                if side == "buy":
                    notl = int(o["notional_quote_units"])
                    if notl < self.min_notional or notl > cash_budget:
                        rejected_count += 1
                        continue
                    # Check max_weight_bps: (held_val + notl) * BPS <= max_weight_bps * eq
                    q0 = positions.get(sym, [0, 0])[0]
                    c_p = int(latest[sym]["c"]) if sym in latest else 0
                    held_val = (q0 * c_p * SCALE_DEN) // SCALE_NUM
                    if (held_val + notl) * BPS > self.max_weight_bps * eq:
                        rejected_count += 1
                        continue
                    cash_budget -= notl
                    accepted_pending.append(o)
                elif side == "sell":
                    qty = int(o["qty"])
                    q0 = positions.get(sym, [0, 0])[0]
                    if qty <= 0 or qty > q0:
                        rejected_count += 1
                        continue
                    c_p = int(latest[sym]["c"]) if sym in latest else 0
                    sell_val = (qty * c_p * SCALE_DEN) // SCALE_NUM
                    if qty < q0 and sell_val < self.min_notional:
                        rejected_count += 1
                        continue
                    accepted_pending.append(o)
            pending_orders = accepted_pending

        # Flatten at end against last close and c_depth
        for sym in sorted(list(positions.keys())):
            qty, _ = positions[sym]
            if qty <= 0:
                continue
            b = latest[sym]
            c_p = int(b["c"])
            d = int(b["c_depth"][0])
            res, _ = fill_sell(sym, qty, 10000, c_p, d, c_p, [d, d], check_slip=False)
            proceeds, price, gross, fee = res
            cash += proceeds
            total_fees += fee
            del positions[sym]

        if cash > peak_eq:
            peak_eq = cash
        dd = (peak_eq - cash) / peak_eq if peak_eq > 0 else 0.0
        if dd > max_dd:
            max_dd = dd

        net_pnl = cash - self.start_cash
        mean_r = sum(returns) / len(returns) if returns else 0.0
        std_r = math.sqrt(sum((r - mean_r) ** 2 for r in returns) / len(returns)) if returns else 0.0
        sharpe = mean_r / std_r if std_r > 0 else 0.0
        return {
            "net_pnl": net_pnl,
            "net_pnl_usd": net_pnl / 1e6,
            "ret_pct": (net_pnl / self.start_cash) * 100,
            "max_dd_pct": max_dd * 100,
            "trades": filled_trades,
            "rejected": rejected_count,
            "fees_usd": total_fees / 1e6,
            "sharpe": sharpe,
        }

def make_regimes(dev_bars):
    regimes = {}
    regimes["R0_Dev"] = dev_bars

    # R1: Time-reversed dev (exact mirror bear)
    r1 = {}
    for s, rows in dev_bars.items():
        rev = []
        n = len(rows)
        for i in range(n):
            src = rows[n - 1 - i]
            # Swap o and c!
            nb = dict(src)
            nb["t"] = rows[i]["t"]
            nb["o"], nb["c"] = src["c"], src["o"]
            nb["o_depth"], nb["c_depth"] = src["c_depth"], src["o_depth"]
            rev.append(nb)
        r1[s] = rev
    regimes["R1_ReverseBear"] = r1

    # Helper: transform log returns with scale & drift
    def transform_bars(scale=1.0, drift_24h_pct=0.0):
        out = {}
        drift_per_bar = (drift_24h_pct / 100.0) / 1440.0
        for s, rows in dev_bars.items():
            p = float(int(rows[0]["o"]))
            res = []
            prev_c_orig = float(int(rows[0]["o"]))
            for i, r in enumerate(rows):
                o0, h0, l0, c0 = int(r["o"]), int(r["h"]), int(r["l"]), int(r["c"])
                # gap from prev close to o0
                g_ret = math.log(o0 / prev_c_orig) if prev_c_orig > 0 else 0.0
                oc_ret = math.log(c0 / o0) if o0 > 0 else 0.0
                oh_ret = math.log(h0 / o0) if o0 > 0 else 0.0
                ol_ret = math.log(l0 / o0) if o0 > 0 else 0.0
                p_o = p * math.exp(scale * g_ret)
                p_c = p_o * math.exp(scale * oc_ret + drift_per_bar)
                # preserve high >= max(o,c) and low <= min(o,c)
                if scale >= 0:
                    p_h = max(p_o, p_c, p_o * math.exp(scale * oh_ret + drift_per_bar))
                    p_l = min(p_o, p_c, p_o * math.exp(scale * ol_ret + drift_per_bar))
                else:
                    p_h = max(p_o, p_c, p_o * math.exp(scale * ol_ret + drift_per_bar))
                    p_l = min(p_o, p_c, p_o * math.exp(scale * oh_ret + drift_per_bar))
                nb = dict(r)
                nb["o"] = str(max(1000, int(round(p_o))))
                nb["h"] = str(max(1000, int(round(p_h))))
                nb["l"] = str(max(1000, int(round(p_l))))
                nb["c"] = str(max(1000, int(round(p_c))))
                res.append(nb)
                p = p_c
                prev_c_orig = float(c0)
            out[s] = res
        return out

    regimes["R2_SignFlipBear"] = transform_bars(scale=-1.0, drift_24h_pct=0.0)
    regimes["R3_Crash_m4pct"] = transform_bars(scale=1.3, drift_24h_pct=-4.5)
    regimes["R4_Bull_p4pct"] = transform_bars(scale=1.2, drift_24h_pct=+3.5)
    regimes["R5_HighVolChop"] = transform_bars(scale=1.8, drift_24h_pct=-1.2)
    regimes["R6_DeadFlat"] = transform_bars(scale=0.25, drift_24h_pct=-0.3)
    return regimes

if __name__ == "__main__":
    dev = load_dev_bars()
    # Test Buy & Hold baseline
    def buy_and_hold(state, batch):
        if state["seq"] == 0:
            slice_amt = state["cash"] // 4
            return [{"side": "buy", "symbol": s, "notional_quote_units": slice_amt, "max_slippage_bps": 10000} for s in SYMS]
        return []
    sim = ExactBarsSim(dev)
    print("Buy & Hold on Dev:", sim.run(buy_and_hold))
    sim2x = ExactBarsSim(dev, fee_bps=20)
    print("Buy & Hold 2x fee:", sim2x.run(buy_and_hold))
