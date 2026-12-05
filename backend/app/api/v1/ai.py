"""Patient AI chat + voice STT proxy: DB-persisted threads, fail-closed (503 when LLM down)."""
import json

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ...core.correlation import new_corr
from ...core.deps import get_current_user
from ...db.session import get_db
from ... import models

router = APIRouter(tags=["ai"])


class ChatIn(BaseModel):
    conversation_id: int | None = None
    message: str
    channel: str = "web"


@router.post("/ai/chat")
async def chat(b: ChatIn, db: Session = Depends(get_db), u=Depends(get_current_user)):
    if not (b.message or "").strip():
        raise HTTPException(400, "message is required")
    if u.role not in ("patient", "doctor", "hospital_admin", "platform_admin"):
        raise HTTPException(403, "AI chat not enabled for this role")
    corr = new_corr()
    from ...ai_assistant.services.assistant import run_turn
    from ...ai_assistant.services.llm import AINotAvailable

    try:
        return await run_turn(db, user=u, conversation_id=b.conversation_id,
                              text=b.message.strip()[:4000],
                              channel=b.channel or "web", corr=corr)
    except AINotAvailable as e:
        import logging as _logging
        _logging.getLogger("careaccess").warning("ai unavailable corr=%s err=%s", corr, str(e)[:500])
        detail = str(e)
        if "no key" in detail.lower():
            raise HTTPException(503, f"AI not configured — add a model key in .env and restart backend ({corr})")
        raise HTTPException(503, f"AI temporarily unavailable — please retry ({corr})")
    except (ValueError, PermissionError) as e:
        import logging as _logging
        _logging.getLogger("careaccess").warning(
            "ai chat rejected corr=%s err=%s", corr, str(e)[:500])
        raise HTTPException(400 if isinstance(e, ValueError) else 403, str(e)[:500])
    except Exception:
        import logging as _logging
        try:
            db.rollback()
        except Exception:
            pass
        _logging.getLogger("careaccess").exception("ai chat failed corr=%s", corr)
        raise HTTPException(500, f"Chat failed — retry ({corr})")


@router.get("/ai/conversations")
def list_conversations(db: Session = Depends(get_db), u=Depends(get_current_user),
                       limit: int = 20):
    q = db.query(models.AIConversation)
    if u.role == "patient":
        q = q.filter(models.AIConversation.user_id == u.id)
    elif u.role in ("hospital_admin", "doctor") and u.hospital_id:
        q = q.filter(models.AIConversation.hospital_id == u.hospital_id)
    rows = q.order_by(models.AIConversation.updated_at.desc()).limit(max(1, min(limit, 50))).all()
    out = []
    for c in rows:
        last = (db.query(models.AIMessage).filter(models.AIMessage.conversation_id == c.id)
                .order_by(models.AIMessage.id.desc()).first())
        out.append({"id": c.id, "status": c.status, "channel": c.channel,
                    "correlation_id": c.correlation_id,
                    "updated_at": c.updated_at.isoformat() if c.updated_at else None,
                    "preview": (last.content[:120] if last else "")})
    return out


@router.get("/ai/conversations/{cid}/messages")
def get_messages(cid: int, db: Session = Depends(get_db), u=Depends(get_current_user),
                 limit: int = 50, before_id: int | None = None):
    c = db.query(models.AIConversation).filter(models.AIConversation.id == cid).first()
    if not c:
        raise HTTPException(404, "Conversation not found")
    if u.role == "patient" and c.user_id != u.id:
        raise HTTPException(403, "Not your conversation")
    if (u.role in ("hospital_admin", "doctor") and c.hospital_id and u.hospital_id
            and int(c.hospital_id) != int(u.hospital_id)):
        raise HTTPException(403, "Cross-tenant denied")
    q = db.query(models.AIMessage).filter(models.AIMessage.conversation_id == cid)
    if before_id:
        q = q.filter(models.AIMessage.id < int(before_id))
    rows = q.order_by(models.AIMessage.id.desc()).limit(max(1, min(limit, 100))).all()
    rows = list(reversed(rows))
    out = []
    for r in rows:
        data = {}
        try:
            data = json.loads(getattr(r, "data_json", "") or "") or {}
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        out.append({"id": r.id, "role": r.role, "content": r.content, "tool_name": r.tool_name,
                    "data": data,
                    "created_at": r.created_at.isoformat() if r.created_at else None})
    return out


@router.delete("/ai/conversations/{cid}")
def close_conversation(cid: int, db: Session = Depends(get_db), u=Depends(get_current_user)):
    c = db.query(models.AIConversation).filter(models.AIConversation.id == cid).first()
    if not c:
        raise HTTPException(404, "Conversation not found")
    if u.role == "patient" and c.user_id != u.id:
        raise HTTPException(403, "Not your conversation")
    c.status = "closed"
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Voice v1: browser orb → Groq-hosted whisper-large-v3-turbo (open weights).
# No local model, no telephone. Mercury stays the brain; this endpoint only
# transcribes audio → text. TTS stays client-side speechSynthesis (no model).
# Free tier: RPM 20 / RPD 2000 / ASH 7200s / ASD 28800s (Groq docs).
# ---------------------------------------------------------------------------
MAX_STT_BYTES = 10 * 1024 * 1024


@router.post("/ai/stt")
async def speech_to_text(audio: UploadFile = File(...), u=Depends(get_current_user)):
    if u.role not in ("patient", "doctor", "hospital_admin", "platform_admin"):
        raise HTTPException(403, "Voice not enabled for this role")
    from ...core.config import settings
    import logging as _logging

    corr = new_corr()
    log = _logging.getLogger("careaccess")
    key = (settings.GROQ_API_KEY or "").strip()
    if not key:
        raise HTTPException(503, f"STT unavailable — configure GROQ_API_KEY ({corr})")
    raw = await audio.read()
    if not raw:
        raise HTTPException(400, "Empty audio — tap orb and speak again")
    if len(raw) > MAX_STT_BYTES:
        raise HTTPException(400, "Audio too long — keep turns under ~60s")
    # Never log audio bytes or transcripts (privacy: PHI stays out of logs).
    log.info("stt request corr=%s bytes=%d ctype=%s", corr, len(raw), audio.content_type)
    base = (settings.GROQ_BASE_URL or "https://api.groq.com/openai/v1").rstrip("/")
    url = f"{base}/audio/transcriptions"
    filename = audio.filename or "turn.webm"
    ctype = audio.content_type or "audio/webm"
    try:
        import httpx

        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {key}"},
                files={"file": (filename, raw, ctype)},
                data={"model": settings.STT_MODEL or "whisper-large-v3-turbo",
                      "language": settings.STT_LANGUAGE or "en",
                      "response_format": "json"},
            )
    except Exception as e:
        log.warning("stt transport failed corr=%s err=%s", corr, type(e).__name__)
        raise HTTPException(503, f"STT transport failed — retry ({corr})")
    if resp.status_code == 429:
        raise HTTPException(429, f"STT rate limited (free tier 20/min, 2000/day) — wait and retry ({corr})")
    if resp.status_code >= 400:
        try:
            detail = (resp.text or "")[:300]
        except Exception:
            detail = ""
        # Server log keeps the provider snippet; client gets actionable hint, never the key.
        log.warning("stt provider error corr=%s status=%d body=%s", corr, resp.status_code, detail)
        if resp.status_code in (401, 403):
            raise HTTPException(503, f"STT key rejected (401/403) — check GROQ_API_KEY in .env, restart backend ({corr})")
        if resp.status_code == 400:
            raise HTTPException(503, f"STT rejected audio (400) — try a shorter turn ({corr})")
        raise HTTPException(503, f"STT provider error {resp.status_code} — retry ({corr})")
    try:
        text = (resp.json().get("text") or "").strip()
    except Exception:
        text = ""
    if not text:
        raise HTTPException(400, f"No speech detected — try again ({corr})")
    return {"text": text[:2000], "model": settings.STT_MODEL,
            "provider": settings.STT_PROVIDER, "correlation_id": corr}


@router.get("/ai/voice-config")
def voice_config(u=Depends(get_current_user)):
    from ...core.config import settings

    return {"stt_provider": settings.STT_PROVIDER, "stt_model": settings.STT_MODEL,
            "tts_provider": settings.TTS_PROVIDER,
            "stt_configured": bool((settings.GROQ_API_KEY or "").strip()),
            "brain_primary": settings.MUSE_SPARK_MODEL, "brain_fallback": settings.INCEPTION_MODEL,
            "brain_fallback2": settings.GROQ_MODEL}
