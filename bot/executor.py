"""Adaptador de ejecución en Bitvavo (ccxt), gestión de Stop Loss nativo y protocolo SEPA.

Reglas AGENTS.md:
- BITVAVO_OPERATOR_ID obligatorio en creación/cancelación de órdenes.
- Redondeo floor estricto a step_size / tick_size verificando min_cost (~5 EUR).
- Clamping de saldo libre antes del Stop Loss nativo.
- Cierre de emergencia inmediato (ABORTED_NO_NATIVE_SL) si falla el SL nativo tras 2 intentos.
"""

from __future__ import annotations

import os
import time
import uuid
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path
from typing import Any

import ccxt
from dotenv import load_dotenv

from bot.ai_router import generate_trade_postmortem
from bot.notifier import send_telegram
from bot.state_store import (
    INCIDENTS_PATH,
    TRADES_CSV_PATH,
    append_trade_csv,
    log_incident,
    utc_iso,
)

load_dotenv()


def get_operator_id() -> int:
    raw = os.getenv("BITVAVO_OPERATOR_ID", "1000001").strip()
    try:
        val = int(raw)
        return val if val > 0 else 1000001
    except ValueError:
        return 1000001


def get_bitvavo_client(require_auth: bool = False) -> ccxt.bitvavo:
    params: dict[str, Any] = {"enableRateLimit": True}
    if require_auth:
        api_key = os.getenv("BITVAVO_API_KEY", "").strip()
        api_secret = os.getenv("BITVAVO_API_SECRET", "").strip()
        if not api_key or not api_secret:
            raise RuntimeError("Faltan BITVAVO_API_KEY / BITVAVO_API_SECRET para modo LIVE.")
        params["apiKey"] = api_key
        params["secret"] = api_secret
    return ccxt.bitvavo(params)


def _floor_to_step(value: float, step: float | int | None) -> float:
    """Redondea hacia abajo (floor) usando aritmética Decimal exacta."""
    if value <= 0:
        return 0.0
    if step is None:
        return float(value)
    d_val = Decimal(str(value))
    if isinstance(step, int) and step >= 1:
        # En algunos exchanges ccxt precision es el número de decimales enteros (ej. 4 -> 0.0001)
        quant = Decimal("1").scaleb(-step)
    else:
        d_step = Decimal(str(step))
        if d_step <= 0:
            return float(value)
        if d_step >= 1 and d_step == int(d_step) and int(d_step) <= 12:
            # Si viene como entero en float (ej. 6.0 significando 6 decimales), tratarlo con cuidado:
            # en Bitvavo tick/step suele ser < 1 (ej 0.0001). Si es >= 1 es tamaño de paso entero.
            quant = d_step
        else:
            quant = d_step
    floored = (d_val / quant).to_integral_value(rounding=ROUND_FLOOR) * quant
    return float(floored)


def round_order_params(
    amount: float,
    price: float,
    market_info: dict[str, Any],
    min_cost_default: float = 5.0,
) -> tuple[float, float, bool, str]:
    """Redondea cantidad y precio con floor a la precisión exacta de Bitvavo y valida min_cost."""
    precision = market_info.get("precision") or {}
    limits = market_info.get("limits") or {}

    step_size = market_info.get("step_size") or precision.get("amount")
    tick_size = market_info.get("tick_size") or precision.get("price")

    rounded_amount = _floor_to_step(amount, step_size)
    rounded_price = _floor_to_step(price, tick_size)

    min_amount = float((limits.get("amount") or {}).get("min") or 0.0)
    min_cost = float((limits.get("cost") or {}).get("min") or min_cost_default)

    if rounded_amount <= 0 or rounded_price <= 0:
        return rounded_amount, rounded_price, False, "Cantidad o precio redondeado a 0."
    if min_amount > 0 and rounded_amount < min_amount:
        return (
            rounded_amount,
            rounded_price,
            False,
            f"Cantidad {rounded_amount} < min_amount {min_amount}.",
        )
    notional = rounded_amount * rounded_price
    if notional < min_cost:
        return (
            rounded_amount,
            rounded_price,
            False,
            f"Nocional {notional:.2f} EUR < min_cost {min_cost:.2f} EUR.",
        )
    return rounded_amount, rounded_price, True, "OK"


def fetch_orderbook_spread_pct(exchange: Any, symbol: str) -> tuple[float | None, float | None]:
    """Consulta el libro de órdenes de Bitvavo y devuelve (spread_pct, mid_price)."""
    try:
        ob = exchange.fetch_order_book(symbol, limit=5)
        bids = ob.get("bids") or []
        asks = ob.get("asks") or []
        if not bids or not asks:
            return None, None
        bid = float(bids[0][0])
        ask = float(asks[0][0])
        if bid <= 0 or ask <= 0 or ask < bid:
            return None, None
        mid = (ask + bid) / 2.0
        spread_pct = (ask - bid) / mid
        return spread_pct, mid
    except Exception as exc:
        log_incident("WARNING", "executor", f"Error leyendo orderbook {symbol}: {exc}")
        return None, None


def cancel_native_sl(
    exchange: Any, symbol: str, sl_order_id: str, mode: str = "PAPER"
) -> bool:
    if mode.upper() != "LIVE" or not sl_order_id or sl_order_id == "PAPER_SL":
        return True
    try:
        exchange.cancel_order(
            sl_order_id, symbol, params={"operatorId": get_operator_id()}
        )
        return True
    except Exception as exc:
        log_incident(
            "WARNING",
            "executor",
            f"Error cancelando SL nativo {sl_order_id} ({symbol}): {exc}",
            INCIDENTS_PATH,
        )
        return False


def place_native_sl(
    exchange: Any,
    symbol: str,
    qty: float,
    trigger_price: float,
    market_info: dict[str, Any],
    *,
    mode: str = "PAPER",
    clamp_free_balance: bool = True,
) -> tuple[str | None, float, float]:
    """Coloca orden Stop Loss nativa en Bitvavo con clamping de saldo libre y operatorId."""
    if mode.upper() != "LIVE":
        return "PAPER_SL", float(qty), float(trigger_price)

    effective_qty = float(qty)
    if clamp_free_balance:
        base_asset = symbol.split("/")[0]
        balance = exchange.fetch_balance()
        free_base = float((balance.get("free") or {}).get(base_asset, 0.0))
        if free_base <= 0:
            raise RuntimeError(f"Saldo libre 0 para {base_asset} antes de colocar SL nativo.")
        effective_qty = min(effective_qty, free_base)

    r_qty, r_price, ok, msg = round_order_params(effective_qty, trigger_price, market_info)
    if not ok:
        raise RuntimeError(f"Parámetros SL inválidos para {symbol}: {msg}")

    order = exchange.create_order(
        symbol=symbol,
        type="stopLoss",
        side="sell",
        amount=r_qty,
        price=None,
        params={
            "triggerType": "price",
            "triggerReference": "lastTrade",
            "triggerAmount": str(r_price),
            "operatorId": get_operator_id(),
        },
    )
    order_id = str(order.get("id") or order.get("orderId") or "")
    if not order_id:
        raise RuntimeError("Bitvavo devolvió respuesta sin order_id para stopLoss.")
    return order_id, r_qty, r_price


def execute_entry(
    *,
    symbol: str,
    strategy_id: str,
    entry_price: float,
    stop_loss: float,
    partial_tp_r: float | None,
    capital_eur: float,
    risk_eur: float,
    analyst_regime: str,
    analyst_confidence: float,
    skeptic_verdict: str,
    reason_and_version: str,
    limits: dict[str, Any],
    exchange: Any | None = None,
    trades_csv_path: Path = TRADES_CSV_PATH,
    incidents_path: Path = INCIDENTS_PATH,
) -> dict[str, Any] | None:
    """Ejecuta compra Spot 1x y coloca Stop Loss nativo obligatorio (o aborta en emergencia)."""
    mode = str(limits.get("mode", "PAPER")).upper()
    fees_cfg = limits.get("fees", {})
    one_side_fee = float(fees_cfg.get("taker_pct", 0.0025))
    one_side_slip = float(fees_cfg.get("slippage_per_side_pct", 0.0005))
    trade_id = f"TRD-{uuid.uuid4().hex[:8].upper()}"

    if mode != "LIVE":
        # Simulación conservadora PAPER: aplica 0.25% comisión + 0.05% deslizamiento en entrada
        fill_price = entry_price * (1.0 + one_side_slip)
        entry_fee_eur = round(capital_eur * one_side_fee, 4)
        qty = capital_eur / fill_price
        sl_order_id = "PAPER_SL"
        effective_sl = stop_loss
    else:
        ex = exchange or get_bitvavo_client(require_auth=True)
        markets = ex.load_markets()
        market_info = markets[symbol]
        raw_qty = capital_eur / entry_price
        r_qty, _r_px, ok, msg = round_order_params(raw_qty, entry_price, market_info)
        if not ok:
            log_incident("WARNING", "executor", f"Entrada cancelada {symbol}: {msg}", incidents_path)
            return None

        buy_order = ex.create_order(
            symbol=symbol,
            type="market",
            side="buy",
            amount=r_qty,
            params={"operatorId": get_operator_id()},
        )
        fill_price = float(buy_order.get("average") or buy_order.get("price") or entry_price)
        filled_qty = float(buy_order.get("filled") or r_qty)
        fee_info = buy_order.get("fee") or {}
        entry_fee_eur = float(fee_info.get("cost") or round(capital_eur * one_side_fee, 4))

        # Colocación obligatoria de Stop Loss nativo (máximo 2 intentos separados 1s)
        sl_order_id = None
        effective_sl = stop_loss
        qty = filled_qty
        last_sl_err: Exception | None = None
        for attempt in range(2):
            try:
                sl_order_id, qty, effective_sl = place_native_sl(
                    ex,
                    symbol,
                    filled_qty,
                    stop_loss,
                    market_info,
                    mode="LIVE",
                    clamp_free_balance=True,
                )
                break
            except Exception as exc:
                last_sl_err = exc
                if attempt == 0:
                    time.sleep(1.0)

        if not sl_order_id:
            # Cierre de emergencia inmediato: ninguna posición LIVE puede existir sin SL nativo
            log_incident(
                "CRITICAL",
                "executor",
                f"ABORTED_NO_NATIVE_SL en {symbol}: fallo SL nativo tras 2 intentos ({last_sl_err}). Vendiendo a mercado.",
                incidents_path,
            )
            try:
                base = symbol.split("/")[0]
                free_bal = float((ex.fetch_balance().get("free") or {}).get(base, filled_qty))
                em_qty, _, em_ok, _ = round_order_params(free_bal, fill_price, market_info)
                if em_ok:
                    ex.create_order(
                        symbol=symbol,
                        type="market",
                        side="sell",
                        amount=em_qty,
                        params={"operatorId": get_operator_id()},
                    )
            except Exception as em_exc:
                log_incident(
                    "CRITICAL",
                    "executor",
                    f"FALLO CRÍTICO en venta de emergencia {symbol}: {em_exc}",
                    incidents_path,
                )
            append_trade_csv(
                {
                    "trade_id": trade_id,
                    "timestamp_utc": utc_iso(),
                    "mode": mode,
                    "symbol": symbol,
                    "strategy_id": strategy_id,
                    "status": "ABORTED_NO_NATIVE_SL",
                    "side": "BUY",
                    "qty": filled_qty,
                    "entry_price": fill_price,
                    "exit_price": fill_price,
                    "stop_loss": stop_loss,
                    "trailing_stop": "",
                    "notional_eur": round(capital_eur, 2),
                    "risk_eur": round(risk_eur, 2),
                    "fees_slippage_eur": round(entry_fee_eur * 2, 4),
                    "pnl_eur": round(-entry_fee_eur * 2, 2),
                    "r_multiple": 0.0,
                    "analyst_regime": analyst_regime,
                    "analyst_confidence": analyst_confidence,
                    "skeptic_verdict": skeptic_verdict,
                    "reason_and_version": f"ABORTED_NO_NATIVE_SL: {last_sl_err}",
                },
                csv_path=trades_csv_path,
            )
            send_telegram(
                f"ABORTED_NO_NATIVE_SL en {symbol}: venta de emergencia ejecutada ({last_sl_err}).",
                severity="CRITICAL",
            )
            return None

    opened_utc = utc_iso()
    position = {
        "trade_id": trade_id,
        "symbol": symbol,
        "strategy_id": strategy_id,
        "side": "BUY",
        "qty": round(float(qty), 8),
        "entry_price": round(float(fill_price), 8),
        "stop_loss": round(float(effective_sl), 8),
        "initial_stop_loss": round(float(effective_sl), 8),
        "partial_tp_r": partial_tp_r,
        "partial_taken": False,
        "trailing_stop": "",
        "breakeven_active": False,
        "candles_4h_held": 0,
        "notional_eur": round(float(capital_eur), 2),
        "risk_eur": round(float(risk_eur), 2),
        "entry_fee_eur": round(float(entry_fee_eur), 4),
        "sl_order_id": sl_order_id,
        "opened_utc": opened_utc,
        "analyst_regime": analyst_regime,
        "analyst_confidence": round(float(analyst_confidence), 3),
        "reason_and_version": reason_and_version,
    }

    append_trade_csv(
        {
            "trade_id": trade_id,
            "timestamp_utc": opened_utc,
            "mode": mode,
            "symbol": symbol,
            "strategy_id": strategy_id,
            "status": "OPEN",
            "side": "BUY",
            "qty": position["qty"],
            "entry_price": position["entry_price"],
            "exit_price": "",
            "stop_loss": position["stop_loss"],
            "trailing_stop": "",
            "notional_eur": position["notional_eur"],
            "risk_eur": position["risk_eur"],
            "fees_slippage_eur": position["entry_fee_eur"],
            "pnl_eur": "",
            "r_multiple": "",
            "analyst_regime": analyst_regime,
            "analyst_confidence": analyst_confidence,
            "skeptic_verdict": skeptic_verdict,
            "reason_and_version": reason_and_version,
        },
        csv_path=trades_csv_path,
    )
    send_telegram(
        f"COMPRA [{mode}] {symbol} ({strategy_id})\n"
        f"Entrada: {position['entry_price']:.6f} EUR | SL: {position['stop_loss']:.6f} EUR\n"
        f"Nocional: {position['notional_eur']:.2f} EUR | Riesgo: {position['risk_eur']:.2f} EUR",
        severity="TRADE",
    )
    return position


def execute_maker_sell_with_fallback(
    exchange: Any,
    symbol: str,
    qty: float,
    fallback_price: float,
    market_info: dict[str, Any],
    *,
    maker_fee_pct: float = 0.0015,
    taker_fee_pct: float = 0.0025,
    timeout_seconds: float = 8.0,
    poll_interval: float = 1.0,
    incidents_path: Path = INCIDENTS_PATH,
) -> tuple[float, float, float, str]:
    """Intenta cobrar beneficios con orden límite Maker (postOnly, 0,15%) durante
    `timeout_seconds`; si no se llena completamente, cancela el resto y cierra a mercado (0,25%).

    Devuelve (precio_medio_llenado, cantidad_total_vendida, comision_total_eur, tipo_ejecucion).
    """
    r_qty, r_px, ok, msg = round_order_params(qty, fallback_price, market_info)
    if not ok:
        raise RuntimeError(f"Salida Maker inválida en {symbol}: {msg}")

    # Consultar mejor ask para colocar postOnly en el mejor nivel sin cruzar el spread
    limit_px = r_px
    try:
        ob = exchange.fetch_order_book(symbol, limit=5)
        asks = ob.get("asks") or []
        if asks and float(asks[0][0]) >= fallback_price * 0.999:
            _, ask_px, ask_ok, _ = round_order_params(r_qty, float(asks[0][0]), market_info)
            if ask_ok and ask_px > 0:
                limit_px = ask_px
    except Exception:
        pass

    maker_filled = 0.0
    maker_avg_px = limit_px
    limit_order_id: str | None = None

    try:
        limit_order = exchange.create_order(
            symbol=symbol,
            type="limit",
            side="sell",
            amount=r_qty,
            price=limit_px,
            params={"postOnly": True, "operatorId": get_operator_id()},
        )
        limit_order_id = str(limit_order.get("id") or "")
        status = str(limit_order.get("status", "")).lower()
        maker_filled = float(limit_order.get("filled") or 0.0)
        if limit_order.get("average"):
            maker_avg_px = float(limit_order["average"])

        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        while status not in {"closed", "filled", "canceled", "cancelled", "rejected"}:
            if time.monotonic() >= deadline:
                break
            if poll_interval > 0:
                time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
            polled = exchange.fetch_order(limit_order_id, symbol)
            status = str(polled.get("status", "")).lower()
            maker_filled = float(polled.get("filled") or maker_filled)
            if polled.get("average"):
                maker_avg_px = float(polled["average"])

        if status not in {"closed", "filled"} and limit_order_id:
            try:
                exchange.cancel_order(
                    limit_order_id, symbol, params={"operatorId": get_operator_id()}
                )
            except Exception as cancel_exc:
                log_incident(
                    "WARNING",
                    "executor",
                    f"Cancelación límite Maker {limit_order_id} ({symbol}): {cancel_exc}",
                    incidents_path,
                )
            try:
                final_check = exchange.fetch_order(limit_order_id, symbol)
                maker_filled = float(final_check.get("filled") or maker_filled)
                if final_check.get("average"):
                    maker_avg_px = float(final_check["average"])
            except Exception:
                pass
    except Exception as exc:
        log_incident(
            "WARNING",
            "executor",
            f"Orden límite Maker rechazada en {symbol}, aplicando respaldo a mercado: {exc}",
            incidents_path,
        )

    remaining = max(0.0, r_qty - maker_filled)
    # Si se llenó prácticamente todo como Maker (remanente inferior al mínimo negociable), terminamos en Maker
    rem_qty, _, rem_ok, _ = round_order_params(remaining, fallback_price, market_info)
    if not rem_ok or remaining <= 1e-12:
        sold = maker_filled if maker_filled > 0 else r_qty
        fee_eur = round((sold * maker_avg_px) * maker_fee_pct, 4)
        return maker_avg_px, sold, fee_eur, "MAKER"

    # Respaldo inmediato a mercado por el remanente no llenado
    mkt_order = exchange.create_order(
        symbol=symbol,
        type="market",
        side="sell",
        amount=rem_qty,
        params={"operatorId": get_operator_id()},
    )
    mkt_filled = float(mkt_order.get("filled") or rem_qty)
    mkt_avg_px = float(mkt_order.get("average") or mkt_order.get("price") or fallback_price)

    total_sold = maker_filled + mkt_filled
    if total_sold <= 0:
        return mkt_avg_px, rem_qty, round((rem_qty * mkt_avg_px) * taker_fee_pct, 4), "MARKET_FALLBACK"

    weighted_px = ((maker_filled * maker_avg_px) + (mkt_filled * mkt_avg_px)) / total_sold
    total_fee = round(
        (maker_filled * maker_avg_px) * maker_fee_pct + (mkt_filled * mkt_avg_px) * taker_fee_pct,
        4,
    )
    exec_mode = "MAKER_PARTIAL_MARKET_FALLBACK" if maker_filled > 0 else "MARKET_FALLBACK"
    return weighted_px, total_sold, total_fee, exec_mode


def execute_partial_tp(
    position: dict[str, Any],
    exit_price: float,
    new_sl_price: float,
    limits: dict[str, Any],
    *,
    exchange: Any | None = None,
    trades_csv_path: Path = TRADES_CSV_PATH,
) -> tuple[dict[str, Any], float]:
    """Ejecuta venta parcial del 50% (Maker con respaldo a mercado en LIVE),
    registra PARTIAL_TP (<trade_id>-PT) y recoloca SL nativo.
    """
    mode = str(limits.get("mode", "PAPER")).upper()
    fees_cfg = limits.get("fees", {})
    maker_fee = float(fees_cfg.get("maker_pct", 0.0015))
    taker_fee = float(fees_cfg.get("taker_pct", 0.0025))
    one_side_slip = float(fees_cfg.get("slippage_per_side_pct", 0.0005))
    maker_timeout = float(fees_cfg.get("maker_exit_timeout_seconds", 8.0))

    symbol = position["symbol"]
    total_qty = float(position["qty"])
    sell_qty = total_qty * 0.5
    remain_qty = total_qty - sell_qty
    entry_price = float(position["entry_price"])
    init_sl = float(position["initial_stop_loss"])
    one_r = max(entry_price - init_sl, 1e-9)
    exec_tag = "PAPER"

    if mode == "LIVE":
        ex = exchange or get_bitvavo_client(require_auth=True)
        markets = ex.load_markets()
        market_info = markets[symbol]
        cancel_native_sl(ex, symbol, position.get("sl_order_id", ""), mode="LIVE")
        fill_exit, sold, exit_fee, exec_tag = execute_maker_sell_with_fallback(
            ex,
            symbol,
            sell_qty,
            exit_price,
            market_info,
            maker_fee_pct=maker_fee,
            taker_fee_pct=taker_fee,
            timeout_seconds=maker_timeout,
        )
        sl_id, clamped_rem, clamped_sl = place_native_sl(
            ex,
            symbol,
            max(total_qty - sold, 0.0),
            new_sl_price,
            market_info,
            mode="LIVE",
            clamp_free_balance=True,
        )
        remain_qty = clamped_rem
        sell_qty = sold
        position["sl_order_id"] = sl_id
        position["stop_loss"] = round(clamped_sl, 8)
    else:
        fill_exit = exit_price * (1.0 - one_side_slip)
        exit_fee = (sell_qty * fill_exit) * taker_fee
        position["stop_loss"] = round(max(float(position["stop_loss"]), new_sl_price), 8)

    half_entry_fee = float(position.get("entry_fee_eur", 0.0)) * 0.5
    total_fees = round(half_entry_fee + exit_fee, 4)
    realized_pnl = round((fill_exit - entry_price) * sell_qty - total_fees, 2)
    r_mult = round((fill_exit - entry_price) / one_r, 2)

    position["qty"] = round(remain_qty, 8)
    position["notional_eur"] = round(float(position["notional_eur"]) * 0.5, 2)
    position["entry_fee_eur"] = round(half_entry_fee, 4)
    position["partial_taken"] = True
    position["breakeven_active"] = True
    position["trailing_stop"] = position["stop_loss"]

    append_trade_csv(
        {
            "trade_id": f"{position['trade_id']}-PT",
            "timestamp_utc": utc_iso(),
            "mode": mode,
            "symbol": symbol,
            "strategy_id": position["strategy_id"],
            "status": "PARTIAL_TP",
            "side": "SELL",
            "qty": round(sell_qty, 8),
            "entry_price": entry_price,
            "exit_price": round(fill_exit, 8),
            "stop_loss": position["stop_loss"],
            "trailing_stop": position["trailing_stop"],
            "notional_eur": round(sell_qty * fill_exit, 2),
            "risk_eur": round(float(position.get("risk_eur", 0.0)) * 0.5, 2),
            "fees_slippage_eur": total_fees,
            "pnl_eur": realized_pnl,
            "r_multiple": r_mult,
            "analyst_regime": position.get("analyst_regime", ""),
            "analyst_confidence": position.get("analyst_confidence", ""),
            "skeptic_verdict": "PASS",
            "reason_and_version": f"Parcial 50% en +{r_mult:.2f}R ({exec_tag})",
        },
        csv_path=trades_csv_path,
    )
    send_telegram(
        f"PARCIAL 50% [{mode}/{exec_tag}] {symbol} en +{r_mult:.2f}R | PnL realizado: {realized_pnl:+.2f} EUR | "
        f"Nuevo SL sobre 50% restante: {position['stop_loss']:.6f}",
        severity="TRADE",
    )
    return position, realized_pnl


def execute_exit(
    position: dict[str, Any],
    exit_price: float,
    exit_reason: str,
    limits: dict[str, Any],
    *,
    sl_already_filled: bool = False,
    prefer_maker: bool = False,
    exchange: Any | None = None,
    trades_csv_path: Path = TRADES_CSV_PATH,
    run_postmortem: bool = True,
) -> float:
    """Cierra la posición restante (Maker con respaldo solo si prefer_maker=True en TP),
    registra CLOSED en bot/trades.csv y envía Post-Mortem L5.
    """
    mode = str(limits.get("mode", "PAPER")).upper()
    fees_cfg = limits.get("fees", {})
    maker_fee = float(fees_cfg.get("maker_pct", 0.0015))
    taker_fee = float(fees_cfg.get("taker_pct", 0.0025))
    one_side_slip = float(fees_cfg.get("slippage_per_side_pct", 0.0005))
    maker_timeout = float(fees_cfg.get("maker_exit_timeout_seconds", 8.0))

    symbol = position["symbol"]
    qty = float(position["qty"])
    entry_price = float(position["entry_price"])
    init_sl = float(position["initial_stop_loss"])
    one_r = max(entry_price - init_sl, 1e-9)
    exit_fee: float | None = None
    exec_tag = ""

    if mode == "LIVE" and not sl_already_filled:
        ex = exchange or get_bitvavo_client(require_auth=True)
        markets = ex.load_markets()
        market_info = markets[symbol]
        cancel_native_sl(ex, symbol, position.get("sl_order_id", ""), mode="LIVE")
        base = symbol.split("/")[0]
        free_base = float((ex.fetch_balance().get("free") or {}).get(base, qty))
        target_qty = min(qty, free_base)
        if prefer_maker:
            fill_exit, qty, exit_fee, exec_tag = execute_maker_sell_with_fallback(
                ex,
                symbol,
                target_qty,
                exit_price,
                market_info,
                maker_fee_pct=maker_fee,
                taker_fee_pct=taker_fee,
                timeout_seconds=maker_timeout,
            )
        else:
            r_qty, _, ok, msg = round_order_params(target_qty, exit_price, market_info)
            if not ok:
                raise RuntimeError(f"Cierre inválido en {symbol}: {msg}")
            order = ex.create_order(
                symbol=symbol,
                type="market",
                side="sell",
                amount=r_qty,
                params={"operatorId": get_operator_id()},
            )
            fill_exit = float(order.get("average") or order.get("price") or exit_price)
            qty = float(order.get("filled") or r_qty)
    else:
        fill_exit = exit_price if sl_already_filled else exit_price * (1.0 - one_side_slip)

    entry_fee = float(position.get("entry_fee_eur", 0.0))
    if exit_fee is None:
        exit_fee = (qty * fill_exit) * taker_fee
    total_fees = round(entry_fee + exit_fee, 4)
    realized_pnl = round((fill_exit - entry_price) * qty - total_fees, 2)
    r_mult = round((fill_exit - entry_price) / one_r, 2)
    reason_final = f"{exit_reason} ({exec_tag})" if exec_tag else exit_reason

    record = {
        "trade_id": position["trade_id"],
        "timestamp_utc": utc_iso(),
        "mode": mode,
        "symbol": symbol,
        "strategy_id": position["strategy_id"],
        "status": "CLOSED",
        "side": "SELL",
        "qty": round(qty, 8),
        "entry_price": entry_price,
        "exit_price": round(fill_exit, 8),
        "stop_loss": position.get("stop_loss", ""),
        "trailing_stop": position.get("trailing_stop", ""),
        "notional_eur": round(qty * fill_exit, 2),
        "risk_eur": position.get("risk_eur", 0.0),
        "fees_slippage_eur": total_fees,
        "pnl_eur": realized_pnl,
        "r_multiple": r_mult,
        "analyst_regime": position.get("analyst_regime", ""),
        "analyst_confidence": position.get("analyst_confidence", ""),
        "skeptic_verdict": "PASS",
        "reason_and_version": reason_final,
    }
    append_trade_csv(record, csv_path=trades_csv_path)

    pm_text = ""
    if run_postmortem:
        pm_text = generate_trade_postmortem(record)
    send_telegram(
        f"CIERRE [{mode}] {symbol} ({exit_reason})\n"
        f"PnL: {realized_pnl:+.2f} EUR ({r_mult:+.2f}R)\n{pm_text}",
        severity="TRADE",
    )
    return realized_pnl


def compute_live_realized_equity(
    free_eur: float, open_positions: list[dict[str, Any]]
) -> float:
    """Balance realizado LIVE = EUR libres en Bitvavo + suma(notional_eur de abiertas).

    Garantiza que comprar cripto mantenga el balance realizado invariante y no dispare
    falsos drawdowns ni el Kill Switch.
    """
    locked = sum(float(pos.get("notional_eur", 0.0)) for pos in open_positions)
    return round(float(free_eur) + locked, 2)


def sync_capital_flows(
    state: dict[str, Any],
    exchange: Any,
    incidents_path: Path = INCIDENTS_PATH,
) -> dict[str, Any]:
    """Detecta ingresos/retiradas SEPA en EUR y ajusta balance, peak_equity y daily_start_equity."""
    if str(state.get("mode", "PAPER")).upper() != "LIVE":
        return state

    try:
        deposits = exchange.fetch_deposits("EUR") or []
        withdrawals = exchange.fetch_withdrawals("EUR") or []
        balance_info = exchange.fetch_balance() or {}
        free_eur = float((balance_info.get("free") or {}).get("EUR", 0.0))
    except Exception as exc:
        log_incident("ERROR", "sync_capital_flows", f"bitvavo {exc}", incidents_path)
        return state

    known_ids: set[str] = {str(t.get("id")) for t in state.get("transfers", [])}
    completed_flows: list[dict[str, Any]] = []

    for dep in deposits:
        if str(dep.get("status", "")).lower() in {"ok", "completed", "closed"}:
            completed_flows.append(
                {
                    "id": f"DEP-{dep.get('id')}",
                    "type": "DEPOSIT",
                    "amount_eur": float(dep.get("amount", 0.0)),
                    "timestamp": dep.get("datetime") or utc_iso(),
                }
            )
    for wd in withdrawals:
        if str(wd.get("status", "")).lower() in {"ok", "completed", "closed"}:
            completed_flows.append(
                {
                    "id": f"WD-{wd.get('id')}",
                    "type": "WITHDRAWAL",
                    "amount_eur": -abs(float(wd.get("amount", 0.0))),
                    "timestamp": wd.get("datetime") or utc_iso(),
                }
            )

    if not state.get("live_initialized", False):
        # Primer arranque LIVE: registrar flujos previos como línea base
        state["transfers"] = completed_flows
        realized_eq = compute_live_realized_equity(free_eur, state.get("open_positions", []))
        state["balance"] = realized_eq
        if float(state.get("initial_equity", 0.0)) <= 0:
            state["initial_equity"] = realized_eq
        state["peak_equity"] = max(float(state.get("peak_equity", realized_eq)), realized_eq)
        state["daily_start_equity"] = realized_eq
        state["live_initialized"] = True
        return state

    net_new_flow = 0.0
    for flow in completed_flows:
        if flow["id"] not in known_ids:
            state.setdefault("transfers", []).append(flow)
            known_ids.add(flow["id"])
            net_new_flow += float(flow["amount_eur"])

    if abs(net_new_flow) > 0.01:
        state["balance"] = round(float(state.get("balance", 0.0)) + net_new_flow, 2)
        state["peak_equity"] = round(float(state.get("peak_equity", 0.0)) + net_new_flow, 2)
        state["daily_start_equity"] = round(
            float(state.get("daily_start_equity", 0.0)) + net_new_flow, 2
        )
        log_incident(
            "INFO",
            "sync_capital_flows",
            f"Flujo SEPA detectado: {net_new_flow:+.2f} EUR ajustado en balance/peak/daily_start.",
            incidents_path,
        )
    else:
        # Sincronizar balance realizado con EUR libres reales + nocional abierto
        state["balance"] = compute_live_realized_equity(
            free_eur, state.get("open_positions", [])
        )
    return state
