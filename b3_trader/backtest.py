"""Historical bar-by-bar Backtest Lab engine for B3 Day Trader.

Replays the robot's intraday rules (ORB 15m + Trend/VWAP, M15 confirmation,
ADX(14), RVOL, Dynamic ATR or Fixed Stop/Target, Breakeven 1R, optional
Trailing post-2R, Post-TP Cooldown, Daily Stop Loss, and Daily Profit Lock)
without ever touching live/paper account state or trader/config.json.
"""

from __future__ import annotations

import math
import random
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from .calendar_b3 import BRT, is_trading_day, parse_hhmm, session_bounds
from .instruments import InstrumentSpec, get_instrument
from .providers import Bar, resolve_mt5_symbol


def _generate_synthetic_history(
    spec: InstrumentSpec,
    date_from: date,
    date_to: date,
) -> List[Bar]:
    """Generate deterministic multi-session 5m B3 bars when MT5 is unavailable."""
    rng = random.Random(f"bt-{spec.canonical}-{date_from.isoformat()}-{date_to.isoformat()}")
    base = 178000.0 if spec.canonical == "WINFUT" else (5800.0 if spec.canonical in ("WDOFUT", "DOLFUT") else 38.0)
    vol_step = 95.0 if spec.canonical == "WINFUT" else (4.0 if spec.canonical in ("WDOFUT", "DOLFUT") else 0.14)

    # Start 5 trading days earlier for indicator warmup
    cur = date_from - timedelta(days=10)
    price = base
    bars: List[Bar] = []

    while cur <= date_to:
        if is_trading_day(cur):
            open_dt, close_dt = session_bounds(cur, spec.session_open, spec.session_close)
            # Random session regime: 55% directional trend day, 45% choppy/range day
            is_trend_day = rng.random() < 0.55
            drift_dir = rng.choice([-1.0, 1.0]) if is_trend_day else 0.0
            drift_per_bar = drift_dir * vol_step * rng.uniform(0.18, 0.42)
            # Overnight gap
            price = max(spec.tick_size * 20, spec.round_to_tick(price + rng.gauss(0, vol_step * 2.5), "nearest"))

            ts = open_dt
            bar_idx = 0
            while ts < close_dt:
                # Stronger trend in the morning, quieter in the afternoon
                hour_factor = 1.15 if ts.hour < 12 else 0.65
                step_drift = drift_per_bar * (1.2 if ts.hour < 12 else 0.25)
                o = price
                move = step_drift + rng.gauss(0, vol_step * hour_factor)
                c = max(spec.tick_size * 10, spec.round_to_tick(o + move, "nearest"))
                wick_up = abs(rng.gauss(0, vol_step * 0.45 * hour_factor))
                wick_dn = abs(rng.gauss(0, vol_step * 0.45 * hour_factor))
                h = spec.round_to_tick(max(o, c) + wick_up, "up")
                l = max(spec.tick_size, spec.round_to_tick(min(o, c) - wick_dn, "down"))
                base_vol = 2500.0 if ts.hour < 12 else 1100.0
                if abs(c - o) > vol_step * 0.9:
                    base_vol *= 1.65
                vol = round(base_vol * rng.uniform(0.65, 1.55), 0)
                bars.append(Bar(timestamp=ts, open=o, high=h, low=l, close=c, volume=vol))
                price = c
                ts += timedelta(minutes=5)
                bar_idx += 1
        cur += timedelta(days=1)
    return bars


def load_backtest_bars(
    symbol: str,
    mode: str,
    date_from: date,
    date_to: date,
) -> Tuple[List[Bar], str]:
    """Load historical 5m bars from BTG MT5 (preferring continuous WIN$N/WDO$N) or synthetic sim."""
    spec = get_instrument(symbol)
    if mode in ("mt5_paper", "mt5"):
        try:
            import MetaTrader5 as mt5  # type: ignore

            if mt5.initialize():
                try:
                    # Warmup 10 calendar days before date_from
                    dt_start = datetime(date_from.year, date_from.month, date_from.day, 0, 0, tzinfo=timezone.utc) - timedelta(days=10)
                    dt_end = datetime(date_to.year, date_to.month, date_to.day, 23, 59, tzinfo=timezone.utc) + timedelta(days=1)

                    candidates: List[str] = []
                    if spec.canonical == "WINFUT":
                        candidates = ["WIN$N", "WIN$", "WIN$D"]
                    elif spec.canonical == "WDOFUT":
                        candidates = ["WDO$N", "WDO$", "WDO$D"]
                    elif spec.canonical == "DOLFUT":
                        candidates = ["DOL$N", "DOL$", "DOL$D"]
                    elif spec.canonical == "INDFUT":
                        candidates = ["IND$N", "IND$"]

                    try:
                        active_sym = resolve_mt5_symbol(mt5, symbol)
                        if active_sym not in candidates:
                            candidates.append(active_sym)
                    except Exception:
                        pass

                    best_rates = None
                    best_sym = None
                    for cand in candidates:
                        mt5.symbol_select(cand, True)
                        rates = mt5.copy_rates_range(cand, mt5.TIMEFRAME_M5, dt_start, dt_end)
                        if rates is not None and len(rates) > 0:
                            if best_rates is None or len(rates) > len(best_rates):
                                best_rates = rates
                                best_sym = cand
                            # Continuous series with lots of bars is ideal
                            if "$" in cand and len(rates) >= 500:
                                break

                    if best_rates is not None and len(best_rates) > 0 and best_sym:
                        bars: List[Bar] = []
                        for r in best_rates:
                            ts = datetime.fromtimestamp(int(r["time"]), tz=timezone.utc).replace(tzinfo=BRT)
                            bars.append(
                                Bar(
                                    timestamp=ts,
                                    open=float(r["open"]),
                                    high=float(r["high"]),
                                    low=float(r["low"]),
                                    close=float(r["close"]),
                                    volume=float(r["real_volume"] or r["tick_volume"]),
                                )
                            )
                        bars.sort(key=lambda b: b.timestamp)
                        return bars, f"MetaTrader 5 BTG Histórico ({best_sym})"
                finally:
                    mt5.shutdown()
        except Exception:
            pass

    return _generate_synthetic_history(spec, date_from, date_to), "Simulador Sintético B3 (MT5 indisponível neste ambiente)"


def _precompute_indicators(bars: List[Bar]) -> Dict[str, List[Any]]:
    """Precompute O(N) intraday indicator series matching autopilot.py logic."""
    n = len(bars)
    if n == 0:
        return {}

    ema9 = [0.0] * n
    ema21 = [0.0] * n
    vwap = [0.0] * n
    atr14 = [0.0] * n
    adx14 = [0.0] * n
    rvol = [1.0] * n
    m15_trend = ["LATERAL"] * n

    k9 = 2.0 / 10.0
    k21 = 2.0 / 22.0
    ema9[0] = bars[0].close
    ema21[0] = bars[0].close

    # Rolling TR for ATR14 and Wilder ADX14 (gap-proof)
    trs: List[float] = [bars[0].high - bars[0].low]
    sm_tr = 0.0
    sm_pdm = 0.0
    sm_mdm = 0.0
    adx_val = 0.0
    dx_seed: List[float] = []

    # Daily VWAP accumulators
    cur_day = None
    cum_pv = 0.0
    cum_v = 0.0

    # Rolling 20-bar volume for RVOL
    vols: List[float] = []

    # M15 aggregation state
    m15_key = None
    m15_close = 0.0
    m15_e9: Optional[float] = None
    m15_e21: Optional[float] = None
    m15_count = 0
    m15_last_state = "LATERAL"

    for i, b in enumerate(bars):
        # EMA9 & EMA21
        if i > 0:
            ema9[i] = b.close * k9 + ema9[i - 1] * (1.0 - k9)
            ema21[i] = b.close * k21 + ema21[i - 1] * (1.0 - k21)

        # Daily VWAP
        d = b.timestamp.date()
        if d != cur_day:
            cur_day = d
            cum_pv = 0.0
            cum_v = 0.0
        typ = (b.high + b.low + b.close) / 3.0
        v = b.volume if b.volume > 0 else 1.0
        cum_pv += typ * v
        cum_v += v
        vwap[i] = cum_pv / cum_v

        # Gap-proof TR, +DM, -DM
        if i > 0:
            prev = bars[i - 1]
            if b.timestamp.date() != prev.timestamp.date():
                tr = b.high - b.low
                pdm = 0.0
                mdm = 0.0
            else:
                up = b.high - prev.high
                dn = prev.low - b.low
                pdm = up if (up > dn and up > 0) else 0.0
                mdm = dn if (dn > up and dn > 0) else 0.0
                tr = max(b.high - b.low, abs(b.high - prev.close), abs(b.low - prev.close))
            trs.append(tr)
            # ATR14 (simple average of last 14 TRs, matching calc_atr)
            w_start = max(1, len(trs) - 14)
            atr14[i] = sum(trs[w_start:]) / len(trs[w_start:])

            # Wilder ADX14
            if i <= 14:
                sm_tr += tr
                sm_pdm += pdm
                sm_mdm += mdm
                if i == 14 and sm_tr > 0:
                    pdi = 100.0 * (sm_pdm / sm_tr)
                    mdi = 100.0 * (sm_mdm / sm_tr)
                    if (pdi + mdi) > 0:
                        dx_seed.append(100.0 * abs(pdi - mdi) / (pdi + mdi))
            else:
                sm_tr = sm_tr - (sm_tr / 14.0) + tr
                sm_pdm = sm_pdm - (sm_pdm / 14.0) + pdm
                sm_mdm = sm_mdm - (sm_mdm / 14.0) + mdm
                if sm_tr > 0:
                    pdi = 100.0 * (sm_pdm / sm_tr)
                    mdi = 100.0 * (sm_mdm / sm_tr)
                    denom = pdi + mdi
                    if denom > 0:
                        dx = 100.0 * abs(pdi - mdi) / denom
                        if len(dx_seed) < 14:
                            dx_seed.append(dx)
                            adx_val = sum(dx_seed) / len(dx_seed)
                        else:
                            adx_val = ((adx_val * 13.0) + dx) / 14.0
            adx14[i] = round(adx_val, 2)

        # RVOL vs previous 20 bars
        if len(vols) >= 5 and b.volume > 0:
            w = [x for x in vols[-20:] if x > 0]
            if w:
                avg_v = sum(w) / len(w)
                rvol[i] = round(b.volume / avg_v, 2) if avg_v > 0 else 1.0
        vols.append(b.volume)

        # M15 trend update when a 15m bucket rolls over
        slot_min = (b.timestamp.minute // 15) * 15
        key = (b.timestamp.year, b.timestamp.month, b.timestamp.day, b.timestamp.hour, slot_min)
        if m15_key is None:
            m15_key = key
            m15_close = b.close
        elif key != m15_key:
            # Finalize previous M15 candle
            if m15_e9 is None:
                m15_e9 = m15_close
                m15_e21 = m15_close
            else:
                m15_e9 = m15_close * k9 + m15_e9 * (1.0 - k9)
                m15_e21 = m15_close * k21 + m15_e21 * (1.0 - k21)  # type: ignore[operator]
            m15_count += 1
            if m15_count >= 10 and m15_e9 is not None and m15_e21 is not None:
                if m15_e9 > m15_e21 and m15_close >= m15_e9:
                    m15_last_state = "ALTA"
                elif m15_e9 < m15_e21 and m15_close <= m15_e9:
                    m15_last_state = "BAIXA"
                else:
                    m15_last_state = "LATERAL"
            m15_key = key
            m15_close = b.close
        else:
            m15_close = b.close
        m15_trend[i] = m15_last_state

    return {
        "ema9": ema9,
        "ema21": ema21,
        "vwap": vwap,
        "atr14": atr14,
        "adx14": adx14,
        "rvol": rvol,
        "m15_trend": m15_trend,
    }


def run_backtest(params: Dict[str, Any]) -> Dict[str, Any]:
    """Run a full historical bar-by-bar backtest with user-selected lab parameters."""
    symbol = str(params.get("symbol", "WINFUT")).upper()
    mode = str(params.get("mode", "mt5_paper"))
    spec = get_instrument(symbol)

    today = datetime.now(BRT).date()
    raw_from = str(params.get("date_from") or (today - timedelta(days=90)).isoformat())
    raw_to = str(params.get("date_to") or today.isoformat())
    date_from = date.fromisoformat(raw_from[:10])
    date_to = date.fromisoformat(raw_to[:10])
    if date_from > date_to:
        date_from, date_to = date_to, date_from

    win_start = parse_hhmm(str(params.get("window_start", "09:15")))
    win_end = parse_hhmm(str(params.get("window_end", "12:30")))
    flatten_t = parse_hhmm(str(params.get("flatten_time", "17:55")))

    stop_mode = str(params.get("stop_mode", "atr"))  # "atr" or "fixed"
    stop_points_cfg = float(params.get("stop_points", 250.0 if spec.canonical == "WINFUT" else 8.0))
    atr_mult = float(params.get("atr_mult", 1.5))
    target_mode = str(params.get("target_mode", "rr"))  # "rr" or "fixed"
    target_rr = float(params.get("target_rr", 2.0))
    target_points_cfg = float(params.get("target_points", 500.0 if spec.canonical == "WINFUT" else 16.0))

    qty = max(spec.lot_step, int(params.get("qty", spec.lot_step)))
    initial_equity = float(params.get("initial_equity_brl", 1000.0))
    max_loss_trade_brl = float(params.get("max_loss_per_trade_brl", 50.0))
    daily_loss_limit = float(params.get("daily_loss_limit_brl", 100.0))
    max_trades_day = max(1, int(params.get("max_trades_per_day", 3)))

    daily_profit_lock_trigger = float(params.get("daily_profit_lock_trigger_brl", 0.0))
    daily_profit_lock_giveback = float(params.get("daily_profit_lock_giveback_brl", 50.0))
    breakeven_1r = bool(params.get("breakeven_1r", True))
    trailing_after_2r = bool(params.get("trailing_after_2r", False))
    cooldown_after_tp_min = max(0, int(params.get("cooldown_after_tp_min", 0)))

    adx_min = float(params.get("adx_min", 20.0))
    m15_filter = bool(params.get("m15_filter", True))
    rvol_min = float(params.get("rvol_min", 1.2))
    allow_short = bool(params.get("allow_short", True))

    bars, data_source = load_backtest_bars(symbol, mode, date_from, date_to)
    if len(bars) < 25:
        return {
            "ok": False,
            "error": "Dados históricos insuficientes para rodar o backtest no período escolhido.",
        }

    ind = _precompute_indicators(bars)
    ema9 = ind["ema9"]
    ema21 = ind["ema21"]
    vwap = ind["vwap"]
    atr14 = ind["atr14"]
    adx14 = ind["adx14"]
    rvol = ind["rvol"]
    m15_trend = ind["m15_trend"]

    trades: List[Dict[str, Any]] = []
    daily_pnl_map: Dict[str, float] = defaultdict(float)
    monthly_pnl_map: Dict[str, Dict[str, Any]] = {}

    equity = initial_equity
    peak_equity = initial_equity
    max_dd_brl = 0.0
    max_dd_pct = 0.0
    equity_curve: List[Dict[str, Any]] = [{"date": date_from.isoformat(), "equity": round(equity, 2)}]

    # Group bar indices by date
    bars_by_day: Dict[date, List[int]] = defaultdict(list)
    for idx, b in enumerate(bars):
        d = b.timestamp.date()
        if date_from <= d <= date_to:
            bars_by_day[d].append(idx)

    sessions = sorted(bars_by_day.keys())

    for d in sessions:
        day_idxs = bars_by_day[d]
        if len(day_idxs) < 6:
            continue

        open_dt, _ = session_bounds(d, spec.session_open, spec.session_close)
        or_end = open_dt + timedelta(minutes=15)
        or_bars_day: List[Bar] = []

        day_trades_count = 0
        day_realized_pnl = 0.0
        day_peak_pnl = 0.0
        day_locked = False
        cooldown_until: Optional[datetime] = None

        pos: Optional[Dict[str, Any]] = None

        for local_k, i in enumerate(day_idxs):
            b = bars[i]
            bt = b.timestamp.time()

            if open_dt <= b.timestamp < or_end:
                or_bars_day.append(b)

            # 1. Manage open position on this bar
            if pos is not None:
                side = pos["side"]
                entry = pos["entry_price"]
                sl = pos["stop_loss"]
                tp = pos["take_profit"]
                risk_pts = pos["risk_pts"]
                exit_price: Optional[float] = None
                exit_reason = ""

                # Conservative intrabar check: Stop-Loss checked before Take-Profit
                if side == "buy":
                    if b.low <= sl:
                        exit_price = sl
                        exit_reason = "STOP-LOSS (0x0 BE)" if pos["be_moved"] and abs(sl - entry) < 1e-6 else ("TRAILING PÓS-2R" if pos["trailing_active"] else "STOP-LOSS")
                    elif (not trailing_after_2r) and b.high >= tp:
                        exit_price = tp
                        exit_reason = "TAKE-PROFIT"
                else:
                    if b.high >= sl:
                        exit_price = sl
                        exit_reason = "STOP-LOSS (0x0 BE)" if pos["be_moved"] and abs(sl - entry) < 1e-6 else ("TRAILING PÓS-2R" if pos["trailing_active"] else "STOP-LOSS")
                    elif (not trailing_after_2r) and b.low <= tp:
                        exit_price = tp
                        exit_reason = "TAKE-PROFIT"

                # Optional Trailing post-2R management (when target hit triggers lock at +1.8R instead of closing)
                if exit_price is None and trailing_after_2r:
                    if side == "buy":
                        if b.high >= tp:
                            pos["trailing_active"] = True
                            lock_lvl = spec.round_to_tick(max(entry + risk_pts * 1.8, b.high - risk_pts * 0.8), "down")
                            if lock_lvl > pos["stop_loss"]:
                                pos["stop_loss"] = lock_lvl
                    else:
                        if b.low <= tp:
                            pos["trailing_active"] = True
                            lock_lvl = spec.round_to_tick(min(entry - risk_pts * 1.8, b.low + risk_pts * 0.8), "up")
                            if lock_lvl < pos["stop_loss"]:
                                pos["stop_loss"] = lock_lvl

                # Breakeven 1R management
                if exit_price is None and breakeven_1r and not pos["be_moved"]:
                    if side == "buy" and b.high >= entry + risk_pts:
                        pos["stop_loss"] = entry
                        pos["be_moved"] = True
                    elif side == "sell" and b.low <= entry - risk_pts:
                        pos["stop_loss"] = entry
                        pos["be_moved"] = True

                # EOD flatten
                if exit_price is None and (bt >= flatten_t or local_k == len(day_idxs) - 1):
                    exit_price = b.close
                    exit_reason = "FIM DO DIA (17:55)"

                if exit_price is not None:
                    pts = (exit_price - entry) if side == "buy" else (entry - exit_price)
                    pnl_brl = round(pts * spec.point_value_brl * qty, 2)
                    day_realized_pnl = round(day_realized_pnl + pnl_brl, 2)
                    day_peak_pnl = max(day_peak_pnl, day_realized_pnl)
                    equity = round(equity + pnl_brl, 2)
                    peak_equity = max(peak_equity, equity)
                    dd = peak_equity - equity
                    if dd > max_dd_brl:
                        max_dd_brl = round(dd, 2)
                        max_dd_pct = round((dd / peak_equity) * 100.0, 2) if peak_equity > 0 else 0.0

                    trades.append(
                        {
                            "date": d.isoformat(),
                            "entry_time": pos["entry_time"],
                            "exit_time": b.timestamp.strftime("%Y-%m-%d %H:%M"),
                            "side": side,
                            "strategy": pos["strategy"],
                            "qty": qty,
                            "entry_price": entry,
                            "exit_price": exit_price,
                            "points": round(pts, 2),
                            "pnl_brl": pnl_brl,
                            "reason": exit_reason,
                        }
                    )

                    if exit_reason in ("TAKE-PROFIT", "TRAILING PÓS-2R") and cooldown_after_tp_min > 0:
                        cooldown_until = b.timestamp + timedelta(minutes=cooldown_after_tp_min)

                    # Check daily stop loss or daily profit lock
                    if daily_loss_limit > 0 and day_realized_pnl <= -daily_loss_limit:
                        day_locked = True
                    if (
                        daily_profit_lock_trigger > 0
                        and day_peak_pnl >= daily_profit_lock_trigger
                        and (day_peak_pnl - day_realized_pnl) >= daily_profit_lock_giveback
                    ):
                        day_locked = True

                    pos = None
                continue  # Don't open another position on the exact same candle

            # 2. Check entry conditions when flat
            if day_locked or day_trades_count >= max_trades_day:
                continue
            if not (win_start <= bt <= win_end):
                continue
            if cooldown_until is not None and b.timestamp < cooldown_until:
                continue
            if local_k < 4:
                continue

            # Professional filters
            if adx_min > 0 and adx14[i] < adx_min:
                continue
            if rvol_min > 0 and rvol[i] < rvol_min:
                continue

            # Determine M5 trend
            if ema9[i] > ema21[i] and b.close > vwap[i]:
                trend = "ALTA"
            elif ema9[i] < ema21[i] and b.close < vwap[i]:
                trend = "BAIXA"
            else:
                trend = "LATERAL"

            prev3 = [bars[day_idxs[local_k - 3]], bars[day_idxs[local_k - 2]], bars[day_idxs[local_k - 1]]]
            prev3_high = max(x.high for x in prev3)
            prev3_low = min(x.low for x in prev3)
            prev_bar = bars[day_idxs[local_k - 1]]

            sig_side: Optional[str] = None
            sig_strat = ""

            # Signal 1: ORB 15m fresh breakout
            if len(or_bars_day) >= 3 and b.timestamp >= or_end:
                or_hi = max(x.high for x in or_bars_day)
                or_lo = min(x.low for x in or_bars_day)
                if b.close > or_hi and prev_bar.close <= or_hi:
                    sig_side = "buy"
                    sig_strat = "ORB 15m"
                elif allow_short and b.close < or_lo and prev_bar.close >= or_lo:
                    sig_side = "sell"
                    sig_strat = "ORB 15m"

            # Signal 2: Trend + VWAP continuation
            if sig_side is None:
                if trend == "ALTA" and b.close > prev3_high and b.close > b.open:
                    sig_side = "buy"
                    sig_strat = "Tendência + VWAP"
                elif allow_short and trend == "BAIXA" and b.close < prev3_low and b.close < b.open:
                    sig_side = "sell"
                    sig_strat = "Tendência + VWAP"

            if sig_side is None:
                continue

            # M15 multi-timeframe confirmation
            if m15_filter:
                expected_m15 = "ALTA" if sig_side == "buy" else "BAIXA"
                if m15_trend[i] != expected_m15:
                    continue

            # Compute Stop & Target
            if stop_mode == "fixed":
                stop_pts = max(spec.tick_size, spec.round_to_tick(stop_points_cfg, "down"))
            else:
                raw_pts = atr14[i] * atr_mult if atr14[i] > 0 else stop_points_cfg
                max_pts_by_risk = max_loss_trade_brl / (spec.point_value_brl * qty)
                min_pts = max(spec.tick_size * 4, 100.0 if spec.canonical == "WINFUT" else spec.tick_size * 6)
                stop_pts = max(spec.tick_size, spec.round_to_tick(max(min_pts, min(raw_pts, max_pts_by_risk)), "down"))

            if target_mode == "fixed":
                target_pts = max(spec.tick_size, spec.round_to_tick(target_points_cfg, "up"))
            else:
                target_pts = max(spec.tick_size, spec.round_to_tick(stop_pts * target_rr, "up"))

            entry_px = b.close
            sl_px = spec.round_to_tick(entry_px - stop_pts if sig_side == "buy" else entry_px + stop_pts, "nearest")
            tp_px = spec.round_to_tick(entry_px + target_pts if sig_side == "buy" else entry_px - target_pts, "nearest")

            pos = {
                "side": sig_side,
                "strategy": sig_strat,
                "entry_price": entry_px,
                "entry_time": b.timestamp.strftime("%Y-%m-%d %H:%M"),
                "stop_loss": sl_px,
                "take_profit": tp_px,
                "risk_pts": stop_pts,
                "be_moved": False,
                "trailing_active": False,
            }
            day_trades_count += 1

        # End of session accounting
        d_str = d.isoformat()
        daily_pnl_map[d_str] = day_realized_pnl
        m_key = d_str[:7]
        if m_key not in monthly_pnl_map:
            monthly_pnl_map[m_key] = {"month": m_key, "pnl_brl": 0.0, "trades": 0, "wins": 0, "losses": 0, "be": 0}
        monthly_pnl_map[m_key]["pnl_brl"] = round(monthly_pnl_map[m_key]["pnl_brl"] + day_realized_pnl, 2)
        equity_curve.append({"date": d_str, "equity": round(equity, 2), "day_pnl": day_realized_pnl})

    # Aggregate statistics
    total_trades = len(trades)
    wins = sum(1 for t in trades if t["pnl_brl"] > 0)
    losses = sum(1 for t in trades if t["pnl_brl"] < 0)
    bes = total_trades - wins - losses
    gross_profit = round(sum(t["pnl_brl"] for t in trades if t["pnl_brl"] > 0), 2)
    gross_loss = round(sum(abs(t["pnl_brl"]) for t in trades if t["pnl_brl"] < 0), 2)
    net_pnl = round(equity - initial_equity, 2)
    return_pct = round((net_pnl / initial_equity) * 100.0, 2) if initial_equity > 0 else 0.0
    win_rate = round((wins / total_trades) * 100.0, 1) if total_trades else 0.0
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)
    avg_win = round(gross_profit / wins, 2) if wins else 0.0
    avg_loss = round(gross_loss / losses, 2) if losses else 0.0
    payoff = round(avg_win / avg_loss, 2) if avg_loss > 0 else 0.0
    expectancy = round(net_pnl / total_trades, 2) if total_trades else 0.0

    pos_days = sum(1 for v in daily_pnl_map.values() if v > 0)
    neg_days = sum(1 for v in daily_pnl_map.values() if v < 0)
    flat_days = sum(1 for v in daily_pnl_map.values() if v == 0)

    for t in trades:
        mk = t["date"][:7]
        if mk in monthly_pnl_map:
            monthly_pnl_map[mk]["trades"] += 1
            if t["pnl_brl"] > 0:
                monthly_pnl_map[mk]["wins"] += 1
            elif t["pnl_brl"] < 0:
                monthly_pnl_map[mk]["losses"] += 1
            else:
                monthly_pnl_map[mk]["be"] += 1

    monthly = [monthly_pnl_map[k] for k in sorted(monthly_pnl_map.keys())]

    return {
        "ok": True,
        "symbol": spec.symbol,
        "data_source": data_source,
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "sessions_count": len(sessions),
        "bars_count": len(bars),
        "honesty_note": (
            "Backtest fiel barra a barra (5m) usando EMA9/EMA21/VWAP, M15, ADX14, RVOL, ORB 15m, Stop/Alvo, "
            "Breakeven 1R, Trailing e travas diárias. Atenção: o MT5 não armazena histórico antigo de Book DOM "
            "nem Times & Trades tick-a-tick, portanto o filtro de fluxo ao vivo entra como camada extra de proteção no pregão real."
        ),
        "summary": {
            "initial_equity_brl": initial_equity,
            "final_equity_brl": round(equity, 2),
            "net_pnl_brl": net_pnl,
            "return_pct": return_pct,
            "total_trades": total_trades,
            "wins": wins,
            "losses": losses,
            "breakevens": bes,
            "win_rate_pct": win_rate,
            "gross_profit_brl": gross_profit,
            "gross_loss_brl": gross_loss,
            "profit_factor": profit_factor,
            "max_drawdown_brl": max_dd_brl,
            "max_drawdown_pct": max_dd_pct,
            "avg_win_brl": avg_win,
            "avg_loss_brl": avg_loss,
            "payoff": payoff,
            "expectancy_brl": expectancy,
            "positive_days": pos_days,
            "negative_days": neg_days,
            "flat_days": flat_days,
        },
        "monthly": monthly,
        "equity_curve": equity_curve,
        "trades": list(reversed(trades))[:500],  # Most recent 500 trades for fast UI table
    }
