"""Ingesta histórica OHLCV desde Bitvavo (y proxy exclusivo Binance /EUR) hacia ArcticDB.

Regla AGENTS.md:
- Prohibido incluir la vela actual sin cerrar (candle_close_ts > now_utc).
- Prohibido mezclar pares /USDT o /USDC como proxy histórico.
- Chequeo de integridad: 0 duplicados, 0 huecos en las últimas 30 velas 4h y
  timestamp final >= último cierre oficial 4h.
"""

from __future__ import annotations

import argparse
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import ccxt
import pandas as pd

from bot.state_store import DATA_DIR, load_limits, log_incident, utc_now

ARCTIC_URI = f"lmdb://{(DATA_DIR / 'arctic').as_posix()}"

TIMEFRAME_MS: dict[str, int] = {
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}

# Fallback exclusivo en pares nativos /EUR en Binance (prohibido /USDT o /USDC)
SYMBOL_PROXIES: dict[str, tuple[str, str]] = {
    "BTC/EUR": ("binance", "BTC/EUR"),
    "ETH/EUR": ("binance", "ETH/EUR"),
    "SOL/EUR": ("binance", "SOL/EUR"),
    "SUI/EUR": ("binance", "SUI/EUR"),
    "XRP/EUR": ("binance", "XRP/EUR"),
    "ADA/EUR": ("binance", "ADA/EUR"),
    "AVAX/EUR": ("binance", "AVAX/EUR"),
    "LINK/EUR": ("binance", "LINK/EUR"),
    "DOT/EUR": ("binance", "DOT/EUR"),
    "NEAR/EUR": ("binance", "NEAR/EUR"),
    "LTC/EUR": ("binance", "LTC/EUR"),
    "UNI/EUR": ("binance", "UNI/EUR"),
}


def expected_last_closed_open_ts(
    timeframe: str = "4h", now_utc: datetime | None = None
) -> pd.Timestamp:
    """Devuelve el timestamp de apertura (UTC) de la última vela oficialmente cerrada."""
    now = (now_utc or utc_now()).astimezone(timezone.utc)
    tf_seconds = TIMEFRAME_MS[timeframe] // 1000
    epoch_sec = int(now.timestamp())
    current_open_sec = (epoch_sec // tf_seconds) * tf_seconds
    last_closed_open_sec = current_open_sec - tf_seconds
    return pd.Timestamp(last_closed_open_sec, unit="s", tz="UTC")


def drop_open_candle_if_live(
    df: pd.DataFrame, timeframe: str, now_utc: datetime | None = None
) -> pd.DataFrame:
    """Protección inteligente contra velas sin cerrar (Zero Lookahead).

    Calcula candle_close_ts = df.index[-1] + tf_ms:
    - Si candle_close_ts > now_utc: elimina la última fila (vela viva).
    - Si candle_close_ts <= now_utc: la conserva intacta.
    """
    if df.empty:
        return df
    now_ts = pd.Timestamp((now_utc or utc_now()).astimezone(timezone.utc))
    tf_delta = timedelta(milliseconds=TIMEFRAME_MS[timeframe])
    out = df.sort_index()
    while not out.empty:
        candle_close_ts = out.index[-1] + tf_delta
        if candle_close_ts > now_ts:
            out = out.iloc[:-1]
        else:
            break
    return out


def fetch_ohlcv_paginated(
    exchange: Any,
    symbol: str,
    timeframe: str,
    since_ms: int,
    now_utc: datetime | None = None,
    limit: int = 1000,
    max_pages: int = 50,
) -> pd.DataFrame:
    """Pagina OHLCV de forma segura descartando únicamente velas aún sin cerrar."""
    tf_ms = TIMEFRAME_MS[timeframe]
    now = (now_utc or utc_now()).astimezone(timezone.utc)
    now_ms = int(now.timestamp() * 1000)

    all_rows: list[list[float]] = []
    cursor = int(since_ms)
    pages = 0

    while cursor < now_ms and pages < max_pages:
        pages += 1
        batch = exchange.fetch_ohlcv(symbol, timeframe=timeframe, since=cursor, limit=limit)
        if not batch:
            break
        all_rows.extend(batch)
        last_ts = int(batch[-1][0])
        if last_ts < cursor:
            break
        next_cursor = last_ts + tf_ms
        if next_cursor <= cursor:
            break
        cursor = next_cursor
        if last_ts >= (now_ms - tf_ms):
            break
        rate_limit_s = max(getattr(exchange, "rateLimit", 100) / 1000.0, 0.05)
        time.sleep(min(rate_limit_s, 0.25))

    if not all_rows:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

    df = pd.DataFrame(
        all_rows, columns=["timestamp", "open", "high", "low", "close", "volume"]
    )
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    df = df.drop_duplicates(subset=["timestamp"]).set_index("timestamp").sort_index()
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = df[col].astype(float)

    return drop_open_candle_if_live(df, timeframe=timeframe, now_utc=now)


def check_ohlcv_integrity(
    df: pd.DataFrame,
    timeframe: str = "4h",
    now_utc: datetime | None = None,
    tail_bars: int = 30,
) -> tuple[bool, str]:
    """Valida integridad estricta antes de operar:
    0 duplicados, 0 huecos en las últimas `tail_bars` velas y frescura hasta el último cierre oficial.
    """
    if df is None or df.empty:
        return False, "BLOQUEADO (sin datos OHLCV)"
    if df.index.has_duplicates:
        return False, "BLOQUEADO (timestamps duplicados)"

    sorted_df = df.sort_index()
    expected_closed = expected_last_closed_open_ts(timeframe=timeframe, now_utc=now_utc)
    last_ts = sorted_df.index[-1]
    if last_ts.tzinfo is None:
        last_ts = last_ts.tz_localize("UTC")

    if last_ts < expected_closed:
        return (
            False,
            f"BLOQUEADO (desactualizado: último={last_ts.isoformat()}, esperado>={expected_closed.isoformat()})",
        )

    if len(sorted_df) < tail_bars:
        return False, f"BLOQUEADO (menos de {tail_bars} velas disponibles: {len(sorted_df)})"

    tail = sorted_df.iloc[-tail_bars:]
    expected_delta = timedelta(milliseconds=TIMEFRAME_MS[timeframe])
    diffs = tail.index.to_series().diff().dropna()
    gaps = diffs[diffs != expected_delta]
    if not gaps.empty:
        return False, f"BLOQUEADO (hueco velas {timeframe}: {len(gaps)} saltos en últimas {tail_bars})"

    if tail[["open", "high", "low", "close", "volume"]].isna().any().any():
        return False, f"BLOQUEADO (valores NaN en últimas {tail_bars} velas {timeframe})"

    return True, "OK"


def _get_arctic_lib(timeframe: str, arctic_dir: Path | None = None) -> Any:
    import arcticdb as adb

    base_dir = arctic_dir or (DATA_DIR / "arctic")
    base_dir.mkdir(parents=True, exist_ok=True)
    uri = f"lmdb://{base_dir.as_posix()}"
    store = adb.Arctic(uri)
    lib_name = f"ohlcv_{timeframe}"
    if lib_name not in store.list_libraries():
        store.create_library(lib_name)
    return store[lib_name]


def save_ohlcv_arctic(
    symbol: str,
    timeframe: str,
    df: pd.DataFrame,
    arctic_dir: Path | None = None,
) -> None:
    if df.empty:
        return
    lib = _get_arctic_lib(timeframe, arctic_dir=arctic_dir)
    clean_df = df.sort_index()
    clean_df = clean_df[~clean_df.index.duplicated(keep="last")]
    lib.write(symbol, clean_df)


def load_ohlcv_arctic(
    symbol: str,
    timeframe: str,
    arctic_dir: Path | None = None,
) -> pd.DataFrame:
    try:
        lib = _get_arctic_lib(timeframe, arctic_dir=arctic_dir)
        if not lib.has_symbol(symbol):
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        df = lib.read(symbol).data
        if df.index.tzinfo is None:
            df.index = df.index.tz_localize("UTC")
        return df.sort_index()
    except Exception:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])


def _merge_with_binance_eur_proxy(
    symbol: str,
    timeframe: str,
    bitvavo_df: pd.DataFrame,
    target_since_ms: int,
    now_utc: datetime,
) -> pd.DataFrame:
    """Completa únicamente historial antiguo faltante usando el par nativo /EUR en Binance."""
    proxy = SYMBOL_PROXIES.get(symbol)
    if not proxy:
        return bitvavo_df
    exchange_id, proxy_symbol = proxy
    if not proxy_symbol.endswith("/EUR"):
        raise ValueError(f"Prohibido proxy que no sea /EUR: {proxy_symbol}")

    earliest_needed_ts = pd.Timestamp(target_since_ms, unit="ms", tz="UTC")
    if not bitvavo_df.empty and bitvavo_df.index[0] <= earliest_needed_ts + timedelta(days=3):
        return bitvavo_df

    try:
        binance = getattr(ccxt, exchange_id)({"enableRateLimit": True})
        proxy_df = fetch_ohlcv_paginated(
            binance,
            proxy_symbol,
            timeframe=timeframe,
            since_ms=target_since_ms,
            now_utc=now_utc,
        )
        if proxy_df.empty:
            return bitvavo_df
        if bitvavo_df.empty:
            return proxy_df
        cutoff = bitvavo_df.index[0]
        older = proxy_df[proxy_df.index < cutoff]
        combined = pd.concat([older, bitvavo_df]).sort_index()
        return combined[~combined.index.duplicated(keep="last")]
    except Exception as exc:
        log_incident("WARNING", "ingest_history", f"Proxy Binance /EUR omitido para {symbol}: {exc}")
        return bitvavo_df


def ingest_all_pairs(
    days_4h: int = 120,
    days_1d: int = 400,
    use_proxy: bool = False,
    pairs: list[str] | None = None,
    arctic_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Actualiza velas cerradas 4h y 1d en ArcticDB para los 12 pares /EUR."""
    limits = load_limits()
    target_pairs = pairs or limits["pairs"]
    now = utc_now()
    bitvavo = ccxt.bitvavo({"enableRateLimit": True})
    summary: dict[str, dict[str, Any]] = {}

    for symbol in target_pairs:
        symbol_info: dict[str, Any] = {}
        for timeframe, default_days in (("4h", days_4h), ("1d", days_1d)):
            existing = load_ohlcv_arctic(symbol, timeframe, arctic_dir=arctic_dir)
            target_since_dt = now - timedelta(days=default_days)
            expected_bars = int((default_days * 24 * 3600 * 1000) // TIMEFRAME_MS[timeframe])
            needs_backfill = use_proxy and (
                existing.empty
                or existing.index[0].to_pydatetime() > target_since_dt + timedelta(days=7)
                or len(existing) < int(expected_bars * 0.85)
            )
            if not existing.empty and not needs_backfill:
                # Re-descargamos las últimas 10 velas para asegurar continuidad sin huecos
                since_dt = existing.index[-1].to_pydatetime() - timedelta(
                    milliseconds=TIMEFRAME_MS[timeframe] * 10
                )
            else:
                since_dt = target_since_dt
            since_ms = int(since_dt.timestamp() * 1000)

            try:
                fresh = fetch_ohlcv_paginated(
                    bitvavo,
                    symbol,
                    timeframe=timeframe,
                    since_ms=since_ms,
                    now_utc=now,
                )
                if not existing.empty and not fresh.empty:
                    merged = pd.concat([existing, fresh]).sort_index()
                    merged = merged[~merged.index.duplicated(keep="last")]
                elif not fresh.empty:
                    merged = fresh
                else:
                    merged = existing

                if use_proxy:
                    full_since_ms = int((now - timedelta(days=default_days)).timestamp() * 1000)
                    merged = _merge_with_binance_eur_proxy(
                        symbol, timeframe, merged, full_since_ms, now
                    )

                merged = drop_open_candle_if_live(merged, timeframe=timeframe, now_utc=now)
                save_ohlcv_arctic(symbol, timeframe, merged, arctic_dir=arctic_dir)

                if timeframe == "4h":
                    ok, reason = check_ohlcv_integrity(merged, timeframe="4h", now_utc=now)
                else:
                    ok, reason = (not merged.empty, "OK" if not merged.empty else "SIN_DATOS")
                symbol_info[timeframe] = {
                    "rows": len(merged),
                    "last_ts": merged.index[-1].isoformat() if not merged.empty else None,
                    "ok": ok,
                    "reason": reason,
                }
            except Exception as exc:
                msg = f"Error descargando {symbol} ({timeframe}): {exc}"
                log_incident("WARNING", "ingest_history", msg)
                symbol_info[timeframe] = {"rows": len(existing), "ok": False, "reason": str(exc)}
        summary[symbol] = symbol_info
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingesta OHLCV Bitvavo -> ArcticDB")
    parser.add_argument("--days-4h", type=int, default=120, help="Días históricos 4h iniciales")
    parser.add_argument("--days-1d", type=int, default=400, help="Días históricos 1d iniciales")
    parser.add_argument(
        "--backfill-proxy",
        action="store_true",
        help="Activa proxy Binance /EUR para completar historia antigua (backtesting)",
    )
    args = parser.parse_args()
    result = ingest_all_pairs(
        days_4h=args.days_4h,
        days_1d=args.days_1d,
        use_proxy=args.backfill_proxy,
    )
    ok_count = sum(1 for info in result.values() if info.get("4h", {}).get("ok"))
    print(f"[ingest_history] Completado: {ok_count}/{len(result)} pares íntegros en 4h.")


if __name__ == "__main__":
    main()
