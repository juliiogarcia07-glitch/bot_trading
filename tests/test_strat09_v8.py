"""Validación de strat_09_4h_giro_suelo (v8): pánico extremo (Z < -2.5 Y RSI < 25),
SL anclado al suelo real y parcial 50% en +1.5R + Trailing sin afectar posiciones antiguas.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from bot.heartbeat import run_heartbeat_once
from bot.quant_metrics import evaluate_strat_09
from bot.state_store import default_state, save_state


def _build_capitulation_frames(extreme_panic: bool) -> tuple[pd.DataFrame, pd.DataFrame]:
    idx_4h = pd.date_range(datetime(2026, 1, 1, tzinfo=timezone.utc), periods=80, freq="4h")
    # 74 velas laterales alrededor de 100 con pequeña oscilación
    base = [100.0 + (0.2 if i % 2 == 0 else -0.2) for i in range(74)]
    if extreme_panic:
        # Caída de capitulación extrema (Z < -2.5 Y RSI < 25) + vela envolvente de absorción
        tail = [97.0, 93.0, 88.0, 82.0, 76.0, 82.5]
        lows_tail = [96.0, 92.0, 87.0, 81.0, 74.0, 75.5]
        highs_tail = [98.0, 94.0, 89.0, 83.0, 78.0, 83.0]
        opens_tail = [99.5, 97.0, 93.0, 88.0, 82.0, 76.2]
        vols_tail = [1000.0, 1200.0, 1500.0, 1800.0, 2200.0, 3500.0]
    else:
        # Sobreventa leve (no cumple pánico extremo)
        tail = [99.5, 99.0, 98.5, 98.0, 97.6, 99.3]
        lows_tail = [99.0, 98.5, 98.0, 97.5, 97.2, 97.5]
        highs_tail = [100.0, 99.5, 99.0, 98.5, 98.0, 99.5]
        opens_tail = [99.8, 99.5, 99.0, 98.5, 98.0, 97.7]
        vols_tail = [1000.0] * 5 + [2500.0]

    closes = base + tail
    opens = [c - 0.1 for c in base] + opens_tail
    highs = [c + 0.4 for c in base] + highs_tail
    lows = [c - 0.4 for c in base] + lows_tail
    vols = [1000.0] * len(base) + vols_tail

    df_4h = pd.DataFrame(
        {"open": opens, "high": highs, "low": lows, "close": closes, "volume": vols},
        index=idx_4h,
    )
    idx_1d = pd.date_range(datetime(2025, 11, 1, tzinfo=timezone.utc), periods=60, freq="1D")
    df_1d = pd.DataFrame(
        {
            "open": np.linspace(120.0, 90.0, 60),
            "high": np.linspace(122.0, 92.0, 60),
            "low": np.linspace(118.0, 88.0, 60),
            "close": np.linspace(120.0, 90.0, 60),
            "volume": [6000.0] * 60,
        },
        index=idx_1d,
    )
    return df_4h, df_1d


def test_strat_09_triggers_on_extreme_capitulation_and_anchors_sl() -> None:
    df_4h, df_1d = _build_capitulation_frames(extreme_panic=True)
    sig = evaluate_strat_09("AVAX/EUR", df_4h, df_1d)
    assert sig is not None
    assert sig.strategy_id == "strat_09_4h_giro_suelo"
    assert sig.partial_tp_r == 1.5
    min_low_3 = float(df_4h["low"].iloc[-3:].min())
    expected_sl = min(min_low_3 * 0.995, sig.entry_price * 0.99)
    assert abs(sig.stop_loss - expected_sl) < 1e-6


def test_strat_09_ignores_mild_oversold() -> None:
    df_4h, df_1d = _build_capitulation_frames(extreme_panic=False)
    sig = evaluate_strat_09("AVAX/EUR", df_4h, df_1d)
    assert sig is None


def test_strat_09_partial_at_1_5r_does_not_affect_legacy_strat_08(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    csv_path = tmp_path / "trades.csv"
    hb_path = tmp_path / "hb.json"
    hist_path = tmp_path / "hist.json"

    state = default_state(balance=500.0, mode="PAPER")
    # Posición strat_09 con partial_tp_r = 1.5 -> en +1.6R debe ejecutar parcial 50%
    state["open_positions"].append(
        {
            "trade_id": "TRD-S09",
            "symbol": "ADA/EUR",
            "strategy_id": "strat_09_4h_giro_suelo",
            "side": "BUY",
            "qty": 100.0,
            "entry_price": 1.00,
            "stop_loss": 0.90,
            "initial_stop_loss": 0.90,  # 1R = 0.10
            "partial_tp_r": 1.5,
            "partial_taken": False,
            "trailing_stop": "",
            "breakeven_active": False,
            "candles_4h_held": 1,
            "notional_eur": 100.0,
            "risk_eur": 10.0,
            "entry_fee_eur": 0.25,
            "sl_order_id": "PAPER_SL",
            "opened_utc": "2026-12-21T08:00:00Z",
            "analyst_regime": "high_vol",
            "analyst_confidence": 0.85,
            "reason_and_version": "test",
        }
    )
    # Posición antigua strat_08 (partial_tp_r = 2.0) -> en +1.6R NO debe hacer parcial todavía, solo BE/Trailing
    state["open_positions"].append(
        {
            "trade_id": "TRD-S08",
            "symbol": "SOL/EUR",
            "strategy_id": "strat_08_4h_volume_ignition",
            "side": "BUY",
            "qty": 1.0,
            "entry_price": 100.0,
            "stop_loss": 90.0,
            "initial_stop_loss": 90.0,  # 1R = 10.0
            "partial_tp_r": 2.0,
            "partial_taken": False,
            "trailing_stop": "",
            "breakeven_active": False,
            "candles_4h_held": 1,
            "notional_eur": 100.0,
            "risk_eur": 10.0,
            "entry_fee_eur": 0.25,
            "sl_order_id": "PAPER_SL",
            "opened_utc": "2026-12-21T08:00:00Z",
            "analyst_regime": "trend",
            "analyst_confidence": 0.85,
            "reason_and_version": "test",
        }
    )
    save_state(state, path=state_path)

    run_heartbeat_once(
        now_utc=datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc),
        prices_override={
            "ADA/EUR": (1.16, 0.01),   # +1.6R -> dispara parcial en strat_09
            "SOL/EUR": (116.0, 0.01),  # +1.6R -> solo BE/Trailing en strat_08
        },
        poll_telegram=False,
        state_path=state_path,
        heartbeat_status_path=hb_path,
        portfolio_history_path=hist_path,
        trades_csv_path=csv_path,
        kill_path=tmp_path / "KILL",
    )

    from bot.state_store import load_state

    updated = load_state(path=state_path)
    by_id = {p["trade_id"]: p for p in updated["open_positions"]}
    assert by_id["TRD-S09"]["partial_taken"] is True
    assert by_id["TRD-S09"]["qty"] == 50.0
    assert by_id["TRD-S09"]["stop_loss"] >= 1.006

    assert by_id["TRD-S08"]["partial_taken"] is False
    assert by_id["TRD-S08"]["qty"] == 1.0
    assert by_id["TRD-S08"]["breakeven_active"] is True
    assert by_id["TRD-S08"]["stop_loss"] >= 100.6
