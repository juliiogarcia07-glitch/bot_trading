"""Demonio vigilante adaptativo 24/7 (15s con posiciones abiertas / 60s en reposo).

Gestiona en tiempo real:
- Break-Even (+0,60%) y Trailing Stop con bloque de rescate del SL previo.
- Venta parcial del 50% (+1,5R en strat_09, +2,0R en strat_07/08 si nocional >= 20 EUR).
- Take Profit completo (100% en +2,0R en strat_10).
- Time-Stop (24 velas 4h si < +1,0R en strat_08/09; 18 velas 4h si < +0,8R en strat_10).
- Crisis L3 ante caída <= -4,0% en vela 15m (con cooldown de 15 min por posición).
- Fusión transaccional segura bajo state_transaction_lock().
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from bot.ai_router import evaluate_crisis
from bot.executor import (
    cancel_native_sl,
    execute_exit,
    execute_partial_tp,
    get_bitvavo_client,
    place_native_sl,
    sync_capital_flows,
)
from bot.notifier import poll_telegram_commands, send_telegram
from bot.risk_check import (
    check_daily_reset,
    compute_drawdown_pct,
    compute_mark_to_market_equity,
)
from bot.state_store import (
    HEARTBEAT_STATUS_PATH,
    INCIDENTS_PATH,
    KILL_PATH,
    PORTFOLIO_HISTORY_PATH,
    STATE_PATH,
    TRADES_CSV_PATH,
    atomic_write_json,
    load_limits,
    load_state,
    log_incident,
    record_portfolio_point,
    save_state,
    state_transaction_lock,
    trigger_kill_switch,
    utc_iso,
    utc_now,
)

# Cooldown en memoria de llamadas L3 Crisis por trade_id
_CRISIS_COOLDOWN_UNTIL: dict[str, datetime] = {}


def _fetch_live_price_and_15m_drop(
    exchange: Any, symbol: str
) -> tuple[float | None, float]:
    """Devuelve (último_precio, retorno_vela_15m)."""
    last_price: float | None = None
    drop_15m = 0.0
    try:
        ticker = exchange.fetch_ticker(symbol)
        last_price = float(ticker.get("last") or ticker.get("close") or 0.0) or None
    except Exception:
        pass
    try:
        ohlcv = exchange.fetch_ohlcv(symbol, timeframe="15m", limit=2)
        if ohlcv:
            bar = ohlcv[-1]
            bar_open = float(bar[1])
            bar_close = float(bar[4])
            if last_price is None and bar_close > 0:
                last_price = bar_close
            if bar_open > 0:
                drop_15m = (bar_close / bar_open) - 1.0
    except Exception:
        pass
    return last_price, drop_15m


def _replace_native_sl_safely(
    exchange: Any,
    position: dict[str, Any],
    new_sl: float,
    mode: str,
    markets: dict[str, Any] | None,
) -> bool:
    """Cancela el SL nativo anterior y coloca el nuevo; si falla, restaura el previo."""
    if mode != "LIVE":
        position["stop_loss"] = round(new_sl, 8)
        return True

    symbol = position["symbol"]
    old_sl = float(position["stop_loss"])
    old_sl_id = str(position.get("sl_order_id", ""))
    qty = float(position["qty"])
    market_info = (markets or exchange.load_markets())[symbol]

    cancel_native_sl(exchange, symbol, old_sl_id, mode="LIVE")
    try:
        new_id, clamped_qty, clamped_sl = place_native_sl(
            exchange, symbol, qty, new_sl, market_info, mode="LIVE", clamp_free_balance=True
        )
        position["sl_order_id"] = new_id
        position["qty"] = round(clamped_qty, 8)
        position["stop_loss"] = round(clamped_sl, 8)
        return True
    except Exception as exc:
        log_incident(
            "WARNING",
            "heartbeat",
            f"Fallo actualizando SL nativo en {symbol} ({exc}); restaurando SL previo {old_sl}.",
            INCIDENTS_PATH,
        )
        try:
            rescue_id, _, rescue_sl = place_native_sl(
                exchange, symbol, qty, old_sl, market_info, mode="LIVE", clamp_free_balance=True
            )
            position["sl_order_id"] = rescue_id
            position["stop_loss"] = round(rescue_sl, 8)
        except Exception as rescue_exc:
            log_incident(
                "CRITICAL",
                "heartbeat",
                f"RESCATE SL FALLIDO en {symbol}: {rescue_exc}",
                INCIDENTS_PATH,
            )
            send_telegram(
                f"ERROR CRÍTICO restaurando SL en {symbol}: {rescue_exc}",
                severity="CRITICAL",
            )
        return False


def reconcile_native_sl(
    exchange: Any,
    position: dict[str, Any],
    last_price: float,
    markets: dict[str, Any] | None,
    limits: dict[str, Any],
    *,
    trades_csv_path: Path = TRADES_CSV_PATH,
    incidents_path: Path = INCIDENTS_PATH,
    retry_delay_seconds: float = 1.0,
) -> tuple[str, float]:
    """Reconciliación activa de Stop Loss nativo en Bitvavo (MODE: LIVE).

    Verifica que la orden stopLoss de toda posición LIVE sigue realmente abierta:
    - Si fue ejecutada ('closed'/'filled'): cierra contablemente como NATIVE_STOP_LOSS.
    - Si está viva ('open'/'new'/'active'): devuelve ('OK', 0.0).
    - Si fue cancelada/expirada/desaparecida: intenta recolocarla hasta 2 veces con clamping
      de saldo libre; si falla tras 2 intentos, cierra a mercado de emergencia para no dejar
      jamás una posición LIVE desprotegida.
    """
    symbol = position["symbol"]
    cur_sl = float(position["stop_loss"])
    sl_id = str(position.get("sl_order_id", "")).strip()

    needs_restore = False
    if not sl_id or sl_id == "PAPER_SL":
        needs_restore = True
    else:
        try:
            sl_order = exchange.fetch_order(sl_id, symbol)
            status = str(sl_order.get("status", "")).lower()
            if status in {"closed", "filled"}:
                fill_px = float(sl_order.get("average") or sl_order.get("price") or cur_sl)
                pnl = execute_exit(
                    position,
                    fill_px,
                    "NATIVE_STOP_LOSS",
                    limits,
                    sl_already_filled=True,
                    exchange=exchange,
                    trades_csv_path=trades_csv_path,
                )
                return "CLOSED", pnl
            if status in {"open", "new", "active"}:
                return "OK", 0.0
            # canceled / expired / rejected -> restaurar inmediatamente
            needs_restore = True
            log_incident(
                "WARNING",
                "heartbeat",
                f"Reconciliación SL nativo {symbol}: orden {sl_id} en estado '{status}'. Restaurando...",
                incidents_path,
            )
        except Exception as exc:
            err_msg = str(exc).lower()
            if any(k in err_msg for k in ("not found", "unknown order", "240", "does not exist")):
                needs_restore = True
                log_incident(
                    "WARNING",
                    "heartbeat",
                    f"Reconciliación SL nativo {symbol}: orden {sl_id} no encontrada ({exc}). Restaurando...",
                    incidents_path,
                )
            else:
                # Error transitorio de red/API: no cancelar ni tocar, reintentar en el próximo ciclo
                return "OK", 0.0

    if not needs_restore:
        return "OK", 0.0

    # Comprobar si todavía poseemos saldo libre del activo en Bitvavo
    base = symbol.split("/")[0]
    try:
        bal = exchange.fetch_balance() or {}
        free_base = float((bal.get("free") or {}).get(base, 0.0))
    except Exception:
        return "OK", 0.0

    if free_base <= 1e-12:
        # El activo ya no está en balance (venta externa o SL ya liquidado)
        pnl = execute_exit(
            position,
            last_price,
            "RECONCILED_ZERO_BALANCE",
            limits,
            sl_already_filled=True,
            exchange=exchange,
            trades_csv_path=trades_csv_path,
        )
        return "CLOSED", pnl

    market_info = (markets or exchange.load_markets())[symbol]
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            new_id, clamped_qty, clamped_sl = place_native_sl(
                exchange,
                symbol,
                min(float(position["qty"]), free_base),
                cur_sl,
                market_info,
                mode="LIVE",
                clamp_free_balance=True,
            )
            position["sl_order_id"] = new_id
            position["qty"] = round(clamped_qty, 8)
            position["stop_loss"] = round(clamped_sl, 8)
            log_incident(
                "WARNING",
                "heartbeat",
                f"SL nativo restaurado automáticamente en {symbol}: id={new_id}, SL={clamped_sl}.",
                incidents_path,
            )
            send_telegram(
                f"RECONCILIACIÓN SL [{symbol}]: la orden Stop Loss previa faltaba y ha sido restaurada automáticamente en {clamped_sl:.6f} EUR.",
                severity="WARN",
            )
            return "RESTORED", 0.0
        except Exception as exc:
            last_err = exc
            if attempt == 0 and retry_delay_seconds > 0:
                time.sleep(retry_delay_seconds)

    # Falló la restauración tras 2 intentos -> cierre de emergencia inmediato a mercado
    log_incident(
        "CRITICAL",
        "heartbeat",
        f"EMERGENCY_SL_RECONCILE_FAILED en {symbol}: imposible restaurar SL tras 2 intentos ({last_err}). Cerrando a mercado.",
        incidents_path,
    )
    pnl = execute_exit(
        position,
        last_price,
        f"EMERGENCY_SL_RECONCILE_FAILED: {last_err}",
        limits,
        sl_already_filled=False,
        prefer_maker=False,
        exchange=exchange,
        trades_csv_path=trades_csv_path,
    )
    send_telegram(
        f"CIERRE DE EMERGENCIA [{symbol}]: no se pudo restaurar el Stop Loss nativo ({last_err}); posición cerrada a mercado.",
        severity="CRITICAL",
    )
    return "CLOSED", pnl


def _evaluate_position_exit_rules(
    position: dict[str, Any],
    last_price: float,
    drop_15m: float,
    now: datetime,
    limits: dict[str, Any],
    exchange: Any | None,
    markets: dict[str, Any] | None,
    trades_csv_path: Path,
) -> tuple[str, float]:
    """Evalúa reconciliación SL, Crisis L3, BE/Trailing, Parcial 50%, TP 100% y Time-Stop.

    Devuelve (status, realized_pnl_delta) donde status es "OPEN" o "CLOSED".
    """
    mode = str(limits.get("mode", "PAPER")).upper()
    strat_id = position["strategy_id"]
    exit_cfg = limits.get("exits", {}).get(strat_id, {})
    risk_cfg = limits.get("risk", {})

    entry_price = float(position["entry_price"])
    init_sl = float(position["initial_stop_loss"])
    cur_sl = float(position["stop_loss"])
    one_r = max(entry_price - init_sl, 1e-9)
    current_r = (last_price - entry_price) / one_r

    # Actualizar velas 4h transcurridas desde apertura
    try:
        opened_dt = datetime.fromisoformat(
            str(position["opened_utc"]).replace("Z", "+00:00")
        ).astimezone(timezone.utc)
        position["candles_4h_held"] = max(
            0, int((now - opened_dt).total_seconds() // (4 * 3600))
        )
    except (KeyError, ValueError):
        pass

    # 1. Reconciliación activa de Stop Loss nativo en LIVE (o chequeo de precio en PAPER)
    if mode == "LIVE" and exchange is not None:
        rec_status, rec_pnl = reconcile_native_sl(
            exchange,
            position,
            last_price,
            markets,
            limits,
            trades_csv_path=trades_csv_path,
        )
        if rec_status == "CLOSED":
            return "CLOSED", rec_pnl
        cur_sl = float(position["stop_loss"])
    elif last_price <= cur_sl:
        reason = "TRAILING_OR_BE_STOP" if position.get("breakeven_active") else "STOP_LOSS"
        pnl = execute_exit(
            position,
            cur_sl,
            reason,
            limits,
            sl_already_filled=True,
            exchange=exchange,
            trades_csv_path=trades_csv_path,
        )
        return "CLOSED", pnl

    # 2. Crisis L3: caída <= -4.0% en 15m (con cooldown de 15 min por posición)
    crisis_drop_thresh = float(risk_cfg.get("crisis_15m_drop_pct", -0.04))
    crisis_cooldown_min = int(risk_cfg.get("crisis_cooldown_minutes", 15))
    tid = position["trade_id"]
    if drop_15m <= crisis_drop_thresh:
        cooldown_until = _CRISIS_COOLDOWN_UNTIL.get(tid)
        if cooldown_until is None or now >= cooldown_until:
            _CRISIS_COOLDOWN_UNTIL[tid] = now + timedelta(minutes=crisis_cooldown_min)
            decision = evaluate_crisis(
                position["symbol"],
                drop_15m,
                {
                    "strategy_id": strat_id,
                    "entry_price": entry_price,
                    "last_price": last_price,
                    "stop_loss": cur_sl,
                    "current_r": round(current_r, 2),
                },
            )
            if decision.action == "close_all_immediately":
                pnl = execute_exit(
                    position,
                    last_price,
                    f"CRISIS_L3: {decision.reason}",
                    limits,
                    prefer_maker=False,
                    exchange=exchange,
                    trades_csv_path=trades_csv_path,
                )
                return "CLOSED", pnl

    realized_delta = 0.0
    be_trigger_r = float(exit_cfg.get("be_trigger_r", 1.0))
    be_buffer = float(exit_cfg.get("be_fee_buffer_pct", 0.006))
    trail_mult = float(exit_cfg.get("trailing_r_mult", 1.0))

    # 3. Take Profit completo 100% (strat_10 en +2.0R) usando Maker con respaldo a mercado
    full_tp_r = exit_cfg.get("full_tp_r")
    if full_tp_r is not None and current_r >= float(full_tp_r):
        pnl = execute_exit(
            position,
            last_price,
            f"FULL_TP_+{full_tp_r}R",
            limits,
            prefer_maker=True,
            exchange=exchange,
            trades_csv_path=trades_csv_path,
        )
        return "CLOSED", pnl

    # 4. Venta Parcial 50% (+1.5R en strat_09, +2.0R en strat_07/08 si nocional inicial >= 20 EUR)
    partial_tp_r = position.get("partial_tp_r")
    if partial_tp_r is None:
        partial_tp_r = exit_cfg.get("partial_tp_r")
    min_partial_notional = float(risk_cfg.get("min_partial_notional_eur", 20.0))

    if (
        partial_tp_r is not None
        and not position.get("partial_taken", False)
        and current_r >= float(partial_tp_r)
        and float(position.get("notional_eur", 0.0)) >= min_partial_notional
    ):
        be_floor = entry_price * (1.0 + be_buffer)
        target_sl = max(cur_sl, be_floor, last_price - trail_mult * one_r)
        position, partial_pnl = execute_partial_tp(
            position,
            exit_price=last_price,
            new_sl_price=target_sl,
            limits=limits,
            exchange=exchange,
            trades_csv_path=trades_csv_path,
        )
        realized_delta += partial_pnl
        cur_sl = float(position["stop_loss"])

    # 5. Break-Even (+0.60%) y Trailing Stop
    if current_r >= be_trigger_r:
        be_floor = entry_price * (1.0 + be_buffer)
        candidate_sl = max(cur_sl, be_floor, last_price - trail_mult * one_r)
        if candidate_sl > cur_sl * 1.0005:
            if _replace_native_sl_safely(exchange, position, candidate_sl, mode, markets):
                position["breakeven_active"] = True
                position["trailing_stop"] = position["stop_loss"]

    # 6. Time-Stop (strat_08/09: 24 velas si < +1.0R; strat_10: 18 velas si < +0.8R; strat_07: None)
    time_stop_candles = exit_cfg.get("time_stop_candles")
    time_stop_min_r = exit_cfg.get("time_stop_min_r")
    if (
        time_stop_candles is not None
        and time_stop_min_r is not None
        and int(position.get("candles_4h_held", 0)) >= int(time_stop_candles)
        and current_r < float(time_stop_min_r)
    ):
        pnl = execute_exit(
            position,
            last_price,
            f"TIME_STOP_{time_stop_candles}x4h",
            limits,
            exchange=exchange,
            trades_csv_path=trades_csv_path,
        )
        return "CLOSED", realized_delta + pnl

    return "OPEN", realized_delta


def run_heartbeat_once(
    *,
    now_utc: datetime | None = None,
    exchange: Any | None = None,
    prices_override: dict[str, tuple[float, float]] | None = None,
    poll_telegram: bool = True,
    state_path: Path = STATE_PATH,
    heartbeat_status_path: Path = HEARTBEAT_STATUS_PATH,
    portfolio_history_path: Path = PORTFOLIO_HISTORY_PATH,
    trades_csv_path: Path = TRADES_CSV_PATH,
    kill_path: Path = KILL_PATH,
) -> dict[str, Any]:
    """Ejecuta un ciclo de vigilancia y fusiona el estado de forma transaccional."""
    now = (now_utc or utc_now()).astimezone(timezone.utc)
    limits = load_limits()
    mode = str(limits.get("mode", "PAPER")).upper()

    state_snapshot = load_state(path=state_path)
    positions_snapshot = [dict(p) for p in state_snapshot.get("open_positions", [])]

    ex = exchange
    if ex is None and (positions_snapshot or mode == "LIVE"):
        ex = get_bitvavo_client(require_auth=(mode == "LIVE"))
    markets = None
    if mode == "LIVE" and ex is not None and positions_snapshot:
        try:
            markets = ex.load_markets()
        except Exception:
            markets = None

    current_prices: dict[str, float] = {}
    updated_by_id: dict[str, dict[str, Any]] = {}
    closed_ids: set[str] = set()
    total_realized_delta = 0.0

    for pos in positions_snapshot:
        sym = pos["symbol"]
        if prices_override and sym in prices_override:
            last_px, drop_15m = prices_override[sym]
        elif ex is not None:
            last_px, drop_15m = _fetch_live_price_and_15m_drop(ex, sym)
        else:
            last_px, drop_15m = float(pos["entry_price"]), 0.0

        if last_px is None:
            updated_by_id[pos["trade_id"]] = pos
            continue

        current_prices[sym] = last_px
        status, pnl_delta = _evaluate_position_exit_rules(
            pos,
            last_px,
            drop_15m,
            now,
            limits,
            ex,
            markets,
            trades_csv_path,
        )
        total_realized_delta += pnl_delta
        if status == "CLOSED":
            closed_ids.add(pos["trade_id"])
        else:
            updated_by_id[pos["trade_id"]] = pos

    # Fusión transaccional segura (AGENTS.md): recargar state.json dentro de state_transaction_lock()
    with state_transaction_lock(state_path):
        fresh_state = check_daily_reset(load_state(path=state_path), now_utc=now)
        if mode == "LIVE" and ex is not None:
            fresh_state = sync_capital_flows(fresh_state, ex)
        elif abs(total_realized_delta) > 0:
            fresh_state["balance"] = round(
                float(fresh_state.get("balance", 0.0)) + total_realized_delta, 2
            )

        merged_positions: list[dict[str, Any]] = []
        for pos in fresh_state.get("open_positions", []):
            tid = pos["trade_id"]
            if tid in closed_ids:
                continue
            if tid in updated_by_id:
                merged_positions.append(updated_by_id[tid])
            else:
                # Posición recién abierta de forma concurrente por scanner.py -> conservar intacta
                merged_positions.append(pos)

        fresh_state["open_positions"] = merged_positions
        mtm, unrealized, free_cash = compute_mark_to_market_equity(
            fresh_state, current_prices=current_prices
        )
        if mtm > float(fresh_state.get("peak_equity", mtm)):
            fresh_state["peak_equity"] = round(mtm, 2)
        dd_pct = compute_drawdown_pct(mtm, float(fresh_state.get("peak_equity", mtm)))

        if dd_pct <= float(limits["risk"]["dd_kill_switch_pct"]):
            trigger_kill_switch(
                f"Heartbeat DD crítico {dd_pct * 100:.2f}% <= -15%",
                kill_path=kill_path,
            )
            send_telegram(
                f"KILL SWITCH ACTIVADO por drawdown {dd_pct * 100:.2f}% (MTM {mtm:.2f} EUR).",
                severity="CRITICAL",
            )

        save_state(fresh_state, path=state_path)

    record_portfolio_point(
        total_equity=mtm,
        free_cash=free_cash,
        unrealized_pnl=unrealized,
        drawdown_pct=dd_pct,
        history_path=portfolio_history_path,
    )

    if poll_telegram:
        poll_telegram_commands(
            current_prices=current_prices,
            state_path=state_path,
            kill_path=kill_path,
        )

    hb_status = {
        "last_beat_utc": utc_iso(now),
        "mode": mode,
        "open_positions_count": len(merged_positions),
        "equity_mtm_eur": round(mtm, 2),
        "free_cash_eur": round(free_cash, 2),
        "unrealized_pnl_eur": round(unrealized, 2),
        "drawdown_pct": round(dd_pct, 4),
        "interval_seconds": 15 if merged_positions else 60,
    }
    atomic_write_json(heartbeat_status_path, hb_status)
    return hb_status


def run_forever() -> None:
    print("[heartbeat] Iniciando demonio vigilante adaptativo (15s activo / 60s reposo)...")
    while True:
        interval = 60
        try:
            status = run_heartbeat_once()
            interval = int(status.get("interval_seconds", 60))
        except Exception as exc:
            log_incident("ERROR", "heartbeat", f"Error en ciclo heartbeat: {exc}", INCIDENTS_PATH)
        time.sleep(interval)


if __name__ == "__main__":
    run_forever()
