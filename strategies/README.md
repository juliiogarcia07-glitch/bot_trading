# Plantilla de Strategy Card (`strategies/README.md`)

Toda estrategia propuesta debe superar el protocolo anti-overfitting (`backtests/run_validation.py`) y rellenar esta ficha antes de pasar a `PAPER` o `LIVE`:

- **ID y Versión**: `strat_XX_nombre`
- **Estado**: `PROPUESTA` | `ACTIVA` | `RETIRADA`
- **Timeframe y Régimen**: `1D` o `4h`; mercado tendencial, bajista o lateral.
- **Hipótesis Microestructural**: Razón económica por la que existe la ineficiencia.
- **Reglas Matemáticas Exactas (Entrada, SL, Salidas)**: Fórmulas deterministas sin lookahead.
- **Resultados 70% IS / 30% OOS (0,60% y 1,20% costes)**: Expectancy en R, Win Rate, Max DD, Profit Factor.
- **Bootstrap Monte Carlo (2.000 sims, percentil p5) y Deflated Sharpe Ratio (DSR)**.
- **Lecciones y Límites**: Condiciones bajo las que se desactiva automáticamente.
