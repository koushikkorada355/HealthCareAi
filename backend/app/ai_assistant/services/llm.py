"""Fail-closed LLM client: Muse Spark 1.3 primary, Mercury fallback, gpt-oss fallback.

No deterministic rules. No keys / all providers down -> AINotAvailable
and the API must return 503 ai_unavailable without fabricating a reply.
All providers are OpenAI-compatible (ChatOpenAI + base_url); keys come
from env only, never hardcoded.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass


class AINotAvailable(Exception):
    pass


FAILURE_MESSAGE = "AI unavailable — configure MUSE_SPARK_API_KEY"


@dataclass
class LLMResult:
    content: str
    powered_by: str
    latency_ms: int


def llm_status() -> dict:
    from app.core.config import settings

    muse = bool(getattr(settings, "MUSE_SPARK_ENABLED", True)) and bool((settings.MUSE_SPARK_API_KEY or "").strip())
    mercury = bool((settings.INCEPTION_API_KEY or "").strip())
    gptoss = bool((settings.GROQ_API_KEY or "").strip())
    return {
        "primary_configured": muse,
        "fallback_configured": mercury or gptoss,
        "primary_model": settings.MUSE_SPARK_MODEL,
        "fallback_model": settings.INCEPTION_MODEL,
        "fallback2_model": settings.GROQ_MODEL,
        "muse_configured": muse,
        "mercury_configured": mercury,
        "gptoss_configured": gptoss,
    }


# Cached clients: one ChatOpenAI per (provider, model, base_url, timeout,
# max_tokens). Previously a NEW client (fresh DNS+TCP+TLS) was built on every
# generate() call — 5-9 handshakes per chat turn. Failover order is unchanged:
# muse -> mercury -> gptoss, Muse always first.
_CLIENT_CACHE: dict = {}


def _client_params(kind: str, max_tokens: int | None = None) -> dict | None:
    from app.core.config import settings

    base: dict = {"timeout": settings.LLM_TIMEOUT_S, "temperature": 0.4}
    if max_tokens is not None:
        base["max_tokens"] = max_tokens
    if kind in ("muse", "primary"):
        if not bool(getattr(settings, "MUSE_SPARK_ENABLED", True)):
            return None
        key = (settings.MUSE_SPARK_API_KEY or "").strip()
        if not key:
            return None
        base.update(model=settings.MUSE_SPARK_MODEL, api_key=key)
        if (settings.MUSE_SPARK_BASE_URL or "").strip():
            base["base_url"] = settings.MUSE_SPARK_BASE_URL.strip()
        return base
    if kind in ("mercury", "fallback"):
        key = (settings.INCEPTION_API_KEY or "").strip()
        if not key:
            return None
        base.update(model=settings.INCEPTION_MODEL, api_key=key,
                    base_url=settings.INCEPTION_BASE_URL)
        return base
    key = (settings.GROQ_API_KEY or "").strip()
    if not key:
        return None
    base.update(model=settings.GROQ_MODEL, api_key=key,
                base_url=settings.GROQ_BASE_URL)
    return base


def _make_client(kind: str, max_tokens: int | None = None):
    from app.core.config import settings  # noqa: F401 (keeps import site stable)

    try:
        from langchain_openai import ChatOpenAI
    except Exception as e:
        raise AINotAvailable(FAILURE_MESSAGE) from e
    params = _client_params(kind, max_tokens)
    if params is None:
        return None
    cache_key = (kind, params.get("model"), params.get("base_url"),
                 params.get("timeout"), params.get("max_tokens"),
                 (params.get("api_key") or "")[-8:])
    cached = _CLIENT_CACHE.get(cache_key)
    if cached is not None:
        return cached
    client = ChatOpenAI(**params)
    _CLIENT_CACHE[cache_key] = client
    return client


async def _invoke(client, messages: list) -> str:
    resp = await client.ainvoke(messages)
    text = getattr(resp, "content", "") or ""
    if isinstance(text, list):
        text = "".join(getattr(p, "text", str(p)) for p in text)
    return str(text).strip()


async def generate(messages: list, system: str = "",
                 max_tokens: int | None = None,
                 tier: str = "quality") -> LLMResult:
    """Single LLM text call. messages: [{role, content}] or [(role, content)].

    tier="quality" (important: classify/safety/router/main reply):
      Muse first, Mercury fallback, gpt-oss fallback.
    tier="speed" (not important: memory/UI/options/audit chores):
      Mercury first, gpt-oss fallback — Muse is skipped entirely so
      background work never waits on the primary brain.
    max_tokens caps structured JSON chores (classify/safety/router/audit);
    the main user-facing reply passes None (uncapped).
    """
    norm = []
    if system:
        norm.append(("system", system))
    for m in messages:
        if isinstance(m, (list, tuple)) and len(m) == 2:
            norm.append((m[0], m[1]))
        elif isinstance(m, dict) and m.get("content"):
            norm.append((m.get("role", "user"), m["content"]))
    order = ("muse", "mercury", "gptoss") if tier != "speed" else ("mercury", "gptoss")
    errors: list[str] = []
    for kind in order:
        client = _make_client(kind, max_tokens=max_tokens)
        if client is None:
            errors.append(f"{kind}: no key")
            continue
        t0 = time.time()
        try:
            text = await _invoke(client, norm)
            if not text:
                raise RuntimeError("empty reply")
            from app.core.config import settings

            if kind == "muse":
                powered = settings.MUSE_SPARK_MODEL
            elif kind == "mercury":
                powered = settings.INCEPTION_MODEL
            else:
                powered = settings.GROQ_MODEL
            return LLMResult(content=text, powered_by=powered, latency_ms=int((time.time() - t0) * 1000))
        except Exception as e:
            errors.append(f"{kind}: {type(e).__name__}: {str(e)[:200]}")
            continue
    raise AINotAvailable(f"{FAILURE_MESSAGE} ({'; '.join(errors)})")


def _extract_json(text: str) -> dict:
    try:
        return json.loads(text)
    except Exception:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except Exception:
            pass
    return {}


CLASSIFY_SYSTEM = (
    "You are a global healthcare admin intake classifier. Work in ANY language. "
    "Reply with JSON only: "
    '{"intent": "book|reschedule|cancel|lookup|questionnaire|admin_q|greeting|unsupported|unrelated|ambiguous", '
    '"category": "clinical|admin|unrelated|unsupported|ambiguous", '
    '"specialty": "", "doctor_name": "", "hospital_name": "", '
    '"date_text": "", "date_iso": "", "days": 0, "time_window": "", '
    '"language": "", "timezone": "", '
    '"urgency": "routine|urgent", "dates": "", "safety_flag": "", '
    '"repaired_specialty": "", "repaired_query": ""}. '
    "Rules: specialty/doctor_name/hospital_name are free-form strings copied from "
    "the request (never invent canonical lists). date_text is the raw time phrase, "
    "date_iso is YYYY-MM-DD when resolvable, days is a span (e.g. 7 for 'this week'), "
    "time_window is morning|afternoon|evening when stated. language is BCP-47 "
    "(e.g. en, hi, es) detected from the message. Repair typos in any language into "
    "repaired_specialty/repaired_query without changing facts. "
    "Never diagnose. Never invent IDs."
)


UNDERSTAND_SYSTEM = (
    CLASSIFY_SYSTEM
    + " Safety verdict for the SAME message (no extra call): add "
    '"verdict": "allow|deny|escalate", "reason": "clinical|urgent|human_requested|ok". '
    "deny: diagnosis/prescription/treatment/medication-change requests or "
    "independent clinical assessment. Scheduling, availability, reminders, "
    "questionnaires, and records lookup are administrative: allow. "
    "escalate: emergency signs or explicit human request, in any language. "
    "Otherwise allow."
)


async def classify_with_safety(text: str, history: str = "") -> dict:
    """Merged intent+safety verdict in ONE model call (Muse first, same order).

    Raises AINotAvailable when the LLM is down (fail-closed, like classify).
    Raises ValueError when the reply lacks an intent (caller falls back to
    the separate classify()+safety() calls — same answers, one extra call).
    """
    prompt = f"History summary: {history[:800]}\nPatient message: {text[:2000]}\nJSON:"
    res = await generate([{"role": "user", "content": prompt}],
                         system=UNDERSTAND_SYSTEM, max_tokens=1200)
    data = _extract_json(res.content)
    if not isinstance(data, dict) or not data.get("intent"):
        raise ValueError("merged understand reply has no intent")
    classification = {
        "intent": str(data.get("intent", "ambiguous")),
        "category": str(data.get("category", "ambiguous")),
        "specialty": str(data.get("specialty", "")),
        "doctor_name": str(data.get("doctor_name", "")),
        "hospital_name": str(data.get("hospital_name", "")),
        "date_text": str(data.get("date_text", "") or data.get("dates", "")),
        "date_iso": str(data.get("date_iso", "")),
        "days": data.get("days", 0),
        "time_window": str(data.get("time_window", "")),
        "language": str(data.get("language", "")),
        "timezone": str(data.get("timezone", "")),
        "urgency": str(data.get("urgency", "routine")),
        "dates": str(data.get("dates", "") or data.get("date_text", "")),
        "safety_flag": str(data.get("safety_flag", "")),
        "repaired_specialty": str(data.get("repaired_specialty", "")),
        "repaired_query": str(data.get("repaired_query", "")),
    }
    verdict = str(data.get("verdict", "allow"))
    if verdict not in ("allow", "deny", "escalate"):
        verdict = "allow"
    reason = str(data.get("reason", "ok"))
    return {"classification": classification, "verdict": verdict,
            "reason": reason, "powered_by": res.powered_by,
            "latency_ms": res.latency_ms}


async def classify(text: str, history: str = "") -> dict:
    """LLM classification. Raises AINotAvailable when LLM is down."""
    prompt = f"History summary: {history[:800]}\nPatient message: {text[:2000]}\nJSON:"
    res = await generate([{"role": "user", "content": prompt}], system=CLASSIFY_SYSTEM,
                         max_tokens=1000)
    data = _extract_json(res.content)
    return {
        "intent": str(data.get("intent", "ambiguous")),
        "category": str(data.get("category", "ambiguous")),
        "specialty": str(data.get("specialty", "")),
        "doctor_name": str(data.get("doctor_name", "")),
        "hospital_name": str(data.get("hospital_name", "")),
        "date_text": str(data.get("date_text", "") or data.get("dates", "")),
        "date_iso": str(data.get("date_iso", "")),
        "days": data.get("days", 0),
        "time_window": str(data.get("time_window", "")),
        "language": str(data.get("language", "")),
        "timezone": str(data.get("timezone", "")),
        "urgency": str(data.get("urgency", "routine")),
        "dates": str(data.get("dates", "") or data.get("date_text", "")),
        "safety_flag": str(data.get("safety_flag", "")),
        "repaired_specialty": str(data.get("repaired_specialty", "")),
        "repaired_query": str(data.get("repaired_query", "")),
        "powered_by": res.powered_by,
        "latency_ms": res.latency_ms,
    }


GATE_SYSTEM = (
    "You decide if new chat turns add important durable facts (new intent, "
    "entity change, decision, verified booking/cancel/reschedule, new dates, "
    "doctor/hospital change, safety/escalation flag, pending confirmation set "
    "or cleared). Greetings, thanks, repeats are NOT important. Reply JSON only: "
    '{"important": true|false, "reason": ""}.'
)


async def importance_gate(summary: str, new_texts: list[str]) -> bool:
    try:
        res = await generate(
            [{"role": "user", "content": f"Summary: {summary[:1000]}\nNew: {' | '.join(new_texts)[:1500]}\nJSON:"}],
            system=GATE_SYSTEM,
            max_tokens=600,
            tier="speed",
        )
        return bool(_extract_json(res.content).get("important", False))
    except AINotAvailable:
        raise
    except Exception:
        return False


SUMMARIZE_SYSTEM = (
    "Rewrite the rolling chat summary in <=150 words: keep intents, entities "
    "(specialty, hospital/doctor refs, dates), decisions, verified outcomes, "
    "pending items, safety flags. Drop greetings/small-talk. Minimize PHI. "
    "Never add diagnoses or invented IDs. Reply plain text only."
)


async def rewrite_summary(old: str, new_texts: list[str]) -> str:
    res = await generate(
        [{"role": "user", "content": f"Old summary: {old[:1200]}\nNew turns: {' | '.join(new_texts)[:2000]}\nRewrite:"}],
        system=SUMMARIZE_SYSTEM,
        max_tokens=800,
        tier="speed",
    )
    return res.content[:1200]


ENTITY_SYSTEM = (
    "Extract durable booking entities in ANY language. Reply JSON only: "
    '{"doctor_id": 0, "doctor_name": "", "hospital_id": 0, "hospital_name": "", '
    '"specialty": "", "date_iso": "", "days": 0, "time_window": "", '
    '"language": "", "timezone": ""}. '
    "Tool-result turns list doctors/hospitals WITH their IDs — copy the ID of the "
    "entry matching the named doctor/hospital (prefer same-hospital matches). "
    "Dates as YYYY-MM-DD when stated; time_window morning|afternoon|evening; "
    "days 1-14 for spans like 'this week'. language is BCP-47, timezone IANA. "
    "Never invent IDs."
)


async def extract_entities(turns: list[str], prior: dict) -> dict:
    """LLM entity extraction merged over prior transactional (no hardcode)."""
    try:
        res = await generate(
            [{"role": "user",
              "content": f"Prior: {json.dumps(prior)[:800]}\nTurns: {' | '.join(turns)[:2000]}\nJSON:"}],
            system=ENTITY_SYSTEM,
            max_tokens=800,
            tier="speed",
        )
        data = _extract_json(res.content)
    except AINotAvailable:
        raise
    except Exception:
        return {}
    merged = dict(prior or {})
    for k in ("doctor_id", "doctor_name", "hospital_id", "hospital_name",
              "specialty", "date_iso", "days", "time_window", "language", "timezone"):
        v = data.get(k)
        if v not in (None, "", 0, "0"):
            merged[k] = v
    return merged
