"""
Meta WhatsApp Cloud API Webhook Ingestion Endpoint for Gujjar Petrolium Kot Gujjran.
Handles GET verification (challenge handshake) and POST events (inbound messages).
Exposes `/webhook`, `/api/webhook`, and `/api/v1/webhook/whatsapp`.
"""

import json
import logging
from typing import Optional
from fastapi import APIRouter, Request, Query, Header, HTTPException, status
from fastapi.responses import PlainTextResponse
from app.core.config import settings
from app.core.constants import MessagingMode
from app.services.whatsapp_service import whatsapp_service

logger = logging.getLogger(__name__)

# Mounted under /api/v1 -> /api/v1/webhook/whatsapp
router = APIRouter(prefix="/webhook/whatsapp", tags=["WhatsApp Webhook"])

# Mounted at app root -> /webhook and /api/webhook
public_router = APIRouter(tags=["WhatsApp Webhook"])


def _handle_verify_webhook(
    hub_mode: Optional[str],
    hub_verify_token: Optional[str],
    hub_challenge: Optional[str],
) -> PlainTextResponse:
    challenge = whatsapp_service.verify_webhook_token(hub_mode, hub_verify_token, hub_challenge)
    if challenge is not None:
        return PlainTextResponse(content=str(challenge), status_code=status.HTTP_200_OK)

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Webhook verification failed: token or mode mismatch.",
    )


async def _handle_receive_webhook(
    request: Request,
    x_hub_signature_256: Optional[str],
) -> dict:
    payload_bytes = await request.body()

    # Validate HMAC-SHA256 signature using META_APP_SECRET (strictly required in LIVE mode and always enforced)
    if settings.MESSAGING_MODE == MessagingMode.LIVE or True:
        if not whatsapp_service.verify_webhook_signature(payload_bytes, x_hub_signature_256):
            logger.warning("Rejected webhook POST with missing or invalid X-Hub-Signature-256")
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Signature validation failed. Untrusted webhook source.",
            )

    try:
        body = json.loads(payload_bytes.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Malformed JSON payload: {str(exc)}",
        )

    if not isinstance(body, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook payload must be a JSON object.",
        )

    entries = body.get("entry") or []
    if not isinstance(entries, list):
        return {"status": "EVENT_RECEIVED", "processed_events": 0, "ignored_statuses": 0}

    processed_count = 0
    ignored_statuses = 0

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        changes = entry.get("changes") or []
        if not isinstance(changes, list):
            continue

        for change in changes:
            if not isinstance(change, dict):
                continue
            value = change.get("value") or {}
            if not isinstance(value, dict):
                continue

            # Ignore status updates / read receipts (sent, delivered, read, failed) to prevent infinite loops
            statuses = value.get("statuses") or []
            if isinstance(statuses, list) and statuses:
                ignored_statuses += len(statuses)
                logger.debug("Ignored %d WhatsApp status/receipt update(s)", len(statuses))

            # Process inbound customer messages in reply-only mode
            messages = value.get("messages") or []
            if not isinstance(messages, list):
                continue

            metadata = value.get("metadata") or {}
            business_phone = metadata.get("display_phone_number") if isinstance(metadata, dict) else None

            # Extract profile names from Meta contacts payload
            contact_names = {}
            for contact in (value.get("contacts") or []):
                if isinstance(contact, dict):
                    wa_id = str(contact.get("wa_id", "")).strip()
                    profile_name = ((contact.get("profile") or {}).get("name") or "").strip()
                    if wa_id and profile_name:
                        contact_names[wa_id] = profile_name

            for msg in messages:
                try:
                    sender = str(msg.get("from", "")).strip() if isinstance(msg, dict) else ""
                    whatsapp_service.process_inbound_message(
                        msg,
                        business_phone_number=business_phone,
                        profile_name=contact_names.get(sender),
                    )
                    processed_count += 1
                except Exception as exc:
                    logger.error("Error processing inbound WhatsApp message: %s", exc, exc_info=True)

    return {
        "status": "EVENT_RECEIVED",
        "processed_events": processed_count,
        "ignored_statuses": ignored_statuses,
    }


@router.get("", response_class=PlainTextResponse)
def verify_webhook(
    hub_mode: Optional[str] = Query(None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(None, alias="hub.challenge"),
):
    """Meta Webhook Verification endpoint (/api/v1/webhook/whatsapp)."""
    return _handle_verify_webhook(hub_mode, hub_verify_token, hub_challenge)


@router.post("")
async def receive_webhook(
    request: Request,
    x_hub_signature_256: Optional[str] = Header(None, alias="X-Hub-Signature-256"),
):
    """Meta Webhook Ingestion endpoint (/api/v1/webhook/whatsapp)."""
    return await _handle_receive_webhook(request, x_hub_signature_256)


@public_router.get("/webhook", response_class=PlainTextResponse)
@public_router.get("/api/webhook", response_class=PlainTextResponse)
def verify_public_webhook(
    hub_mode: Optional[str] = Query(None, alias="hub.mode"),
    hub_verify_token: Optional[str] = Query(None, alias="hub.verify_token"),
    hub_challenge: Optional[str] = Query(None, alias="hub.challenge"),
):
    """Meta Webhook Verification endpoint (/webhook and /api/webhook)."""
    return _handle_verify_webhook(hub_mode, hub_verify_token, hub_challenge)


@public_router.post("/webhook")
@public_router.post("/api/webhook")
async def receive_public_webhook(
    request: Request,
    x_hub_signature_256: Optional[str] = Header(None, alias="X-Hub-Signature-256"),
):
    """Meta Webhook Ingestion endpoint (/webhook and /api/webhook)."""
    return await _handle_receive_webhook(request, x_hub_signature_256)
