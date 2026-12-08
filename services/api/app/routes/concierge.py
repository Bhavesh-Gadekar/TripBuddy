from typing import List, Optional, Any
import uuid
import datetime
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from tripbuddy_core.db import get_db
from tripbuddy_core.models import User, ConciergeSession
from tripbuddy_core.config import settings
from app.dependencies import get_current_user
from app.concierge import run_concierge_loop

router = APIRouter(prefix="/concierge", tags=["concierge"])


class ChatTurn(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    prompt: str
    session_id: Optional[str] = None
    history: List[ChatTurn] = []


class ChatStep(BaseModel):
    tool: str
    arguments: dict
    result: Any


class ChatResponse(BaseModel):
    reply: str
    session_id: str
    steps: List[ChatStep]


class ConciergeConfigResponse(BaseModel):
    provider: str
    model: str
    base_url: str
    temperature: float
    max_steps: int


@router.get("/config", response_model=ConciergeConfigResponse)
def get_concierge_config(
    current_user: User = Depends(get_current_user),
):
    """Return model settings for automated test tools. Never returns the API key."""
    return ConciergeConfigResponse(
        provider=settings.LLM_PROVIDER,
        model=settings.LLM_MODEL,
        base_url=settings.LLM_BASE_URL,
        temperature=settings.LLM_TEMPERATURE,
        max_steps=settings.CONCIERGE_MAX_STEPS,
    )


@router.post("/chat", response_model=ChatResponse)
async def chat_with_concierge(
    req: ChatRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Authenticated chat endpoint for AI Concierge.

    Writes concierge_sessions row BEFORE calling model tools via MCP client.
    """
    if not req.prompt or not req.prompt.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Prompt cannot be empty",
        )

    if req.session_id is not None:
        try:
            val = uuid.UUID(req.session_id)
            session_id = str(val)
        except (ValueError, AttributeError):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid session_id: must be a valid UUID",
            )

        existing = db.query(ConciergeSession).filter(ConciergeSession.session_id == session_id).first()
        if existing:
            if existing.user_id != current_user.id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Forbidden: session belongs to another user",
                )
            # Follow-up turn by the same user: append prompt after a blank line
            existing.user_prompt = f"{existing.user_prompt}\n\n{req.prompt}"
            existing.status = "in_progress"
            db.commit()
        else:
            # Supplied and unused: create session row before model runs
            session_row = ConciergeSession(
                session_id=session_id,
                user_id=current_user.id,
                user_prompt=req.prompt,
                created_at=datetime.datetime.utcnow(),
                status="in_progress",
            )
            db.add(session_row)
            db.commit()
    else:
        # Not supplied: TripBuddy generates a UUID
        session_id = str(uuid.uuid4())
        session_row = ConciergeSession(
            session_id=session_id,
            user_id=current_user.id,
            user_prompt=req.prompt,
            created_at=datetime.datetime.utcnow(),
            status="in_progress",
        )
        db.add(session_row)
        db.commit()

    try:
        reply, steps = await run_concierge_loop(
            prompt=req.prompt,
            session_id=session_id,
            user_id=current_user.id,
            history=[{"role": turn.role, "content": turn.content} for turn in req.history],
        )

        # Update session with final reply
        session_to_update = db.query(ConciergeSession).filter(ConciergeSession.session_id == session_id).first()
        if session_to_update:
            session_to_update.final_reply = reply
            session_to_update.status = "completed"
            db.commit()

        return ChatResponse(
            reply=reply,
            session_id=session_id,
            steps=[
                ChatStep(
                    tool=s["tool"],
                    arguments=s["arguments"],
                    result=s["result"],
                )
                for s in steps
            ],
        )
    except Exception as e:
        session_to_update = db.query(ConciergeSession).filter(ConciergeSession.session_id == session_id).first()
        if session_to_update:
            session_to_update.status = "failed"
            db.commit()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Concierge execution error: {str(e)}",
        )
