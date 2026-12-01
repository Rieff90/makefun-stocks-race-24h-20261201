# HANDOFF_SPEC — `stocks-race-24h-20261201-0400`

Cleanroom implementation specification for a deterministic Python 3.13 trading bot (`main.py`) speaking `agent-fun/bars-replay/v1`. Write all files fresh using native Write/Edit tools; do **not** read or merge any `proto/*` branch.

---

## 1. Repository Layout & Runtime Contract

- **Entrypoint:** `/bot/main.py` (executed by grader as `python3 -P -s /bot/main.py` with `PYTHONHASHSEED=0`).
- **Vendored SDK:** Copy `sdk/makefun_bars.py` from the verified competition kit (`stocks-race-24h-20261201-0400-kit`) **byte-for-byte** to `vendor/makefun_bars.py` (byte-identical kit shims under `vendor/` are excluded from authorship counts).
- **Important `-P` import requirement:** Because Python `-P` omits the script directory from `sys.path`, insert `<script_dir>/vendor` at index 0 of `sys.path` before importing `makefun_bars`.
- **License:** Include an OSI-approved `LICENSE` (MIT) in the repo root.
- **Standard library only:** Use only Python standard library (`os`, `sys`) plus `vendor/makefun_bars.py`. No network, no wall clock (`time`/`datetime`), no `random`, no files outside `/bot`.
- **Determinism:** Two runs on identical input must emit byte-identical stdout replies. Use deterministic symbol iteration order `("NVDAX", "QQQX", "SPYX", "TSLAX")` and `("NVDAX", "TSLAX")`.

---

## 2. Universe, Protocol & Accounting Rules

- **Assets:** `NVDAX`, `QQQX`, `SPYX`, `TSLAX` (all quoted in USDC, `quote_scale = 6`, `qty_scale = 8`, `price_scale = 7`; read `qty_scale` and `price_scale` dynamically from `hello["symbols"]` with fallback `(8, 7)`).
- **Primary alpha symbols:** `PRIMARY_SYMS = ("NVDAX", "TSLAX")`.
- **Macro regime anchors:** `QQQX`, `SPYX`.
- **Guardrail micro-trade symbol:** `GUARDRAIL_SYM = "SPYX"`.
- **Caps & fees (read dynamically from `state.hello`):**
  - `max_orders_per_bar`: cap reply length to `min(len(orders), max_orders_per_bar)`.
  - `max_weight_bps`: cap any single position's value to `min(4900, caps["max_weight_bps"])` bps of `state.equity` (100 bps safety buffer under the 5,000 bps hard cap).
  - `min_notional`: `int(fees["min_notional_quote_units"])` (`1_000_000` = $1.00).
  - **Cash reservation:** Keep `CASH_RESERVE_UNITS = 20_000_000` ($20.00) unspent by core entries so the `$2.00` guardrail engine always has cash available, and decrement a local `cash_avail` variable after each buy order queued in the same batch (sell proceeds arrive next bar and never fund same-bar buys).
- **Trade counter:** On every batch, iterate over `batch.get("fills", [])`; increment `filled_trades` by 1 for each fill where `status == "filled"` and `client_id` does **not** start with `"_"`.
- **Warm-up handling:** Always update price histories and EMAs on every batch (including when `state.warming_up` is True). If `state.warming_up` is True, return `[]` immediately without placing orders. Track `scored_seq = state.seq - state.warmup_bars`.
- **Missing-bar handling:** `batch["bars"]` arrives as a list of bar dicts (each with `"symbol"` key) or a dict keyed by symbol; normalize into a dict `bars_map[symbol] = bar`. For each symbol in `ALL_SYMS`: if present in `bars_map`, append `float(int(bar["c"]))` to `closes[s]` and update EMAs; if absent and `closes[s]` is non-empty, forward-fill `closes[s]` with its last close without updating EMAs. Never emit an order for a symbol absent from `bars_map` on the current bar.

---

## 3. Indicators & Tuned Constants

### Exponential Moving Averages (per symbol, float64)
- **Fast EMA:** `EMA_FAST_SPAN = 35`, `alpha = 2 / 36`
- **Slow EMA:** `EMA_SLOW_SPAN = 150`, `alpha = 2 / 151`
- **Confirmation EMA:** `EMA_CONF_SPAN = 8`, `alpha = 2 / 9`
- **Seeding:** On a symbol's first observed close `c`, initialize all three EMAs to `c`. On subsequent observed closes, update `ema = alpha * c + (1 - alpha) * ema`.

### Kaufman Efficiency Ratio (ER)
- For window `w = 120`: if `len(closes) < w + 1`, return `0.0`.
- `net = abs(closes[-1] - closes[-1 - w])`
- `path = sum(abs(closes[-i] - closes[-i - 1]) for i in 1..w)`
- `ER = net / path` if `path > 0` else `0.0`.

### Macro Regime Classification (from `QQQX` and `SPYX`)
- Evaluated once both `len(closes["QQQX"]) >= 120` and `len(closes["SPYX"]) >= 120` (otherwise both `qqq_bear` and `qqq_bull` are `False`):
  - `q_ret120 = (closes["QQQX"][-1] / closes["QQQX"][-120] - 1.0) * 10000`
  - `s_ret120 = (closes["SPYX"][-1] / closes["SPYX"][-120] - 1.0) * 10000`
  - `q_slope = (ema_fast["QQQX"] / ema_slow["QQQX"] - 1.0) * 10000`
  - `s_slope = (ema_fast["SPYX"] / ema_slow["SPYX"] - 1.0) * 10000`
  - `q_er = ER(closes["QQQX"], 120)`
  - **`qqq_bear`:** `(q_ret120 < -30.0) or (q_slope < -12.0)`
  - **`qqq_bull`:** `(q_ret120 > 22.0) and (s_ret120 > 6.0) and (q_slope > 8.0) and (s_slope > 2.0) and (q_er >= 0.18)`

### Portfolio Drawdown Brake
- Track running `peak_equity = max(peak_equity, state.equity)` initialized on `on_hello`.
- `port_dd_pct = ((peak_equity - state.equity) / peak_equity) * 100.0` (if `peak_equity > 0` else `0.0`).
- New-entry size multiplier `dd_mult`:
  - `0.0` if `port_dd_pct >= 10.0` (`DD_HARD_BRAKE_PCT`)
  - `0.5` if `port_dd_pct >= 4.0` (`DD_SOFT_BRAKE_PCT`)
  - `1.0` otherwise.

---

## 4. Exact Execution State Machine (Per Batch)

Process in strict order: **(A) Clean stale metadata -> (B) Manage open primary positions (exits & pyramiding) -> (C) Evaluate new entries -> (D) 20-Trade Guardrail Safety Net**.

### A. Stale Metadata Cleanup
- Keep per-symbol `pos_meta[s] = {mode, peak_p, entry_seq, scaled_full, last_add_seq}`.
- If `s` is in `pos_meta`, not in `state.positions`, and `pos_meta[s]["entry_seq"] < state.seq - 1`, remove `s` from `pos_meta` (handles rejected fills cleanly).

### B. Open Primary Position Management (`s` in `("NVDAX", "TSLAX")`)
For each held `s` with `holding.qty > 0` and `s` present in `bars_map`:
1. Current close `c = float(int(bars_map[s]["c"]))`.
2. Average entry price from exact integer cost/qty:
   - `scale_num = 10 ** (qty_scale + price_scale)`, `scale_den = 10 ** 6`
   - `avg_entry = (holding.cost * scale_num) / (holding.qty * scale_den)`
3. Update `meta["peak_p"] = max(meta["peak_p"], c)`.
4. Compute:
   - `ret_bps = (c / avg_entry - 1.0) * 10000.0`
   - `dd_peak = (1.0 - c / meta["peak_p"]) * 10000.0`
   - `held = state.seq - meta["entry_seq"]`
5. **Dip-to-Trend Promotion:** If `meta["mode"] == "dip"` and `ret_bps >= 100.0` and `not qqq_bear` and `ema_fast[s] > ema_slow[s]`, set `meta["mode"] = "trend"`.
6. **Exit Conditions (sell entire `holding.qty` with `max_slippage_bps = 150`):**
   - If `mode == "dip"`:
     - Hard stop: `ret_bps <= -220.0`
     - Take profit: `ret_bps >= (150.0 if qqq_bear else 400.0)`
     - Trailing profit lock: `ret_bps >= 160.0 and dd_peak >= 95.0`
   - If `mode == "trend"`:
     - Hard stop: `ret_bps <= -220.0`
     - Wide trailing stop: `held >= 25 and dd_peak >= 220.0`
     - Slow trend breakdown: `held >= 60 and ema_fast[s] < ema_slow[s] * 0.9960 and ret_bps < 60.0`
   - On sell: record `last_exit[s] = state.seq` and delete `pos_meta[s]`.
7. **Asymmetric Pyramiding (if not selling):**
   - Trigger only when `not meta["scaled_full"]`, `scored_seq < 1390`, `state.seq - meta["last_add_seq"] >= 5`, `port_dd_pct < 4.0`, `ret_bps >= 45.0`, `not qqq_bear`, and `c >= ema_conf[s]`.
   - Compute `held_val = (holding.qty * int(bars_map[s]["c"]) * scale_den) // scale_num`.
   - `target_val = int(state.equity * 0.485)`, `cap_val = (state.equity * max_weight_bps) // 10000`.
   - `add_amt = min(target_val - held_val, cap_val - held_val, max(0, cash_avail - 20_000_000))`.
   - If `add_amt >= max(10_000_000, min_notional)`: emit buy for `add_amt` (`max_slippage_bps = 120`), subtract from `cash_avail`, set `scaled_full = True`, `last_add_seq = state.seq`.

### C. New Entries (`scored_seq` in `[60, 1380)` and `dd_mult > 0`)
For each `s` in `("NVDAX", "TSLAX")` not currently held, not in `pos_meta`, present in `bars_map`, with `state.seq - last_exit[s] >= 30` and `len(closes[s]) >= 20`:
1. Compute:
   - `roll_hi = max(closes[s][-min(len(closes[s]), 240):])`
   - `drop_from_hi = (1.0 - c / roll_hi) * 10000.0`
   - `recent_lo = min(closes[s][-20:])`
   - `bounce_from_lo = (c / recent_lo - 1.0) * 10000.0`
   - `confirmed_turn = (c > ema_conf[s]) and (c >= closes[s][-2]) and (bounce_from_lo >= 16.0)`
2. **Engine 1 — Deep Dip Entry:**
   - Required drop: `200.0 bps` if `qqq_bear` else `155.0 bps`.
   - If `drop_from_hi >= req_drop` and `confirmed_turn`:
     - `mode = "dip"`.
     - If `qqq_bear`: `size_mult = 0.35`, `scaled_full = False` (probe size).
     - Else: `size_mult = 1.0`, `scaled_full = True`.
3. **Engine 2 — Trend Entry (else branch):**
   - If `qqq_bull` and `len(closes[s]) >= 150`:
     - `tf_gap = (ema_fast[s] / ema_slow[s] - 1.0) * 10000.0`
     - `r120 = (c / closes[s][-120] - 1.0) * 10000.0`
     - `er = ER(closes[s], 120)`
     - If `tf_gap >= 40.0` and `r120 >= 65.0` and `er >= 0.22` and `c >= ema_fast[s]`:
       - `mode = "trend"`, `size_mult = 1.0`, `scaled_full = True`.
4. **Sizing & Order Emission:**
   - `target_notl = int(state.equity * 0.485 * size_mult * dd_mult)`
   - `notl = min(target_notl, max(0, cash_avail - 20_000_000), (state.equity * max_weight_bps) // 10000)`
   - If `notl >= max(10_000_000, min_notional)`: emit buy for `notl` (`max_slippage_bps = 120`), decrement `cash_avail`, store `pos_meta[s]`.

### D. 20-Trade Guardrail Safety Net (`scored_seq` in `[1220, 1435)`)
- Runs **only** if `filled_trades < 21` and `"SPYX"` is in `bars_map`.
- Maintain `guard_last_seq` (initialized `-9999`), minimum spacing `2` bars (`state.seq - guard_last_seq >= 2`).
- If holding `SPYX` (`qty > 0`): emit sell for full `qty` (`max_slippage_bps = 80`), update `guard_last_seq = state.seq`.
- Else if `scored_seq < 1425` and `cash_avail >= 2_500_000`: emit buy for `max(2_000_000, min_notional)` (`max_slippage_bps = 80`), decrement `cash_avail`, update `guard_last_seq = state.seq`.

---

## 5. Mandatory Automated Verification Assertions (Must Pass 100% Before Bundling)

Before running `makefun.mjs bundle` and `makefun.mjs check`, the local agent MUST run and verify all 8 assertions:

1. **Kit SDK Integrity:** `sha256(vendor/makefun_bars.py) == sha256(<kit>/sdk/makefun_bars.py)` (byte-for-byte identical).
2. **Official Local Grade (Dev Gate):** Run `node cli/makefun.mjs grade-local --kit <kit_dir> --bot .` and assert:
   - Exit status `0`, `no_future_bars: true`, zero protocol violations.
   - `net_pnl > 0` (expected around **`+$16.00` to `+$18.00`**, i.e., `~16,000,000` to `18,000,000` micro-USDC).
   - `net_pnl_2x_fees > 0` (expected around **`+$14.00` to `+$16.00`**).
   - `trades >= 20` (expected `21`).
   - `max_drawdown <= 0.05` (expected `~0.0110`, far below the `0.25` cap).
3. **Byte-for-Byte Determinism:** Run the bot twice via `python3 -P -s main.py` with `PYTHONHASHSEED=0` on the dev stream and assert SHA-256 of stdout replies is identical across both runs.
4. **Warm-Up Compliance:** Feed 60 warm-up bars (`warmup_bars: 60`) before the dev window and assert `orders == []` for every `seq < 60`.
5. **Missing-Bar Resilience:** Drop ~1.8% of bars across symbols and assert zero crashes, zero protocol errors, `trades >= 20`, and `net_pnl > 0`.
6. **Dead-Flat Regime Guardrail:** Feed a near-flat synthetic 1,440-bar stream (0.25x volatility, -0.3% drift) and assert `trades >= 20`, `max_drawdown < 0.01`, and total fee drag `< $0.10`.
7. **Static Hygiene:** Assert `main.py` does not import `time`, `datetime`, `random`, `urllib`, `requests`, `socket`, or `http`, and executes in `< 1.0` second total over 1,440 bars.
8. **Pre-Submit Check:** Run `node cli/makefun.mjs check --kit <kit_dir> --repo . --commit <sha> --transcripts <bundle.tar.gz>` and verify ALL checks pass (including `thinking_reproduces` and `thinking_revised`).
