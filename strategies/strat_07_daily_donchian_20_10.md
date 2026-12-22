# Strategy Card: `strat_07_daily_donchian_20_10`

- **Estado**: `ACTIVA` — **Champion (Prioridad Tier 4)**
- **Timeframe**: Diario `1D` (evaluación exclusiva en la ventana de cierre diario `00:00 UTC`, `now_utc.hour < 4`).
- **Precio de entrada**: Anclado al cierre `4h` real más reciente.
- **Condición matemática**:
  - `EMA20(1D) > EMA50(1D)`
  - `Close(1D) > max(High_1D[-21:-1])`
  - `Close(4h) > max(High_1D[-21:-1])`
- **Stop Loss inicial**: `entry_price - 2,5 * ATR(14)_1D`.
- **Salidas**:
  - Break-Even (`+0,60%`) + Trailing Stop `1R` al alcanzar `+1,0R`.
  - Venta parcial del `50%` en `+2,0R` (si nocional inicial `>= 20 EUR`).
  - Salida tendencial completa en el escaneo de las `00:00 UTC` si `Close(1D) < min(Low_1D[-11:-1])`.
  - Sin Time-Stop de 4 días para no cortar tendencias macro.
- **Supervivencia en drawdown**: Única estrategia permitida cuando el drawdown alcanza `-10%`.
