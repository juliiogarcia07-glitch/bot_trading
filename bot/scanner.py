"""Motor de escaneo 4h en dos fases: Nivel 0 + Ranking -> Riesgo -> Comité IA -> Ejecución.

Se ejecuta al cierre de vela 4h (00, 04, 08, 12, 16, 20:00:15 UTC).
Tras el escaneo de las 20:00 UTC envía el Briefing Diario L5 por Telegram.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from bot.ai_router import generate_daily_briefing, run_analyst, run_skeptic
from bot.executor import (
    execute_entry,
    execute_exit,
    fetch_orderbook_spread_pct,
    get_bitvavo_client,
)
from bot.ingest_history import (
    check_ohlcv_integrity,
    ingest_all_pairs,
    load_ohlcv_arctic,
)
from bot.notifier import send_telegram
from bot.quant_metrics import (
    StrategySignal,
    check_strat_07_daily_exit,
    detect_near_miss,
    evaluate_all_strategies,
)
from bot.risk_check import (
    check_daily_reset,
    compute_drawdown_pct,
    compute_mark_to_market_equity,
    evaluate_risk,
)
from bot.state_store import (
    CALENDAR_PATH,
    INCIDENTS_PATH,
    KILL_PATH,
    LEARNING_PATH,
    NEWS_CACHE_PATH,
    SCANNER_STATUS_PATH,
    STATE_PATH,
    TRADES_CSV_PATH,
    append_trade_csv,
    atomic_write_json,
    load_limits,
    load_state,
    log_incident,
    read_json,
    save_state,
    state_transaction_lock,
    utc_iso,
    utc_now,
)


def _log_veto_csv(
    mode: str,
    signal: StrategySignal,
    status: str,
    reason: str,
    analyst_regime: str = "",
    analyst_confidence: float | str = "",
    skeptic_verdict: str = "",
    trades_csv_path: Path = TRADES_CSV_PATH,
) -> None:
    append_trade_csv(
        {
            "trade_id": f"VETO-{signal.symbol.replace('/', '')}-{utc_now().strftime('%H%M%S')}",
            "timestamp_utc": utc_iso(),
            "mode": mode,
            "symbol": signal.symbol,
            "strategy_id": signal.strategy_id,
            "status": status,
            "side": "BUY",
            "qty": "",
            "entry_price": round(signal.entry_price, 8),
            "exit_price": "",
            "stop_loss": round(signal.stop_loss, 8),
            "trailing_stop": "",
            "notional_eur": "",
            "risk_eur": "",
            "fees_slippage_eur": "",
            "pnl_eur": "",
            "r_multiple": "",
            "analyst_regime": analyst_regime,
            "analyst_confidence": analyst_confidence,
            "skeptic_verdict": skeptic_verdict,
            "reason_and_version": reason[:300],
        },
        csv_path=trades_csv_path,
    )


def run_scanner_cycle(
    *,
    now_utc: datetime | None = None,
    skip_ingest: bool = False,
    exchange: Any | None = None,
    state_path: Path = STATE_PATH,
    scanner_status_path: Path = SCANNER_STATUS_PATH,
    trades_csv_path: Path = TRADES_CSV_PATH,
    kill_path: Path = KILL_PATH,
    calendar_path: Path = CALENDAR_PATH,
) -> dict[str, Any]:
    """Ejecuta el ciclo completo de escaneo 4h en dos fases."""
    now = (now_utc or utc_now()).astimezone(timezone.utc)
    limits = load_limits()
    mode = str(limits.get("mode", "PAPER")).upper()
    pairs: list[str] = limits["pairs"]
    ai_cfg = limits.get("ai", {})

    if not skip_ingest:
        ingest_all_pairs(pairs=pairs)

    ex = exchange or get_bitvavo_client(require_auth=(mode == "LIVE"))

    # Cargar dataframes 4h y 1d verificando integridad
    data_4h: dict[str, pd.DataFrame] = {}
    data_1d: dict[str, pd.DataFrame] = {}
    closes_4h: dict[str, pd.Series] = {}
    current_prices: dict[str, float] = {}
    pairs_status: dict[str, dict[str, Any]] = {}

    for sym in pairs:
        df4 = load_ohlcv_arctic(sym, "4h")
        df1 = load_ohlcv_arctic(sym, "1d")
        ok, integrity_msg = check_ohlcv_integrity(df4, timeframe="4h", now_utc=now)
        last_close = round(float(df4["close"].iloc[-1]), 6) if not df4.empty else None
        pairs_status[sym] = {
            "close_4h": last_close,
            "rows_4h": len(df4),
            "rows_1d": len(df1),
            "integrity": integrity_msg,
            "ok": ok,
        }
        if last_close is not None:
            current_prices[sym] = last_close
        if not ok:
            log_incident("WARNING", "scanner", f"{sym}: {integrity_msg}", INCIDENTS_PATH)
            continue
        data_4h[sym] = df4
        data_1d[sym] = df1
        closes_4h[sym] = df4["close"]

    # Salida tendencial diaria de strat_07 en el cierre de las 00:00 UTC
    if now.hour < 4:
        with state_transaction_lock(state_path):
            state = check_daily_reset(load_state(path=state_path), now_utc=now)
            remaining_positions = []
            for pos in state.get("open_positions", []):
                sym = pos["symbol"]
                if (
                    pos.get("strategy_id") == "strat_07_daily_donchian_20_10"
                    and sym in data_1d
                    and check_strat_07_daily_exit(data_1d[sym])
                ):
                    exit_px = current_prices.get(sym, float(pos["entry_price"]))
                    pnl = execute_exit(
                        pos,
                        exit_px,
                        "DONCHIAN_10D_DAILY_EXIT",
                        limits,
                        exchange=ex,
                        trades_csv_path=trades_csv_path,
                    )
                    state["balance"] = round(float(state["balance"]) + pnl, 2)
                else:
                    remaining_positions.append(pos)
            state["open_positions"] = remaining_positions
            save_state(state, path=state_path)

    # FASE 1 (Coste 0 EUR): Evaluar 12 pares y ordenar por rank_score
    state_snapshot = load_state(path=state_path)
    open_symbols = {p["symbol"] for p in state_snapshot.get("open_positions", [])}
    btc_4h = data_4h.get("BTC/EUR")

    candidates: list[StrategySignal] = []
    near_misses: list[dict[str, Any]] = []

    active_strategies = limits.get("active_strategies")
    for sym in pairs:
        if sym not in data_4h or sym not in data_1d:
            continue
        sigs = evaluate_all_strategies(
            sym,
            data_4h[sym],
            data_1d[sym],
            btc_4h=btc_4h,
            now_utc=now,
            enforce_daily_window=True,
            active_strategies=active_strategies,
        )
        if sigs:
            # Conservar la señal de mayor prioridad para este símbolo
            best_sig = max(sigs, key=lambda s: s.rank_score)
            candidates.append(best_sig)
        else:
            nm = detect_near_miss(
                sym,
                data_4h[sym],
                data_1d[sym],
                open_symbols=open_symbols,
                btc_4h=btc_4h,
                active_strategies=active_strategies,
            )
            if nm is not None:
                near_misses.append(nm)

    candidates.sort(key=lambda s: s.rank_score, reverse=True)

    # Cargar contexto contextual para L2A solo si hay candidatos
    news_cache = read_json(NEWS_CACHE_PATH, default={"items": []}) or {"items": []}
    news_items = news_cache.get("items", [])
    calendar_text = (
        calendar_path.read_text(encoding="utf-8") if Path(calendar_path).exists() else ""
    )
    learning_text = (
        LEARNING_PATH.read_text(encoding="utf-8") if LEARNING_PATH.exists() else ""
    )

    executed_trades: list[str] = []
    vetoes: list[dict[str, str]] = []

    # FASE 2 (Ordenada de mayor a menor rank_score): Riesgo -> Comité IA -> Ejecución
    for sig in candidates:
        spread_pct, _mid = fetch_orderbook_spread_pct(ex, sig.symbol)

        with state_transaction_lock(state_path):
            state = check_daily_reset(load_state(path=state_path), now_utc=now)
            risk_dec = evaluate_risk(
                symbol=sig.symbol,
                strategy_id=sig.strategy_id,
                entry_price=sig.entry_price,
                stop_loss=sig.stop_loss,
                spread_pct=spread_pct,
                state=state,
                limits=limits,
                closes_4h_by_symbol=closes_4h,
                current_prices=current_prices,
                now_utc=now,
                kill_path=kill_path,
                calendar_path=calendar_path,
            )
            save_state(state, path=state_path)

        if not risk_dec.approved:
            _log_veto_csv(mode, sig, risk_dec.veto_code, risk_dec.reason, trades_csv_path=trades_csv_path)
            vetoes.append({"symbol": sig.symbol, "code": risk_dec.veto_code, "reason": risk_dec.reason})
            continue

        # Comité Adversarial Gemini: L2A Analista -> L2B Escéptico Aislado
        analyst_out = run_analyst(
            metrics_json=sig.metrics,
            news_items=news_items,
            calendar_excerpt=calendar_text,
            learning_text=learning_text,
        )
        min_conf = float(ai_cfg.get("min_analyst_confidence", 0.75))
        min_qual = int(ai_cfg.get("min_analyst_quality", 2))
        if (
            analyst_out.direction != "long"
            or analyst_out.quality < min_qual
            or analyst_out.confidence < min_conf
        ):
            reason = f"L2A veto: dir={analyst_out.direction}, q={analyst_out.quality}, conf={analyst_out.confidence:.2f} | {analyst_out.thesis}"
            _log_veto_csv(
                mode,
                sig,
                "AI-L2A_VETO",
                reason,
                analyst_regime=analyst_out.regime,
                analyst_confidence=analyst_out.confidence,
                trades_csv_path=trades_csv_path,
            )
            vetoes.append({"symbol": sig.symbol, "code": "AI-L2A_VETO", "reason": reason})
            continue

        # L2B Escéptico Aislado: recibe SOLO metrics_json y JSON de salida del Analista
        skeptic_out = run_skeptic(
            metrics_json=sig.metrics,
            analyst_output_json=analyst_out.model_dump(),
        )
        if skeptic_out.verdict != "PASS":
            reason = f"L2B KILL: {skeptic_out.reason}"
            _log_veto_csv(
                mode,
                sig,
                "AI-L2B_KILL",
                reason,
                analyst_regime=analyst_out.regime,
                analyst_confidence=analyst_out.confidence,
                skeptic_verdict=skeptic_out.verdict,
                trades_csv_path=trades_csv_path,
            )
            vetoes.append({"symbol": sig.symbol, "code": "AI-L2B_KILL", "reason": reason})
            continue

        # Ejecución atómica bajo state_transaction_lock
        with state_transaction_lock(state_path):
            state = load_state(path=state_path)
            # Doble verificación por concurrencia
            if any(p["symbol"] == sig.symbol for p in state.get("open_positions", [])):
                continue
            reason_summary = f"Analista: {analyst_out.thesis} | Escéptico: {skeptic_out.reason} (v1)"
            new_pos = execute_entry(
                symbol=sig.symbol,
                strategy_id=sig.strategy_id,
                entry_price=sig.entry_price,
                stop_loss=sig.stop_loss,
                partial_tp_r=sig.partial_tp_r,
                capital_eur=risk_dec.capital_eur,
                risk_eur=risk_dec.risk_eur,
                analyst_regime=analyst_out.regime,
                analyst_confidence=analyst_out.confidence,
                skeptic_verdict=skeptic_out.verdict,
                reason_and_version=reason_summary,
                limits=limits,
                exchange=ex,
                trades_csv_path=trades_csv_path,
            )
            if new_pos is not None:
                state.setdefault("open_positions", []).append(new_pos)
                save_state(state, path=state_path)
                executed_trades.append(sig.symbol)

    status_payload = {
        "last_scan_utc": utc_iso(now),
        "mode": mode,
        "signals_found": [
            {
                "symbol": s.symbol,
                "strategy_id": s.strategy_id,
                "rank_score": round(s.rank_score, 2),
                "entry_price": round(s.entry_price, 6),
                "stop_loss": round(s.stop_loss, 6),
            }
            for s in candidates
        ],
        "executed_trades": executed_trades,
        "vetoes": vetoes,
        "near_misses": near_misses,
        "pairs_status": pairs_status,
    }
    atomic_write_json(scanner_status_path, status_payload)

    # Briefing Diario L5 tras el escaneo de las 20:00 UTC (21:00 Madrid)
    if now.hour == 20:
        final_state = load_state(path=state_path)
        mtm, _unrl, free_cash = compute_mark_to_market_equity(final_state, current_prices)
        peak = max(float(final_state.get("peak_equity", mtm)), mtm)
        briefing_ctx = {
            "timestamp_utc": utc_iso(now),
            "mode": mode,
            "equity_eur": round(mtm, 2),
            "free_cash_eur": round(free_cash, 2),
            "drawdown_pct": round(compute_drawdown_pct(mtm, peak), 4),
            "open_positions_count": len(final_state.get("open_positions", [])),
            "executed_today": executed_trades,
            "near_misses": near_misses[:5],
            "top_news": news_items[-5:],
            "calendar_excerpt": calendar_text[:600],
        }
        briefing = generate_daily_briefing(briefing_ctx)
        send_telegram(briefing, severity="BRIEFING")

    return status_payload


def main() -> None:
    res = run_scanner_cycle()
    print(
        f"[scanner] {res['last_scan_utc']} | Señales={len(res['signals_found'])} | "
        f"Ejecutadas={len(res['executed_trades'])} | Near-misses={len(res['near_misses'])}"
    )


if __name__ == "__main__":
    main()
