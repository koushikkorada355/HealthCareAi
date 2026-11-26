"""classification node: intent (+safety verdict) fail-closed.

Merges classify+safety into ONE model call (Muse first, same failover).
On a malformed merged reply it falls back to the separate classify() call
and the safety node performs its own verdict call — same answers, one
extra call. AINotAvailable always propagates (503, never fabricated).
"""
from __future__ import annotations


async def run(state: dict) -> dict:
    from app.ai_assistant.services import llm as llm_mod
    from app.ai_assistant.services.llm import AINotAvailable

    text = ""
    for m in reversed(state.get("messages", [])):
        if m.get("role") == "user":
            text = m.get("content", "")
            break
    prior_turns = " | ".join(
        f"{m.get('role')}: {(m.get('content') or '')[:300]}"
        for m in (state.get("messages", []) or [])[-5:-1])
    history = f"{state.get('conversation_summary', '')}\n{prior_turns}"[:2000]
    try:
        merged = await llm_mod.classify_with_safety(text, history)
    except AINotAvailable:
        raise
    except Exception:
        merged = None
    if merged is not None:
        cls = merged["classification"]
        safety = {"verdict": merged["verdict"],
                  "reason_category": merged["reason"]}
        trace = [*state.get("trace", []),
                 f"classify:{cls.get('intent')}/{cls.get('category')}"]
        return {"intent": cls.get("intent", "ambiguous"), "classification": cls,
                "powered_by": merged.get("powered_by", ""), "trace": trace,
                "safety": safety, "_safety_prefetched": True}
    data = await llm_mod.classify(text, history)
    trace = [*state.get("trace", []),
             f"classify:{data.get('intent')}/{data.get('category')}"]
    return {"intent": data.get("intent", "ambiguous"), "classification": data,
            "powered_by": data.get("powered_by", ""), "trace": trace}
