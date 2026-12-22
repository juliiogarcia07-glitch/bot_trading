"""Envoltorios deterministas de backtesting sin lookahead para las 4 estrategias activas."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd

from bot.quant_metrics import (
    StrategySignal,
    check_strat_07_daily_exit,
    evaluate_strat_07,
    evaluate_strat_08,
    evaluate_strat_09,
    evaluate_strat_10,
)


@dataclass
class SimulatedTrade:
    symbol: str
    strategy_id: str
    entry_time: pd.Timestamp
    exit_time: pd.Timestamp
    entry_price: float
    exit_price: float
    r_multiple: float
    exit_reason: str


def simulate_strategy_on_symbol(
    symbol: str,
    strategy_id: str,
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    btc_4h: pd.DataFrame | None = None,
    roundtrip_cost_pct: float = 0.006,
    exits_cfg: dict[str, Any] | None = None,
) -> list[SimulatedTrade]:
    """Simula barra a barra con estricto cero lookahead (solo datos cerrados hasta índice i)."""
    if len(df_4h) < 70 or len(df_1d) < 60:
        return []

    cfg = (exits_cfg or {}).get(strategy_id, {})
    be_trigger_r = float(cfg.get("be_trigger_r", 0.9 if strategy_id == "strat_10_4h_btc_leader_rebound" else 1.0))
    be_buffer = float(cfg.get("be_fee_buffer_pct", 0.006))
    trail_mult = float(cfg.get("trailing_r_mult", 0.9 if strategy_id == "strat_10_4h_btc_leader_rebound" else 1.0))
    partial_tp_r = cfg.get(
        "partial_tp_r",
        1.5 if strategy_id == "strat_09_4h_giro_suelo" else (None if strategy_id == "strat_10_4h_btc_leader_rebound" else 2.0),
    )
    full_tp_r = cfg.get("full_tp_r", 2.0 if strategy_id == "strat_10_4h_btc_leader_rebound" else None)
    time_stop_candles = cfg.get(
        "time_stop_candles",
        None if strategy_id == "strat_07_daily_donchian_20_10" else (18 if strategy_id == "strat_10_4h_btc_leader_rebound" else 24),
    )
    time_stop_min_r = cfg.get(
        "time_stop_min_r",
        None if strategy_id == "strat_07_daily_donchian_20_10" else (0.8 if strategy_id == "strat_10_4h_btc_leader_rebound" else 1.0),
    )

    trades: list[SimulatedTrade] = []
    open_pos: dict[str, Any] | None = None

    for i in range(65, len(df_4h)):
        ts = df_4h.index[i]
        bar = df_4h.iloc[i]
        sub_4h = df_4h.iloc[: i + 1]
        sub_1d = df_1d[df_1d.index <= ts]
        if len(sub_1d) < 55:
            continue
        sub_btc = btc_4h[btc_4h.index <= ts] if btc_4h is not None else None

        if open_pos is not None:
            open_pos["bars_held"] += 1
            high_px = float(bar["high"])
            low_px = float(bar["low"])
            close_px = float(bar["close"])
            entry_px = open_pos["entry_price"]
            one_r = open_pos["one_r"]

            # 1. Stop Loss intravela conservador (asumimos peor caso primero)
            if low_px <= open_pos["stop_loss"]:
                exit_px = open_pos["stop_loss"]
                gross_r = (exit_px - entry_px) / one_r
                cost_r = (roundtrip_cost_pct * entry_px) / one_r
                net_r = (
                    open_pos["realized_r"] + (open_pos["rem_frac"] * (gross_r - cost_r))
                )
                trades.append(
                    SimulatedTrade(
                        symbol,
                        strategy_id,
                        open_pos["entry_time"],
                        ts,
                        entry_px,
                        exit_px,
                        round(net_r, 4),
                        "STOP_LOSS",
                    )
                )
                open_pos = None
                continue

            # 2. Full TP (strat_10)
            if full_tp_r is not None and high_px >= entry_px + full_tp_r * one_r:
                exit_px = entry_px + full_tp_r * one_r
                cost_r = (roundtrip_cost_pct * entry_px) / one_r
                net_r = full_tp_r - cost_r
                trades.append(
                    SimulatedTrade(
                        symbol,
                        strategy_id,
                        open_pos["entry_time"],
                        ts,
                        entry_px,
                        exit_px,
                        round(net_r, 4),
                        "FULL_TP",
                    )
                )
                open_pos = None
                continue

            # 3. Venta parcial 50%
            if (
                partial_tp_r is not None
                and not open_pos["partial_taken"]
                and high_px >= entry_px + float(partial_tp_r) * one_r
            ):
                cost_r = (roundtrip_cost_pct * entry_px) / one_r
                open_pos["realized_r"] += 0.5 * (float(partial_tp_r) - cost_r)
                open_pos["rem_frac"] = 0.5
                open_pos["partial_taken"] = True

            # 4. Break-Even y Trailing al cierre de vela
            cur_r = (close_px - entry_px) / one_r
            if cur_r >= be_trigger_r:
                be_floor = entry_px * (1.0 + be_buffer)
                open_pos["stop_loss"] = max(
                    open_pos["stop_loss"], be_floor, close_px - trail_mult * one_r
                )

            # 5. Salida tendencial diaria strat_07 (00:00 UTC)
            if strategy_id == "strat_07_daily_donchian_20_10" and ts.hour < 4:
                if check_strat_07_daily_exit(sub_1d):
                    gross_r = (close_px - entry_px) / one_r
                    cost_r = (roundtrip_cost_pct * entry_px) / one_r
                    net_r = open_pos["realized_r"] + open_pos["rem_frac"] * (gross_r - cost_r)
                    trades.append(
                        SimulatedTrade(
                            symbol,
                            strategy_id,
                            open_pos["entry_time"],
                            ts,
                            entry_px,
                            close_px,
                            round(net_r, 4),
                            "DONCHIAN_10D_EXIT",
                        )
                    )
                    open_pos = None
                    continue

            # 6. Time-Stop
            if (
                time_stop_candles is not None
                and time_stop_min_r is not None
                and open_pos["bars_held"] >= int(time_stop_candles)
                and cur_r < float(time_stop_min_r)
            ):
                gross_r = (close_px - entry_px) / one_r
                cost_r = (roundtrip_cost_pct * entry_px) / one_r
                net_r = open_pos["realized_r"] + open_pos["rem_frac"] * (gross_r - cost_r)
                trades.append(
                    SimulatedTrade(
                        symbol,
                        strategy_id,
                        open_pos["entry_time"],
                        ts,
                        entry_px,
                        close_px,
                        round(net_r, 4),
                        "TIME_STOP",
                    )
                )
                open_pos = None
            continue

        # Evaluar entrada
        sig: StrategySignal | None = None
        if strategy_id == "strat_07_daily_donchian_20_10":
            sig = evaluate_strat_07(symbol, sub_4h, sub_1d, now_utc=ts.to_pydatetime(), enforce_daily_window=True)
        elif strategy_id == "strat_08_4h_volume_ignition":
            sig = evaluate_strat_08(symbol, sub_4h, sub_1d)
        elif strategy_id == "strat_09_4h_giro_suelo":
            sig = evaluate_strat_09(symbol, sub_4h, sub_1d)
        elif strategy_id == "strat_10_4h_btc_leader_rebound":
            sig = evaluate_strat_10(symbol, sub_4h, sub_1d, btc_4h=sub_btc)

        if sig is not None:
            open_pos = {
                "entry_time": ts,
                "entry_price": sig.entry_price,
                "stop_loss": sig.stop_loss,
                "one_r": max(sig.entry_price - sig.stop_loss, 1e-9),
                "bars_held": 0,
                "partial_taken": False,
                "realized_r": 0.0,
                "rem_frac": 1.0,
            }

    return trades
