import json, subprocess, hashlib, time, math
from sim_bench import load_dev_bars, ExactBarsSim, make_regimes, SYMS, BPS, SCALE_NUM, SCALE_DEN

def make_v_shape(dev_bars, d1_pct, d2_pct):
    out = {}
    for s, rows in dev_bars.items():
        p = float(int(rows[0]["o"]))
        prev_c_orig = p
        res = []
        for i, r in enumerate(rows):
            drift = (d1_pct / 100.0 / 720.0) if i < 720 else (d2_pct / 100.0 / 720.0)
            o0, h0, l0, c0 = int(r["o"]), int(r["h"]), int(r["l"]), int(r["c"])
            g_ret = math.log(o0 / prev_c_orig) if prev_c_orig > 0 else 0.0
            oc_ret = math.log(c0 / o0) if o0 > 0 else 0.0
            oh_ret = math.log(h0 / o0) if o0 > 0 else 0.0
            ol_ret = math.log(l0 / o0) if o0 > 0 else 0.0
            p_o = p * math.exp(g_ret)
            p_c = p_o * math.exp(oc_ret + drift)
            p_h = max(p_o, p_c, p_o * math.exp(oh_ret + drift))
            p_l = min(p_o, p_c, p_o * math.exp(ol_ret + drift))
            nb = dict(r)
            nb["o"], nb["h"], nb["l"], nb["c"] = str(int(round(p_o))), str(int(round(p_h))), str(int(round(p_l))), str(int(round(p_c)))
            res.append(nb)
            p = p_c
            prev_c_orig = float(c0)
        out[s] = res
    return out

def run_wire_subprocess(bars_by_sym, fee_bps=10, warmup_bars=0):
    sim = ExactBarsSim(bars_by_sym, fee_bps=fee_bps)
    hello = dict(sim.hello)
    hello["type"] = "hello"
    hello["warmup_bars"] = warmup_bars
    env = {"PATH": "/usr/bin:/bin", "PYTHONHASHSEED": "0"}
    proc = subprocess.Popen(
        ["python3", "-P", "-s", "proto_repo/main.py"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env,
    )
    proc.stdin.write(json.dumps(hello) + "\n")
    proc.stdin.flush()

    replies_raw = []
    cash = sim.start_cash
    positions = {}
    latest = {}
    pending = []
    filled_trades = 0
    total_fees = 0
    peak_eq = cash
    max_dd = 0.0

    for seq, t in enumerate(sim.times):
        cur_bars = sim.by_t[t]
        fills_out = []
        pool_states = {s: [int(b["o_depth"][0]), int(b["o_depth"][0])] for s, b in cur_bars.items()}
        for o in pending:
            side, sym, cid = o["side"], o["symbol"], o["client_id"]
            max_slip = int(o["max_slippage_bps"])
            if sym not in cur_bars:
                fills_out.append({"client_id": cid, "symbol": sym, "side": side, "status": "rejected", "reason": "no_bar"})
                continue
            open_p = int(cur_bars[sym]["o"])
            prev_c = int(latest[sym]["c"]) if sym in latest else open_p
            dq, db = pool_states[sym]
            if side == "buy":
                notl = int(o["notional_quote_units"])
                spend = (notl * (BPS - fee_bps)) // BPS
                fee = notl - spend
                price = (open_p * (BPS + 5) * (dq + spend)) // (BPS * db)
                if notl < sim.min_notional or notl > cash or price * BPS > prev_c * (BPS + max_slip):
                    fills_out.append({"client_id": cid, "symbol": sym, "side": side, "status": "rejected", "reason": "rejected"})
                    continue
                qty = (spend * SCALE_NUM) // (price * SCALE_DEN)
                pool_states[sym] = [dq + spend, max(1, (dq * db) // (dq + spend))]
                cash -= notl
                q0, c0 = positions.get(sym, [0, 0])
                positions[sym] = [q0 + qty, c0 + notl]
                filled_trades += 1
                total_fees += fee
                fills_out.append({"client_id": cid, "symbol": sym, "side": side, "status": "filled", "qty": str(qty), "price": str(price), "fee_quote_units": str(fee)})
            else:
                qty = int(o["qty"])
                q0, c0 = positions.get(sym, [0, 0])
                val = (qty * open_p * SCALE_DEN) // SCALE_NUM
                price = max(1, (open_p * (BPS - 5) * dq) // (BPS * (db + val)))
                if qty <= 0 or qty > q0 or price * BPS < prev_c * (BPS - max_slip):
                    fills_out.append({"client_id": cid, "symbol": sym, "side": side, "status": "rejected", "reason": "rejected"})
                    continue
                gross = (qty * price * SCALE_DEN) // SCALE_NUM
                proc_amt = (gross * (BPS - fee_bps)) // BPS
                fee = gross - proc_amt
                pool_states[sym] = [max(1, (dq * db) // (db + val)), db + val]
                cash += proc_amt
                rem = q0 - qty
                if rem == 0: del positions[sym]
                else: positions[sym] = [rem, (c0 * rem) // q0]
                filled_trades += 1
                total_fees += fee
                fills_out.append({"client_id": cid, "symbol": sym, "side": side, "status": "filled", "qty": str(qty), "price": str(price), "fee_quote_units": str(fee)})

        for s, b in cur_bars.items():
            latest[s] = b
        eq = cash + sum((q * int(latest[s]["c"]) * SCALE_DEN) // SCALE_NUM for s, (q, _) in positions.items() if s in latest)
        if seq >= warmup_bars:
            if eq > peak_eq: peak_eq = eq
            dd = (peak_eq - eq) / peak_eq if peak_eq > 0 else 0.0
            if dd > max_dd: max_dd = dd

        batch_msg = {
            "type": "batch",
            "seq": seq,
            "t": t,
            "bars": [dict(b, symbol=s) for s, b in sorted(cur_bars.items())],
            "fills": fills_out,
            "account": {
                "cash_quote_units": str(cash),
                "equity_quote_units": str(eq),
                "positions": [{"symbol": s, "qty": str(q), "cost_quote_units": str(c)} for s, (q, c) in sorted(positions.items())],
            },
        }
        proc.stdin.write(json.dumps(batch_msg) + "\n")
        proc.stdin.flush()
        reply_line = proc.stdout.readline()
        replies_raw.append(reply_line)
        reply = json.loads(reply_line)
        assert reply["type"] == "reply" and reply["seq"] == seq, f"Bad reply: {reply}"
        assert len(reply["orders"]) <= 16, f"Too many orders: {len(reply['orders'])}"
        if seq < warmup_bars:
            assert reply["orders"] == [], f"Ordered during warmup at seq={seq}"
            pending = []
        else:
            pending = reply["orders"]

    for s in sorted(list(positions.keys())):
        qty, _ = positions[s]
        c_p = int(latest[s]["c"])
        d = int(latest[s]["c_depth"][0])
        val = (qty * c_p * SCALE_DEN) // SCALE_NUM
        price = max(1, (c_p * (BPS - 5) * d) // (BPS * (d + val)))
        gross = (qty * price * SCALE_DEN) // SCALE_NUM
        proc_amt = (gross * (BPS - fee_bps)) // BPS
        cash += proc_amt
        total_fees += gross - proc_amt
        del positions[s]
    if cash > peak_eq: peak_eq = cash
    max_dd = max(max_dd, (peak_eq - cash) / peak_eq)

    done_msg = {"type": "done", "seq": len(sim.times), "account": {"cash_quote_units": str(cash), "equity_quote_units": str(cash), "positions": []}}
    proc.stdin.write(json.dumps(done_msg) + "\n")
    proc.stdin.flush()
    proc.stdin.close()
    stderr_out = proc.stderr.read()
    rc = proc.wait(timeout=10)
    assert rc == 0, f"Bot exited {rc}: {stderr_out}"
    digest = hashlib.sha256("".join(replies_raw).encode()).hexdigest()
    return {
        "ret_pct": (cash - sim.start_cash) / sim.start_cash * 100,
        "pnl_usd": (cash - sim.start_cash) / 1e6,
        "dd_pct": max_dd * 100,
        "trades": filled_trades,
        "fees_usd": total_fees / 1e6,
        "digest": digest,
    }

dev = load_dev_bars()
regimes = make_regimes(dev)
regimes["R7_PumpThenDump"] = make_v_shape(dev, +2.5, -5.0)
regimes["R8_DumpThenPump"] = make_v_shape(dev, -3.5, +4.5)
r9 = {s: [r for i, r in enumerate(rows) if (i + si * 7) % 57 != 13] for si, (s, rows) in enumerate(dev.items())}
regimes["R9_DevWithGaps"] = r9

t0 = time.time()
r1 = run_wire_subprocess(dev)
dt = time.time() - t0
r2 = run_wire_subprocess(dev)
assert r1["digest"] == r2["digest"], "NONDETERMINISTIC!"
print(f"Determinism check PASSED! SHA256={r1['digest'][:16]}... runtime={dt:.3f}s")
print(f"Wire R0_Dev:     ret={r1['ret_pct']:+.2f}% (${r1['pnl_usd']:+.2f}) dd={r1['dd_pct']:.2f}% trades={r1['trades']} fees=${r1['fees_usd']:.2f}")

r2x = run_wire_subprocess(dev, fee_bps=20)
print(f"Wire R0_2xFees:  ret={r2x['ret_pct']:+.2f}% (${r2x['pnl_usd']:+.2f}) dd={r2x['dd_pct']:.2f}% trades={r2x['trades']} fees=${r2x['fees_usd']:.2f}")

rw = run_wire_subprocess(dev, warmup_bars=60)
print(f"Wire Warmup=60:  ret={rw['ret_pct']:+.2f}% (${rw['pnl_usd']:+.2f}) dd={rw['dd_pct']:.2f}% trades={rw['trades']} (warmup zero-order PASSED)")

print("\n=== Full 10-Regime Wire Subprocess Benchmark ===")
tot = 0.0
worst_dd = 0.0
min_tr = 999
for k, rbars in regimes.items():
    r = run_wire_subprocess(rbars)
    tot += r["ret_pct"]
    worst_dd = max(worst_dd, r["dd_pct"])
    min_tr = min(min_tr, r["trades"])
    print(f"  {k:18s}: ret={r['ret_pct']:+6.2f}% (${r['pnl_usd']:+6.2f}) | dd={r['dd_pct']:4.2f}% | trades={r['trades']:2d} | fees=${r['fees_usd']:.2f}")
print(f"  10-Regime Avg: {tot/len(regimes):+.2f}% | Worst DD: {worst_dd:.2f}% | Min Trades: {min_tr}")
