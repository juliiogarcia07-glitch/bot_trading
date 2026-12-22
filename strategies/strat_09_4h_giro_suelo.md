# Strategy Card: `strat_09_4h_giro_suelo`

- **Estado**: `ACTIVA` — **Capitulación Extrema (Prioridad Tier 2)**
- **Timeframe**: `4h` (sin requerir `EMA50_1D`; diseñada para mercados bajistas/laterales).
- **Hipótesis microestructural**: Tras una liquidación de pánico extrema simultánea en Z-score y RSI seguida de una vela envolvente de absorción con alto volumen, se produce un rebote elástico de alta probabilidad.
- **Condición matemática**:
  - En las últimas 3 velas 4h: `min(Z-score_60) < -2,5` **Y** `min(RSI_14) < 25`.
  - Vela 4h cerrada verde (`Close > Open`) con retorno `Close / prev_Close - 1 >= +1,5%`, `Close > prev_High`, cierre en el tramo alto `(Close - Low) / (High - Low) >= 0,60` y `vol_ratio >= 1,8x`.
- **Stop Loss anclado al suelo real**: `min(min_low_3bars * 0,995, entry_price * 0,99)`.
- **Salidas**:
  - Break-Even (`+0,60%`) en `+1,0R`.
  - Venta parcial del `50%` en `+1,5R` (`partial_tp_r = 1.5`), dejando el `50%` restante sin techo con Trailing Stop `1R`.
  - Time-Stop a las `24` velas `4h` (4 días) solo si `< +1,0R`.
