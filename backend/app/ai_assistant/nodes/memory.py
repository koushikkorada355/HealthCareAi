"""memory node: LLM importance gate; rewrite summary only when important.

Stays on the critical path (reply waits for it). The summary rewrite and
entity extraction are independent — run concurrently, persist together.
"""
from __future__ import annotations

import asyncio
import json


async def run(state: dict) -> dict:
    rt = state.get("_runtime", {}) or {}
    db = rt.get("db")
    from app.ai_assistant.services import llm as llm_mod
    from app.models import AIContext, AIMessage

    try:
        msgs = state.get("messages", []) or []
        if (not state.get("conversation_summary") and len(msgs) <= 2
                and state.get("intent") == "greeting"):
            # First-turn greeting: nothing durable to accumulate yet (the
            # gate prompt itself rates greetings NOT important), and the
            # next important turn re-reads this window for entities.
            # Deterministic skip — memory stays on-path, one call saved.
            return {"trace": [*state.get("trace", []), "memory:skip"]}
        important = await llm_mod.importance_gate(
            state.get("conversation_summary", ""),
            [m.get("content", "") for m in msgs[-3:]])
    except Exception:
        raise
    trace = [*state.get("trace", []), f"memory:{'important' if important else 'skip'}"]
    if not important:
        return {"trace": trace}
    rows = (db.query(AIMessage).filter(
        AIMessage.conversation_id == state.get("conversation_id"))
        .order_by(AIMessage.id.desc()).limit(3).all())
    ctx = db.query(AIContext).filter(
        AIContext.conversation_id == state.get("conversation_id")).first()
    prior_tx: dict = {}
    if ctx:
        try:
            prior_tx = json.loads(ctx.transactional or "{}")
        except Exception:
            prior_tx = {}
    if not isinstance(prior_tx, dict):
        prior_tx = {}
    turn_texts = [r.content for r in reversed(rows)]
    # Independent: summary rewrite + entity extraction run concurrently.
    # AINotAvailable from the summary propagates (fail-closed, as before);
    # extract_entities degrades to {} on its own errors internally.
    new_summary, merged = await asyncio.gather(
        llm_mod.rewrite_summary(state.get("conversation_summary", ""), turn_texts),
        llm_mod.extract_entities(turn_texts, prior_tx),
    )
    new_summary = (new_summary or "")[:1200]
    if ctx:
        try:
            cur = json.loads(ctx.conversational or "{}")
        except Exception:
            cur = {}
        cur["summary"] = new_summary
        ctx.conversational = json.dumps(cur)
        if isinstance(merged, dict) and merged != prior_tx:
            ctx.transactional = json.dumps(merged)
        db.commit()
    out = {"conversation_summary": new_summary, "trace": trace}
    # Global: every turn can carry entities (any intent, any language).
    if isinstance(merged, dict):
        out["context_refs"] = {**(state.get("context_refs") or {}),
                               "transactional": merged}
    return out
