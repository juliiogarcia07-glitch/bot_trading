# Strategy Card: `strat_08_4h_volume_ignition`

- **Estado**: `ACTIVA` — **Satélite de Explosión (Prioridad Tier 3)**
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
