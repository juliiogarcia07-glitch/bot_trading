"""Motor de simulación causal sin lookahead (precalculado en O(N)) para las 4 estrategias activas.

Mantiene 100% fidelidad matemática con bot/quant_metrics.py y zero lookahead estricto:
toda métrica diaria 1D alineada a una vela 4h usa exclusivamente la última vela 1D ya CERRADA
(shift en alineación temporal) y ningún valor futuro participa jamás en una decisión.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from bot.quant_metrics import atr, ema, rsi, volume_ratio, zscore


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


def _prepare_causal_frame(
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    btc_4h: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Construye una tabla 4h con todos los indicadores causales precalculados sin lookahead."""
    f4 = df_4h.sort_index().copy()
    f4 = f4[~f4.index.duplicated(keep="last")]
    f1 = df_1d.sort_index().copy()
    f1 = f1[~f1.index.duplicated(keep="last")]

    # Indicadores 4h estrictamente causales
    c4 = f4["close"].astype(float)
    h4 = f4["high"].astype(float)
    l4 = f4["low"].astype(float)
    o4 = f4["open"].astype(float)
    v4 = f4["volume"].astype(float)

    f4["ema12_4h"] = ema(c4, 12)
    f4["atr14_4h"] = atr(f4, 14)
    f4["rsi14_4h"] = rsi(c4, 14)
    f4["z60_4h"] = zscore(c4, 60)
    f4["vol_ratio_4h"] = volume_ratio(v4, 20)
    f4["high_30_prev"] = h4.rolling(30, min_periods=30).max().shift(1)
    f4["min_z_3"] = f4["z60_4h"].rolling(3, min_periods=3).min()
    f4["min_rsi_3"] = f4["rsi14_4h"].rolling(3, min_periods=3).min()
    f4["min_low_3"] = l4.rolling(3, min_periods=3).min()
    f4["prev_close"] = c4.shift(1)
    f4["prev_high"] = h4.shift(1)
    f4["prev_ema12"] = f4["ema12_4h"].shift(1)
    f4["ret_24h"] = (c4 / c4.shift(6)) - 1.0
    f4["body_pct"] = (c4 - o4) / o4.replace(0.0, np.nan)
    bar_range = (h4 - l4).replace(0.0, np.nan)
    f4["close_pos"] = (c4 - l4) / bar_range

    # Indicadores 1D estrictamente causales: una vela 1D de fecha D cierra en D+1 00:00 UTC.
    # Por tanto, su timestamp de disponibilidad sin lookahead es index + 1 día (o para el cierre 4h de las 20:00 -> 00:00 UTC).
    c1 = f1["close"].astype(float)
    d1_feat = pd.DataFrame(index=f1.index)
    d1_feat["close_1d"] = c1
    d1_feat["ema20_1d"] = ema(c1, 20)
    d1_feat["ema50_1d"] = ema(c1, 50)
    d1_feat["atr14_1d"] = atr(f1, 14)
    d1_feat["donchian_high_20_1d"] = f1["high"].astype(float).rolling(20, min_periods=20).max().shift(1)
    d1_feat["donchian_low_10_1d"] = f1["low"].astype(float).rolling(10, min_periods=10).min().shift(1)
    # Desplazar índice +20h (la vela 1D de día D ya está cerrada exactamente cuando cierra la vela 4h de las 20:00 UTC de ese día, i.e. 00:00 UTC del día D+1)
    d1_feat.index = d1_feat.index + pd.Timedelta(hours=20)

    merged = pd.merge_asof(
        f4.reset_index().rename(columns={f4.index.name or "index": "timestamp"}),
        d1_feat.reset_index().rename(columns={d1_feat.index.name or "index": "timestamp"}),
        on="timestamp",
        direction="backward",
    ).set_index("timestamp")

    # Indicadores causales de BTC/EUR para strat_10
    if btc_4h is not None and not btc_4h.empty:
        fb = btc_4h.sort_index().copy()
        fb = fb[~fb.index.duplicated(keep="last")]
        cb = fb["close"].astype(float)
        btc_feat = pd.DataFrame(index=fb.index)
        btc_feat["btc_close"] = cb
        btc_feat["btc_ema12"] = ema(cb, 12)
        btc_feat["btc_min_rsi_18"] = rsi(cb, 14).rolling(18, min_periods=18).min()
        btc_feat["btc_ret_24h"] = (cb / cb.shift(6)) - 1.0
        merged = merged.join(btc_feat, how="left")
    else:
        merged["btc_close"] = np.nan
        merged["btc_ema12"] = np.nan
        merged["btc_min_rsi_18"] = np.nan
        merged["btc_ret_24h"] = np.nan

    return merged


def simulate_strategy_on_symbol(
    symbol: str,
    strategy_id: str,
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    btc_4h: pd.DataFrame | None = None,
    roundtrip_cost_pct: float = 0.006,
    exits_cfg: dict[str, Any] | None = None,
) -> list[SimulatedTrade]:
    """Simula barra a barra en O(N) con estricto cero lookahead."""
    if len(df_4h) < 70 or len(df_1d) < 60:
        return []

    cfg = (exits_cfg or {}).get(strategy_id, {})
    be_trigger_r = float(
        cfg.get("be_trigger_r", 0.9 if strategy_id == "strat_10_4h_btc_leader_rebound" else 1.0)
    )
    be_buffer = float(cfg.get("be_fee_buffer_pct", 0.006))
    trail_mult = float(
        cfg.get("trailing_r_mult", 0.9 if strategy_id == "strat_10_4h_btc_leader_rebound" else 1.0)
    )
    partial_tp_r = cfg.get(
        "partial_tp_r",
        1.5
        if strategy_id == "strat_09_4h_giro_suelo"
        else (None if strategy_id == "strat_10_4h_btc_leader_rebound" else 2.0),
    )
    full_tp_r = cfg.get(
        "full_tp_r", 2.0 if strategy_id == "strat_10_4h_btc_leader_rebound" else None
    )
    time_stop_candles = cfg.get(
        "time_stop_candles",
        None
        if strategy_id == "strat_07_daily_donchian_20_10"
        else (18 if strategy_id == "strat_10_4h_btc_leader_rebound" else 24),
    )
    time_stop_min_r = cfg.get(
        "time_stop_min_r",
        None
        if strategy_id == "strat_07_daily_donchian_20_10"
        else (0.8 if strategy_id == "strat_10_4h_btc_leader_rebound" else 1.0),
    )

    frame = _prepare_causal_frame(df_4h, df_1d, btc_4h=btc_4h)
    trades: list[SimulatedTrade] = []
    open_pos: dict[str, Any] | None = None

    for i in range(65, len(frame)):
        row = frame.iloc[i]
        ts = frame.index[i]

        if open_pos is not None:
            open_pos["bars_held"] += 1
            high_px = float(row["high"])
            low_px = float(row["low"])
            close_px = float(row["close"])
            entry_px = open_pos["entry_price"]
            one_r = open_pos["one_r"]

            # 1. Stop Loss intravela conservador
            if low_px <= open_pos["stop_loss"]:
                exit_px = open_pos["stop_loss"]
                gross_r = (exit_px - entry_px) / one_r
                cost_r = (roundtrip_cost_pct * entry_px) / one_r
                net_r = open_pos["realized_r"] + (open_pos["rem_frac"] * (gross_r - cost_r))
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
            if full_tp_r is not None and high_px >= entry_px + float(full_tp_r) * one_r:
                exit_px = entry_px + float(full_tp_r) * one_r
                cost_r = (roundtrip_cost_pct * entry_px) / one_r
                net_r = float(full_tp_r) - cost_r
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

            # 3. Parcial 50%
            if (
                partial_tp_r is not None
                and not open_pos["partial_taken"]
                and high_px >= entry_px + float(partial_tp_r) * one_r
            ):
                cost_r = (roundtrip_cost_pct * entry_px) / one_r
                open_pos["realized_r"] += 0.5 * (float(partial_tp_r) - cost_r)
                open_pos["rem_frac"] = 0.5
                open_pos["partial_taken"] = True

            # 4. Break-Even y Trailing al cierre
            cur_r = (close_px - entry_px) / one_r
            if cur_r >= be_trigger_r:
                be_floor = entry_px * (1.0 + be_buffer)
                open_pos["stop_loss"] = max(
                    open_pos["stop_loss"], be_floor, close_px - trail_mult * one_r
                )

            # 5. Salida tendencial diaria strat_07 en cierre diario (vela 20:00 -> cierre 00:00 UTC)
            if strategy_id == "strat_07_daily_donchian_20_10" and ts.hour == 20:
                c1d = row["close_1d"]
                dlow10 = row["donchian_low_10_1d"]
                if pd.notna(c1d) and pd.notna(dlow10) and float(c1d) < float(dlow10):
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

        # Evaluar señal de entrada según estrategia
        entry_px = float(row["close"])
        stop_loss: float | None = None

        if strategy_id == "strat_07_daily_donchian_20_10":
            # Ventana de cierre diario (vela 4h de las 20:00 UTC que cierra a las 00:00 UTC)
            if ts.hour == 20:
                ema20_1d = row["ema20_1d"]
                ema50_1d = row["ema50_1d"]
                c1d = row["close_1d"]
                dhigh20 = row["donchian_high_20_1d"]
                atr1d = row["atr14_1d"]
                if (
                    pd.notna(ema20_1d)
                    and pd.notna(ema50_1d)
                    and pd.notna(dhigh20)
                    and pd.notna(atr1d)
                    and float(ema20_1d) > float(ema50_1d)
                    and float(c1d) > float(dhigh20)
                    and entry_px > float(dhigh20)
                ):
                    stop_loss = entry_px - 2.5 * float(atr1d)

        elif strategy_id == "strat_08_4h_volume_ignition":
            ema50_1d = row["ema50_1d"]
            h30 = row["high_30_prev"]
            vr = row["vol_ratio_4h"]
            bp = row["body_pct"]
            atr4 = row["atr14_4h"]
            if (
                pd.notna(ema50_1d)
                and pd.notna(h30)
                and pd.notna(vr)
                and pd.notna(bp)
                and pd.notna(atr4)
                and entry_px > float(ema50_1d)
                and entry_px > float(h30)
                and float(vr) >= 3.0
                and float(bp) >= 0.025
            ):
                stop_loss = entry_px - 2.0 * float(atr4)

        elif strategy_id == "strat_09_4h_giro_suelo":
            mz = row["min_z_3"]
            mr = row["min_rsi_3"]
            pc = row["prev_close"]
            ph = row["prev_high"]
            cp = row["close_pos"]
            vr = row["vol_ratio_4h"]
            ml3 = row["min_low_3"]
            if (
                pd.notna(mz)
                and pd.notna(mr)
                and pd.notna(pc)
                and pd.notna(ph)
                and pd.notna(cp)
                and pd.notna(vr)
                and pd.notna(ml3)
                and float(mz) < -2.5
                and float(mr) < 25.0
                and entry_px > float(row["open"])
                and float(pc) > 0
                and ((entry_px / float(pc)) - 1.0) >= 0.015
                and entry_px > float(ph)
                and float(cp) >= 0.60
                and float(vr) >= 1.8
            ):
                stop_loss = min(float(ml3) * 0.995, entry_px * 0.99)

        elif strategy_id == "strat_10_4h_btc_leader_rebound":
            b_rsi = row["btc_min_rsi_18"]
            b_c = row["btc_close"]
            b_e12 = row["btc_ema12"]
            b_ret = row["btc_ret_24h"]
            pc = row["prev_close"]
            pe12 = row["prev_ema12"]
            e12 = row["ema12_4h"]
            a_ret = row["ret_24h"]
            vr = row["vol_ratio_4h"]
            atr4 = row["atr14_4h"]
            if (
                pd.notna(b_rsi)
                and pd.notna(b_c)
                and pd.notna(b_e12)
                and pd.notna(b_ret)
                and pd.notna(pc)
                and pd.notna(pe12)
                and pd.notna(e12)
                and pd.notna(a_ret)
                and pd.notna(vr)
                and pd.notna(atr4)
                and float(b_rsi) < 35.0
                and float(b_c) > float(b_e12)
                and float(b_ret) > 0.02
                and float(pc) <= float(pe12)
                and entry_px > float(e12)
                and entry_px > float(row["open"])
                and float(a_ret) >= 0.9 * float(b_ret)
                and float(vr) >= 1.2
            ):
                stop_loss = entry_px - 2.0 * float(atr4)

        if stop_loss is not None and 0 < stop_loss < entry_px:
            open_pos = {
                "entry_time": ts,
                "entry_price": entry_px,
                "stop_loss": stop_loss,
                "one_r": max(entry_px - stop_loss, 1e-9),
                "bars_held": 0,
                "partial_taken": False,
                "realized_r": 0.0,
                "rem_frac": 1.0,
            }

    return trades
