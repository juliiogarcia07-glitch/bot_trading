# Documento Maestro de Diseño — Sistema Cuantitativo Autónomo (`bot_trading`)

## Visión y Principios
Diseñar y operar un desk cuantitativo autónomo Spot 1x en pares nativos `/EUR` de Bitvavo, conforme a MiCA y bajo la filosofía **"Survive First"** (fallar siempre en cerrado).

## Arquitectura en Capas
1. **Ingesta y Persistencia**: Descarga paginada OHLCV (Bitvavo + proxy `/EUR` Binance), protección inteligente de vela cerrada, verificación de integridad en ArcticDB LMDB (`ohlcv_4h`, `ohlcv_1d`), lector RSS horario (4 fuentes con memoria `seen_titles` de 150 titulares y TTL de 36h) y sincronización cada 12h del calendario macroeconómico FairEconomy preservando eventos manuales.
2. **Motor Cuantitativo (Fase 1 y Fase 2)**: Evaluación determinista en Python de 4 estrategias validadas con protocolo anti-overfitting (70/30 IS/OOS, Walk-Forward 12m/3m, doble fricción 0,60%/1,20%, Bootstrap Monte Carlo 2.000 iteraciones y DSR), ranking por convicción, filtro determinista de riesgo (`risk_check.py`) y comité adversarial de IA en Gemini (Analista L2A + Escéptico Aislado L2B).
3. **Ejecución y Vigilancia 24/7**: Adaptador Bitvavo con `operatorId`, redondeo `floor` a precisión del exchange, clamping de saldo libre, obligación innegociable de Stop Loss nativo (o venta inmediata de emergencia), demonio adaptativo `heartbeat.py` (`15s` activo / `60s` reposo) con Break-Even, parciales, Trailing Stop, Time-Stop, Crisis L3 y reconciliación SEPA.
4. **Observabilidad, Auditoría y Despliegue**: Escritura atómica con `FileLock` y `state_transaction_lock()`, libro mayor `bot/trades.csv` de 21 columnas, panel FastAPI ultraligero en `127.0.0.1:8080` vía túnel SSH, alertas y comandos autenticados en Telegram, auditoría semanal L4 con stress test (`-20%` + `3x` spread + `30m` corte) y unidades `systemd` optimizadas para VM `e2-micro`.
