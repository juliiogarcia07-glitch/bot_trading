"""Router multi-nivel de Inteligencia Artificial (Gemini L1 a L5) con esquemas Pydantic.

Reglas AGENTS.md inquebrantables:
- Jamás inventa señales, jamás decide tamaños y jamás lee claves Bitvavo ni limits.json.
- Fail-Closed ante cualquier timeout, error HTTP o ausencia de GEMINI_API_KEY.
- Aislamiento estricto de L2B (Escéptico): recibe EXCLUSIVAMENTE metrics_json y analyst_output_json
  con temperature=0.0 y max_output_tokens=120.
"""

from __future__ import annotations

import json
import os
from typing import Any, Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field

from bot.state_store import INCIDENTS_PATH, load_models, log_incident

load_dotenv()


class GatekeeperOutput(BaseModel):
    classification: Literal["RIESGO_ALTO", "ALCISTA", "IRRELEVANTE"]
    reason: str = Field(max_length=200)


class AnalystOutput(BaseModel):
    direction: Literal["long", "neutral"]
    quality: int = Field(ge=0, le=3)
    confidence: float = Field(ge=0.0, le=1.0)
    regime: str = Field(max_length=40)
    thesis: str = Field(max_length=400)
    risk_flags: list[str] = Field(default_factory=list)


class SkepticOutput(BaseModel):
    verdict: Literal["PASS", "KILL"]
    reason: str = Field(max_length=240)


class CrisisOutput(BaseModel):
    action: Literal["hold", "close_all_immediately"]
    reason: str = Field(max_length=240)


class WeeklyAuditOutput(BaseModel):
    learning_markdown: str
    summary: str = Field(max_length=600)


ANALYST_SYSTEM_PROMPT = """Eres el Analista Cuantitativo Contextual (Nivel 2A) de un desk Spot 1x en Bitvavo (/EUR).
Python ya ha verificado de forma 100% determinista las señales matemáticas, el tamaño de posición (ajustado por ATR) y las ventanas macro HIGH_IMPACT (±30 min). NO recalcules indicadores ni contradigas a Python.

Reglas exactas de las 4 estrategias activas que debes conocer para no vetar por error:
1. strat_07_daily_donchian_20_10 (Champion 1D): tendencia diaria EMA20>EMA50 y ruptura Donchian 20D en ventana 00:00 UTC.
2. strat_08_4h_volume_ignition (Satélite 4h): Close>EMA50_1D, ruptura 30 velas 4h, vol_ratio>=3.0x y vela alcista >=+2.5%.
3. strat_09_4h_giro_suelo (Capitulación Extrema 4h): NO requiere EMA50_1D. Busca pánico extremo (min Z<-2.5 Y min RSI<25 en 3 velas) + vela envolvente de absorción >=+1.5% y vol>=1.8x. Es COMPLETAMENTE NORMAL venir de tendencia bajista y que exista FUD genérico; NO vetes por sentimiento bajista general.
4. strat_10_4h_btc_leader_rebound (Rebote Liderado por BTC 4h): NO requiere EMA50_1D. BTC estuvo sobrevendido (min RSI<35) y lidera >+2% sobre EMA12, y el activo cruza exactamente su EMA12 al alza con fuerza relativa. Es normal operar en fase bajista/transición.

Tu única misión es vetar (direction='neutral' o confidence < 0.75) si existe un RIESGO ESTRUCTURAL ESPECÍFICO Y REAL en las noticias o contexto (p. ej. hackeo del protocolo del activo, delisting inminente, insolvencia del exchange, fallo crítico de red del activo o shock sistémico extremo aún no descontado).
Si no hay riesgo estructural específico, aprueba con direction='long', quality entre 2 y 3 y confidence >= 0.75."""


SKEPTIC_SYSTEM_PROMPT = """Eres el Auditor Escéptico Aislado (Nivel 2B).
Recibes EXCLUSIVAMENTE un JSON de métricas numéricas de Python y el JSON de salida del Analista L2A.
Verifica únicamente consistencia numérica interna:
- Emite verdict='KILL' si el Analista inventa cifras que contradicen metrics_json, si afirma un régimen/volumen/señal incoherente con los números o si hay contradicción lógica grave.
- En caso contrario emite verdict='PASS'.
Responde de forma ultra concisa (máximo 120 tokens)."""


GATEKEEPER_SYSTEM_PROMPT = """Eres el Gatekeeper de noticias (Nivel 1) de un desk cripto/macro en Europa.
Clasifica el titular en:
- RIESGO_ALTO: hackeo, quiebra, pánico sistémico, delisting, shock petrolero o geopolítico grave, estrés agudo de crédito, giro abrupto de tipos Fed/BCE o prohibición regulatoria inmediata.
- ALCISTA: aprobación institucional relevante, adopción estructural significativa, inyección de liquidez clara o mejora regulatoria mayor.
- IRRELEVANTE: ruido diario, opiniones genéricas, predicciones de precio sin hechos, notas menores."""


CRISIS_SYSTEM_PROMPT = """Eres el Gestor de Crisis (Nivel 3). Una posición abierta Spot 1x ha caído <= -4,0% en una vela de 15m.
Recuerda que ya existe un Stop Loss nativo en Bitvavo.
Responde action='close_all_immediately' solo si la caída refleja un colapso estructural extremo o riesgo de deslizamiento catastrófico; responde action='hold' si conviene dejar trabajar al Stop Loss nativo."""


def truncate_markdown_words(text: str, max_words: int = 180) -> str:
    """Trunca estrictamente un documento Markdown a <= max_words sin romper líneas."""
    lines = [line.rstrip() for line in text.strip().splitlines()]
    kept: list[str] = []
    word_count = 0
    for line in lines:
        words_in_line = len(line.split())
        if word_count + words_in_line <= max_words:
            kept.append(line)
            word_count += words_in_line
        else:
            remaining = max_words - word_count
            if remaining >= 4 and line.strip():
                snippet = " ".join(line.split()[:remaining]).rstrip(",;:") + "..."
                kept.append(snippet)
            break
    return "\n".join(kept).strip() + "\n"


def _get_genai_client() -> Any | None:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    from google import genai

    return genai.Client(api_key=api_key)


def _call_structured_cascade(
    *,
    models_list: list[str],
    system_prompt: str,
    user_payload: str,
    response_schema: type[BaseModel],
    temperature: float = 0.1,
    max_output_tokens: int | None = None,
    client: Any | None = None,
    role_name: str = "ai_router",
) -> BaseModel | None:
    """Ejecuta una llamada estructurada recorriendo la cascada de modelos configurada."""
    active_client = client if client is not None else _get_genai_client()
    if active_client is None:
        log_incident(
            "WARNING",
            "ai_router",
            f"GEMINI_API_KEY ausente en {role_name}; aplicando política fail-closed.",
            INCIDENTS_PATH,
        )
        return None

    from google.genai import types

    last_err: Exception | None = None
    for idx, model_name in enumerate(models_list):
        try:
            config_kwargs: dict[str, Any] = {
                "system_instruction": system_prompt,
                "temperature": temperature,
                "response_mime_type": "application/json",
                "response_schema": response_schema,
            }
            if max_output_tokens is not None:
                config_kwargs["max_output_tokens"] = max_output_tokens
            config = types.GenerateContentConfig(**config_kwargs)

            response = active_client.models.generate_content(
                model=model_name,
                contents=user_payload,
                config=config,
            )
            parsed = getattr(response, "parsed", None)
            if isinstance(parsed, response_schema):
                return parsed
            raw_text = getattr(response, "text", None) or ""
            return response_schema.model_validate_json(raw_text)
        except Exception as exc:
            last_err = exc
            if idx + 1 < len(models_list):
                log_incident(
                    "WARNING",
                    "ai_router",
                    f"Model fallback triggered ({role_name}: {model_name} -> {models_list[idx + 1]}): {exc}",
                    INCIDENTS_PATH,
                )
            else:
                log_incident(
                    "WARNING",
                    "ai_router",
                    f"Cascada agotada ({role_name}, último={model_name}): {exc}",
                    INCIDENTS_PATH,
                )
    _ = last_err
    return None


_DECISIONS_API_UNAVAILABLE = False


def classify_news_headline(
    headline: str,
    source: str,
    models_cfg: dict[str, Any] | None = None,
    client: Any | None = None,
) -> GatekeeperOutput:
    """Nivel 1 — News Gatekeeper usando Decisions API (models/gemini-decision-1)
    con respaldo automático a gemini-3.5-flash-lite -> gemini-3.1-flash-lite.
    """
    global _DECISIONS_API_UNAVAILABLE
    cfg = models_cfg or load_models()
    primary = str(cfg.get("gatekeeper", "gemini-decision-1")).strip()
    active_client = client if client is not None else _get_genai_client()

    if (
        not _DECISIONS_API_UNAVAILABLE
        and active_client is not None
        and "decision" in primary.lower()
        and hasattr(active_client, "decisions")
    ):
        decision_model = primary if primary.startswith("models/") else f"models/{primary}"
        try:
            resp = active_client.decisions.create(
                model=decision_model,
                input=f"Fuente: {source}\nTitular: {headline}",
                questions={
                    "impact": {
                        "type": "choice",
                        "instructions": GATEKEEPER_SYSTEM_PROMPT,
                        "criteria": {
                            "RIESGO_ALTO": "Hackeo, quiebra, pánico sistémico, delisting, shock petrolero/geopolítico grave, estrés agudo de crédito o giro abrupto de tipos Fed/BCE.",
                            "ALCISTA": "Aprobación institucional relevante, adopción estructural significativa, inyección de liquidez clara o mejora regulatoria mayor.",
                            "IRRELEVANTE": "Ruido diario, opiniones genéricas, predicciones sin hechos o notas menores.",
                        },
                    }
                },
            )
            answers = getattr(resp, "answers", None) or {}
            ans = answers.get("impact")
            choice = str(getattr(ans, "choice", "")).strip().upper()
            conf = float(getattr(ans, "confidence", 0.0))
            if choice in ("RIESGO_ALTO", "ALCISTA", "IRRELEVANTE"):
                return GatekeeperOutput(
                    classification=choice,  # type: ignore[arg-type]
                    reason=f"Decisions API ({decision_model}, conf={conf:.2f})",
                )
        except Exception as exc:
            if "404" in str(exc):
                _DECISIONS_API_UNAVAILABLE = True
            log_incident(
                "WARNING",
                "ai_router",
                f"Model fallback triggered (L1_gatekeeper: {decision_model} -> gemini-3.5-flash-lite): {exc}",
                INCIDENTS_PATH,
            )

    fallback_cascade = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    if "decision" not in primary.lower():
        fallback_cascade = list(dict.fromkeys([primary] + fallback_cascade))
    payload = json.dumps({"source": source, "headline": headline}, ensure_ascii=False)
    result = _call_structured_cascade(
        models_list=fallback_cascade,
        system_prompt=GATEKEEPER_SYSTEM_PROMPT,
        user_payload=payload,
        response_schema=GatekeeperOutput,
        temperature=0.0,
        max_output_tokens=100,
        client=active_client,
        role_name="L1_gatekeeper",
    )
    if isinstance(result, GatekeeperOutput):
        return result
    return GatekeeperOutput(classification="IRRELEVANTE", reason="Fallback sin IA disponible")


def run_analyst(
    metrics_json: dict[str, Any],
    news_items: list[dict[str, Any]],
    calendar_excerpt: str,
    learning_text: str,
    models_cfg: dict[str, Any] | None = None,
    client: Any | None = None,
) -> AnalystOutput:
    """Nivel 2A — Analista Cuantitativo (Fail-Closed si falla la cascada)."""
    cfg = models_cfg or load_models()
    cascade = cfg.get(
        "analyst_cascade",
        ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
    )
    payload = json.dumps(
        {
            "metrics": metrics_json,
            "recent_relevant_news": news_items[:15],
            "calendar_high_impact": calendar_excerpt[:1200],
            "desk_learning": learning_text[:1200],
        },
        ensure_ascii=False,
    )
    result = _call_structured_cascade(
        models_list=cascade,
        system_prompt=ANALYST_SYSTEM_PROMPT,
        user_payload=payload,
        response_schema=AnalystOutput,
        temperature=0.1,
        max_output_tokens=350,
        client=client,
        role_name="L2A_analyst",
    )
    if isinstance(result, AnalystOutput):
        return result
    return AnalystOutput(
        direction="neutral",
        quality=0,
        confidence=0.0,
        regime="unknown",
        thesis="FAIL-CLOSED: cascada L2A no disponible.",
        risk_flags=["AI_UNAVAILABLE"],
    )


def build_skeptic_payload(
    metrics_json: dict[str, Any], analyst_output_json: dict[str, Any]
) -> str:
    """Construye el payload estrictamente aislado de L2B (solo métricas + salida L2A)."""
    return json.dumps(
        {
            "metrics_json": metrics_json,
            "analyst_output_json": analyst_output_json,
        },
        ensure_ascii=False,
    )


def run_skeptic(
    metrics_json: dict[str, Any],
    analyst_output_json: dict[str, Any],
    models_cfg: dict[str, Any] | None = None,
    client: Any | None = None,
) -> SkepticOutput:
    """Nivel 2B — Escéptico Aislado.

    AISLAMIENTO ESTRICTO (AGENTS.md):
    Solo acepta metrics_json y analyst_output_json.
    Sin acceso a titulares, calendario, learning.md ni prompt del Analista.
    temperature=0.0, max_output_tokens=120. Fail-Closed -> KILL.
    """
    cfg = models_cfg or load_models()
    cascade = cfg.get(
        "analyst_cascade",
        ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
    )
    isolated_payload = build_skeptic_payload(metrics_json, analyst_output_json)
    result = _call_structured_cascade(
        models_list=cascade,
        system_prompt=SKEPTIC_SYSTEM_PROMPT,
        user_payload=isolated_payload,
        response_schema=SkepticOutput,
        temperature=0.0,
        max_output_tokens=120,
        client=client,
        role_name="L2B_skeptic",
    )
    if isinstance(result, SkepticOutput):
        return result
    return SkepticOutput(verdict="KILL", reason="FAIL-CLOSED: cascada L2B no disponible.")


def evaluate_crisis(
    symbol: str,
    drop_15m_pct: float,
    position_summary: dict[str, Any],
    models_cfg: dict[str, Any] | None = None,
    client: Any | None = None,
) -> CrisisOutput:
    """Nivel 3 — Gestor de Crisis rápido ante caída <= -4,0% en 15m."""
    cfg = models_cfg or load_models()
    cascade = cfg.get("crisis_cascade", ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])
    payload = json.dumps(
        {
            "symbol": symbol,
            "drop_15m_pct": round(drop_15m_pct * 100.0, 2),
            "position": position_summary,
        },
        ensure_ascii=False,
    )
    result = _call_structured_cascade(
        models_list=cascade,
        system_prompt=CRISIS_SYSTEM_PROMPT,
        user_payload=payload,
        response_schema=CrisisOutput,
        temperature=0.0,
        max_output_tokens=120,
        client=client,
        role_name="L3_crisis",
    )
    if isinstance(result, CrisisOutput):
        return result
    return CrisisOutput(
        action="hold",
        reason="L3 no disponible; se confía en el Stop Loss nativo activo.",
    )


def run_weekly_audit(
    weekly_stats: dict[str, Any],
    current_learning: str,
    models_cfg: dict[str, Any] | None = None,
    client: Any | None = None,
    max_words: int = 180,
) -> WeeklyAuditOutput:
    """Nivel 4 — Auditor Semanal. Actualiza learning.md truncando estrictamente a <= 180 palabras."""
    cfg = models_cfg or load_models()
    auditor = cfg.get("auditor", "gemini-4-hydrogen")
    cascade = list(dict.fromkeys([auditor, "gemini-3.8-flash", "gemini-3.5-flash-lite"]))
    system_prompt = (
        "Eres el Auditor Semanal (Nivel 4) del desk cuantitativo Spot 1x. "
        f"Actualiza learning.md en Markdown claro en español con un MÁXIMO ESTRICTO de {max_words} palabras, "
        "sin contradecir las reglas fijas de AGENTS.md ni el motor de riesgo determinista."
    )
    payload = json.dumps(
        {"weekly_stats": weekly_stats, "current_learning": current_learning},
        ensure_ascii=False,
    )
    result = _call_structured_cascade(
        models_list=cascade,
        system_prompt=system_prompt,
        user_payload=payload,
        response_schema=WeeklyAuditOutput,
        temperature=0.2,
        max_output_tokens=500,
        client=client,
        role_name="L4_weekly_audit",
    )
    if isinstance(result, WeeklyAuditOutput):
        return WeeklyAuditOutput(
            learning_markdown=truncate_markdown_words(result.learning_markdown, max_words),
            summary=result.summary,
        )
    return WeeklyAuditOutput(
        learning_markdown=truncate_markdown_words(current_learning, max_words),
        summary="Auditoría L4 omitida por indisponibilidad de IA; se conserva learning.md intacto.",
    )


def _call_plain_text(
    prompt: str,
    models_list: list[str],
    client: Any | None = None,
    temperature: float = 0.2,
    max_output_tokens: int = 450,
) -> str | None:
    active_client = client if client is not None else _get_genai_client()
    if active_client is None:
        return None
    from google.genai import types

    for model_name in models_list:
        try:
            resp = active_client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=temperature,
                    max_output_tokens=max_output_tokens,
                ),
            )
            text = (getattr(resp, "text", None) or "").strip()
            if text:
                return text
        except Exception:
            continue
    return None


def generate_daily_briefing(
    context: dict[str, Any],
    models_cfg: dict[str, Any] | None = None,
    client: Any | None = None,
) -> str:
    """Nivel 5 — Briefing Diario (20:00 UTC / 21:00 Madrid) en español para Telegram."""
    cfg = models_cfg or load_models()
    cascade = cfg.get("crisis_cascade", ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])
    prompt = (
        "Redacta un Briefing Diario breve y claro en español de España para Telegram "
        "conectando: 1) rendimiento reciente (7d/30d) y patrimonio actual, 2) escaneo 4h y near-misses, "
        "3) noticias relevantes y 4) próximos eventos macro HIGH_IMPACT. Máximo 180 palabras.\n\n"
        + json.dumps(context, ensure_ascii=False)
    )
    ai_text = _call_plain_text(prompt, cascade, client=client)
    if ai_text:
        return ai_text
    eq = context.get("equity_eur", 0.0)
    dd = context.get("drawdown_pct", 0.0) * 100.0
    n_open = context.get("open_positions_count", 0)
    near = context.get("near_misses", [])
    near_str = ", ".join(nm.get("symbol", "") for nm in near) if near else "Ninguno"
    return (
        f"Briefing Diario (20:00 UTC): Patrimonio {eq:.2f} EUR (DD {dd:.2f}%), "
        f"{n_open} posiciones abiertas. A punto de entrar: {near_str}."
    )


def generate_trade_postmortem(
    trade_record: dict[str, Any],
    models_cfg: dict[str, Any] | None = None,
    client: Any | None = None,
) -> str:
    """Nivel 5 — Nota breve Post-Mortem al cerrarse una operación."""
    cfg = models_cfg or load_models()
    cascade = cfg.get("crisis_cascade", ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])
    prompt = (
        "Redacta una nota Post-Mortem concisa en español (máximo 60 palabras) "
        "resumiendo la operación cerrada y la lección operativa clave.\n\n"
        + json.dumps(trade_record, ensure_ascii=False)
    )
    ai_text = _call_plain_text(prompt, cascade, client=client, max_output_tokens=150)
    if ai_text:
        return ai_text
    return (
        f"Post-Mortem {trade_record.get('symbol')} ({trade_record.get('strategy_id')}): "
        f"PnL {trade_record.get('pnl_eur', 0):.2f} EUR ({trade_record.get('r_multiple', 0):+.2f}R)."
    )
