import os
import sys
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from tripbuddy_core.config import settings
from tripbuddy_core.db import get_db
from tripbuddy_core.errors import InvalidDatesError
from tripbuddy_core.services import reset_since_service

# Ensure scripts/seed.py is importable both locally and inside Docker (/app/scripts)
_scripts_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "scripts"))
if os.path.isdir(_scripts_dir) and _scripts_dir not in sys.path:
    sys.path.insert(0, _scripts_dir)
if "/app/scripts" not in sys.path and os.path.isdir("/app/scripts"):
    sys.path.insert(0, "/app/scripts")

from seed import resolve_anchor_date, seed_database  # noqa: E402

router = APIRouter(prefix="/lab", tags=["lab"])


class ReseedRequest(BaseModel):
    anchor_date: Optional[str] = None


class ResetSinceRequest(BaseModel):
    timestamp: str


def verify_lab_token(request: Request) -> None:
    """Require LAB_TOKEN header when lab routes are mounted."""
    provided = request.headers.get("LAB_TOKEN") or request.headers.get("X-Lab-Token")
    if not provided:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing LAB_TOKEN header",
        )
    expected = settings.LAB_TOKEN or os.getenv("LAB_TOKEN", "")
    if not expected or provided != expected:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid LAB_TOKEN",
        )


@router.post("/reseed", dependencies=[Depends(verify_lab_token)])
def lab_reseed(body: Optional[ReseedRequest] = None):
    """Truncate and deterministically reseed the TripBuddy lab database."""
    anchor_arg = body.anchor_date if body else None
    anchor = resolve_anchor_date(anchor_arg)
    seed_database(anchor_date=anchor.isoformat())
    return {
        "status": "ok",
        "anchor_date": anchor.isoformat(),
    }


@router.post("/reset-since", dependencies=[Depends(verify_lab_token)])
def lab_reset_since(
    body: ResetSinceRequest,
    db: Session = Depends(get_db),
):
    """Delete rows created after timestamp in FK child-first order, preserving seed rows."""
    try:
        deleted = reset_since_service(db=db, timestamp_str=body.timestamp)
        return {
            "status": "ok",
            "timestamp": body.timestamp,
            "deleted": deleted,
        }
    except InvalidDatesError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(e),
        )
