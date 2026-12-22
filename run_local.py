"""Lanzador local todo-en-uno para Windows/macOS sin systemd (MODE: PAPER).

Lanza un hilo en segundo plano (_paper_worker) que:
- Hace polling de Telegram.
- Ejecuta run_news_ingest() al arrancar y en cada cambio de hora UTC.
- Ejecuta sync_calendar() al arrancar y cada 12 horas.
- Ejecuta run_scanner_cycle() en los primeros 5 minutos de las horas múltiplo de 4 (00,04,08,12,16,20 UTC).
- Corre run_heartbeat_once() cada 120 segundos (o cada 15s si hay posiciones abiertas).
Simultáneamente levanta el panel web en http://127.0.0.1:8080 y abre el navegador.
"""

from __future__ import annotations

import threading
import time
import webbrowser

import uvicorn

from bot.calendar_sync import sync_calendar
from bot.heartbeat import run_heartbeat_once
from bot.news_ingest import run_news_ingest
from bot.notifier import poll_telegram_commands
from bot.scanner import run_scanner_cycle
from bot.state_store import INCIDENTS_PATH, load_state, log_incident, utc_now


def _paper_worker(stop_event: threading.Event) -> None:
    last_news_hour: int | None = None
    last_calendar_ts: float = 0.0
    last_scanner_slot: tuple[str, int] | None = None
    last_heartbeat_ts: float = 0.0

    # Asegurar state.json inicializado
    load_state(create_if_missing=True)

    while not stop_event.is_set():
        now = utc_now()
        now_ts = time.time()

        # 1. Polling de Telegram
        try:
            poll_telegram_commands()
        except Exception as exc:
            log_incident("WARNING", "run_local", f"Error polling Telegram: {exc}", INCIDENTS_PATH)

        # 2. Ingesta RSS al arrancar y en cada cambio de hora UTC
        if last_news_hour != now.hour:
            try:
                run_news_ingest()
                last_news_hour = now.hour
            except Exception as exc:
                log_incident("WARNING", "run_local", f"Error news_ingest: {exc}", INCIDENTS_PATH)

        # 3. Sincronización de calendario macro cada 12 horas
        if (now_ts - last_calendar_ts) >= 12 * 3600:
            try:
                sync_calendar()
                last_calendar_ts = now_ts
            except Exception as exc:
                log_incident("WARNING", "run_local", f"Error calendar_sync: {exc}", INCIDENTS_PATH)

        # 4. Escáner 4h solo en los primeros 5 minutos de horas múltiplo de 4 (00,04,08,12,16,20 UTC)
        slot_key = (now.strftime("%Y-%m-%d"), now.hour)
        if now.hour % 4 == 0 and now.minute < 5 and last_scanner_slot != slot_key:
            try:
                run_scanner_cycle()
                last_scanner_slot = slot_key
            except Exception as exc:
                log_incident("WARNING", "run_local", f"Error scanner: {exc}", INCIDENTS_PATH)

        # 5. Heartbeat cada 120s (o 15s si hay posiciones abiertas)
        state = load_state(create_if_missing=True)
        hb_interval = 15 if state.get("open_positions") else 120
        if (now_ts - last_heartbeat_ts) >= hb_interval:
            try:
                run_heartbeat_once(poll_telegram=False)
                last_heartbeat_ts = now_ts
            except Exception as exc:
                log_incident("WARNING", "run_local", f"Error heartbeat: {exc}", INCIDENTS_PATH)

        stop_event.wait(10.0)


def main() -> None:
    stop_event = threading.Event()
    worker = threading.Thread(target=_paper_worker, args=(stop_event,), daemon=True)
    worker.start()

    # Abrir navegador tras 2 segundos
    threading.Timer(2.0, lambda: webbrowser.open("http://127.0.0.1:8080")).start()
    print("[run_local] Panel disponible en http://127.0.0.1:8080 (Ctrl+C para detener)")
    try:
        uvicorn.run("bot.dashboard:app", host="127.0.0.1", port=8080, workers=1, log_level="warning")
    finally:
        stop_event.set()


if __name__ == "__main__":
    main()
