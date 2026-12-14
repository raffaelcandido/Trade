"""Unit and end-to-end tests for b3_trader (WINFUT, WDOFUT, DOLFUT, and B3 stocks)."""

from __future__ import annotations

import random
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

from b3_trader.budget import size_position
from b3_trader.calendar_b3 import BRT, market_status, now_brt
from b3_trader.cli import main as cli_main
from b3_trader.config import DEFAULT_CONFIG, save_json
from b3_trader.entry import evaluate_entry
from b3_trader.exit_plan import build_plan
from b3_trader.instruments import get_instrument, yahoo_symbol_for
from b3_trader.providers import Bar, load_bars_csv
from b3_trader.risk import check_order
from b3_trader.timemachine import run_timemachine


def _make_synthetic_sessions(
    start_price: float,
    tick: float,
    n_days: int = 25,
    seed: int = 7,
    open_hour: int = 9,
    final_day_breakout: str = "buy",
) -> tuple[list[Bar], date]:
    """Generate deterministic 5-minute B3 sessions (09:00-18:00 BRT) for testing."""
    rng = random.Random(seed)
    bars: list[Bar] = []
    cur_date = date(2026, 9, 1)
    generated = 0
    last_date = cur_date

    while generated < n_days:
        if cur_date.weekday() < 5 and cur_date != date(2026, 9, 7):
            is_last = generated == n_days - 1
            price = start_price
            dt = datetime(cur_date.year, cur_date.month, cur_date.day, open_hour, 0, tzinfo=BRT)
            for i in range(108):  # 9 hours of 5m bars
                if is_last and i < 3:
                    # Clean opening range
                    o = start_price
                    h = start_price + 10 * tick
                    l = start_price - 10 * tick
                    c = start_price
                elif is_last and i == 3:
                    # Breakout candle right after 15m OR
                    if final_day_breakout == "buy":
                        o = start_price + 5 * tick
                        h = start_price + 20 * tick
                        l = start_price + 2 * tick
                        c = start_price + 15 * tick
                    else:
                        o = start_price - 5 * tick
                        h = start_price - 2 * tick
                        l = start_price - 20 * tick
                        c = start_price - 15 * tick
                else:
                    move = rng.choice([-4, -3, -2, -1, 0, 1, 2, 3, 4]) * tick
                    o = price
                    c = max(tick, round((o + move) / tick) * tick)
                    h = max(o, c) + rng.randint(1, 3) * tick
                    l = max(tick, min(o, c) - rng.randint(1, 3) * tick)
                bars.append(Bar(timestamp=dt, open=o, high=h, low=l, close=c, volume=1000.0))
                price = c
                dt += timedelta(minutes=5)
            last_date = cur_date
            generated += 1
        cur_date += timedelta(days=1)

    return bars, last_date


class TestInstruments(unittest.TestCase):
    def test_winfut_and_contract_codes(self) -> None:
        win = get_instrument("WINFUT")
        self.assertEqual(win.canonical, "WINFUT")
        self.assertEqual(win.tick_size, 5.0)
        self.assertEqual(win.point_value_brl, 0.20)
        self.assertEqual(win.tick_value_brl, 1.0)
        self.assertEqual(win.lot_step, 1)
        self.assertEqual(win.round_to_tick(128432.0, "down"), 128430.0)
        self.assertEqual(win.round_to_tick(128432.0, "up"), 128435.0)
        self.assertEqual(get_instrument("WINZ26").canonical, "WINFUT")
        self.assertEqual(get_instrument("WIN$N").canonical, "WINFUT")

    def test_dolfut_and_wdofut(self) -> None:
        wdo = get_instrument("WDOFUT")
        self.assertEqual(wdo.tick_size, 0.5)
        self.assertEqual(wdo.point_value_brl, 10.0)
        self.assertEqual(wdo.lot_step, 1)

        dol = get_instrument("DOLFUT")
        self.assertEqual(dol.tick_size, 0.5)
        self.assertEqual(dol.point_value_brl, 50.0)
        self.assertEqual(dol.lot_step, 5)
        self.assertEqual(dol.round_to_tick(5432.3, "up"), 5432.5)
        self.assertEqual(dol.round_to_tick(5432.3, "down"), 5432.0)

    def test_b3_stocks_and_yahoo_mapping(self) -> None:
        petr = get_instrument("PETR4")
        self.assertEqual(petr.asset_class, "stock")
        self.assertEqual(petr.lot_step, 100)
        self.assertEqual(yahoo_symbol_for("PETR4"), "PETR4.SA")
        self.assertEqual(get_instrument("PETR4F").lot_step, 1)
        self.assertEqual(yahoo_symbol_for("PETR4F"), "PETR4.SA")
        self.assertEqual(get_instrument("BOVA11").lot_step, 1)
        self.assertEqual(yahoo_symbol_for("IBOV"), "^BVSP")


class TestCalendarB3(unittest.TestCase):
    def test_holidays_and_ash_wednesday(self) -> None:
        # Dia da Consciência Negra (feriado nacional / B3)
        st_hol = market_status(now_brt("2026-11-20 11:00"), "09:00", "18:25")
        self.assertFalse(st_hol["open"])
        self.assertIn("Consciência Negra", str(st_hol["reason"]))

        # Quarta-feira de Cinzas: abre às 13:00 BRT
        st_pre = market_status(now_brt("2026-02-18 11:30"), "09:00", "18:25")
        self.assertFalse(st_pre["open"])
        self.assertEqual(st_pre["session_open"], "13:00")

        st_open = market_status(now_brt("2026-02-18 13:05"), "09:00", "18:25")
        self.assertTrue(st_open["open"])


class TestCsvProvider(unittest.TestCase):
    def test_profitchart_brazilian_csv(self) -> None:
        content = (
            "Data;Hora;Abertura;Máxima;Mínima;Fechamento;Volume\n"
            "24/11/2026;09:00;128.400,00;128.500,00;128.350,00;128.450,00;15000\n"
            "24/11/2026;09:05;128.450,00;128.550,00;128.420,00;128.525,00;12000\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "win.csv"
            p.write_text(content, encoding="utf-8")
            bars = load_bars_csv(p)
            self.assertEqual(len(bars), 2)
            self.assertEqual(bars[0].open, 128400.0)
            self.assertEqual(bars[1].close, 128525.0)
            self.assertEqual(bars[0].timestamp.tzinfo, BRT)


class TestEndToEndPipelines(unittest.TestCase):
    def test_winfut_long_full_pipeline(self) -> None:
        bars, last_day = _make_synthetic_sessions(128000.0, tick=5.0, n_days=22, final_day_breakout="buy")
        now_str = f"{last_day.isoformat()} 09:25"

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            entry_path = Path(td) / "entry.json"
            save_json(cfg_path, DEFAULT_CONFIG)

            entry = evaluate_entry("WINFUT", bars, setup="orb", side="both", now_override=now_str, config_path=cfg_path)
            self.assertEqual(entry["status"], "triggered")
            self.assertEqual(entry["side"], "buy")
            self.assertEqual(entry["entry_price"], 128075.0)
            save_json(entry_path, entry)

            plan = build_plan(stop_rule="or-mid", target_rule="2R", entry_path=entry_path, config_path=cfg_path)
            self.assertEqual(plan["stop_price"], 128000.0)
            self.assertEqual(plan["risk_pts"], 75.0)
            self.assertEqual(plan["risk_per_unit_brl"], 15.0)  # 75 * R$0.20
            self.assertEqual(plan["target_price"], 128225.0)
            self.assertEqual(plan["rr"], 2.0)

            tm = run_timemachine(plan, bars, replays=1000, seed=42, min_sessions=10)
            self.assertEqual(tm["replays"], 1000)
            self.assertAlmostEqual(
                tm["target_first_pct"] + tm["stop_first_pct"] + tm["open_at_flat_by_pct"], 100.0, delta=0.3
            )

            sized = size_position(plan, config_path=cfg_path)
            self.assertEqual(sized["status"], "sized")
            order = sized["orders"][0]
            # max_loss = 150 / 15 = 10 contracts (also equals max_contracts=10)
            self.assertEqual(order["qty"], 10)
            self.assertEqual(order["max_loss_brl"], 150.0)

            verdict = check_order(order, DEFAULT_CONFIG, now_brt(now_str))
            self.assertEqual(verdict["verdict"], "PASS")

    def test_dolfut_short_and_risk_blocks(self) -> None:
        bars, last_day = _make_synthetic_sessions(5500.0, tick=0.5, n_days=20, final_day_breakout="sell")
        now_str = f"{last_day.isoformat()} 09:25"

        with tempfile.TemporaryDirectory() as td:
            cfg = dict(DEFAULT_CONFIG)
            cfg["account_equity_brl"] = 50000.0
            cfg["max_loss_per_trade_brl"] = 2500.0
            cfg["daily_loss_limit_brl"] = 5000.0
            cfg_path = Path(td) / "config.json"
            entry_path = Path(td) / "entry.json"
            save_json(cfg_path, cfg)

            entry = evaluate_entry("DOLFUT", bars, setup="orb", side="both", now_override=now_str, config_path=cfg_path)
            self.assertEqual(entry["status"], "triggered")
            self.assertEqual(entry["side"], "sell")
            save_json(entry_path, entry)

            plan = build_plan(stop_rule="or-mid", target_rule="2R", entry_path=entry_path, config_path=cfg_path)
            # Entry 5492.5, stop 5500.0 -> 7.5 pts * R$50 = R$375/contract -> 5 contracts = R$1875
            self.assertEqual(plan["side"], "sell")
            self.assertGreater(plan["stop_price"], plan["entry_price"])
            self.assertLess(plan["target_price"], plan["entry_price"])

            sized = size_position(plan, config_path=cfg_path)
            self.assertEqual(sized["status"], "sized")
            order = sized["orders"][0]
            self.assertEqual(order["qty"], 5)  # DOLFUT minimum lot_step is 5

            # PASS inside window
            v_pass = check_order(order, cfg, now_brt(now_str))
            self.assertEqual(v_pass["verdict"], "PASS")

            # BLOCK after entry window (17:45 BRT)
            v_late = check_order(order, cfg, now_brt(f"{last_day.isoformat()} 17:45"))
            self.assertEqual(v_late["verdict"], "BLOCK")

            # Reduce-only flatten order is NEVER blocked by late window
            flatten_order = dict(order, side="buy", reduce_only=True)
            v_flat = check_order(flatten_order, cfg, now_brt(f"{last_day.isoformat()} 17:50"))
            self.assertEqual(v_flat["verdict"], "PASS")

    def test_cli_status_smoke(self) -> None:
        rc = cli_main(["status", "WINFUT", "--now", "2026-11-24 10:30"])
        self.assertEqual(rc, 0)


class TestWebDashboardAndExecutor(unittest.TestCase):
    def test_dashboard_plan_order_and_flatten_flow(self) -> None:
        from b3_trader.web import B3DashboardApp

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            state_path = Path(td) / "broker.json"
            cfg = dict(DEFAULT_CONFIG)
            cfg["account_equity_brl"] = 1000.0
            cfg["max_loss_per_trade_brl"] = 50.0
            cfg["daily_loss_limit_brl"] = 100.0
            cfg["min_rr"] = 2.0
            save_json(cfg_path, cfg)

            app = B3DashboardApp(config_path=cfg_path, state_path=state_path)
            st = app.get_state(symbol="WINFUT", mode="sim")
            self.assertEqual(st["canonical"], "WINFUT")
            self.assertGreater(len(st["chart_bars"]), 10)

            plan_res = app.compute_plan(
                {
                    "symbol": "WINFUT",
                    "mode": "sim",
                    "side": "buy",
                    "entry_price": st["last_price"],
                    "stop_rule": "points:200",
                    "target_rule": "2R",
                    "now_override": st["effective_now_brt"],
                }
            )
            self.assertTrue(plan_res["ok"])
            self.assertEqual(plan_res["verdict"]["verdict"], "PASS")
            order = plan_res["budget"]["orders"][0]
            self.assertEqual(order["qty"], 1)

            # Unconfirmed order must be rejected
            rej = app.place_order({"order": order, "mode": "sim", "confirmed": False, "now_override": st["effective_now_brt"]})
            self.assertFalse(rej["ok"])

            # Confirmed order executes in simulator
            ok = app.place_order({"order": order, "mode": "sim", "confirmed": True, "now_override": st["effective_now_brt"]})
            self.assertTrue(ok["ok"])

            # Time Machine runs cleanly
            tm = app.run_tm({"symbol": "WINFUT", "mode": "sim", "plan": plan_res["plan"], "replays": 500})
            self.assertTrue(tm["ok"])
            self.assertEqual(tm["timemachine"]["replays"], 500)

            # Flatten closes open position
            flat = app.flatten({"symbol": "WINFUT", "mode": "sim", "current_price": st["last_price"] + 100})
            self.assertEqual(flat["count"], 1)

    def test_mt5_paper_live_bar_sync_triggers_tp(self) -> None:
        from b3_trader.mt5_executor import BrokerBridge

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            state_path = Path(td) / "broker.json"
            cfg = dict(DEFAULT_CONFIG)
            cfg["account_equity_brl"] = 1000.0
            cfg["max_loss_per_trade_brl"] = 50.0
            cfg["daily_loss_limit_brl"] = 100.0
            cfg["min_rr"] = 2.0
            save_json(cfg_path, cfg)

            bridge = BrokerBridge(config_path=cfg_path, state_path=state_path)
            order = {
                "symbol": "WINFUT",
                "side": "buy",
                "qty": 1,
                "entry_price": 128500.0,
                "stop_loss_price": 128300.0,
                "take_profit_price": 128900.0,
                "reduce_only": False,
            }
            res = bridge.execute_order(order, mode="mt5_paper", confirmed=True, now_override="2026-11-25 10:30")
            self.assertTrue(res["ok"])
            self.assertTrue(res["order_id"].startswith("PAPER-"))

            # Simulate a live BTG MT5 bar that hits Take-Profit (128900)
            live_bar = Bar(
                timestamp=now_brt("2026-11-25 10:45"),
                open=128750.0,
                high=128950.0,
                low=128700.0,
                close=128920.0,
                volume=12000.0,
            )
            closed = bridge.sync_positions_with_bar("WINFUT", live_bar)
            self.assertEqual(len(closed), 1)
            self.assertEqual(closed[0]["status"], "FECHADO (TAKE-PROFIT)")
            self.assertEqual(closed[0]["pnl_brl"], 80.0)

    def test_autopilot_dynamic_atr_and_breakeven_1r(self) -> None:
        from b3_trader.autopilot import analyze_intraday_context, apply_breakeven_1r
        from b3_trader.mt5_executor import BrokerBridge

        bars, last_day = _make_synthetic_sessions(170000.0, tick=5.0, n_days=15, final_day_breakout="buy")
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            state_path = Path(td) / "broker.json"
            cfg = dict(DEFAULT_CONFIG)
            cfg["account_equity_brl"] = 1000.0
            cfg["max_loss_per_trade_brl"] = 50.0
            cfg["daily_loss_limit_brl"] = 100.0
            cfg["min_rr"] = 2.0
            save_json(cfg_path, cfg)

            ctx = analyze_intraday_context("WINFUT", bars, now_brt(f"{last_day.isoformat()} 10:30"), cfg)
            self.assertIn(ctx["trend"], ("ALTA", "BAIXA", "LATERAL"))
            self.assertGreaterEqual(ctx["dynamic_stop_pts"], 100.0)
            self.assertLessEqual(ctx["dynamic_stop_pts"], 250.0)  # Bounded by R$ 50 risk (250 pts * R$0.20)

            bridge = BrokerBridge(config_path=cfg_path, state_path=state_path)
            order = {
                "symbol": "WINFUT",
                "side": "buy",
                "qty": 1,
                "entry_price": 170000.0,
                "stop_loss_price": 169800.0,  # 200 pts risk (1R)
                "take_profit_price": 170400.0,
                "reduce_only": False,
            }
            res = bridge.execute_order(order, mode="mt5_paper", confirmed=True, now_override=f"{last_day.isoformat()} 10:30")
            self.assertTrue(res["ok"])

            # Price advances +200 pts (1R) -> Breakeven moves stop to 170000.0
            be = apply_breakeven_1r(bridge, "WINFUT", last_price=170200.0, enabled=True)
            self.assertIsNotNone(be)
            self.assertEqual(be["new_stop"], 170000.0)

    def test_news_blackout_and_professional_filters(self) -> None:
        from b3_trader.autopilot import analyze_intraday_context, run_autopilot_step
        from b3_trader.mt5_executor import BrokerBridge
        from b3_trader.news_calendar import check_news_blackout

        events = [
            {
                "title": "US Core CPI m/m",
                "country": "USD",
                "impact": "High",
                "date": "2026-11-27",
                "time_brt": "10:30",
                "datetime_brt": "2026-11-27T10:30:00-03:00",
                "source": "ForexFactory",
            }
        ]
        # 10 min before CPI -> BLOCKED
        st_block = check_news_blackout(now_brt("2026-11-27 10:20"), before_minutes=15, after_minutes=15, events_override=events)
        self.assertTrue(st_block["blocked"])
        self.assertEqual(st_block["active_event"]["title"], "US Core CPI m/m")

        # 30 min before CPI -> NOT blocked, shows next_event
        st_free = check_news_blackout(now_brt("2026-11-27 10:00"), before_minutes=15, after_minutes=15, events_override=events)
        self.assertFalse(st_free["blocked"])
        self.assertEqual(st_free["next_event"]["time_brt"], "10:30")

        # Autopilot respects news blackout
        bars, last_day = _make_synthetic_sessions(170000.0, tick=5.0, n_days=15, final_day_breakout="buy")
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            state_path = Path(td) / "broker.json"
            cfg = dict(DEFAULT_CONFIG)
            cfg["autopilot_enabled"] = True
            save_json(cfg_path, cfg)
            bridge = BrokerBridge(config_path=cfg_path, state_path=state_path)
            ctx = analyze_intraday_context("WINFUT", bars, now_brt(f"{last_day.isoformat()} 10:20"), cfg)
            self.assertIn("adx14", ctx)
            self.assertIn("m15_trend", ctx)
            self.assertIn("rvol", ctx)
            res = run_autopilot_step(
                bridge, "WINFUT", "mt5_paper", bars, now_brt("2026-11-27 10:20"), cfg, ctx, news_status=st_block
            )
            self.assertEqual(res["action"], "blocked_news")

    def test_institutional_milhar_channel_and_score(self) -> None:
        from b3_trader.institutional import (
            analyze_channel_and_frequency,
            analyze_milhar_levels,
            compute_institutional_score,
        )

        win = get_instrument("WINFUT")
        # 184950 is only 50 pts below 185000 resistance -> buy wall blocked!
        ml = analyze_milhar_levels(win, 184950.0)
        self.assertEqual(ml["support_milhar"], 184000.0)
        self.assertEqual(ml["resistance_milhar"], 185000.0)
        self.assertTrue(ml["blocked_buy_wall"])
        self.assertFalse(ml["blocked_sell_wall"])

        bars, _ = _make_synthetic_sessions(184000.0, tick=5.0, n_days=3)
        ch = analyze_channel_and_frequency(bars, window=24)
        self.assertGreater(ch["frequency_pts"], 0.0)

        flow = {"available": True, "flow_bias": "COMPRADOR", "delta_pct": 22.0, "book_imbalance_pct": 63.0, "big_buy_lots": 5, "big_sell_lots": 1}
        ctx = {"trend": "ALTA", "m15_trend": "ALTA", "adx14": 28.0, "rvol": 1.6}
        ml_free = analyze_milhar_levels(win, 184400.0)
        sc = compute_institutional_score("buy", ctx, flow, ml_free, {**ch, "overbought": False})
        self.assertGreaterEqual(sc["score"], 90)

    def test_backtest_lab_engine(self) -> None:
        from b3_trader.backtest import run_backtest

        res = run_backtest(
            {
                "symbol": "WINFUT",
                "mode": "sim",
                "date_from": "2026-01-02",
                "date_to": "2026-03-31",
                "window_start": "09:15",
                "window_end": "12:30",
                "stop_mode": "fixed",
                "stop_points": 200,
                "target_mode": "fixed",
                "target_points": 500,
                "qty": 1,
                "max_trades_per_day": 3,
                "daily_loss_limit_brl": 100,
                "daily_profit_lock_trigger_brl": 200,
                "daily_profit_lock_giveback_brl": 50,
                "breakeven_1r": True,
                "trailing_after_2r": True,
                "cooldown_after_tp_min": 15,
                "adx_min": 15,
                "rvol_min": 1.0,
                "m15_filter": False,
                "allow_short": True,
                "initial_equity_brl": 1000.0,
            }
        )
        self.assertTrue(res["ok"])
        self.assertGreater(res["sessions_count"], 40)
        self.assertGreater(res["summary"]["total_trades"], 0)
        self.assertGreater(len(res["monthly"]), 0)
        self.assertGreater(len(res["equity_curve"]), 10)

    def test_pullback_signal_and_post_tp_cooldown(self) -> None:
        from b3_trader.autopilot import analyze_intraday_context, run_autopilot_step
        from b3_trader.mt5_executor import BrokerBridge

        bars, last_day = _make_synthetic_sessions(175000.0, tick=5.0, n_days=4, final_day_breakout="buy")
        # Craft a clean Pullback to EMA9/VWAP on the last completed bar + forming bar
        last_close = bars[-2].close
        t0 = bars[-1].timestamp
        # Completed bar: dips to touch EMA9/VWAP zone and closes bullishly resuming uptrend
        bars[-2] = Bar(timestamp=bars[-2].timestamp, open=last_close - 20.0, high=last_close + 40.0, low=last_close - 180.0, close=last_close + 30.0, volume=2000.0)
        bars[-1] = Bar(timestamp=t0, open=last_close + 30.0, high=last_close + 45.0, low=last_close + 15.0, close=last_close + 35.0, volume=500.0)

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            state_path = Path(td) / "broker.json"
            cfg = dict(DEFAULT_CONFIG)
            cfg["autopilot_enabled"] = True
            cfg["cooldown_after_tp_min"] = 15
            cfg["breakeven_at_1r"] = False
            cfg["target_rr"] = 1.5
            save_json(cfg_path, cfg)
            bridge = BrokerBridge(config_path=cfg_path, state_path=state_path)

            dt_now = now_brt(f"{last_day.isoformat()} 11:35")
            ctx = analyze_intraday_context("WINFUT", bars, dt_now, cfg)
            self.assertIn("stretch_atr", ctx)

            # Inject a TAKE-PROFIT 5 minutes ago -> must trigger cooldown_tp
            st = bridge._load_state()
            st["orders_log"].insert(
                0,
                {
                    "id": "TP-TEST",
                    "time_brt": f"{last_day.isoformat()} 11:30:00 BRT",
                    "symbol": "WINFUT",
                    "side": "buy",
                    "qty": 1,
                    "price": last_close,
                    "status": "FECHADO (TAKE-PROFIT)",
                    "pnl_brl": 75.0,
                },
            )
            bridge._save_state(st)
            res = run_autopilot_step(bridge, "WINFUT", "mt5_paper", bars, dt_now, cfg, ctx)
            self.assertEqual(res["action"], "cooldown_tp")


if __name__ == "__main__":
    unittest.main()
