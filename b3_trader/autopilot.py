"""Intraday technical indicators, dynamic ATR stop, Breakeven 1R, and Autopilot engine for B3."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from .budget import size_position
from .calendar_b3 import BRT, is_trading_day, parse_hhmm, session_bounds
from .exit_plan import build_plan
from .instruments import InstrumentSpec, get_instrument
from .providers import Bar
from .risk import check_order
from .timemachine import run_timemachine


def calc_ema(values: List[float], period: int) -> List[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def calc_atr(bars: List[Bar], period: int = 14) -> float:
    if len(bars) < 2:
        return 0.0
    trs: List[float] = []
    for i in range(1, len(bars)):
        b = bars[i]
        prev = bars[i - 1]
        if b.timestamp.date() != prev.timestamp.date():
            # Do not let overnight B3 gaps artificially inflate intraday ATR
            tr = b.high - b.low
        else:
            tr = max(b.high - b.low, abs(b.high - prev.close), abs(b.low - prev.close))
        trs.append(tr)
    window = trs[-period:] if len(trs) >= period else trs
    return sum(window) / len(window)


def calc_vwap(day_bars: List[Bar]) -> List[float]:
    out: List[float] = []
    cum_pv = 0.0
    cum_v = 0.0
    for b in day_bars:
        typical = (b.high + b.low + b.close) / 3.0
        vol = b.volume if b.volume > 0 else 1.0
        cum_pv += typical * vol
        cum_v += vol
        out.append(cum_pv / cum_v)
    return out


def calc_adx(bars: List[Bar], period: int = 14) -> float:
    """Compute Wilder's ADX(14) trend-strength indicator ignoring overnight gaps."""
    if len(bars) < period + 2:
        return 0.0
    trs: List[float] = []
    plus_dms: List[float] = []
    minus_dms: List[float] = []
    for i in range(1, len(bars)):
        cur, prev = bars[i], bars[i - 1]
        if cur.timestamp.date() != prev.timestamp.date():
            # Ignore overnight B3 gap in directional movement and true range
            tr = cur.high - cur.low
            plus_dm = 0.0
            minus_dm = 0.0
        else:
            up_move = cur.high - prev.high
            down_move = prev.low - cur.low
            plus_dm = up_move if (up_move > down_move and up_move > 0) else 0.0
            minus_dm = down_move if (down_move > up_move and down_move > 0) else 0.0
            tr = max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close))
        trs.append(tr)
        plus_dms.append(plus_dm)
        minus_dms.append(minus_dm)

    if len(trs) < period:
        return 0.0

    # Wilder smoothing
    sm_tr = sum(trs[:period])
    sm_pdm = sum(plus_dms[:period])
    sm_mdm = sum(minus_dms[:period])
    dxs: List[float] = []

    for i in range(period, len(trs)):
        sm_tr = sm_tr - (sm_tr / period) + trs[i]
        sm_pdm = sm_pdm - (sm_pdm / period) + plus_dms[i]
        sm_mdm = sm_mdm - (sm_mdm / period) + minus_dms[i]
        if sm_tr <= 0:
            continue
        pdi = 100.0 * (sm_pdm / sm_tr)
        mdi = 100.0 * (sm_mdm / sm_tr)
        denom = pdi + mdi
        if denom > 0:
            dxs.append(100.0 * abs(pdi - mdi) / denom)

    if not dxs:
        return 0.0
    adx = sum(dxs[:period]) / min(period, len(dxs))
    for dx in dxs[period:]:
        adx = ((adx * (period - 1)) + dx) / period
    return round(adx, 2)


def analyze_m15_trend(bars: List[Bar]) -> str:
    """Aggregate 5m bars into 15-minute candles and classify M15 trend (ALTA/BAIXA/LATERAL)."""
    if len(bars) < 30:
        return "LATERAL"
    buckets: Dict[Tuple[int, int, int, int, int], List[Bar]] = {}
    for b in bars[-180:]:
        slot_min = (b.timestamp.minute // 15) * 15
        key = (b.timestamp.year, b.timestamp.month, b.timestamp.day, b.timestamp.hour, slot_min)
        buckets.setdefault(key, []).append(b)
    m15_closes = [grp[-1].close for _, grp in sorted(buckets.items())]
    if len(m15_closes) < 10:
        return "LATERAL"
    ema9 = calc_ema(m15_closes, 9)[-1]
    ema21 = calc_ema(m15_closes, 21)[-1]
    last_c = m15_closes[-1]
    if ema9 > ema21 and last_c >= ema9:
        return "ALTA"
    if ema9 < ema21 and last_c <= ema9:
        return "BAIXA"
    return "LATERAL"


def calc_rvol(bars: List[Bar], period: int = 20) -> float:
    """Compute relative volume of the latest completed candle vs 20-bar average."""
    if len(bars) < 5:
        return 1.0
    completed = bars[:-1] if len(bars) >= 6 else bars
    last_vol = completed[-1].volume
    window = [b.volume for b in completed[-(period + 1):-1] if b.volume > 0]
    if not window or last_vol <= 0:
        return 1.0
    avg_vol = sum(window) / len(window)
    return round(last_vol / avg_vol, 2) if avg_vol > 0 else 1.0


def choose_dynamic_stop_pts(
    spec: InstrumentSpec,
    bars: List[Bar],
    max_loss_per_trade_brl: float,
    atr_mult: float = 1.5,
) -> float:
    """Compute a volatility-adapted stop in points, bounded by the user's BRL risk limit."""
    atr = calc_atr(bars, period=14)
    raw_pts = atr * atr_mult if atr > 0 else (200.0 if spec.canonical == "WINFUT" else 8.0)

    # Hard risk ceiling for 1 minimum lot so the trade never gets refused for wide stop
    max_pts_by_risk = max_loss_per_trade_brl / (spec.point_value_brl * spec.lot_step)
    min_pts = max(spec.tick_size * 4, 100.0 if spec.canonical == "WINFUT" else spec.tick_size * 6)
    clamped = max(min_pts, min(raw_pts, max_pts_by_risk))
    return max(spec.tick_size, spec.round_to_tick(clamped, "down"))


def analyze_intraday_context(
    symbol: str,
    bars: List[Bar],
    dt_now: datetime,
    cfg: Dict[str, Any],
) -> Dict[str, Any]:
    """Compute live indicators (EMA9, EMA21, VWAP, ATR14, ADX14, M15, RVOL) and fresh signals."""
    spec = get_instrument(symbol)
    today = dt_now.date()
    day_bars = [b for b in bars if b.timestamp.date() == today]
    recent = bars[-60:] if len(bars) >= 60 else bars
    closes = [b.close for b in recent]

    ema9_series = calc_ema(closes, 9)
    ema21_series = calc_ema(closes, 21)
    vwap_series = calc_vwap(day_bars) if day_bars else []
    atr14 = round(calc_atr(recent, 14), 2)
    adx14 = calc_adx(bars[-90:] if len(bars) >= 90 else bars, 14)
    m15_trend = analyze_m15_trend(bars)
    rvol = calc_rvol(bars, 20)
    dyn_stop_pts = choose_dynamic_stop_pts(spec, recent, float(cfg["max_loss_per_trade_brl"]))

    ema9 = round(ema9_series[-1], 2) if ema9_series else 0.0
    ema21 = round(ema21_series[-1], 2) if ema21_series else 0.0
    vwap = round(vwap_series[-1], 2) if vwap_series else (closes[-1] if closes else 0.0)
    last_close = closes[-1] if closes else 0.0

    if ema9 > ema21 and last_close > vwap:
        trend = "ALTA"
    elif ema9 < ema21 and last_close < vwap:
        trend = "BAIXA"
    else:
        trend = "LATERAL"

    # Detect fresh Pullback na Tendência (EMA9 / EMA21 / VWAP) + Anti-Lateralidade + Anti-Esticamento
    signal: Optional[Dict[str, Any]] = None
    stretch_atr_val = 0.0
    ema_sep_atr_val = 0.0
    max_stretch_atr = float(cfg.get("pullback_max_stretch_atr", 1.2))
    min_ema_sep_atr = float(cfg.get("pullback_min_ema_sep_atr", 0.35))
    completed = day_bars[:-1] if len(day_bars) >= 4 else day_bars
    if len(completed) >= 3 and len(ema9_series) >= 5 and len(ema21_series) >= 5:
        last_done = completed[-1]
        prev_done = completed[-2]
        # Indicator values aligned with last completed candle
        idx_done = -2 if len(day_bars) >= 4 else -1
        e9 = ema9_series[idx_done]
        e21 = ema21_series[idx_done]
        e21_prev3 = ema21_series[idx_done - 3]
        vw = vwap_series[-2] if (len(vwap_series) >= 2 and len(day_bars) >= 4) else (vwap_series[-1] if vwap_series else last_done.close)
        atr_ref = atr14 if atr14 > 0 else (150.0 if spec.canonical == "WINFUT" else 6.0)
        touch_tol = atr_ref * 0.25
        stretch_atr_val = round(abs(last_done.close - e9) / max(1e-6, atr_ref), 2)
        ema_sep_atr_val = round(abs(e9 - e21) / max(1e-6, atr_ref), 2)
        allow_short = cfg["allow_short_futures"] if spec.asset_class == "future" else cfg["allow_short_stocks"]

        # Anti-Lateralidade: médias precisam estar realmente abertas (não emboladas na horizontal)
        if ema_sep_atr_val >= min_ema_sep_atr:
            # Pullback de COMPRA: EMA9 > EMA21, EMA21 subindo, fechamento > VWAP, recuou na zona e retomou alta
            if e9 > e21 and e21 > e21_prev3 and last_done.close > vw:
                touched_zone = (
                    last_done.low <= (e9 + touch_tol)
                    or prev_done.low <= (e9 + touch_tol)
                    or last_done.low <= e21
                    or last_done.low <= vw
                )
                resumed_up = last_done.close > last_done.open and last_done.close > e9
                if touched_zone and resumed_up and stretch_atr_val <= max_stretch_atr:
                    signal = {
                        "strategy": "Pullback Tendência",
                        "side": "buy",
                        "price": last_done.close,
                        "bar_time": last_done.timestamp.strftime("%Y-%m-%d %H:%M"),
                        "reason": (
                            f"Pullback de ALTA na zona EMA9/EMA21/VWAP com médias abertas "
                            f"(sep {ema_sep_atr_val:.2f}x ATR, esticamento {stretch_atr_val:.2f}x ATR)."
                        ),
                    }

            # Pullback de VENDA: EMA9 < EMA21, EMA21 caindo, fechamento < VWAP, repicou na zona e retomou baixa
            elif allow_short and e9 < e21 and e21 < e21_prev3 and last_done.close < vw:
                touched_zone = (
                    last_done.high >= (e9 - touch_tol)
                    or prev_done.high >= (e9 - touch_tol)
                    or last_done.high >= e21
                    or last_done.high >= vw
                )
                resumed_dn = last_done.close < last_done.open and last_done.close < e9
                if touched_zone and resumed_dn and stretch_atr_val <= max_stretch_atr:
                    signal = {
                        "strategy": "Pullback Tendência",
                        "side": "sell",
                        "price": last_done.close,
                        "bar_time": last_done.timestamp.strftime("%Y-%m-%d %H:%M"),
                        "reason": (
                            f"Pullback de BAIXA na zona EMA9/EMA21/VWAP com médias abertas "
                            f"(sep {ema_sep_atr_val:.2f}x ATR, esticamento {stretch_atr_val:.2f}x ATR)."
                        ),
                    }

    return {
        "trend": trend,
        "ema9": ema9,
        "ema21": ema21,
        "vwap": vwap,
        "atr14": atr14,
        "adx14": adx14,
        "m15_trend": m15_trend,
        "rvol": rvol,
        "stretch_atr": stretch_atr_val,
        "ema_sep_atr": ema_sep_atr_val,
        "dynamic_stop_pts": dyn_stop_pts,
        "signal": signal,
        "ema9_tail": [round(x, 2) for x in ema9_series[-45:]],
        "ema21_tail": [round(x, 2) for x in ema21_series[-45:]],
    }


def apply_breakeven_1r(
    bridge: Any,
    symbol: str,
    last_price: float,
    enabled: bool = True,
) -> Optional[Dict[str, Any]]:
    """Move open position's stop-loss to entry price (0x0) once price advances >= 1R."""
    if not enabled:
        return None
    spec = get_instrument(symbol)
    st = bridge._load_state()
    changed = False
    event: Optional[Dict[str, Any]] = None

    for pos in st.get("positions", []):
        if pos["canonical"] != spec.canonical or pos.get("breakeven_moved"):
            continue
        entry = float(pos["entry_price"])
        sl = float(pos["stop_loss_price"])
        side = pos["side"]
        risk_pts = abs(entry - sl)
        if risk_pts <= 0:
            continue
        moved_pts = (last_price - entry) if side == "buy" else (entry - last_price)
        if moved_pts >= risk_pts:
            pos["stop_loss_price"] = entry
            pos["breakeven_moved"] = True
            changed = True
            event = {
                "symbol": pos["symbol"],
                "new_stop": entry,
                "message": f"Breakeven (1R) ativado em {pos['symbol']}: Stop movido para {entry} (risco R$ 0,00).",
            }
            st.setdefault("orders_log", []).insert(
                0,
                {
                    "id": f"BE-{pos['id'][-4:]}",
                    "time_brt": datetime.now(BRT).strftime("%Y-%m-%d %H:%M:%S BRT"),
                    "symbol": pos["symbol"],
                    "side": side,
                    "qty": pos["qty"],
                    "price": entry,
                    "status": "BREAKEVEN 1R (STOP NO 0x0)",
                    "pnl_brl": 0.0,
                },
            )
    if changed:
        bridge._save_state(st)
    return event


def _minutes_since_last_tp(st: Dict[str, Any], dt_now: datetime) -> Optional[float]:
    """Return minutes elapsed since the most recent TAKE-PROFIT trade on the same day, if any."""
    today_prefix = dt_now.strftime("%Y-%m-%d")
    for item in st.get("orders_log", []):
        status_up = str(item.get("status", "")).upper()
        if "TAKE-PROFIT" not in status_up:
            continue
        ts_raw = str(item.get("time_brt", ""))
        if not ts_raw.startswith(today_prefix):
            continue
        try:
            # Formats like "2026-12-01 11:27:47 BRT" or "2026-12-01 11:27:47"
            clean = ts_raw.replace(" BRT", "").strip()[:19]
            tp_dt = datetime.strptime(clean, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BRT)
            delta = (dt_now - tp_dt).total_seconds() / 60.0
            if delta >= 0:
                return delta
        except Exception:
            continue
    return None


def run_autopilot_step(
    bridge: Any,
    symbol: str,
    mode: str,
    bars: List[Bar],
    dt_now: datetime,
    cfg: Dict[str, Any],
    context: Dict[str, Any],
    news_status: Optional[Dict[str, Any]] = None,
    institutional: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run one autonomous Pullback na Tendência robot cycle (EOD flatten, News blackout, Cooldown pós-TP, 1.5R target)."""
    spec = get_instrument(symbol)
    st = bridge._load_state()
    open_pos = [p for p in st.get("positions", []) if p["canonical"] == spec.canonical]
    be_enabled = bool(cfg.get("breakeven_at_1r", False))

    # 1. Always manage open positions (optional Breakeven + flat_by auto-close)
    if open_pos and bars:
        be_evt = apply_breakeven_1r(
            bridge,
            symbol,
            last_price=bars[-1].close,
            enabled=be_enabled,
        )
        flat_str = cfg["futures_flat_by"] if spec.asset_class == "future" else cfg["stocks_flat_by"]
        if dt_now.time() >= parse_hhmm(flat_str):
            bridge.flatten_all(symbol, mode=mode, current_price=bars[-1].close)
            return {"active": bool(cfg.get("autopilot_enabled", False)), "action": "flattened_eod", "message": f"Zeragem automática às {flat_str} BRT executada."}
        if be_evt:
            return {"active": bool(cfg.get("autopilot_enabled", False)), "action": "breakeven", "message": be_evt["message"]}
        be_txt = ("ATIVADO" if open_pos[0].get("breakeven_moved") else "armado") if be_enabled else "DESLIGADO"
        return {
            "active": bool(cfg.get("autopilot_enabled", False)),
            "action": "managing",
            "message": f"Monitorando operação aberta (Alvo {cfg.get('target_rr', 1.5):g}R | Breakeven: {be_txt}).",
        }

    # 2. If Autopilot is OFF, just report clean Pullback context
    if not cfg.get("autopilot_enabled", False):
        return {
            "active": False,
            "action": "idle",
            "message": (
                f"Robô em pausa. Estratégia: Pullback na Tendência (EMA9/EMA21/VWAP) | "
                f"Tendência: {context['trend']} | Stop ATR: {context['dynamic_stop_pts']} pts | Alvo: {cfg.get('target_rr', 1.5):g}R."
            ),
        }

    # 3. Safety gate for live real-money autopilot
    if mode == "mt5" and (cfg.get("paper", True) or not cfg.get("allow_live_autopilot", False)):
        return {
            "active": False,
            "action": "blocked_live",
            "message": "Robô bloqueado em Conta REAL por segurança (use 'MT5 Ao Vivo + Paper Local' ou libere allow_live_autopilot no config.json).",
        }

    # 4. News blackout filter (High Impact USD/BRL ±15m)
    if cfg.get("news_blackout_enabled", True) and news_status and news_status.get("blocked"):
        return {
            "active": True,
            "action": "blocked_news",
            "message": str(news_status.get("summary", "Blackout de notícia de alto impacto ativo.")),
        }

    # 5. Check trading day & entry window
    trading_day, reason = is_trading_day(dt_now.date())
    if not trading_day:
        return {"active": True, "action": "closed", "message": f"Robô aguardando pregão ({reason})."}

    entries_from = cfg.get("futures_entries_from", "09:15") if spec.asset_class == "future" else cfg.get("stocks_entries_from", "10:15")
    no_entries = cfg["futures_no_entries_after"] if spec.asset_class == "future" else cfg["stocks_no_entries_after"]
    if dt_now.time() < parse_hhmm(entries_from):
        return {"active": True, "action": "before_window", "message": f"Aguardando abertura da janela ({entries_from}–{no_entries} BRT)."}
    if dt_now.time() > parse_hhmm(no_entries):
        return {"active": True, "action": "after_window", "message": f"Janela de entradas encerrada ({entries_from}–{no_entries} BRT)."}

    # 6. Cooldown pós-Take-Profit (default 15 min)
    cooldown_min = int(cfg.get("cooldown_after_tp_min", 15))
    if cooldown_min > 0:
        mins_tp = _minutes_since_last_tp(st, dt_now)
        if mins_tp is not None and mins_tp < cooldown_min:
            rem = max(1, int(cooldown_min - mins_tp))
            return {
                "active": True,
                "action": "cooldown_tp",
                "message": f"Cooldown pós-Take-Profit ativo: aguardando {rem} min para evitar entrada esticada.",
            }

    sig = context.get("signal")
    if not sig:
        return {
            "active": True,
            "action": "scanning",
            "message": (
                f"Robô ativo (Pullback na Tendência) monitorando {spec.symbol} — "
                f"Tendência: {context['trend']} | Esticamento: {context.get('stretch_atr', 0):.2f}x ATR. Aguardando recuo na EMA9/EMA21/VWAP."
            ),
        }

    # Prevent duplicate entry on the same candle
    sig_key = f"{spec.canonical}:{sig['bar_time']}:{sig['side']}"
    if st.get("last_autopilot_signal") == sig_key:
        return {
            "active": True,
            "action": "waiting_next",
            "message": f"Sinal {sig['strategy']} ({sig['side'].upper()}) já avaliado neste candle. Aguardando próximo.",
        }

    # 7. Build plan with dynamic ATR stop and 1.5R target (Breakeven OFF by default)
    stop_pts = context["dynamic_stop_pts"] if cfg.get("dynamic_atr_stop", True) else 250.0
    target_mult = float(cfg.get("target_rr", cfg.get("min_rr", 1.5)))
    plan = build_plan(
        symbol=spec.symbol,
        side=sig["side"],
        entry_price=bars[-1].close,
        stop_rule=f"points:{stop_pts}",
        target_rule=f"{target_mult:g}R",
        config_path=bridge.config_path,
    )

    # 8. Size + Risk check + Execute automatically
    sized = size_position(plan, config_path=bridge.config_path)
    if sized.get("status") != "sized":
        return {"active": True, "action": "refused_budget", "message": f"Robô recusou entrada: {sized.get('reason')}"}

    order = sized["orders"][0]
    verdict = check_order(
        order,
        cfg=cfg,
        dt_now=dt_now,
        used_daily_risk_brl=bridge.effective_daily_risk_brl(st),
        trades_today=int(st["trades_today"]),
        ignore_daily_limits=(mode != "mt5" and bool(cfg.get("paper_unlimited_daily", False))),
    )
    if verdict["verdict"] != "PASS":
        return {"active": True, "action": "blocked_risk", "message": "Robô bloqueado pelo risco: " + " | ".join(verdict["reasons"])}

    res = bridge.execute_order(order, mode=mode, confirmed=True, now_override=dt_now.strftime("%Y-%m-%d %H:%M"))
    st2 = bridge._load_state()
    st2["last_autopilot_signal"] = sig_key
    bridge._save_state(st2)

    if res.get("ok"):
        return {
            "active": True,
            "action": "executed",
            "order_id": res["order_id"],
            "message": f"🤖 ROBÔ EXECUTOU {order['side'].upper()} {order['qty']} {spec.symbol} @ {order['entry_price']} (Stop {order['stop_loss_price']} / Alvo {order['take_profit_price']}) [{sig['strategy']}]!",
        }
    return {"active": True, "action": "error", "message": f"Falha na execução automática: {res.get('error')}"}
