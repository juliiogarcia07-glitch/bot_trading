# AGENTS.md — Reglas Inquebrantables del Desk Cuantitativo (`bot_trading`)

Este repositorio implementa un desk cuantitativo autónomo **Spot 1x** sobre **Bitvavo (`/EUR`)**, plenamente alineado con el marco europeo **MiCA** (cero apalancamiento, cero futuros/derivados y cero ventas en corto automáticas).

## Cinco Leyes Inquebrantables
1. **Separación radical entre Matemáticas (Python) e IA (Gemini)**: Python (100% determinista) descarga velas, verifica integridad, calcula indicadores, genera señales, dimensiona posiciones, aplica riesgo y ejecuta órdenes. Gemini actúa exclusivamente como filtro contextual y auditor adversarial; jamás inventa señales, jamás decide tamaños y jamás lee `.env`, claves de Bitvavo ni `limits.json`.
2. **Fricción realista y prueba de doble coste**: Modelado conservador de `0,60%` ida y vuelta (`0,25%` comisión + `0,05%` deslizamiento por lado) en `PAPER` y exigencia de supervivencia bajo estrés de doble comisión (`1,20%`).
3. **Cero sesgo de anticipación (Zero Lookahead)**: Prohibido incluir velas sin cerrar, fabricar precios para rellenar huecos o ajustar parámetros mirando el tramo final fuera de muestra (`30% OOS`).
4. **Política Fail-Closed ("Survive First")**: Ante timeout de IA, huecos de datos, spread `> 0,30%`, evento macro `HIGH_IMPACT` o presencia física del archivo `./KILL`, el sistema aborta toda nueva compra por defecto.
5. **Trazabilidad total**: Cualquier modificación en reglas, riesgo, fuentes o prompts exige pasar `pytest`, hacer commit en Git/GitHub y mantener sincronizados `playbook.md`, `data/sources.md`, `learning.md` y los prompts de `bot/ai_router.py`.

## Prohibición Específica ("Un Nunca") por Módulo
- `bot/ingest_history.py`: **Nunca** incluir una vela cuya hora de cierre sea posterior al instante UTC actual ni mezclar proxies `/USDT` o `/USDC`.
- `bot/quant_metrics.py`: **Nunca** introducir funciones aleatorias, llamadas de red ni acceso a datos futuros.
- `bot/risk_check.py`: **Nunca** permitir una compra si existe `./KILL`, si el spread supera `0,30%` o si el drawdown alcanza `-15%`.
- `bot/ai_router.py`: **Nunca** pasar titulares, calendario, `learning.md` ni instrucciones del Analista al Escéptico (L2B); **nunca** devolver aprobación por defecto ante error o timeout.
- `bot/executor.py`: **Nunca** dejar viva una posición en `LIVE` sin orden `stopLoss` nativa confirmada en Bitvavo (tras 2 intentos fallidos, vender inmediatamente a mercado).
- `bot/state_store.py`: **Nunca** escribir `state.json` directamente sin archivo temporal `<PID>.tmp`, `fsync`, `os.replace` y bloqueo `FileLock`.
- `bot/heartbeat.py`: **Nunca** sobrescribir `state.json` sin recargar y fusionar posiciones bajo `state_transaction_lock()`.
- `bot/dashboard.py`: **Nunca** importar `pandas` ni `arcticdb` ni exponerse fuera de `127.0.0.1:8080`.
- `bot/notifier.py`: **Nunca** ejecutar comandos procedentes de un `chat_id` distinto de `TELEGRAM_CHAT_ID`.
- `tests/test_desk_safety.py`: **Nunca** relajar ni desactivar las aserciones de seguridad nuclear.
