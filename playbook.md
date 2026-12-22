# Playbook Operativo — Desk Cuantitativo Spot 1x (`bot_trading`)

## 1. Universo y Microestructura (Bitvavo `/EUR`)
- **Pares activos (12)**: `BTC/EUR`, `ETH/EUR`, `SOL/EUR`, `SUI/EUR`, `XRP/EUR`, `ADA/EUR`, `AVAX/EUR`, `LINK/EUR`, `DOT/EUR`, `NEAR/EUR`, `LTC/EUR`, `UNI/EUR`.
- **Proxies históricos**: Bitvavo como fuente primaria; fallback exclusivo a pares nativos `/EUR` en Binance (`("binance", "<PAR>/EUR")`).
- **Fricción operativa**: `0,60%` ida y vuelta (`0,25%` Taker + `0,05%` slippage por lado). Filtro de spread máximo: `0,30%` sobre `(ask - bid) / mid`.
- **Operator ID**: Obligatorio (`BITVAVO_OPERATOR_ID`) en toda creación y cancelación de órdenes en Bitvavo.

## 2. Las Cuatro Estrategias Activas y Ranking
Orden de prioridad por convicción en Fase 1:
`rank_score = strat_tier * 1000 + vol_ratio_4h * 10 + ret_24h_pct`
donde `strat_tier`: `strat_07 (4) > strat_08 (3) > strat_09 (2) > strat_10 (1)`.

1. **`strat_07_daily_donchian_20_10` (Champion 1D)**: Evalúa solo en ventana `00:00 UTC` (`now_utc.hour < 4`). `EMA20(1D) > EMA50(1D)`, `Close(1D) > max(High_1D[-21:-1])`, `Close(4h) > max(High_1D[-21:-1])`. SL: `entry - 2.5 * ATR(14)_1D`. BE (`+0,60%`) + Trailing `1R` en `+1,0R`; parcial `50%` en `+2,0R`; salida tendencial a las `00:00 UTC` si `Close(1D) < min(Low_1D[-11:-1])`. Sin Time-Stop.
2. **`strat_08_4h_volume_ignition` (Satélite 4h)**: `Close(4h) > EMA50(1D)`, `Close(4h) > max(High_4h[-31:-1])`, `vol_ratio >= 3.0`, `(Close - Open)/Open >= +2,5%`. Desactivada automáticamente si drawdown `<= -10%`. SL: `entry - 2.0 * ATR(14)_4h`. BE + Trailing `1R` desde `+1,0R`; parcial `50%` en `+2,0R`; Time-Stop `24` velas 4h si `< +1,0R`.
3. **`strat_09_4h_giro_suelo` (Capitulación Extrema 4h)**: Sin filtro `EMA50_1D`. En últimas 3 velas 4h: `min(Z-score_60) < -2.5` y `min(RSI_14) < 25`. Vela cerrada verde con `Close/prev_Close - 1 >= +1,5%`, `Close > prev_High`, `(Close - Low)/(High - Low) >= 0.60`, `vol_ratio >= 1.8`. SL: `min(min_low_3bars * 0.995, entry * 0.99)`. BE en `+1,0R`; parcial `50%` en `+1,5R` + Trailing `1R`; Time-Stop `24` velas 4h si `< +1,0R`.
4. **`strat_10_4h_btc_leader_rebound` (Rebote Liderado por BTC 4h)**: Sin filtro `EMA50_1D`. BTC con `min_RSI14_18bars < 35`, `BTC_Close > BTC_EMA12`, `Ret_24h(BTC) > +2,0%`. Activo cruza `EMA12(4h)` al alza en esa vela (`prev_Close <= prev_EMA12` y `Close > EMA12`), cierra verde, `Ret_24h(activo) >= 0.9 * Ret_24h(BTC)`, `vol_ratio >= 1.2`. SL: `entry - 2.0 * ATR(14)_4h`. BE + Trailing `0,9R` en `+0,9R`; TP completo `100%` en `+2,0R`; Time-Stop `18` velas 4h si `< +0,8R`.

## 3. Motor de Riesgo Determinista
- Riesgo base por operación: `2,0%` del patrimonio mark-to-market (`balance + PnL_latente`), con tope de `30,0%` por posición y limitado al efectivo EUR libre.
- Máximo `3` posiciones simultáneas y riesgo abierto agregado `<= 6,0%`.
- Correlación de Pearson 4h: bloquea si ya existen `2` posiciones abiertas con correlación `> 0,70`.
- Pérdida diaria máxima: `-3,0%` sobre `daily_start_equity` (reiniciado a `00:00 UTC`).
- Escalera de Drawdown sobre `peak_equity`: `<= -5%` reduce tamaño al `50%`; `<= -10%` solo permite `strat_07`; `<= -15%` activa `./KILL` y alerta `CRITICAL`.
- Ventana macro `HIGH_IMPACT` (USD/EUR): bloqueo total `[-30m, +30m]` y enfriamiento `+15m` adicionales al `50%` de tamaño.

## 4. Protocolo SEPA y Contabilidad en LIVE
- Balance realizado en LIVE: `EUR libres en Bitvavo + suma(notional_eur de posiciones abiertas)`.
- Al detectar depósitos o retiradas SEPA posteriores a `live_initialized: true`, `sync_capital_flows()` ajusta simultáneamente `balance`, `peak_equity` y `daily_start_equity` por el importe exacto del flujo para evitar falsos drawdowns.
