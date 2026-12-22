"""Guardián determinista de riesgo, capital, correlación, spread, drawdown y ventana macro.

Regla AGENTS.md: Política Fail-Closed ("Survive First").
Nunca permite una compra si existe ./KILL, spread > 0,30%, drawdown <= -15% o evento macro activo.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from bot.quant_metrics import pearson_correlation
from bot.state_store import (
    CALENDAR_PATH,
    INCIDENTS_PATH,
    KILL_PATH,
    is_kill_switch_active,
    trigger_kill_switch,
    utc_now,
)


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    veto_code: str
    reason: str
    capital_eur: float = 0.0
    risk_eur: float = 0.0
    size_multiplier: float = 1.0
    drawdown_pct: float = 0.0
    macro_status: str = "ALLOW"


def compute_drawdown_pct(current_equity: float, peak_equity: float) -> float:
    if peak_equity <= 0:
        return 0.0
    return (current_equity - peak_equity) / peak_equity


def compute_mark_to_market_equity(
    state: dict[str, Any], current_prices: dict[str, float] | None = None
) -> tuple[float, float, float]:
    """Devuelve (patrimonio_actual_mtm, pnl_latente_total, efectivo_libre_eur)."""
    prices = current_prices or {}
    balance = float(state.get("balance", 0.0))
    open_positions = state.get("open_positions", [])
    notional_locked = 0.0
    unrealized_pnl = 0.0

    for pos in open_positions:
        qty = float(pos.get("qty", 0.0))
        entry = float(pos.get("entry_price", 0.0))
        notional = float(pos.get("notional_eur", qty * entry))
        notional_locked += notional
        sym = pos.get("symbol", "")
        mark_price = float(prices.get(sym, entry))
        unrealized_pnl += (mark_price - entry) * qty

    total_equity = balance + unrealized_pnl
    free_cash = max(0.0, balance - notional_locked)
    return total_equity, unrealized_pnl, free_cash


def parse_calendar_events(calendar_path: Path = CALENDAR_PATH) -> list[dict[str, Any]]:
    """Lee la tabla Markdown de calendar.md y devuelve eventos con timestamp UTC."""
    path = Path(calendar_path)
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line.startswith("|"):
            continue
        parts = [cell.strip() for cell in line.strip("|").split("|")]
        if len(parts) < 5:
            continue
        ts_str, _madrid, currency, title, impact = parts[:5]
        origin = parts[5] if len(parts) >= 6 else "AUTO"
        if ts_str.lower().startswith("fecha") or set(ts_str) <= {"-", ":"}:
            continue
        try:
            event_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).astimezone(
                timezone.utc
            )
        except ValueError:
            continue
        events.append(
            {
                "timestamp_utc": event_dt,
                "currency": currency.upper(),
                "title": title,
                "impact": impact.upper(),
                "origin": origin.upper(),
            }
        )
    return events


def check_macro_window(
    now_utc: datetime | None = None,
    symbol: str = "BTC/EUR",
    calendar_path: Path = CALENDAR_PATH,
    limits: dict[str, Any] | None = None,
) -> tuple[str, str, float]:
    """Evalúa la ventana macroeconómica HIGH_IMPACT:
    - [-30 min, +30 min]: BLOCK (multiplicador 0.0)
    - (+30 min, +45 min]: COOLDOWN (multiplicador 0.50)
    - Fuera de ventana: ALLOW (multiplicador 1.0)
    """
    now = (now_utc or utc_now()).astimezone(timezone.utc)
    macro_cfg = (limits or {}).get("macro", {})
    block_before = int(macro_cfg.get("block_before_minutes", 30))
    block_after = int(macro_cfg.get("block_after_minutes", 30))
    cooldown_after = int(macro_cfg.get("cooldown_after_minutes", 15))
    cooldown_mult = float(macro_cfg.get("cooldown_size_multiplier", 0.50))

    base_asset = symbol.split("/")[0].upper() if "/" in symbol else symbol.upper()
    quote_asset = symbol.split("/")[1].upper() if "/" in symbol else "EUR"
    relevant_currencies = {"ALL", "USD", quote_asset, base_asset}

    cooldown_hit: tuple[str, str, float] | None = None
    for ev in parse_calendar_events(calendar_path):
        impact = ev["impact"]
        if "HIGH" not in impact:
            continue
        if ev["currency"] not in relevant_currencies:
            continue
        ev_time: datetime = ev["timestamp_utc"]
        delta_min = (now - ev_time).total_seconds() / 60.0
        if -block_before <= delta_min <= block_after:
            return (
                "BLOCK",
                f"Bloqueo macro HIGH_IMPACT ({ev['currency']} - {ev['title']}, delta={delta_min:+.1f}m)",
                0.0,
            )
        if block_after < delta_min <= (block_after + cooldown_after):
            cooldown_hit = (
                "COOLDOWN",
                f"Enfriamiento macro 50% ({ev['currency']} - {ev['title']}, delta={delta_min:+.1f}m)",
                cooldown_mult,
            )

    if cooldown_hit is not None:
        return cooldown_hit
    return ("ALLOW", "Sin eventos macro HIGH_IMPACT activos", 1.0)


def check_daily_reset(state: dict[str, Any], now_utc: datetime | None = None) -> dict[str, Any]:
    """Reinicia daily_start_equity y daily_loss_blocked a las 00:00 UTC."""
    now = (now_utc or utc_now()).astimezone(timezone.utc)
    today_str = now.strftime("%Y-%m-%d")
    if state.get("daily_start_date_utc") != today_str:
        state["daily_start_date_utc"] = today_str
        state["daily_start_equity"] = round(float(state.get("balance", 0.0)), 2)
        state["daily_loss_blocked"] = False
    return state


def evaluate_risk(
    *,
    symbol: str,
    strategy_id: str,
    entry_price: float,
    stop_loss: float,
    spread_pct: float | None,
    state: dict[str, Any],
    limits: dict[str, Any],
    closes_4h_by_symbol: dict[str, pd.Series] | None = None,
    current_prices: dict[str, float] | None = None,
    free_cash_override_eur: float | None = None,
    now_utc: datetime | None = None,
    kill_path: Path = KILL_PATH,
    calendar_path: Path = CALENDAR_PATH,
    incidents_path: Path = INCIDENTS_PATH,
) -> RiskDecision:
    """Evalúa todas las reglas deterministas de riesgo antes de consultar a Gemini."""
    now = (now_utc or utc_now()).astimezone(timezone.utc)
    risk_cfg = limits["risk"]
    champion = limits.get("champion_strategy", "strat_07_daily_donchian_20_10")

    # 1. Kill Switch físico
    if is_kill_switch_active(kill_path=kill_path):
        return RiskDecision(False, "VETO-KILL_SWITCH", "Interruptor físico ./KILL activo.")

    # Validación básica de precios (fail-closed)
    if entry_price <= 0 or stop_loss <= 0 or stop_loss >= entry_price:
        return RiskDecision(False, "VETO-INVALID_PRICES", "Precio de entrada o Stop Loss inválido.")

    # 2. Patrimonio Mark-to-Market, Drawdown y Pérdida Diaria
    mtm_equity, _unrealized, computed_free_cash = compute_mark_to_market_equity(
        state, current_prices=current_prices
    )
    free_cash_eur = (
        float(free_cash_override_eur)
        if free_cash_override_eur is not None
        else computed_free_cash
    )
    peak_equity = max(float(state.get("peak_equity", mtm_equity)), mtm_equity)
    dd_pct = compute_drawdown_pct(mtm_equity, peak_equity)

    # Escalera de Drawdown: <= -15% activa ./KILL inmediatamente
    if dd_pct <= float(risk_cfg["dd_kill_switch_pct"]):
        trigger_kill_switch(
            f"Drawdown crítico alcanzado: {dd_pct * 100:.2f}% (MTM={mtm_equity:.2f} EUR, Peak={peak_equity:.2f} EUR)",
            kill_path=kill_path,
            incidents_path=incidents_path,
        )
        return RiskDecision(
            False,
            "VETO-DD_KILL_SWITCH",
            f"Drawdown {dd_pct * 100:.2f}% <= -15%: ./KILL activado.",
            drawdown_pct=dd_pct,
        )

    # Pérdida diaria máxima: -3%
    daily_start = float(state.get("daily_start_equity", mtm_equity))
    daily_change = ((mtm_equity - daily_start) / daily_start) if daily_start > 0 else 0.0
    if state.get("daily_loss_blocked") or daily_change <= float(risk_cfg["max_daily_loss_pct"]):
        state["daily_loss_blocked"] = True
        return RiskDecision(
            False,
            "VETO-DAILY_LOSS",
            f"Límite de pérdida diaria alcanzado ({daily_change * 100:.2f}% <= -3,0%).",
            drawdown_pct=dd_pct,
        )

    # Escalera de Drawdown: <= -10% bloquea satélites y solo permite Champion (strat_07)
    if dd_pct <= float(risk_cfg["dd_champion_only_pct"]) and strategy_id != champion:
        return RiskDecision(
            False,
            "VETO-DD_CHAMPION_ONLY",
            f"Drawdown {dd_pct * 100:.2f}% <= -10%: solo permitida {champion} (bloqueada {strategy_id}).",
            drawdown_pct=dd_pct,
        )

    size_mult = 1.0
    if dd_pct <= float(risk_cfg["dd_half_size_pct"]):
        size_mult *= 0.50

    # 3. Ventana Macroeconómica
    macro_status, macro_reason, macro_mult = check_macro_window(
        now_utc=now, symbol=symbol, calendar_path=calendar_path, limits=limits
    )
    if macro_status == "BLOCK":
        return RiskDecision(
            False,
            "VETO-MACRO",
            macro_reason,
            drawdown_pct=dd_pct,
            macro_status=macro_status,
        )
    size_mult *= macro_mult

    # 4. Microestructura: Spread real del libro de órdenes (fail-closed)
    max_spread = float(risk_cfg["max_spread_pct"])
    if spread_pct is None or spread_pct < 0 or spread_pct > max_spread:
        return RiskDecision(
            False,
            "VETO-SPREAD",
            f"Spread excesivo o no disponible ({spread_pct if spread_pct is not None else 'N/A'} > {max_spread:.4f}).",
            drawdown_pct=dd_pct,
            macro_status=macro_status,
        )

    # 5. No duplicación de símbolo y cupo máximo de posiciones
    open_positions = state.get("open_positions", [])
    if any(pos.get("symbol") == symbol for pos in open_positions):
        return RiskDecision(
            False,
            "VETO-DUPLICATE",
            f"Ya existe una posición abierta en {symbol}.",
            drawdown_pct=dd_pct,
            macro_status=macro_status,
        )

    if len(open_positions) >= int(risk_cfg["max_open_positions"]):
        return RiskDecision(
            False,
            "VETO-MAX_POSITIONS",
            f"Tope simultáneo alcanzado ({len(open_positions)}/{risk_cfg['max_open_positions']}).",
            drawdown_pct=dd_pct,
            macro_status=macro_status,
        )

    # 6. Filtro de correlación de Pearson sobre cierres 4h (> 0.70 con >= 2 abiertas)
    if closes_4h_by_symbol and symbol in closes_4h_by_symbol and open_positions:
        cand_series = closes_4h_by_symbol[symbol]
        corr_threshold = float(risk_cfg["correlation_threshold"])
        corr_window = int(risk_cfg.get("correlation_window_bars", 60))
        max_corr_pos = int(risk_cfg["max_correlated_positions"])
        correlated_open = 0
        for pos in open_positions:
            open_sym = pos.get("symbol")
            if open_sym in closes_4h_by_symbol:
                corr = pearson_correlation(
                    cand_series, closes_4h_by_symbol[open_sym], window=corr_window
                )
                if corr > corr_threshold:
                    correlated_open += 1
        if correlated_open >= max_corr_pos:
            return RiskDecision(
                False,
                "VETO-CORRELATION",
                f"Correlación > {corr_threshold:.2f} con {correlated_open} posiciones abiertas.",
                drawdown_pct=dd_pct,
                macro_status=macro_status,
            )

    # 7. Riesgo abierto agregado <= 6.0%
    base_risk_pct = float(risk_cfg["risk_per_trade_pct"]) * size_mult
    open_risk_eur = sum(float(pos.get("risk_eur", 0.0)) for pos in open_positions)
    open_risk_pct = (open_risk_eur / mtm_equity) if mtm_equity > 0 else 1.0
    max_agg_risk = float(risk_cfg["max_aggregate_risk_pct"])
    if (open_risk_pct + base_risk_pct) > (max_agg_risk + 1e-9):
        return RiskDecision(
            False,
            "VETO-AGGREGATE_RISK",
            f"Riesgo agregado excedería {max_agg_risk * 100:.1f}% (actual {open_risk_pct * 100:.2f}% + nuevo {base_risk_pct * 100:.2f}%).",
            drawdown_pct=dd_pct,
            macro_status=macro_status,
        )

    # 8. Dimensionamiento exacto: min((equity * 0.02 * mult) / sl_dist, equity * 0.30, free_cash)
    sl_dist_pct = (entry_price - stop_loss) / entry_price
    max_pos_eur = mtm_equity * float(risk_cfg["max_position_pct"])
    target_risk_eur = mtm_equity * base_risk_pct
    raw_capital_eur = target_risk_eur / sl_dist_pct
    capital_eur = min(raw_capital_eur, max_pos_eur, free_cash_eur)
    actual_risk_eur = capital_eur * sl_dist_pct

    min_notional = float(risk_cfg.get("min_order_notional_eur", 5.0))
    if capital_eur < min_notional:
        return RiskDecision(
            False,
            "VETO-MIN_NOTIONAL",
            f"Capital calculado ({capital_eur:.2f} EUR) inferior al mínimo de Bitvavo ({min_notional:.2f} EUR).",
            drawdown_pct=dd_pct,
            macro_status=macro_status,
        )

    return RiskDecision(
        approved=True,
        veto_code="APPROVED",
        reason=f"Aprobado ({macro_reason}; mult={size_mult:.2f}x)",
        capital_eur=round(capital_eur, 2),
        risk_eur=round(actual_risk_eur, 2),
        size_multiplier=size_mult,
        drawdown_pct=dd_pct,
        macro_status=macro_status,
    )
