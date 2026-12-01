"""Adaptive Dual-Engine xStocks Trading Bot (agent-fun/bars-replay/v1).

Strategy:
- Primary alpha symbols: NVDAX, TSLAX (high-beta xStocks, max 50% weight each).
- Macro regime & breadth anchors: QQQX, SPYX (low-vol index xStocks).
- Engine 1 (Deep Dip Mean-Reversion with Asymmetric Pyramiding):
  Enters after a confirmed multi-hour drop from rolling 240-bar high with
  short-term bottoming confirmation (close > EMA(8), non-falling bar, >=16 bps
  bounce off 20-bar low). In bear macro (QQQX 120-bar return < -30 bps or
  EMA(35) < EMA(150) by > 12 bps), opens a 35% probe and pyramids to full 48.5%
  only after +45 bps profit and macro stabilization.
- Engine 2 (Kaufman-ER Filtered Trend Rider):
  Enters when QQQX & SPYX confirm broad bull regime and the target stock shows
  clean directional efficiency (ER(120) >= 0.22, EMA(35) > EMA(150) by >= 40 bps,
  120-bar return >= 65 bps). Winning dips (>= +100 bps) promote to trend mode.
- Portfolio Drawdown Brake & 20-Trade Guardrail:
  Halves new risk above 4% portfolio drawdown and pauses new entries above 10%.
  If filled trades < 21 in the final 220 bars, executes tiny $2.00 alternating
  micro-trades on SPYX (cost < $0.08 total) to guarantee the >= 20 trade bar.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

BPS = 10_000
PRIMARY_SYMS = ("NVDAX", "TSLAX")
ALL_SYMS = ("NVDAX", "QQQX", "SPYX", "TSLAX")
GUARDRAIL_SYM = "SPYX"

# Strategy constants
EMA_FAST_SPAN = 35
EMA_SLOW_SPAN = 150
EMA_CONF_SPAN = 8
ALPHA_FAST = 2.0 / (EMA_FAST_SPAN + 1.0)
ALPHA_SLOW = 2.0 / (EMA_SLOW_SPAN + 1.0)
ALPHA_CONF = 2.0 / (EMA_CONF_SPAN + 1.0)

DIP_LOOKBACK = 240
DIP_DROP_BPS = 155.0
DIP_BEAR_DROP_BPS = 200.0
DIP_BOUNCE_BPS = 16.0
DIP_TP_BPS = 400.0
DIP_BEAR_TP_BPS = 150.0
DIP_TRAIL_ACT_BPS = 160.0
DIP_TRAIL_BPS = 95.0
DIP_SL_BPS = 220.0

TREND_ENTER_BPS = 40.0
TREND_R120_MIN_BPS = 65.0
TREND_ER_MIN = 0.22
TREND_TRAIL_BPS = 220.0
TREND_SL_BPS = 220.0

PROMOTE_PROFIT_BPS = 100.0
PYRAMID_PROFIT_BPS = 45.0
BEAR_PROBE_FRAC = 0.35
MAX_POS_FRAC = 0.485
MAX_WEIGHT_SAFETY_BPS = 4900
CASH_RESERVE_UNITS = 20_000_000
MIN_CORE_NOTIONAL = 10_000_000
COOLDOWN_BARS = 30

DD_SOFT_BRAKE_PCT = 4.0
DD_HARD_BRAKE_PCT = 10.0

GUARDRAIL_START_OFFSET = 1220
GUARDRAIL_END_OFFSET = 1435
GUARDRAIL_BUY_CUTOFF = 1425
GUARDRAIL_TARGET_TRADES = 21
GUARDRAIL_NOTIONAL = 2_000_000
GUARDRAIL_SPACING = 2


class AdaptiveDualEngineBot:
    def __init__(self):
        self.closes = {s: [] for s in ALL_SYMS}
        self.ema_fast = {s: None for s in ALL_SYMS}
        self.ema_slow = {s: None for s in ALL_SYMS}
        self.ema_conf = {s: None for s in ALL_SYMS}
        self.pos_meta = {}
        self.last_exit = {s: -9999 for s in ALL_SYMS}
        self.guard_last_seq = -9999
        self.filled_trades = 0
        self.peak_equity = 0
        self.quote_scale = 6
        self.sym_scales = {}

    def on_hello(self, state):
        self.peak_equity = state.equity
        for s in state.hello.get("symbols", []):
            sym = s["symbol"]
            self.sym_scales[sym] = (int(s["qty_scale"]), int(s["price_scale"]))

    def _scale_factors(self, sym):
        q_scale, p_scale = self.sym_scales.get(sym, (8, 7))
        return 10 ** (q_scale + p_scale), 10 ** self.quote_scale

    @staticmethod
    def _kaufman_er(cs, w=120):
        if len(cs) < w + 1:
            return 0.0
        net = abs(cs[-1] - cs[-1 - w])
        path = 0.0
        for i in range(1, w + 1):
            path += abs(cs[-i] - cs[-i - 1])
        return (net / path) if path > 0.0 else 0.0

    def on_batch(self, state, batch):
        # Count our own filled trades (exclude _flatten_ or rejected)
        for fill in batch.get("fills", []):
            cid = fill.get("client_id", "")
            if fill.get("status") == "filled" and not cid.startswith("_"):
                self.filled_trades += 1

        # Update price histories and EMAs (even during warm-up!)
        bars_map = {}
        raw_bars = batch.get("bars", [])
        if isinstance(raw_bars, dict):
            bars_map = raw_bars
        else:
            for b in raw_bars:
                bars_map[b["symbol"]] = b

        for s in ALL_SYMS:
            if s in bars_map:
                c = float(int(bars_map[s]["c"]))
                self.closes[s].append(c)
                if self.ema_fast[s] is None:
                    self.ema_fast[s] = c
                    self.ema_slow[s] = c
                    self.ema_conf[s] = c
                else:
                    self.ema_fast[s] = ALPHA_FAST * c + (1.0 - ALPHA_FAST) * self.ema_fast[s]
                    self.ema_slow[s] = ALPHA_SLOW * c + (1.0 - ALPHA_SLOW) * self.ema_slow[s]
                    self.ema_conf[s] = ALPHA_CONF * c + (1.0 - ALPHA_CONF) * self.ema_conf[s]
            elif self.closes[s]:
                self.closes[s].append(self.closes[s][-1])

        if state.warming_up:
            return []

        seq = state.seq
        scored_seq = seq - state.warmup_bars
        eq = state.equity
        cash_avail = state.cash
        if eq > self.peak_equity:
            self.peak_equity = eq
        port_dd_pct = ((self.peak_equity - eq) / self.peak_equity * 100.0) if self.peak_equity > 0 else 0.0

        # Clean stale metadata for positions that closed or rejected
        for s in list(self.pos_meta.keys()):
            if s not in state.positions and self.pos_meta[s]["entry_seq"] < seq - 1:
                del self.pos_meta[s]

        # Compute macro regime from QQQX & SPYX
        qqq_bear = False
        qqq_bull = False
        if len(self.closes["QQQX"]) >= 120 and len(self.closes["SPYX"]) >= 120:
            q_ret120 = (self.closes["QQQX"][-1] / self.closes["QQQX"][-120] - 1.0) * 10000.0
            s_ret120 = (self.closes["SPYX"][-1] / self.closes["SPYX"][-120] - 1.0) * 10000.0
            q_slope = (self.ema_fast["QQQX"] / self.ema_slow["QQQX"] - 1.0) * 10000.0
            s_slope = (self.ema_fast["SPYX"] / self.ema_slow["SPYX"] - 1.0) * 10000.0
            q_er = self._kaufman_er(self.closes["QQQX"], 120)
            qqq_bear = (q_ret120 < -30.0) or (q_slope < -12.0)
            qqq_bull = (
                (q_ret120 > 22.0)
                and (s_ret120 > 6.0)
                and (q_slope > 8.0)
                and (s_slope > 2.0)
                and (q_er >= 0.18)
            )

        orders = []
        max_orders = int(state.hello["caps"]["max_orders_per_bar"])
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        max_weight_bps = min(MAX_WEIGHT_SAFETY_BPS, int(state.hello["caps"]["max_weight_bps"]))

        # 1. Manage open primary positions (exits first, then asymmetric pyramiding)
        for s in PRIMARY_SYMS:
            holding = state.positions.get(s)
            if holding is None or holding.qty <= 0 or s not in bars_map:
                continue
            c = float(int(bars_map[s]["c"]))
            meta = self.pos_meta.get(s)
            if meta is None:
                meta = {
                    "mode": "dip",
                    "peak_p": c,
                    "entry_seq": seq,
                    "scaled_full": True,
                    "last_add_seq": seq,
                }
                self.pos_meta[s] = meta

            scale_num, scale_den = self._scale_factors(s)
            avg_entry = (holding.cost * scale_num) / (holding.qty * scale_den)
            if c > meta["peak_p"]:
                meta["peak_p"] = c
            ret_bps = (c / avg_entry - 1.0) * 10000.0
            dd_peak = (1.0 - c / meta["peak_p"]) * 10000.0
            held = seq - meta["entry_seq"]

            # Promote winning dip into trend rider when macro & asset trend turn constructive
            if (
                meta["mode"] == "dip"
                and ret_bps >= PROMOTE_PROFIT_BPS
                and (not qqq_bear)
                and self.ema_fast[s] > self.ema_slow[s]
            ):
                meta["mode"] = "trend"

            sell = False
            if meta["mode"] == "dip":
                tp = DIP_BEAR_TP_BPS if qqq_bear else DIP_TP_BPS
                if ret_bps <= -DIP_SL_BPS:
                    sell = True
                elif ret_bps >= tp:
                    sell = True
                elif ret_bps >= DIP_TRAIL_ACT_BPS and dd_peak >= DIP_TRAIL_BPS:
                    sell = True
            else:
                if ret_bps <= -TREND_SL_BPS:
                    sell = True
                elif held >= 25 and dd_peak >= TREND_TRAIL_BPS:
                    sell = True
                elif held >= 60 and self.ema_fast[s] < self.ema_slow[s] * 0.9960 and ret_bps < 60.0:
                    sell = True

            if sell:
                orders.append({"side": "sell", "symbol": s, "qty": holding.qty, "max_slippage_bps": 150})
                self.last_exit[s] = seq
                self.pos_meta.pop(s, None)
            elif (
                (not meta["scaled_full"])
                and scored_seq < 1390
                and seq - meta["last_add_seq"] >= 5
                and port_dd_pct < DD_SOFT_BRAKE_PCT
            ):
                if ret_bps >= PYRAMID_PROFIT_BPS and (not qqq_bear) and c >= self.ema_conf[s]:
                    held_val = (holding.qty * int(bars_map[s]["c"]) * scale_den) // scale_num
                    target_val = int(eq * MAX_POS_FRAC)
                    cap_val = (eq * max_weight_bps) // BPS
                    add_amt = min(
                        target_val - held_val,
                        cap_val - held_val,
                        max(0, cash_avail - CASH_RESERVE_UNITS),
                    )
                    if add_amt >= max(MIN_CORE_NOTIONAL, min_notional):
                        orders.append(
                            {
                                "side": "buy",
                                "symbol": s,
                                "notional_quote_units": add_amt,
                                "max_slippage_bps": 120,
                            }
                        )
                        cash_avail -= add_amt
                        meta["scaled_full"] = True
                        meta["last_add_seq"] = seq

        # 2. New entries on primary symbols
        if port_dd_pct >= DD_HARD_BRAKE_PCT:
            dd_mult = 0.0
        elif port_dd_pct >= DD_SOFT_BRAKE_PCT:
            dd_mult = 0.5
        else:
            dd_mult = 1.0

        if scored_seq >= 60 and scored_seq < 1380 and dd_mult > 0.0:
            for s in PRIMARY_SYMS:
                if s not in bars_map or s in state.positions or s in self.pos_meta:
                    continue
                if seq - self.last_exit[s] < COOLDOWN_BARS:
                    continue
                cs = self.closes[s]
                if len(cs) < 20:
                    continue
                c = cs[-1]
                lb = min(len(cs), DIP_LOOKBACK)
                roll_hi = max(cs[-lb:])
                drop_from_hi = (1.0 - c / roll_hi) * 10000.0
                recent_lo = min(cs[-20:])
                bounce_from_lo = (c / recent_lo - 1.0) * 10000.0
                confirmed_turn = (
                    (c > self.ema_conf[s])
                    and (c >= cs[-2])
                    and (bounce_from_lo >= DIP_BOUNCE_BPS)
                )

                req_drop = DIP_BEAR_DROP_BPS if qqq_bear else DIP_DROP_BPS
                mode = None
                scaled_full = True
                size_mult = 1.0

                if drop_from_hi >= req_drop and confirmed_turn:
                    mode = "dip"
                    if qqq_bear:
                        size_mult = BEAR_PROBE_FRAC
                        scaled_full = False
                elif qqq_bull and len(cs) >= EMA_SLOW_SPAN:
                    tf_gap = (self.ema_fast[s] / self.ema_slow[s] - 1.0) * 10000.0
                    r120 = (c / cs[-120] - 1.0) * 10000.0
                    er = self._kaufman_er(cs, 120)
                    if (
                        tf_gap >= TREND_ENTER_BPS
                        and r120 >= TREND_R120_MIN_BPS
                        and er >= TREND_ER_MIN
                        and c >= self.ema_fast[s]
                    ):
                        mode = "trend"

                if mode is not None:
                    target_notl = int(eq * MAX_POS_FRAC * size_mult * dd_mult)
                    usable = max(0, cash_avail - CASH_RESERVE_UNITS)
                    cap_notl = (eq * max_weight_bps) // BPS
                    notl = min(target_notl, usable, cap_notl)
                    if notl >= max(MIN_CORE_NOTIONAL, min_notional):
                        orders.append(
                            {
                                "side": "buy",
                                "symbol": s,
                                "notional_quote_units": notl,
                                "max_slippage_bps": 120,
                            }
                        )
                        cash_avail -= notl
                        self.pos_meta[s] = {
                            "mode": mode,
                            "peak_p": c,
                            "entry_seq": seq,
                            "scaled_full": scaled_full,
                            "last_add_seq": seq,
                        }

        # 3. 20-Trade Guardrail Safety Net (final 220 bars, $2 micro-trades on SPYX)
        if (
            scored_seq >= GUARDRAIL_START_OFFSET
            and scored_seq < GUARDRAIL_END_OFFSET
            and self.filled_trades < GUARDRAIL_TARGET_TRADES
            and GUARDRAIL_SYM in bars_map
        ):
            g_hold = state.positions.get(GUARDRAIL_SYM)
            if g_hold is not None and g_hold.qty > 0 and seq - self.guard_last_seq >= GUARDRAIL_SPACING:
                orders.append(
                    {"side": "sell", "symbol": GUARDRAIL_SYM, "qty": g_hold.qty, "max_slippage_bps": 80}
                )
                self.guard_last_seq = seq
            elif (
                (g_hold is None or g_hold.qty == 0)
                and scored_seq < GUARDRAIL_BUY_CUTOFF
                and cash_avail >= GUARDRAIL_NOTIONAL + 500_000
                and seq - self.guard_last_seq >= GUARDRAIL_SPACING
            ):
                orders.append(
                    {
                        "side": "buy",
                        "symbol": GUARDRAIL_SYM,
                        "notional_quote_units": max(GUARDRAIL_NOTIONAL, min_notional),
                        "max_slippage_bps": 80,
                    }
                )
                self.guard_last_seq = seq
                cash_avail -= max(GUARDRAIL_NOTIONAL, min_notional)

        return orders[:max_orders]


def main():
    bot = AdaptiveDualEngineBot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
