"""Integración con Telegram Bot API: alertas por severidad y comandos autenticados.

Regla AGENTS.md: Nunca ejecutar comandos procedentes de un chat_id distinto de TELEGRAM_CHAT_ID.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

from bot.risk_check import compute_drawdown_pct, compute_mark_to_market_equity
from bot.state_store import (
    DATA_DIR,
    INCIDENTS_PATH,
    KILL_PATH,
    SCANNER_STATUS_PATH,
    STATE_PATH,
    atomic_write_json,
    clear_kill_switch,
    is_kill_switch_active,
    load_state,
    log_incident,
    read_json,
    trigger_kill_switch,
)

load_dotenv()

TELEGRAM_OFFSET_PATH = DATA_DIR / "telegram_offset.json"

SEVERITY_PREFIX = {
    "INFO": "ℹ️",
    "WARN": "⚠️",
    "TRADE": "📈",
    "CRITICAL": "🚨",
    "BRIEFING": "📊",
}


def _telegram_creds() -> tuple[str, str]:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    return token, chat_id


def send_telegram(
    message: str,
    severity: str = "INFO",
    *,
    token_override: str | None = None,
    chat_id_override: str | None = None,
) -> bool:
    token, chat_id = _telegram_creds()
    token = token_override if token_override is not None else token
    chat_id = chat_id_override if chat_id_override is not None else chat_id
    if not token or not chat_id:
        return False

    prefix = SEVERITY_PREFIX.get(severity.upper(), "•")
    text = f"{prefix} [{severity.upper()}]\n{message}"[:4000]
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            timeout=10,
        )
        return resp.status_code == 200
    except Exception as exc:
        log_incident(
            "WARNING",
            "notifier",
            f"Error enviando Telegram ({type(exc).__name__}).",
            INCIDENTS_PATH,
        )
        return False


def format_estado_message(
    state: dict[str, Any],
    current_prices: dict[str, float] | None = None,
    kill_path: Path = KILL_PATH,
) -> str:
    mtm, unrealized, free_cash = compute_mark_to_market_equity(state, current_prices)
    peak = max(float(state.get("peak_equity", mtm)), mtm)
    dd_pct = compute_drawdown_pct(mtm, peak) * 100.0
    kill_txt = "ACTIVO (bloqueado)" if is_kill_switch_active(kill_path) else "OFF"
    lines = [
        f"Modo: {state.get('mode', 'PAPER')} | ./KILL: {kill_txt}",
        f"Patrimonio MTM: {mtm:.2f} EUR (Libre: {free_cash:.2f} EUR | Latente: {unrealized:+.2f} EUR)",
        f"Peak: {peak:.2f} EUR | Drawdown: {dd_pct:.2f}%",
        f"Posiciones abiertas: {len(state.get('open_positions', []))}",
    ]
    for pos in state.get("open_positions", []):
        sym = pos["symbol"]
        entry = float(pos["entry_price"])
        sl = float(pos["stop_loss"])
        qty = float(pos["qty"])
        mark = float((current_prices or {}).get(sym, entry))
        pnl = (mark - entry) * qty
        lines.append(
            f"- {sym} ({pos['strategy_id']}): entrada {entry:.4f}, actual {mark:.4f}, "
            f"SL {sl:.4f}, PnL {pnl:+.2f} EUR"
        )
    return "\n".join(lines)


def handle_command(
    command_text: str,
    sender_chat_id: str,
    *,
    authorized_chat_id: str | None = None,
    state_path: Path = STATE_PATH,
    kill_path: Path = KILL_PATH,
    scanner_status_path: Path = SCANNER_STATUS_PATH,
    current_prices: dict[str, float] | None = None,
) -> str | None:
    """Procesa comandos de Telegram verificando estrictamente TELEGRAM_CHAT_ID."""
    expected_chat = authorized_chat_id or os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not expected_chat or str(sender_chat_id).strip() != str(expected_chat).strip():
        log_incident(
            "WARNING",
            "notifier",
            f"Intento de comando no autorizado desde chat_id={sender_chat_id}",
        )
        return None

    cmd = command_text.strip().split()[0].lower() if command_text.strip() else ""
    if cmd == "/estado":
        state = load_state(path=state_path)
        return format_estado_message(state, current_prices=current_prices, kill_path=kill_path)

    if cmd == "/resumen":
        scan = read_json(scanner_status_path, default={}) or {}
        ts = scan.get("last_scan_utc", "Sin escaneos todavía")
        signals = scan.get("signals_found", [])
        near = scan.get("near_misses", [])
        lines = [
            f"Último escaneo 4h: {ts}",
            f"Señales detectadas: {len(signals)}",
            f"A punto de entrar: {len(near)}",
        ]
        for nm in near[:6]:
            lines.append(f"- {nm.get('symbol')}: {nm.get('reason')}")
        return "\n".join(lines)

    if cmd == "/mercado":
        scan = read_json(scanner_status_path, default={}) or {}
        pairs_status = scan.get("pairs_status", {})
        if not pairs_status:
            return "Aún no hay snapshot de mercado en scanner_status.json."
        lines = ["Estado de los 12 pares /EUR:"]
        for sym, info in pairs_status.items():
            price = info.get("close_4h", "-")
            status = info.get("integrity", "OK")
            lines.append(f"- {sym}: {price} EUR ({status})")
        return "\n".join(lines)

    if cmd == "/kill":
        trigger_kill_switch("Comando remoto /kill vía Telegram", kill_path=kill_path)
        return "Interruptor físico ./KILL ACTIVADO. Nuevas compras bloqueadas."

    if cmd == "/reanudar":
        removed = clear_kill_switch(kill_path=kill_path)
        if removed:
            return "Interruptor ./KILL retirado. Operativa reanudada."
        return "El interruptor ./KILL no estaba activo."

    if cmd == "/ayuda":
        return (
            "Comandos disponibles:\n"
            "/estado - Patrimonio, drawdown y posiciones abiertas\n"
            "/resumen - Último escaneo 4h y near-misses\n"
            "/mercado - Precios y estado de los 12 pares /EUR\n"
            "/kill - Activa el interruptor físico ./KILL\n"
            "/reanudar - Retira el interruptor físico ./KILL\n"
            "/ayuda - Muestra este menú"
        )
    return "Comando no reconocido. Envía /ayuda para ver los comandos disponibles."


def poll_telegram_commands(
    *,
    current_prices: dict[str, float] | None = None,
    state_path: Path = STATE_PATH,
    kill_path: Path = KILL_PATH,
    scanner_status_path: Path = SCANNER_STATUS_PATH,
) -> int:
    """Lee mensajes nuevos de Telegram y responde únicamente al TELEGRAM_CHAT_ID autorizado."""
    token, chat_id = _telegram_creds()
    if not token or not chat_id:
        return 0

    offset_data = read_json(TELEGRAM_OFFSET_PATH, default={"offset": 0}) or {"offset": 0}
    offset = int(offset_data.get("offset", 0))
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    try:
        resp = requests.get(
            url, params={"timeout": 1, "offset": offset, "limit": 20}, timeout=6
        )
        if resp.status_code != 200:
            return 0
        payload = resp.json()
    except Exception:
        return 0

    updates = payload.get("result", [])
    handled = 0
    max_update_id = offset - 1
    for upd in updates:
        uid = int(upd.get("update_id", 0))
        if uid > max_update_id:
            max_update_id = uid
        msg = upd.get("message") or {}
        text = str(msg.get("text", "")).strip()
        sender_id = str((msg.get("chat") or {}).get("id", ""))
        if not text.startswith("/"):
            continue
        reply = handle_command(
            text,
            sender_id,
            authorized_chat_id=chat_id,
            state_path=state_path,
            kill_path=kill_path,
            scanner_status_path=scanner_status_path,
            current_prices=current_prices,
        )
        if reply:
            send_telegram(reply, severity="INFO")
            handled += 1

    if updates:
        atomic_write_json(TELEGRAM_OFFSET_PATH, {"offset": max_update_id + 1})
    return handled
