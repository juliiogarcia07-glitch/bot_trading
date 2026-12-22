"""Funciones matemáticas puras y motor determinista de señales (Nivel 0).

Regla AGENTS.md: 100% determinista, cero llamadas de red, cero lookahead.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

STRATEGY_TIERS: dict[str, int] = {
    "strat_07_daily_donchian_20_10": 4,
    "strat_08_4h_volume_ignition": 3,
    "strat_09_4h_giro_suelo": 2,
    "strat_10_4h_btc_leader_rebound": 1,
}


@dataclass(frozen=True)
class StrategySignal:
    symbol: str
    strategy_id: str
    entry_price: float
    stop_loss: float
    partial_tp_r: float | None
    vol_ratio_4h: float
    ret_24h_pct: float
    rank_score: float
    metrics: dict[str, Any] = field(default_factory=dict)


def ema(series: pd.Series, span: int) -> pd.Series:
    return series.astype(float).ewm(span=span, adjust=False).mean()


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False).mean()


def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    close = series.astype(float)
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    result = 100.0 - (100.0 / (1.0 + rs))
    return result.fillna(100.0).where(~((avg_gain == 0.0) & (avg_loss == 0.0)), 50.0)


def zscore(series: pd.Series, window: int = 60) -> pd.Series:
    close = series.astype(float)
    mean = close.rolling(window=window, min_periods=window).mean()
    std = close.rolling(window=window, min_periods=window).std(ddof=0)
    return (close - mean) / std.replace(0.0, np.nan)


def volume_ratio(volume_series: pd.Series, window: int = 20) -> pd.Series:
    vol = volume_series.astype(float)
    sma = vol.rolling(window=window, min_periods=window).mean()
    return vol / sma.replace(0.0, np.nan)


def annualized_volatility(close_series: pd.Series, periods_per_year: int = 2190) -> float:
    returns = close_series.astype(float).pct_change().dropna()
    if len(returns) < 2:
        return 0.0
    return float(returns.std(ddof=1) * np.sqrt(periods_per_year))


def pearson_correlation(
    series_a: pd.Series, series_b: pd.Series, window: int = 60
) -> float:
    aligned = pd.concat(
        [series_a.astype(float).rename("a"), series_b.astype(float).rename("b")],
        axis=1,
    ).dropna()
    if len(aligned) < 10:
        return 0.0
    tail = aligned.iloc[-window:]
    rets = tail.pct_change().dropna()
    if len(rets) < 5 or rets["a"].std() == 0 or rets["b"].std() == 0:
        return 0.0
    corr = rets["a"].corr(rets["b"])
    return 0.0 if pd.isna(corr) else float(corr)


def compute_rank_score(
    strategy_id: str, vol_ratio_4h: float, ret_24h_pct: float
) -> float:
    """rank_score = strat_tier * 1000 + vol_ratio_4h * 10 + ret_24h_pct."""
    tier = STRATEGY_TIERS.get(strategy_id, 0)
    return float(tier * 1000.0 + float(vol_ratio_4h) * 10.0 + float(ret_24h_pct))


def _ret_24h_pct(df_4h: pd.DataFrame) -> float:
    if len(df_4h) < 7:
        return 0.0
    c_now = float(df_4h["close"].iloc[-1])
    c_prev = float(df_4h["close"].iloc[-7])
    if c_prev <= 0:
        return 0.0
    return ((c_now / c_prev) - 1.0) * 100.0


def build_symbol_metrics(
    symbol: str,
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    btc_4h: pd.DataFrame | None = None,
) -> dict[str, Any]:
    close_4h = df_4h["close"].astype(float)
    close_1d = df_1d["close"].astype(float)
    vol_r_4h = volume_ratio(df_4h["volume"], 20)
    rsi_4h = rsi(close_4h, 14)
    z_4h = zscore(close_4h, 60)
    atr_4h = atr(df_4h, 14)
    atr_1d = atr(df_1d, 14)
    ema12_4h = ema(close_4h, 12)
    ema20_1d = ema(close_1d, 20)
    ema50_1d = ema(close_1d, 50)

    corr_btc = (
        pearson_correlation(close_4h, btc_4h["close"], window=60)
        if btc_4h is not None and len(btc_4h) >= 20
        else 1.0 if symbol == "BTC/EUR" else 0.0
    )

    last_close_4h = float(close_4h.iloc[-1])
    last_atr_4h = float(atr_4h.iloc[-1])
    last_atr_1d = float(atr_1d.iloc[-1])
    last_vol_ratio = float(vol_r_4h.iloc[-1]) if pd.notna(vol_r_4h.iloc[-1]) else 0.0
    last_rsi = float(rsi_4h.iloc[-1]) if pd.notna(rsi_4h.iloc[-1]) else 50.0
    last_z = float(z_4h.iloc[-1]) if pd.notna(z_4h.iloc[-1]) else 0.0

    return {
        "symbol": symbol,
        "close_4h": round(last_close_4h, 6),
        "close_1d": round(float(close_1d.iloc[-1]), 6),
        "ema12_4h": round(float(ema12_4h.iloc[-1]), 6),
        "ema20_1d": round(float(ema20_1d.iloc[-1]), 6),
        "ema50_1d": round(float(ema50_1d.iloc[-1]), 6),
        "atr_14_4h": round(last_atr_4h, 6),
        "atr_14_4h_pct": round((last_atr_4h / last_close_4h) * 100.0, 3)
        if last_close_4h > 0
        else 0.0,
        "atr_14_1d": round(last_atr_1d, 6),
        "rsi_14_4h": round(last_rsi, 2),
        "zscore_60_4h": round(last_z, 3),
        "vol_ratio_4h": round(last_vol_ratio, 3),
        "ret_24h_pct": round(_ret_24h_pct(df_4h), 3),
        "ann_vol_4h": round(annualized_volatility(close_4h, 2190), 4),
        "corr_btc_4h": round(corr_btc, 3),
    }


def check_strat_07_daily_exit(df_1d: pd.DataFrame) -> bool:
    """Salida tendencial completa a las 00:00 UTC si Close(1D) < min(Low_1D[-11:-1])."""
    if len(df_1d) < 12:
        return False
    close_1d = float(df_1d["close"].iloc[-1])
    donchian_low_10 = float(df_1d["low"].iloc[-11:-1].min())
    return close_1d < donchian_low_10


def evaluate_strat_07(
    symbol: str,
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    now_utc: datetime | None = None,
    enforce_daily_window: bool = True,
    btc_4h: pd.DataFrame | None = None,
) -> StrategySignal | None:
    """strat_07_daily_donchian_20_10 — Champion (Tendencia Diaria 1D)."""
    now = now_utc or datetime.now(timezone.utc)
    if enforce_daily_window and now.hour >= 4:
        return None
    if len(df_1d) < 55 or len(df_4h) < 25:
        return None

    ema20_1d = float(ema(df_1d["close"], 20).iloc[-1])
    ema50_1d = float(ema(df_1d["close"], 50).iloc[-1])
    close_1d = float(df_1d["close"].iloc[-1])
    close_4h = float(df_4h["close"].iloc[-1])
    donchian_high_20 = float(df_1d["high"].iloc[-21:-1].max())

    if not (
        ema20_1d > ema50_1d
        and close_1d > donchian_high_20
        and close_4h > donchian_high_20
    ):
        return None

    atr_1d = float(atr(df_1d, 14).iloc[-1])
    entry_price = close_4h
    stop_loss = entry_price - 2.5 * atr_1d
    if stop_loss <= 0 or stop_loss >= entry_price:
        return None

    metrics = build_symbol_metrics(symbol, df_4h, df_1d, btc_4h=btc_4h)
    metrics["strategy_id"] = "strat_07_daily_donchian_20_10"
    metrics["donchian_high_20_1d"] = round(donchian_high_20, 6)
    metrics["entry_price"] = round(entry_price, 6)
    metrics["stop_loss"] = round(stop_loss, 6)
    metrics["stop_loss_pct"] = round(((entry_price - stop_loss) / entry_price) * 100.0, 3)

    rank = compute_rank_score(
        "strat_07_daily_donchian_20_10",
        metrics["vol_ratio_4h"],
        metrics["ret_24h_pct"],
    )
    return StrategySignal(
        symbol=symbol,
        strategy_id="strat_07_daily_donchian_20_10",
        entry_price=entry_price,
        stop_loss=stop_loss,
        partial_tp_r=2.0,
        vol_ratio_4h=metrics["vol_ratio_4h"],
        ret_24h_pct=metrics["ret_24h_pct"],
        rank_score=rank,
        metrics=metrics,
    )


def evaluate_strat_08(
    symbol: str,
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    btc_4h: pd.DataFrame | None = None,
) -> StrategySignal | None:
    """strat_08_4h_volume_ignition — Satélite de Explosión (4h)."""
    if len(df_1d) < 55 or len(df_4h) < 35:
        return None

    ema50_1d = float(ema(df_1d["close"], 50).iloc[-1])
    last_bar = df_4h.iloc[-1]
    open_4h = float(last_bar["open"])
    close_4h = float(last_bar["close"])
    high_30 = float(df_4h["high"].iloc[-31:-1].max())
    vol_r = float(volume_ratio(df_4h["volume"], 20).iloc[-1])
    body_pct = ((close_4h - open_4h) / open_4h) if open_4h > 0 else 0.0

    if pd.isna(vol_r):
        return None
    if not (
        close_4h > ema50_1d
        and close_4h > high_30
        and vol_r >= 3.0
        and body_pct >= 0.025
    ):
        return None

    atr_4h = float(atr(df_4h, 14).iloc[-1])
    entry_price = close_4h
    stop_loss = entry_price - 2.0 * atr_4h
    if stop_loss <= 0 or stop_loss >= entry_price:
        return None

    metrics = build_symbol_metrics(symbol, df_4h, df_1d, btc_4h=btc_4h)
    metrics["strategy_id"] = "strat_08_4h_volume_ignition"
    metrics["high_30_4h"] = round(high_30, 6)
    metrics["body_pct"] = round(body_pct * 100.0, 3)
    metrics["entry_price"] = round(entry_price, 6)
    metrics["stop_loss"] = round(stop_loss, 6)
    metrics["stop_loss_pct"] = round(((entry_price - stop_loss) / entry_price) * 100.0, 3)

    rank = compute_rank_score(
        "strat_08_4h_volume_ignition",
        metrics["vol_ratio_4h"],
        metrics["ret_24h_pct"],
    )
    return StrategySignal(
        symbol=symbol,
        strategy_id="strat_08_4h_volume_ignition",
        entry_price=entry_price,
        stop_loss=stop_loss,
        partial_tp_r=2.0,
        vol_ratio_4h=metrics["vol_ratio_4h"],
        ret_24h_pct=metrics["ret_24h_pct"],
        rank_score=rank,
        metrics=metrics,
    )


def evaluate_strat_09(
    symbol: str,
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    btc_4h: pd.DataFrame | None = None,
) -> StrategySignal | None:
    """strat_09_4h_giro_suelo — Capitulación Extrema (4h, sin requerir EMA50_1D)."""
    if len(df_4h) < 65 or len(df_1d) < 20:
        return None

    z_series = zscore(df_4h["close"], 60)
    rsi_series = rsi(df_4h["close"], 14)
    vol_r_series = volume_ratio(df_4h["volume"], 20)

    min_z_3 = float(z_series.iloc[-3:].min())
    min_rsi_3 = float(rsi_series.iloc[-3:].min())
    if pd.isna(min_z_3) or pd.isna(min_rsi_3):
        return None
    if not (min_z_3 < -2.5 and min_rsi_3 < 25.0):
        return None

    cur = df_4h.iloc[-1]
    prev = df_4h.iloc[-2]
    open_c = float(cur["open"])
    high_c = float(cur["high"])
    low_c = float(cur["low"])
    close_c = float(cur["close"])
    prev_close = float(prev["close"])
    prev_high = float(prev["high"])
    vol_r = float(vol_r_series.iloc[-1])

    if pd.isna(vol_r) or prev_close <= 0 or high_c <= low_c:
        return None

    ret_1bar = (close_c / prev_close) - 1.0
    close_pos = (close_c - low_c) / (high_c - low_c)

    if not (
        close_c > open_c
        and ret_1bar >= 0.015
        and close_c > prev_high
        and close_pos >= 0.60
        and vol_r >= 1.8
    ):
        return None

    min_low_3bars = float(df_4h["low"].iloc[-3:].min())
    entry_price = close_c
    stop_loss = min(min_low_3bars * 0.995, entry_price * 0.99)
    if stop_loss <= 0 or stop_loss >= entry_price:
        return None

    metrics = build_symbol_metrics(symbol, df_4h, df_1d, btc_4h=btc_4h)
    metrics["strategy_id"] = "strat_09_4h_giro_suelo"
    metrics["min_z_3bars"] = round(min_z_3, 3)
    metrics["min_rsi_3bars"] = round(min_rsi_3, 2)
    metrics["ret_1bar_pct"] = round(ret_1bar * 100.0, 3)
    metrics["close_pos_in_bar"] = round(close_pos, 3)
    metrics["min_low_3bars"] = round(min_low_3bars, 6)
    metrics["entry_price"] = round(entry_price, 6)
    metrics["stop_loss"] = round(stop_loss, 6)
    metrics["stop_loss_pct"] = round(((entry_price - stop_loss) / entry_price) * 100.0, 3)

    rank = compute_rank_score(
        "strat_09_4h_giro_suelo",
        metrics["vol_ratio_4h"],
        metrics["ret_24h_pct"],
    )
    return StrategySignal(
        symbol=symbol,
        strategy_id="strat_09_4h_giro_suelo",
        entry_price=entry_price,
        stop_loss=stop_loss,
        partial_tp_r=1.5,
        vol_ratio_4h=metrics["vol_ratio_4h"],
        ret_24h_pct=metrics["ret_24h_pct"],
        rank_score=rank,
        metrics=metrics,
    )


def evaluate_strat_10(
    symbol: str,
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    btc_4h: pd.DataFrame | None,
) -> StrategySignal | None:
    """strat_10_4h_btc_leader_rebound — Rebote Liderado por BTC (4h)."""
    if btc_4h is None or len(btc_4h) < 30 or len(df_4h) < 30 or len(df_1d) < 20:
        return None

    # 1. Liderazgo de BTC
    btc_rsi = rsi(btc_4h["close"], 14)
    btc_ema12 = ema(btc_4h["close"], 12)
    min_btc_rsi_18 = float(btc_rsi.iloc[-18:].min())
    btc_close = float(btc_4h["close"].iloc[-1])
    btc_ema12_last = float(btc_ema12.iloc[-1])
    btc_ret_24h = _ret_24h_pct(btc_4h) / 100.0

    if not (
        min_btc_rsi_18 < 35.0
        and btc_close > btc_ema12_last
        and btc_ret_24h > 0.02
    ):
        return None

    # 2. Arranque exacto del activo (cruce exacto de EMA12 en esta vela)
    ema12 = ema(df_4h["close"], 12)
    vol_r_series = volume_ratio(df_4h["volume"], 20)
    cur = df_4h.iloc[-1]
    prev = df_4h.iloc[-2]
    open_c = float(cur["open"])
    close_c = float(cur["close"])
    prev_close = float(prev["close"])
    ema12_cur = float(ema12.iloc[-1])
    ema12_prev = float(ema12.iloc[-2])
    vol_r = float(vol_r_series.iloc[-1])
    asset_ret_24h = _ret_24h_pct(df_4h) / 100.0

    if pd.isna(vol_r):
        return None

    if not (
        prev_close <= ema12_prev
        and close_c > ema12_cur
        and close_c > open_c
        and asset_ret_24h >= 0.9 * btc_ret_24h
        and vol_r >= 1.2
    ):
        return None

    atr_4h = float(atr(df_4h, 14).iloc[-1])
    entry_price = close_c
    stop_loss = entry_price - 2.0 * atr_4h
    if stop_loss <= 0 or stop_loss >= entry_price:
        return None

    metrics = build_symbol_metrics(symbol, df_4h, df_1d, btc_4h=btc_4h)
    metrics["strategy_id"] = "strat_10_4h_btc_leader_rebound"
    metrics["btc_min_rsi_18"] = round(min_btc_rsi_18, 2)
    metrics["btc_ret_24h_pct"] = round(btc_ret_24h * 100.0, 3)
    metrics["entry_price"] = round(entry_price, 6)
    metrics["stop_loss"] = round(stop_loss, 6)
    metrics["stop_loss_pct"] = round(((entry_price - stop_loss) / entry_price) * 100.0, 3)

    rank = compute_rank_score(
        "strat_10_4h_btc_leader_rebound",
        metrics["vol_ratio_4h"],
        metrics["ret_24h_pct"],
    )
    return StrategySignal(
        symbol=symbol,
        strategy_id="strat_10_4h_btc_leader_rebound",
        entry_price=entry_price,
        stop_loss=stop_loss,
        partial_tp_r=None,
        vol_ratio_4h=metrics["vol_ratio_4h"],
        ret_24h_pct=metrics["ret_24h_pct"],
        rank_score=rank,
        metrics=metrics,
    )


def evaluate_all_strategies(
    symbol: str,
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    btc_4h: pd.DataFrame | None = None,
    now_utc: datetime | None = None,
    enforce_daily_window: bool = True,
    active_strategies: list[str] | set[str] | None = None,
) -> list[StrategySignal]:
    """Evalúa las estrategias activas en orden de prioridad y devuelve las señales válidas."""
    allowed = set(active_strategies) if active_strategies is not None else set(STRATEGY_TIERS.keys())
    signals: list[StrategySignal] = []
    evaluators = [
        (
            "strat_07_daily_donchian_20_10",
            lambda: evaluate_strat_07(
                symbol,
                df_4h,
                df_1d,
                now_utc=now_utc,
                enforce_daily_window=enforce_daily_window,
                btc_4h=btc_4h,
            ),
        ),
        (
            "strat_08_4h_volume_ignition",
            lambda: evaluate_strat_08(symbol, df_4h, df_1d, btc_4h=btc_4h),
        ),
        (
            "strat_09_4h_giro_suelo",
            lambda: evaluate_strat_09(symbol, df_4h, df_1d, btc_4h=btc_4h),
        ),
        (
            "strat_10_4h_btc_leader_rebound",
            lambda: evaluate_strat_10(symbol, df_4h, df_1d, btc_4h=btc_4h),
        ),
    ]
    for strat_id, fn in evaluators:
        if strat_id not in allowed:
            continue
        sig = fn()
        if sig is not None:
            signals.append(sig)
    return signals


def detect_near_miss(
    symbol: str,
    df_4h: pd.DataFrame,
    df_1d: pd.DataFrame,
    open_symbols: set[str],
    btc_4h: pd.DataFrame | None = None,
    active_strategies: list[str] | set[str] | None = None,
) -> dict[str, Any] | None:
    """Detecta monedas cercanas a activar una estrategia activa excluyendo símbolos ya abiertos."""
    if symbol in open_symbols or len(df_4h) < 65 or len(df_1d) < 55:
        return None
    allowed = set(active_strategies) if active_strategies is not None else set(STRATEGY_TIERS.keys())

    close_4h = float(df_4h["close"].iloc[-1])
    ema20_1d = float(ema(df_1d["close"], 20).iloc[-1])
    ema50_1d = float(ema(df_1d["close"], 50).iloc[-1])
    donchian_high_20 = float(df_1d["high"].iloc[-21:-1].max())
    high_30_4h = float(df_4h["high"].iloc[-31:-1].max())
    vol_r = float(volume_ratio(df_4h["volume"], 20).iloc[-1] or 0.0)
    z_min_3 = float(zscore(df_4h["close"], 60).iloc[-3:].min())
    rsi_min_3 = float(rsi(df_4h["close"], 14).iloc[-3:].min())

    # Cerca de strat_07 (a menos de 1.5% del máximo Donchian 20D en tendencia alcista)
    if "strat_07_daily_donchian_20_10" in allowed and ema20_1d > ema50_1d and donchian_high_20 > 0:
        dist_pct = ((donchian_high_20 - close_4h) / donchian_high_20) * 100.0
        if 0.0 <= dist_pct <= 1.5:
            return {
                "symbol": symbol,
                "strategy_id": "strat_07_daily_donchian_20_10",
                "reason": f"A {dist_pct:.2f}% de ruptura Donchian 20D ({donchian_high_20:.4f})",
            }

    # Cerca de strat_08 (solo si está activa)
    if "strat_08_4h_volume_ignition" in allowed and close_4h > ema50_1d and high_30_4h > 0:
        dist_pct = ((high_30_4h - close_4h) / high_30_4h) * 100.0
        if -0.5 <= dist_pct <= 1.5 and vol_r >= 2.0:
            return {
                "symbol": symbol,
                "strategy_id": "strat_08_4h_volume_ignition",
                "reason": f"A {max(0.0, dist_pct):.2f}% de máximo 30v 4h con vol {vol_r:.2f}x",
            }

    # Cerca de strat_09 (capitulación extrema en formación esperando vela envolvente)
    if (
        "strat_09_4h_giro_suelo" in allowed
        and pd.notna(z_min_3)
        and pd.notna(rsi_min_3)
        and z_min_3 < -2.3
        and rsi_min_3 < 28.0
    ):
        return {
            "symbol": symbol,
            "strategy_id": "strat_09_4h_giro_suelo",
            "reason": f"Sobreventa extrema Z={z_min_3:.2f}, RSI={rsi_min_3:.1f} (esperando absorción)",
        }

    # Cerca de strat_10 (BTC liderando y activo cerca de cruzar EMA12)
    if "strat_10_4h_btc_leader_rebound" in allowed and btc_4h is not None and len(btc_4h) >= 30:
        btc_rsi_min = float(rsi(btc_4h["close"], 14).iloc[-18:].min())
        btc_ema12 = float(ema(btc_4h["close"], 12).iloc[-1])
        btc_ret = _ret_24h_pct(btc_4h)
        ema12_asset = float(ema(df_4h["close"], 12).iloc[-1])
        if btc_rsi_min < 35.0 and float(btc_4h["close"].iloc[-1]) > btc_ema12 and btc_ret > 2.0:
            dist_ema12 = ((ema12_asset - close_4h) / ema12_asset) * 100.0 if ema12_asset > 0 else 99.0
            if 0.0 <= dist_ema12 <= 1.2:
                return {
                    "symbol": symbol,
                    "strategy_id": "strat_10_4h_btc_leader_rebound",
                    "reason": f"BTC liderando (+{btc_ret:.1f}%) y activo a {dist_ema12:.2f}% de EMA12",
                }

    return None
