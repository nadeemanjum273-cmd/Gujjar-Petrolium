"""
Official Meta WhatsApp Cloud API Service for Gujjar Petrolium Kot Gujjran.
Implements reminder dispatch, approved templates, inbound message parsing,
webhook signature verification, delivery tracking, and safe dry-run simulation.
Official Meta Graph API Documentation Reference:
- Cloud API Messages: https://developers.facebook.com/docs/whatsapp/cloud-api/reference/messages
- Webhooks: https://developers.facebook.com/docs/whatsapp/cloud-api/webhooks
"""

import hmac
import hashlib
import json
import logging
import time
import uuid
from datetime import datetime
from typing import Dict, Any, Optional, List, Tuple
from decimal import Decimal

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from app.core.config import settings
from app.core.constants import MessagingMode, ReminderStatus, ReminderType, ReceiptStatus, AuditAction
from app.services.sheets import sheets_service, parse_sheet_amount
from app.services.customer_service import customer_service
from app.services.ledger_service import ledger_service
from app.services.assistant_service import assistant_service

logger = logging.getLogger(__name__)


class ReplyOnlyPolicyError(RuntimeError):
    """Raised when an outbound broadcast or non-reply message is blocked by reply-only safety."""


def normalize_meta_phone(phone: str) -> str:
    """
    Format phone number to standard Meta WhatsApp format (digits only with country code, no '+').
    e.g. '+923001234567' -> '923001234567'
    e.g. '03001234567' -> '923001234567'
    """
    digits = "".join(filter(str.isdigit, phone))
    if digits.startswith("0") and len(digits) == 11:
        digits = "92" + digits[1:]
    elif digits.startswith("0092"):
        digits = "92" + digits[4:]
    return digits


class WhatsAppService:
    """
    Production-ready Meta WhatsApp Cloud API Service.
    Guarantees strict isolation in DRY_RUN mode and bounded retries in LIVE mode.
    """

    def __init__(self):
        self._processed_events: set = set()
        self._max_event_cache_size = 5000

        # Configure resilient HTTP session for live mode
        self._session = requests.Session()
        retries = Retry(
            total=2,
            backoff_factor=0.5,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=["POST"],
            raise_on_status=False,
        )
        self._session.mount("https://", HTTPAdapter(max_retries=retries))

    @property
    def api_url(self) -> str:
        return f"https://graph.facebook.com/{settings.WHATSAPP_API_VERSION}/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"

    @property
    def is_dry_run(self) -> bool:
        return settings.MESSAGING_MODE == MessagingMode.DRY_RUN

    @property
    def is_reply_only(self) -> bool:
        return settings.WHATSAPP_REPLY_ONLY

    # =========================================================================
    # Webhook Verification & Security
    # =========================================================================

    def verify_webhook_token(self, mode: Optional[str], token: Optional[str], challenge: Optional[str]) -> Optional[str]:
        """
        Validates Meta's GET Webhook Challenge according to official docs.
        Returns the challenge string if valid, None if invalid.
        """
        expected_token = settings.WHATSAPP_WEBHOOK_VERIFY_TOKEN or ""
        if (
            mode == "subscribe"
            and token
            and expected_token
            and hmac.compare_digest(token, expected_token)
            and challenge is not None
        ):
            logger.info("Meta Webhook verification succeeded")
            return challenge
        logger.warning("Meta Webhook verification failed: invalid token or mode")
        return None

    def verify_webhook_signature(self, payload_bytes: bytes, signature_header: Optional[str]) -> bool:
        """
        Verifies HMAC-SHA256 signature from Meta (X-Hub-Signature-256).
        Protects against spoofed incoming webhook requests.
        """
        if not signature_header or not signature_header.startswith("sha256="):
            return False

        app_secret = settings.META_APP_SECRET or ""
        if not app_secret:
            logger.error("META_APP_SECRET is not configured; rejecting webhook POST")
            return False

        expected_sig = signature_header.split("sha256=", 1)[1].strip().lower()
        computed_sig = hmac.new(
            app_secret.encode("utf-8"),
            payload_bytes,
            hashlib.sha256,
        ).hexdigest().lower()

        return hmac.compare_digest(expected_sig, computed_sig)

    def is_event_duplicate(self, event_id: str) -> bool:
        """
        Check if webhook event (message_id or status_id) has already been processed.
        Maintains an in-memory sliding cache.
        """
        if not event_id:
            return False
        if event_id in self._processed_events:
            return True

        if len(self._processed_events) >= self._max_event_cache_size:
            # Clear half to prevent unbounded memory growth
            self._processed_events = set(list(self._processed_events)[len(self._processed_events) // 2:])

        self._processed_events.add(event_id)
        return False

    def download_media(self, media_id: str) -> Tuple[Optional[bytes], Optional[str]]:
        """
        Download inbound WhatsApp media (image/PDF) from Meta Graph API.
        Returns (media_bytes, mime_type). Returns (None, None) in DRY_RUN mode or on failure.
        """
        if not media_id or self.is_dry_run:
            return None, None

        token = (settings.WHATSAPP_ACCESS_TOKEN or "").strip()
        if not token or token.startswith("placeholder_"):
            return None, None

        headers = {"Authorization": f"Bearer {token}"}
        meta_url = f"https://graph.facebook.com/{settings.WHATSAPP_API_VERSION}/{media_id}"

        try:
            info_resp = self._session.get(meta_url, headers=headers, timeout=10.0)
            if info_resp.status_code >= 400:
                logger.warning("Meta media metadata lookup failed (%d) for %s", info_resp.status_code, media_id)
                return None, None

            info_data = info_resp.json()
            download_url = info_data.get("url")
            mime_type = info_data.get("mime_type")
            if not download_url:
                return None, None

            file_resp = self._session.get(download_url, headers=headers, timeout=15.0)
            if file_resp.status_code >= 400:
                logger.warning("Meta media download failed (%d) for %s", file_resp.status_code, media_id)
                return None, None

            return file_resp.content, mime_type
        except requests.exceptions.RequestException as exc:
            logger.warning("Network error downloading Meta media %s: %s", media_id, exc)
            return None, None

    # =========================================================================
    # Outbound Message Sending
    # =========================================================================

    def _dispatch_graph_message(
        self,
        payload: Dict[str, Any],
        formatted_phone: str,
        dry_run_label: str,
    ) -> Dict[str, Any]:
        """Dispatch a prepared payload to Meta Graph API (or simulate in DRY_RUN mode)."""
        if self.is_dry_run:
            simulated_wamid = f"wamid.HBgL{uuid.uuid4().hex[:16]}simulated"
            logger.info("DRY_RUN: Simulated %s to %s (wamid: %s)", dry_run_label, formatted_phone, simulated_wamid)
            return {
                "messaging_product": "whatsapp",
                "contacts": [{"input": formatted_phone, "wa_id": formatted_phone}],
                "messages": [{"id": simulated_wamid}],
                "dry_run": True,
                "simulated": True,
            }

        headers = {
            "Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}",
            "Content-Type": "application/json",
        }

        try:
            resp = self._session.post(self.api_url, json=payload, headers=headers, timeout=10.0)
            data = resp.json()

            if resp.status_code >= 400:
                err_msg = data.get("error", {}).get("message", f"Meta API HTTP {resp.status_code}")
                logger.error("Meta API Error (%d): %s", resp.status_code, err_msg)
                raise RuntimeError(f"Meta API Error: {err_msg}")

            data["dry_run"] = False
            return data
        except requests.exceptions.RequestException as exc:
            logger.error("Network error while connecting to Meta WhatsApp API: %s", exc)
            raise RuntimeError(f"Failed to communicate with Meta Cloud API: {str(exc)}")

    def send_template_message(
        self,
        to_phone: str,
        template_name: str,
        template_lang: str,
        body_parameters: List[str],
    ) -> Dict[str, Any]:
        """
        Sends an approved Meta WhatsApp Message Template.
        Blocked in LIVE mode when WHATSAPP_REPLY_ONLY=True to prevent business-initiated broadcasts.
        In DRY_RUN mode, generates a simulated delivery response without making network calls.
        """
        if self.is_reply_only and not self.is_dry_run:
            logger.warning(
                "Blocked outbound template '%s' to %s because WHATSAPP_REPLY_ONLY=True",
                template_name,
                to_phone,
            )
            raise ReplyOnlyPolicyError(
                "Reply-only safety rule is active: business-initiated templates and outbound broadcasts are disabled."
            )

        formatted_phone = normalize_meta_phone(to_phone)
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": formatted_phone,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": template_lang},
                "components": [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": str(p)} for p in body_parameters],
                    }
                ],
            },
        }
        return self._dispatch_graph_message(payload, formatted_phone, f"template '{template_name}'")

    def send_whatsapp_message(
        self,
        to_phone: str,
        message_text: str,
        *,
        inbound_message_id: Optional[str] = None,
        is_admin_manual: bool = False,
    ) -> Dict[str, Any]:
        """
        Sends a free-form WhatsApp text message via Meta Cloud API.
        Requires either an `inbound_message_id` (AI auto-reply) or `is_admin_manual=True` (Manager Takeover).
        """
        if self.is_reply_only and not inbound_message_id and not is_admin_manual:
            raise ReplyOnlyPolicyError(
                "Reply-only safety rule is active: replies may only be sent in direct response to an incoming user message."
            )

        formatted_phone = normalize_meta_phone(to_phone)
        if not formatted_phone:
            raise ValueError("Cannot send WhatsApp reply without a valid recipient phone number.")

        payload: Dict[str, Any] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": formatted_phone,
            "type": "text",
            "text": {
                "preview_url": False,
                "body": message_text,
            },
        }
        label = "manual admin reply" if is_admin_manual else "session reply"
        return self._dispatch_graph_message(payload, formatted_phone, label)

    def send_session_reply(
        self,
        to_phone: str,
        message_text: str,
        inbound_message_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Sends a free-form customer service reply strictly in direct response to an incoming user message.
        """
        return self.send_whatsapp_message(
            to_phone=to_phone,
            message_text=message_text,
            inbound_message_id=inbound_message_id,
            is_admin_manual=False,
        )

    # =========================================================================
    # Reminder Workflow Engine
    # =========================================================================

    def generate_reminder_preview(self, customer_id: str, override_cooldown: bool = False) -> Dict[str, Any]:
        """
        Generates full reminder preview including financial validation, WhatsApp consent check,
        and duplicate-send cooldown enforcement.
        """
        customer = customer_service.get_customer(customer_id)
        if not customer:
            raise ValueError(f"Customer '{customer_id}' does not exist.")

        ledger = ledger_service.get_customer_ledger(customer_id)
        current_balance = ledger.outstanding_balance
        days_overdue = ledger.days_overdue
        oldest_unpaid_date = str(ledger.oldest_unpaid_date) if ledger.oldest_unpaid_date else None

        can_send = True
        rejection_reasons = []

        # Consent check
        if not customer.whatsapp_consent:
            can_send = False
            rejection_reasons.append("گاہک نے واٹس ایپ پر اطلاعات موصول کرنے کی رضامندی (Consent) نہیں دی ہے۔")

        # Balance check
        if current_balance <= Decimal("0"):
            can_send = False
            rejection_reasons.append("کسٹمر کے ذمے کوئی بقایا رقم نہیں ہے۔")

        # Cooldown check
        reminder_rows = sheets_service.read_records("ReminderLog")
        cust_reminders = [r for r in reminder_rows if str(r.get("customer_id")).strip() == customer_id]

        duplicate_warning = False
        last_reminder_at = None
        cooldown_days = settings.WHATSAPP_COOLDOWN_DAYS

        if cust_reminders:
            # Check latest reminder date
            latest_rem = cust_reminders[-1]
            sent_str = latest_rem.get("sent_at") or latest_rem.get("queued_at")
            if sent_str:
                try:
                    import dateutil.parser
                    last_reminder_at = dateutil.parser.parse(sent_str)
                    days_since = (datetime.utcnow() - last_reminder_at.replace(tzinfo=None)).days
                    if days_since < cooldown_days:
                        duplicate_warning = True
                        if not override_cooldown:
                            can_send = False
                            rejection_reasons.append(
                                f"گزشتہ ریمائنڈر {days_since} دن قبل بھیجا جا چکا ہے۔ کول ڈاؤن کی مدت {cooldown_days} دن ہے۔"
                            )
                except Exception:
                    pass

        # Format Urdu and English messages
        cust_name_display = customer.name_ur or customer.name
        bal_str = f"PKR {current_balance:,.2f}"

        rendered_message_ur = (
            f"محترم جناب {cust_name_display} صاحب،\n"
            f"گجر پیٹرولیم کوٹ گجراں کے کھاتے کے مطابق آپ کا واجب الادا بقایا {bal_str} ہے "
            f"جو کہ پچھلے {days_overdue} دنوں سے زیرِ التواء ہے۔\n"
            f"برائے مہربانی اپنا کھاتہ جلد از جلد کلیئر فرمائیں۔\n"
            f"شکریہ۔\n"
            f"{settings.MANAGER_NAME} (مجاز منیجر) — {settings.BUSINESS_NAME_UR}"
        )

        rendered_message_en = (
            f"Dear {customer.name}, your outstanding balance at Gujjar Petrolium Kot Gujjran is {bal_str} "
            f"({days_overdue} days overdue). Kindly arrange payment at your earliest convenience. Thank you."
        )

        template_params = [
            cust_name_display,
            bal_str,
            str(days_overdue),
            settings.MANAGER_NAME,
        ]

        return {
            "customer_id": customer.id,
            "customer_name": customer.name,
            "customer_name_ur": customer.name_ur,
            "phone": customer.phone,
            "current_balance": current_balance,
            "days_overdue": days_overdue,
            "due_date": oldest_unpaid_date,
            "whatsapp_consent": customer.whatsapp_consent,
            "template_name": settings.WHATSAPP_REMINDER_TEMPLATE_NAME,
            "template_lang": settings.WHATSAPP_REMINDER_TEMPLATE_LANG,
            "template_components": template_params,
            "rendered_message_ur": rendered_message_ur,
            "rendered_message_en": rendered_message_en,
            "duplicate_warning": duplicate_warning,
            "last_reminder_at": last_reminder_at,
            "cooldown_days": cooldown_days,
            "can_send": can_send,
            "rejection_reasons": rejection_reasons,
        }

    def send_approved_reminder(
        self,
        customer_id: str,
        reminder_type: ReminderType = ReminderType.GENTLE,
        override_cooldown: bool = False,
        notes: Optional[str] = None,
        actor_name: str = "Muhammad Asad",
    ) -> Dict[str, Any]:
        """
        Dispatches an approved reminder after verifying consent and logging to ReminderLog and AuditLog.
        """
        preview = self.generate_reminder_preview(customer_id, override_cooldown=override_cooldown)

        if not preview["can_send"]:
            reasons = "؛ ".join(preview["rejection_reasons"])
            raise ValueError(f"نہیں بھیجا جا سکتا: {reasons}")

        # Send via WhatsApp Service
        resp = self.send_template_message(
            to_phone=preview["phone"],
            template_name=preview["template_name"],
            template_lang=preview["template_lang"],
            body_parameters=preview["template_components"],
        )

        wamid = resp.get("messages", [{}])[0].get("id", "")
        now = datetime.utcnow()

        # Generate REM ID
        existing_rows = sheets_service.read_records("ReminderLog")
        existing_nums = [
            int(r["id"].split("-")[1])
            for r in existing_rows
            if r.get("id", "").startswith("REM-") and r.get("id", "").split("-")[1].isdigit()
        ]
        next_num = max(existing_nums, default=0) + 1
        rem_id = f"REM-{next_num:03d}"

        # Write to ReminderLog
        sheet_record = {
            "id": rem_id,
            "customer_id": customer_id,
            "phone": preview["phone"],
            "reminder_type": reminder_type.value,
            "amount_due": str(preview["current_balance"]),
            "message_text_ur": preview["rendered_message_ur"],
            "status": ReminderStatus.SENT.value,
            "wamid": wamid,
            "sent_at": now.isoformat(),
            "dry_run": "TRUE" if self.is_dry_run else "FALSE",
        }
        sheets_service.append_record("ReminderLog", sheet_record)

        # Log in AuditLog
        try:
            audit_record = {
                "id": f"AUD-{uuid.uuid4().hex[:8].upper()}",
                "timestamp": now.isoformat(),
                "actor_name": actor_name,
                "actor_role": "MANAGER",
                "action": AuditAction.CREATE.value,
                "entity_type": "REMINDER",
                "entity_id": rem_id,
                "details": f"Sent WhatsApp reminder to {customer_id} ({preview['phone']}) - WAMID: {wamid}",
                "details_ur": f"گاہک {customer_id} کو واٹس ایپ وصولی یاددہانی ارسال کی گئی ({'ٹیسٹ موڈ' if self.is_dry_run else 'براہ راست'})",
            }
            sheets_service.append_record("AuditLog", audit_record)
        except Exception as e:
            logger.warning("Failed to append audit record: %s", e)

        return {
            "reminder_id": rem_id,
            "customer_id": customer_id,
            "phone": preview["phone"],
            "amount_due": preview["current_balance"],
            "wamid": wamid,
            "status": ReminderStatus.SENT,
            "dry_run": self.is_dry_run,
            "sent_at": now,
        }

    # =========================================================================
    # Webhook Processing (Statuses & Inbound Messages)
    # =========================================================================

    def process_delivery_status(self, status_payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Updates delivery status of a previously sent message in ReminderLog.
        Meta statuses: 'sent', 'delivered', 'read', 'failed'.
        """
        wamid = status_payload.get("id")
        if not wamid:
            return None

        # Check deduplication
        event_key = f"status_{wamid}_{status_payload.get('status')}"
        if self.is_event_duplicate(event_key):
            logger.info("Ignoring duplicate status update: %s", event_key)
            return None

        status_str = status_payload.get("status", "").upper()
        meta_status_map = {
            "SENT": ReminderStatus.SENT,
            "DELIVERED": ReminderStatus.DELIVERED,
            "READ": ReminderStatus.READ,
            "FAILED": ReminderStatus.FAILED,
        }
        mapped_status = meta_status_map.get(status_str)
        if not mapped_status:
            return None

        error_message = None
        if mapped_status == ReminderStatus.FAILED:
            errors = status_payload.get("errors", [])
            if errors:
                error_message = errors[0].get("message") or errors[0].get("title")

        # Find row in ReminderLog
        rows = sheets_service.read_records("ReminderLog")
        for idx, row in enumerate(rows):
            if row.get("wamid") == wamid:
                sheets_service.update_cell_by_id("ReminderLog", row["id"], "status", mapped_status.value)
                if mapped_status == ReminderStatus.FAILED and error_message:
                    try:
                        sheets_service.update_cell_by_id("ReminderLog", row["id"], "error_message", error_message)
                    except Exception:
                        pass
                logger.info("Updated ReminderLog %s to status %s", row["id"], mapped_status.value)
                return {"reminder_id": row["id"], "wamid": wamid, "status": mapped_status.value}

        return None

    def process_inbound_message(
        self,
        message_payload: Dict[str, Any],
        business_phone_number: Optional[str] = None,
        profile_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Processes an inbound WhatsApp message via Gujjar-Petroleum assistant logic,
        logs both incoming customer message and AI Bot reply to `Chat_Logs`,
        and sends a reply strictly in direct response to the incoming user message.
        """
        if not isinstance(message_payload, dict):
            return {"action": "IGNORED_INVALID_PAYLOAD"}

        msg_id = str(message_payload.get("id", "")).strip()
        sender_phone = str(message_payload.get("from", "")).strip()
        if not msg_id or not sender_phone:
            logger.warning("Ignoring malformed inbound message missing id or from")
            return {"action": "IGNORED_INVALID_PAYLOAD"}

        # Never reply to echoed messages from our own business WhatsApp number
        normalized_sender = normalize_meta_phone(sender_phone)
        if business_phone_number and normalize_meta_phone(business_phone_number) == normalized_sender:
            logger.info("Ignoring echoed message from business phone %s", sender_phone)
            return {"action": "IGNORED_SELF_MESSAGE"}

        if self.is_event_duplicate(f"msg_{msg_id}"):
            logger.info("Ignoring duplicate inbound message: %s", msg_id)
            return {"status": "duplicate_ignored", "action": "DUPLICATE_IGNORED"}

        # Look up customer by normalized phone
        matched_customer = None
        if normalized_sender:
            for cust in customer_service.list_customers():
                cust_phone_norm = normalize_meta_phone(cust.phone)
                if cust_phone_norm and cust_phone_norm == normalized_sender:
                    matched_customer = cust
                    break

        msg_type = str(message_payload.get("type", "")).strip().lower()
        if msg_type == "text":
            inbound_text = ((message_payload.get("text") or {}).get("body") or "").strip()
            inbound_media_info = f"wamid:{msg_id}"
        elif msg_type in ("image", "document"):
            media_obj = message_payload.get(msg_type) or {}
            caption = (media_obj.get("caption") or "").strip()
            inbound_text = f"[{msg_type.upper()}] {caption}".strip()
            inbound_media_info = f"media:{media_obj.get('id', '')}"
        else:
            inbound_text = f"[{msg_type or 'UNKNOWN'}]"
            inbound_media_info = f"wamid:{msg_id}"

        from app.services.assistant_service import extract_customer_name

        extracted_name = extract_customer_name(inbound_text) if msg_type == "text" else None
        customer_display_name = (
            (matched_customer.name if matched_customer else None)
            or (profile_name.strip() if profile_name else None)
            or extracted_name
            or normalized_sender
        )

        # Log incoming customer message to Chat_Logs BEFORE processing
        try:
            sheets_service.log_whatsapp_message(
                phone=normalized_sender,
                customer_name=customer_display_name,
                direction="INBOUND",
                sender_type="Customer",
                message_text=inbound_text,
                media_info=inbound_media_info,
            )
        except Exception as exc:
            logger.error("Failed to log inbound WhatsApp message to Chat_Logs: %s", exc, exc_info=True)

        result = assistant_service.handle_inbound_message(
            message_payload=message_payload,
            sender_phone=sender_phone,
            matched_customer=matched_customer,
            media_downloader=self.download_media,
        )

        reply_text = result.get("reply_text")
        if reply_text:
            delivery = self.send_session_reply(
                to_phone=sender_phone,
                message_text=reply_text,
                inbound_message_id=msg_id,
            )
            out_wamid = delivery.get("messages", [{}])[0].get("id")
            result["reply_sent"] = True
            result["wamid"] = out_wamid

            # Log AI Bot outgoing reply right after sending
            try:
                sheets_service.log_whatsapp_message(
                    phone=normalized_sender,
                    customer_name=customer_display_name,
                    direction="OUTBOUND",
                    sender_type="AI_Bot",
                    message_text=reply_text,
                    media_info=f"wamid:{out_wamid}" if out_wamid else "",
                )
            except Exception as exc:
                logger.error("Failed to log AI Bot reply to Chat_Logs: %s", exc, exc_info=True)
        else:
            result["reply_sent"] = False

        return result


whatsapp_service = WhatsAppService()
