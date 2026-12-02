"""
Admin Live WhatsApp Chat Viewer & Manual Reply (Human Takeover) Endpoints.
Exposes:
- GET  /api/admin/whatsapp-chats   (and /api/v1/admin/whatsapp-chats)
- POST /api/admin/whatsapp-reply   (and /api/v1/admin/whatsapp-reply)
"""

import logging
from typing import Any, Dict, List
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator

from app.core.constants import AuditAction
from app.core.security import require_staff_or_manager
from app.schemas.common import APIResponse
from app.services.audit_service import audit_service
from app.services.customer_service import customer_service
from app.services.sheets import sheets_service
from app.services.whatsapp_service import normalize_meta_phone, whatsapp_service

logger = logging.getLogger(__name__)

# Mounted at /api/v1 -> /api/v1/admin/...
router = APIRouter(prefix="/admin", tags=["Admin WhatsApp Chats"])

# Mounted at app root -> /api/admin/...
public_router = APIRouter(prefix="/api/admin", tags=["Admin WhatsApp Chats"])


class AdminWhatsAppReplyRequest(BaseModel):
    phone: str = Field(..., min_length=7, max_length=25)
    message: str = Field(..., min_length=1, max_length=4096)

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: str) -> str:
        digits = normalize_meta_phone(v)
        if len(digits) < 10:
            raise ValueError("Please provide a valid WhatsApp phone number (e.g. 923XXXXXXXXX).")
        return digits

    @field_validator("message")
    @classmethod
    def validate_message(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Reply message cannot be empty.")
        return cleaned


def _get_whatsapp_chats_handler() -> APIResponse[List[Dict[str, Any]]]:
    try:
        conversations = sheets_service.fetch_whatsapp_conversations(bypass_cache=True)
    except Exception as exc:
        logger.error("Failed to fetch WhatsApp conversations from Chat_Logs: %s", exc, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to read Chat_Logs from Google Sheets: {exc}",
        )
    return APIResponse(
        message=f"Loaded {len(conversations)} WhatsApp conversation(s)",
        message_ur=f"{len(conversations)} واٹس ایپ گفتگو لوڈ ہو گئیں",
        data=conversations,
    )


def _send_whatsapp_reply_handler(
    payload: AdminWhatsAppReplyRequest,
    current_user: dict,
) -> APIResponse[Dict[str, Any]]:
    normalized_phone = payload.phone

    # Resolve customer name from Customers sheet or existing Chat_Logs
    customer_name = normalized_phone
    try:
        for cust in customer_service.list_customers():
            if normalize_meta_phone(cust.phone) == normalized_phone:
                customer_name = cust.name
                break
        if customer_name == normalized_phone:
            convs = sheets_service.fetch_whatsapp_conversations()
            matched_conv = next((c for c in convs if c.get("phone") == normalized_phone), None)
            if matched_conv and matched_conv.get("customer_name"):
                customer_name = matched_conv["customer_name"]
    except Exception:
        pass

    try:
        delivery = whatsapp_service.send_whatsapp_message(
            to_phone=normalized_phone,
            message_text=payload.message,
            is_admin_manual=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))

    wamid = delivery.get("messages", [{}])[0].get("id", "")
    logged_entry = sheets_service.log_whatsapp_message(
        phone=normalized_phone,
        customer_name=customer_name,
        direction="OUTBOUND",
        sender_type="Admin_Manual",
        message_text=payload.message,
        media_info=f"wamid:{wamid}" if wamid else "",
    )

    try:
        audit_service.log_event(
            action=AuditAction.CREATE,
            entity_type="WHATSAPP_MANUAL_REPLY",
            entity_id=wamid or normalized_phone,
            actor_name=current_user.get("name", "Muhammad Asad"),
            actor_role=str(current_user.get("role", "MANAGER")),
            details=f"Manager sent manual WhatsApp reply to {normalized_phone}",
            details_ur=f"منیجر نے {normalized_phone} کو دستی واٹس ایپ جواب ارسال کیا",
        )
    except Exception as exc:
        logger.warning("Failed to record audit log for manual WhatsApp reply: %s", exc)

    return APIResponse(
        message="Manual WhatsApp reply sent successfully",
        message_ur="دستی واٹس ایپ جواب کامیابی سے ارسال کر دیا گیا",
        data={
            "phone": normalized_phone,
            "customer_name": customer_name,
            "wamid": wamid,
            "dry_run": delivery.get("dry_run", False),
            "logged_message": logged_entry,
        },
    )


@router.get("/whatsapp-chats", response_model=APIResponse[List[Dict[str, Any]]])
def list_whatsapp_chats_v1(
    current_user: dict = Depends(require_staff_or_manager),
) -> APIResponse[List[Dict[str, Any]]]:
    """Return grouped WhatsApp conversations from Chat_Logs (/api/v1/admin/whatsapp-chats)."""
    return _get_whatsapp_chats_handler()


@router.post("/whatsapp-reply", response_model=APIResponse[Dict[str, Any]])
def send_whatsapp_reply_v1(
    payload: AdminWhatsAppReplyRequest,
    current_user: dict = Depends(require_staff_or_manager),
) -> APIResponse[Dict[str, Any]]:
    """Send a manual manager WhatsApp reply (/api/v1/admin/whatsapp-reply)."""
    return _send_whatsapp_reply_handler(payload, current_user)


@public_router.get("/whatsapp-chats", response_model=APIResponse[List[Dict[str, Any]]])
def list_whatsapp_chats_public(
    current_user: dict = Depends(require_staff_or_manager),
) -> APIResponse[List[Dict[str, Any]]]:
    """Return grouped WhatsApp conversations from Chat_Logs (/api/admin/whatsapp-chats)."""
    return _get_whatsapp_chats_handler()


@public_router.post("/whatsapp-reply", response_model=APIResponse[Dict[str, Any]])
def send_whatsapp_reply_public(
    payload: AdminWhatsAppReplyRequest,
    current_user: dict = Depends(require_staff_or_manager),
) -> APIResponse[Dict[str, Any]]:
    """Send a manual manager WhatsApp reply (/api/admin/whatsapp-reply)."""
    return _send_whatsapp_reply_handler(payload, current_user)
