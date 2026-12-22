# Strategy Card: `strat_08_4h_volume_ignition`

- **Estado**: `RETIRADA (2026-12-22)` — Desactivada en `limits.json` tras auditoría histórica de 4,3 años (`2022-09-04` a `2026-12-22`).
- **Motivo de retirada**: En `validation_report.json` quedó plana en IS a `0,60%` (`+0,55R`, `PF 1,00`), perdió `-10,00R` en OOS (`PF 0,81`) y suspendió la prueba de doble comisión `1,20%` (`-37,22R` IS, `-21,83R` OOS, Walk-Forward `-26,01R`). Retirarla eleva la cartera combinada OOS a `+10,19R` (`0,60%`) y `+2,61R` (`1,20%`).
- **Timeframe**: `4h` con filtro de tendencia diaria `1D`.
- **Condición matemática**:
  - `Close(4h) > EMA50(1D)`
  - `Close(4h) > max(High_4h[-31:-1])` (ruptura de 30 velas 4h)
  - `vol_ratio >= 3,0 * SMA20(vol)`
  - Cuerpo alcista `(Close - Open) / Open >= +2,5%`
- **Protección por drawdown**: Desactivada automáticamente por `risk_check.py` si el drawdown alcanza `-10%`.
- **Stop Loss inicial**: `entry_price - 2,0 * ATR(14)_4h`.
- **Salidas**:
  - Break-Even (`+0,60%`) + Trailing Stop `1R` desde `+1,0R`.
  - Venta parcial del `50%` en `+2,0R` dejando el otro `50%` sin techo.
  - Time-Stop a las `24` velas `4h` (4 días) solo si `< +1,0R`.
