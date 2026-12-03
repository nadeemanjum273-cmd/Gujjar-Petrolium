"""
Multimodal AI Pump Assistant Endpoint (`POST /api/assistant/command`).
Supports both `multipart/form-data` (text + image + audio) and `application/json`,
and strictly enforces RBAC (ADMIN/MANAGER vs FUELER).
"""

import json
import logging
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.core.security import require_assistant_user
from app.schemas.common import APIResponse
from app.services.dashboard_assistant_service import dashboard_assistant_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/assistant", tags=["AI Assistant"])
public_router = APIRouter(prefix="/api/assistant", tags=["AI Assistant"])


async def _handle_assistant_command(
    request: Request,
    current_user: dict,
) -> APIResponse[Dict[str, Any]]:
    content_type = (request.headers.get("content-type") or "").lower()

    message = ""
    confirm = False
    pending_action: Optional[Dict[str, Any]] = None
    media_bytes: Optional[bytes] = None
    media_mime_type: Optional[str] = None
    audio_bytes: Optional[bytes] = None
    audio_mime_type: Optional[str] = None

    if "multipart/form-data" in content_type:
        form = await request.form()
        message = str(form.get("message") or "").strip()
        confirm_raw = str(form.get("confirm") or "false").strip().lower()
        confirm = confirm_raw in ("true", "1", "yes")

        pending_raw = form.get("pending_action")
        if pending_raw:
            try:
                pending_action = json.loads(str(pending_raw))
            except Exception:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid pending_action JSON payload.",
                )

        image_file = form.get("image")
        if image_file is not None and hasattr(image_file, "read"):
            media_bytes = await image_file.read()
            media_mime_type = getattr(image_file, "content_type", None) or "image/jpeg"
            if not media_bytes:
                media_bytes = None

        audio_file = form.get("audio")
        if audio_file is not None and hasattr(audio_file, "read"):
            audio_bytes = await audio_file.read()
            audio_mime_type = getattr(audio_file, "content_type", None) or "audio/webm"
            if not audio_bytes:
                audio_bytes = None
    else:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Request body must be a JSON object or multipart/form-data.",
            )
        message = str(body.get("message") or "").strip()
        confirm = bool(body.get("confirm", False))
        pending_action = body.get("pending_action") if isinstance(body.get("pending_action"), dict) else None

    try:
        result = dashboard_assistant_service.handle_command(
            current_user=current_user,
            message=message,
            confirm=confirm,
            pending_action=pending_action,
            media_bytes=media_bytes,
            media_mime_type=media_mime_type,
            audio_bytes=audio_bytes,
            audio_mime_type=audio_mime_type,
        )
        return APIResponse(
            message="Assistant command processed",
            message_ur="اسسٹنٹ کی کارروائی مکمل ہو گئی",
            data=result,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/command", response_model=APIResponse[Dict[str, Any]])
async def assistant_command_v1(
    request: Request,
    current_user: dict = Depends(require_assistant_user),
) -> APIResponse[Dict[str, Any]]:
    """Multimodal AI Pump Assistant endpoint (/api/v1/assistant/command)."""
    return await _handle_assistant_command(request, current_user)


@public_router.post("/command", response_model=APIResponse[Dict[str, Any]])
async def assistant_command_public(
    request: Request,
    current_user: dict = Depends(require_assistant_user),
) -> APIResponse[Dict[str, Any]]:
    """Multimodal AI Pump Assistant endpoint (/api/assistant/command)."""
    return await _handle_assistant_command(request, current_user)
