"""Configuration and JSON state helpers for B3 Day Trader."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

DEFAULT_CONFIG: Dict[str, Any] = {
    "currency": "BRL",
    "timezone": "America/Sao_Paulo",
    "paper": True,
    "account_equity_brl": 10000.0,
    "cash_buffer_pct": 0.10,
    "max_loss_per_trade_brl": 150.0,
    "daily_loss_limit_brl": 450.0,
    "max_trades_per_day": 4,
    "min_rr": 1.0,
    "max_contracts": {
        "WINFUT": 10,
        "WDOFUT": 5,
        "DOLFUT": 5,
        "INDFUT": 5,
    },
    "margin_per_contract_brl": {
        "WINFUT": 150.0,
        "WDOFUT": 200.0,
        "DOLFUT": 1000.0,
        "INDFUT": 750.0,
    },
    "max_position_pct_stocks": 0.35,
    "allow_short_futures": True,
    "allow_short_stocks": False,
    "futures_entries_from": "09:15",
    "futures_no_entries_after": "13:00",
    "futures_flat_by": "17:55",
    "stocks_no_entries_after": "16:45",
    "stocks_flat_by": "17:45",
    "blocked_tickers": [],
    "data_provider": "auto",  # auto | mt5 | csv | yahoo | brapi
    "brapi_token": "",
    "autopilot_enabled": False,
    "dynamic_atr_stop": True,
    "breakeven_at_1r": False,
    "target_rr": 1.5,
    "pullback_max_stretch_atr": 1.2,
    "pullback_min_ema_sep_atr": 0.35,
    "cooldown_after_tp_min": 15,
    "autopilot_min_avg_r": 0.0,
    "allow_live_autopilot": False,
    "news_blackout_enabled": True,
    "news_blackout_before_min": 15,
    "news_blackout_after_min": 15,
    "adx_filter_enabled": False,
    "min_adx": 20.0,
    "mtf_m15_filter_enabled": False,
    "rvol_filter_enabled": False,
    "min_rvol": 1.2,
    "institutional_filter_enabled": False,
    "min_institutional_score": 70,
    "milhar_wall_filter_enabled": False,
    "flow_filter_enabled": False,
    "paper_unlimited_daily": False,
}


def load_config(path: Path = Path("trader/config.json")) -> Dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if path.exists():
        user_cfg = json.loads(path.read_text(encoding="utf-8"))
        for k, v in user_cfg.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    return cfg


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_json(path: Path) -> Any:
    if not path.exists():
        raise FileNotFoundError(f"Arquivo não encontrado: {path}")
    return json.loads(path.read_text(encoding="utf-8"))
