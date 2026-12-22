"""Auditoría Semanal L4 y Stress Test Nocturno (domingos 22:00 UTC).

1. run_stress_test(): Simula flash-crash de -20% + spread x3 + corte de red de 30m
   sobre las posiciones abiertas reales.
2. Revisión de bot/trades.csv: Filtra últimos 7 días en el modo activo (PAPER/LIVE),
   agrupa operaciones y motivos de veto (Counter), actualiza learning.md (<= 180 palabras)
   con L4 y envía informe a Telegram.
"""

from __future__ import annotations

import csv
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from bot.ai_router import run_weekly_audit
from bot.notifier import send_telegram
from bot.state_store import (
    LEARNING_PATH,
    STATE_PATH,
    TRADES_CSV_PATH,
    atomic_write_text,
    load_limits,
    load_state,
    utc_now,
)


def run_stress_test(
    state: dict[str, Any],
    *,
    crash_pct: float = -0.20,
    base_spread_pct: float = 0.003,
    spread_multiplier: float = 3.0,
    outage_extra_slip_pct: float = 0.02,
) -> dict[str, Any]:
    """Simula escenario de catástrofe (-20% crash + 3x spread + 30m corte de red)."""
    balance = float(state.get("balance", 0.0))
    open_positions = state.get("open_positions", [])
    effective_drop = abs(crash_pct) + (base_spread_pct * spread_multiplier) + outage_extra_slip_pct

    total_notional = 0.0
    worst_loss_eur = 0.0
    per_position: list[dict[str, Any]] = []

    for pos in open_positions:
        notional = float(pos.get("notional_eur", 0.0))
        loss = notional * effective_drop
        total_notional += notional
        worst_loss_eur += loss
        per_position.append(
            {
                "symbol": pos.get("symbol"),
                "notional_eur": round(notional, 2),
                "simulated_loss_eur": round(-loss, 2),
            }
        )

    worst_equity = max(0.0, balance - worst_loss_eur)
    worst_dd_pct = ((worst_equity - balance) / balance) if balance > 0 else 0.0
    return {
        "scenario": "Flash-crash -20% + spread 3x + corte de red 30m",
        "current_balance_eur": round(balance, 2),
        "exposed_notional_eur": round(total_notional, 2),
        "worst_case_loss_eur": round(-worst_loss_eur, 2),
        "worst_case_equity_eur": round(worst_equity, 2),
        "worst_case_drop_pct": round(worst_dd_pct * 100.0, 2),
        "positions_impacted": per_position,
    }


def summarize_weekly_trades(
    mode: str,
    *,
    trades_csv_path: Path = TRADES_CSV_PATH,
    now_utc: datetime | None = None,
    days: int = 7,
) -> dict[str, Any]:
    """Filtra bot/trades.csv por últimos 7 días y modo activo (PAPER o LIVE)."""
    now = (now_utc or utc_now()).astimezone(timezone.utc)
    cutoff = now - timedelta(days=days)
    path = Path(trades_csv_path)

    closed_trades: list[dict[str, Any]] = []
    partial_trades: list[dict[str, Any]] = []
    veto_counter: Counter[str] = Counter()
    strategy_counter: Counter[str] = Counter()

    if path.exists():
        with open(path, "r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                if str(row.get("mode", "")).upper() != mode.upper():
                    continue
                ts_raw = row.get("timestamp_utc", "")
                try:
                    dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00")).astimezone(
                        timezone.utc
                    )
                except ValueError:
                    continue
                if dt < cutoff:
                    continue
                status = str(row.get("status", "")).upper()
                strat = str(row.get("strategy_id", ""))
                if status == "CLOSED":
                    closed_trades.append(row)
                    strategy_counter[strat] += 1
                elif status == "PARTIAL_TP":
                    partial_trades.append(row)
                elif status.startswith("VETO-") or status.startswith("AI-"):
                    veto_counter[status] += 1

    total_pnl = sum(float(r.get("pnl_eur") or 0.0) for r in closed_trades + partial_trades)
    wins = sum(1 for r in closed_trades if float(r.get("pnl_eur") or 0.0) > 0)
    win_rate = (wins / len(closed_trades) * 100.0) if closed_trades else 0.0

    return {
        "mode": mode.upper(),
        "window_days": days,
        "closed_count": len(closed_trades),
        "partial_count": len(partial_trades),
        "win_rate_pct": round(win_rate, 1),
        "total_pnl_eur": round(total_pnl, 2),
        "by_strategy": dict(strategy_counter),
        "top_vetoes": dict(veto_counter.most_common(10)),
    }


def run_weekly_review(
    *,
    state_path: Path = STATE_PATH,
    trades_csv_path: Path = TRADES_CSV_PATH,
    learning_path: Path = LEARNING_PATH,
    now_utc: datetime | None = None,
    notify: bool = True,
) -> dict[str, Any]:
    """Ejecuta stress test, auditoría L4 y actualización truncada de learning.md."""
    limits = load_limits()
    mode = str(limits.get("mode", "PAPER")).upper()
    max_words = int(limits.get("ai", {}).get("learning_max_words", 180))
    state = load_state(path=state_path)

    stress = run_stress_test(state)
    weekly_stats = summarize_weekly_trades(
        mode, trades_csv_path=trades_csv_path, now_utc=now_utc
    )
    weekly_stats["stress_test"] = stress

    current_learning = (
        learning_path.read_text(encoding="utf-8") if Path(learning_path).exists() else ""
    )
    audit = run_weekly_audit(
        weekly_stats=weekly_stats,
        current_learning=current_learning,
        max_words=max_words,
    )
    atomic_write_text(learning_path, audit.learning_markdown)

    if notify:
        msg = (
            f"AUDITORÍA SEMANAL L4 [{mode}]\n"
            f"Cerradas (7d): {weekly_stats['closed_count']} | WR: {weekly_stats['win_rate_pct']}% | "
            f"PnL: {weekly_stats['total_pnl_eur']:+.2f} EUR\n"
            f"Stress Test (-20% + 3x spread + 30m): patrimonio peor escenario "
            f"{stress['worst_case_equity_eur']:.2f} EUR ({stress['worst_case_drop_pct']:+.2f}%)\n"
            f"Top vetos: {weekly_stats['top_vetoes'] or 'Ninguno'}\n"
            f"Resumen L4: {audit.summary}"
        )
        send_telegram(msg, severity="BRIEFING")

    return {"weekly_stats": weekly_stats, "stress_test": stress, "audit_summary": audit.summary}


def main() -> None:
    res = run_weekly_review()
    print(
        f"[weekly_review] Cerradas={res['weekly_stats']['closed_count']} | "
        f"Stress worst equity={res['stress_test']['worst_case_equity_eur']:.2f} EUR"
    )


if __name__ == "__main__":
    main()
