"""
Comprehensive Unit & Integration Test Suite for Phase 4:
Official Meta WhatsApp Cloud API Integration.
Covers:
- Template payload construction and phone formatting
- Configuration and API version validation
- Webhook GET challenge verification
- Webhook POST HMAC-SHA256 signature verification
- Deduplication and idempotency
- Delivery-status tracking (sent, delivered, read, failed)
- Inbound commands (LEDGER, HELP, STOP, START)
- Unauthorized ledger query protection
- Dry-run mode isolation
- WhatsApp receipt media intake without automatic payment approval
"""

import hmac
import hashlib
import json
from decimal import Decimal
from datetime import datetime
from unittest.mock import MagicMock, patch
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.config import settings, Settings
from app.core.constants import MessagingMode, ReminderStatus, ReceiptStatus
from app.services.sheets import sheets_service
from app.services.customer_service import customer_service
from app.services.scheduler_service import scheduler_service
from app.services.whatsapp_service import whatsapp_service, normalize_meta_phone, ReplyOnlyPolicyError


@pytest.fixture
def client():
    return TestClient(app)


# 1. Phone number normalization
def test_phone_normalization():
    assert normalize_meta_phone("+923001234567") == "923001234567"
    assert normalize_meta_phone("03001234567") == "923001234567"
    assert normalize_meta_phone("923001234567") == "923001234567"
    assert normalize_meta_phone("00923001234567") == "923001234567"


# 2. Configuration & API version validation
def test_api_version_validation():
    # Valid versions
    s = Settings(WHATSAPP_API_VERSION="v20.0")
    assert s.WHATSAPP_API_VERSION == "v20.0"

    s2 = Settings(WHATSAPP_API_VERSION="v21.0")
    assert s2.WHATSAPP_API_VERSION == "v21.0"

    # Invalid version should raise ValueError
    with pytest.raises(ValueError, match="is invalid. Must follow 'vXX.X' format"):
        Settings(WHATSAPP_API_VERSION="invalid_version")


# 3. Dry-run mode outbound isolation
def test_dry_run_template_message():
    assert whatsapp_service.is_dry_run is True

    resp = whatsapp_service.send_template_message(
        to_phone="+923001234567",
        template_name="payment_reminder_v1",
        template_lang="ur",
        body_parameters=["چوہدری طارق", "PKR 70,000", "15", "محمد اسد"],
    )

    assert resp["dry_run"] is True
    assert resp["simulated"] is True
    assert "messages" in resp
    assert resp["messages"][0]["id"].startswith("wamid.")
    assert "simulated" in resp["messages"][0]["id"]


# 4. Webhook GET verification handshake
def test_webhook_get_verification_success(client):
    verify_token = settings.WHATSAPP_WEBHOOK_VERIFY_TOKEN
    challenge = "challenge_code_12345"

    resp = client.get(
        f"/api/v1/webhook/whatsapp?hub.mode=subscribe&hub.verify_token={verify_token}&hub.challenge={challenge}"
    )
    assert resp.status_code == 200
    assert resp.text == challenge


def test_webhook_get_verification_failure(client):
    resp = client.get(
        "/api/v1/webhook/whatsapp?hub.mode=subscribe&hub.verify_token=wrong_token&hub.challenge=12345"
    )
    assert resp.status_code == 403


# 5. Webhook POST HMAC-SHA256 signature verification
def test_webhook_post_signature_validation(client):
    body = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WHATSAPP_BUSINESS_ACCOUNT_ID",
                "changes": [
                    {
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"display_phone_number": "923001234567"},
                            "statuses": [
                                {
                                    "id": "wamid.TEST123456",
                                    "status": "delivered",
                                    "timestamp": "1729850000",
                                    "recipient_id": "923000000001",
                                }
                            ],
                        },
                        "field": "messages",
                    }
                ],
            }
        ],
    }
    payload_bytes = json.dumps(body).encode("utf-8")

    # Invalid signature
    resp = client.post(
        "/api/v1/webhook/whatsapp",
        content=payload_bytes,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=invalid_signature"},
    )
    assert resp.status_code == 403

    # Missing signature header
    resp = client.post(
        "/api/v1/webhook/whatsapp",
        content=payload_bytes,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 403

    # Valid signature
    computed_sig = hmac.new(
        settings.META_APP_SECRET.encode("utf-8"),
        payload_bytes,
        hashlib.sha256,
    ).hexdigest()

    resp = client.post(
        "/api/v1/webhook/whatsapp",
        content=payload_bytes,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": f"sha256={computed_sig}"},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "EVENT_RECEIVED"


# 6. Delivery-status processing (sent, delivered, read, failed)
def test_delivery_status_updates():
    # Insert a dummy record in ReminderLog
    rem_id = "REM-999"
    wamid = "wamid.HBgLTEST999"
    sheets_service.append_record(
        "ReminderLog",
        {
            "id": rem_id,
            "customer_id": "CUST-001",
            "phone": "+923000000001",
            "reminder_type": "GENTLE",
            "amount_due": "70000.00",
            "message_text_ur": "Test",
            "status": ReminderStatus.SENT.value,
            "wamid": wamid,
            "sent_at": datetime.utcnow().isoformat(),
            "dry_run": "TRUE",
        },
    )

    # Status update: DELIVERED
    delivered_update = {
        "id": wamid,
        "status": "delivered",
        "timestamp": "1729850000",
        "recipient_id": "923000000001",
    }
    res = whatsapp_service.process_delivery_status(delivered_update)
    assert res is not None
    assert res["status"] == "DELIVERED"

    # Status update: READ
    read_update = {
        "id": wamid,
        "status": "read",
        "timestamp": "1729850100",
        "recipient_id": "923000000001",
    }
    res = whatsapp_service.process_delivery_status(read_update)
    assert res is not None
    assert res["status"] == "READ"

    # Duplicate status update should be ignored (idempotency)
    dup_res = whatsapp_service.process_delivery_status(read_update)
    assert dup_res is None


# 7. Inbound message: LEDGER for registered customer
def test_inbound_ledger_command():
    # CUST-001 has phone +923000000001 in mock sheet
    msg = {
        "from": "923000000001",
        "id": "wamid.INBOUND001",
        "timestamp": "1729850200",
        "type": "text",
        "text": {"body": "LEDGER"},
    }
    res = whatsapp_service.process_inbound_message(msg)
    assert res["action"] == "LEDGER_SENT"
    assert res["customer_id"] == "CUST-001"


# 8. Inbound message: LEDGER from unregistered phone (Protection from unauthorized leakage)
def test_inbound_ledger_unregistered_phone():
    msg = {
        "from": "923999999999",
        "id": "wamid.INBOUND_UNAUTH",
        "timestamp": "1729850300",
        "type": "text",
        "text": {"body": "LEDGER"},
    }
    res = whatsapp_service.process_inbound_message(msg)
    assert res["action"] == "UNAUTHORIZED_LEDGER_REQUEST"


# 9. Inbound message: STOP (Opt-out) and START (Opt-in)
def test_inbound_stop_and_start_consent():
    # Send STOP
    stop_msg = {
        "from": "923000000001",
        "id": "wamid.INBOUND_STOP",
        "timestamp": "1729850400",
        "type": "text",
        "text": {"body": "STOP"},
    }
    res = whatsapp_service.process_inbound_message(stop_msg)
    assert res["action"] == "OPT_OUT"

    # Customer consent in sheet should now be False
    cust = customer_service.get_customer("CUST-001")
    assert cust.whatsapp_consent is False

    # Send START
    start_msg = {
        "from": "923000000001",
        "id": "wamid.INBOUND_START",
        "timestamp": "1729850500",
        "type": "text",
        "text": {"body": "START"},
    }
    res = whatsapp_service.process_inbound_message(start_msg)
    assert res["action"] == "OPT_IN"

    cust = customer_service.get_customer("CUST-001")
    assert cust.whatsapp_consent is True


# 10. Inbound receipt media intake (Never automatically marks payment or reduces balance)
def test_inbound_receipt_media_intake():
    ledger_before = sheets_service.read_records("Transactions")
    approved_txns_before = len(ledger_before)

    media_msg = {
        "from": "923000000001",
        "id": "wamid.INBOUND_MEDIA_RECEIPT",
        "timestamp": "1729850600",
        "type": "image",
        "image": {
            "id": "media_987654321",
            "mime_type": "image/jpeg",
            "caption": "Meezan Bank slip Rs. 20000",
        },
    }
    res = whatsapp_service.process_inbound_message(media_msg)
    assert res["action"] == "RECEIPT_QUEUED"
    assert res["customer_id"] == "CUST-001"
    assert res["receipt_id"].startswith("RCPT-")

    # Verify receipt is in ReceiptQueue with PENDING_VERIFICATION
    rcpt_rows = sheets_service.read_records("ReceiptQueue")
    rcpt_row = next((r for r in rcpt_rows if r.get("id") == res["receipt_id"]), None)
    assert rcpt_row is not None
    assert rcpt_row["status"] == ReceiptStatus.PENDING_VERIFICATION.value

    # CRITICAL: Verify NO transaction was automatically created and NO balance reduced!
    ledger_after = sheets_service.read_records("Transactions")
    assert len(ledger_after) == approved_txns_before


# 11. Reminder Preview & Approval Send Endpoints
def test_reminder_preview_endpoint(client):
    headers = {"X-Dev-Manager-Secret": settings.ADMIN_SESSION_SECRET}
    resp = client.post("/api/v1/reminders/preview", json={"customer_id": "CUST-001", "override_cooldown": True}, headers=headers)
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["customer_id"] == "CUST-001"
    assert data["whatsapp_consent"] is True
    assert "template_name" in data
    assert "rendered_message_ur" in data
    assert data["can_send"] is True


def test_reminder_send_endpoint_authorized(client):
    headers = {"X-Dev-Manager-Secret": "dev-session-secret-placeholder-min-32-chars"}
    resp = client.post(
        "/api/v1/reminders/send",
        json={"customer_id": "CUST-001", "reminder_type": "GENTLE", "override_cooldown": True},
        headers=headers,
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["customer_id"] == "CUST-001"
    assert data["dry_run"] is True
    assert data["whatsapp_message_id"].startswith("wamid.")


def test_reminder_send_unauthorized(client):
    # Without manager write access
    resp = client.post(
        "/api/v1/reminders/send",
        json={"customer_id": "CUST-001", "reminder_type": "GENTLE"},
    )
    assert resp.status_code in [401, 403]


def _sign_payload(payload_bytes: bytes) -> str:
    digest = hmac.new(
        settings.META_APP_SECRET.encode("utf-8"),
        payload_bytes,
        hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


# 12. Public /webhook and /api/webhook GET verification
@pytest.mark.parametrize("path", ["/webhook", "/api/webhook"])
def test_public_webhook_get_verification(client, path):
    verify_token = settings.WHATSAPP_WEBHOOK_VERIFY_TOKEN
    challenge = "987654321"

    ok_resp = client.get(
        f"{path}?hub.mode=subscribe&hub.verify_token={verify_token}&hub.challenge={challenge}"
    )
    assert ok_resp.status_code == 200
    assert ok_resp.text == challenge
    assert ok_resp.headers["content-type"].startswith("text/plain")

    bad_resp = client.get(
        f"{path}?hub.mode=subscribe&hub.verify_token=wrong_token&hub.challenge={challenge}"
    )
    assert bad_resp.status_code == 403


# 13. LIVE mode signature verification & status/read receipt loop prevention
@pytest.mark.parametrize("path", ["/webhook", "/api/webhook"])
def test_webhook_live_signature_and_ignores_statuses(client, monkeypatch, path):
    monkeypatch.setattr(settings, "MESSAGING_MODE", MessagingMode.LIVE)
    status_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_ID",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"display_phone_number": "923009998888"},
                            "statuses": [
                                {"id": "wamid.STATUS_1", "status": "read", "timestamp": "1729851000"},
                                {"id": "wamid.STATUS_2", "status": "delivered", "timestamp": "1729851001"},
                            ],
                        },
                    }
                ],
            }
        ],
    }
    raw = json.dumps(status_payload).encode("utf-8")

    # Missing/bad signature rejected in LIVE mode
    assert client.post(path, content=raw, headers={"Content-Type": "application/json"}).status_code == 403
    assert (
        client.post(
            path,
            content=raw,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=deadbeef"},
        ).status_code
        == 403
    )

    with patch.object(whatsapp_service._session, "post") as mock_post:
        resp = client.post(
            path,
            content=raw,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_payload(raw)},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "EVENT_RECEIVED"
        assert data["ignored_statuses"] == 2
        assert data["processed_events"] == 0
        mock_post.assert_not_called()


# 14. Strict reply-only safety rule in LIVE mode
def test_reply_only_blocks_outbound_templates_and_broadcasts_in_live_mode(client, monkeypatch):
    monkeypatch.setattr(settings, "MESSAGING_MODE", MessagingMode.LIVE)
    monkeypatch.setattr(settings, "WHATSAPP_REPLY_ONLY", True)

    with patch.object(whatsapp_service._session, "post") as mock_post:
        # 1. Direct template send blocked
        with pytest.raises(ReplyOnlyPolicyError):
            whatsapp_service.send_template_message(
                to_phone="+923000000001",
                template_name="payment_reminder_v1",
                template_lang="ur",
                body_parameters=["Tariq", "PKR 50,000", "10", "Muhammad Asad"],
            )

        # 2. Unsolicited session reply without inbound message ID blocked
        with pytest.raises(ReplyOnlyPolicyError):
            whatsapp_service.send_session_reply(to_phone="+923000000001", message_text="Unsolicited broadcast")

        # 3. Manager reminder endpoint blocked in LIVE reply-only mode
        headers = {"X-Dev-Manager-Secret": settings.ADMIN_SESSION_SECRET}
        rem_resp = client.post(
            "/api/v1/reminders/send",
            json={"customer_id": "CUST-001", "reminder_type": "GENTLE", "override_cooldown": True},
            headers=headers,
        )
        assert rem_resp.status_code == 403

        # 4. Scheduler batch blocked in LIVE reply-only mode
        sched_summary = scheduler_service.run_scheduler_batch(actor_name="Test")
        assert sched_summary["reply_only_blocked"] is True
        assert sched_summary["dispatched_live"] == 0

        mock_post.assert_not_called()


# 15. End-to-end LIVE webhook -> Urdu/Roman Urdu assistant -> Meta Graph API reply
def test_webhook_live_assistant_replies_via_graph_api(client, monkeypatch):
    monkeypatch.setattr(settings, "MESSAGING_MODE", MessagingMode.LIVE)
    monkeypatch.setattr(settings, "WHATSAPP_REPLY_ONLY", True)

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "messaging_product": "whatsapp",
        "contacts": [{"input": "923000000001", "wa_id": "923000000001"}],
        "messages": [{"id": "wamid.REPLY_OUT_1"}],
    }

    expected_url = (
        f"https://graph.facebook.com/{settings.WHATSAPP_API_VERSION}/"
        f"{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    )

    test_cases = [
        ("wamid.IN_RATE_ROMAN", "923000000001", "Assalam o Alaikum, aaj petrol aur diesel ka rate kya hai?", "280.00"),
        ("wamid.IN_RATE_URDU", "923000000001", "آج پیٹرول اور ڈیزل کا ریٹ بتائیں", "285.00"),
        ("wamid.IN_KHATA_ROMAN", "923000000001", "Bhai mera khata aur baqaya kitna hai?", "Mojooda Baqaya"),
        ("wamid.IN_KHATA_URDU", "923000000001", "میرا کھاتہ اور بقایا بتائیں", "موجودہ بقایا"),
        ("wamid.IN_STATION", "923000000001", "Pump ki location aur timing kya hai?", "Kot Gujjran"),
        ("wamid.IN_BANK", "923000000001", "Mujhe bank account number aur payment details bhejein", "PK44MEZN"),
    ]

    with patch.object(whatsapp_service._session, "post", return_value=mock_resp) as mock_post:
        for msg_id, from_phone, text_body, expected_snippet in test_cases:
            payload = {
                "object": "whatsapp_business_account",
                "entry": [
                    {
                        "id": "WABA_ID",
                        "changes": [
                            {
                                "field": "messages",
                                "value": {
                                    "messaging_product": "whatsapp",
                                    "metadata": {"display_phone_number": "923009998888"},
                                    "messages": [
                                        {
                                            "from": from_phone,
                                            "id": msg_id,
                                            "timestamp": "1729852000",
                                            "type": "text",
                                            "text": {"body": text_body},
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                ],
            }
            raw = json.dumps(payload).encode("utf-8")
            resp = client.post(
                "/webhook",
                content=raw,
                headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_payload(raw)},
            )
            assert resp.status_code == 200
            assert resp.json()["processed_events"] == 1

            call_args = mock_post.call_args
            assert call_args.args[0] == expected_url
            sent_json = call_args.kwargs["json"]
            assert sent_json["to"] == from_phone
            assert sent_json["type"] == "text"
            assert expected_snippet in sent_json["text"]["body"]

        assert mock_post.call_count == len(test_cases)


# 16. Vehicle / Khata / Fueling lookup (Found vs Not Found + strict bank restriction)
def test_webhook_vehicle_fueling_and_strict_bank_rules(client, monkeypatch):
    monkeypatch.setattr(settings, "MESSAGING_MODE", MessagingMode.LIVE)
    monkeypatch.setattr(settings, "WHATSAPP_REPLY_ONLY", True)

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"messages": [{"id": "wamid.REPLY_VEH"}]}

    def _send_webhook(msg_id: str, from_phone: str, text_body: str):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "WABA_ID",
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {"display_phone_number": "923009998888"},
                                "messages": [
                                    {
                                        "from": from_phone,
                                        "id": msg_id,
                                        "timestamp": "1729853000",
                                        "type": "text",
                                        "text": {"body": text_body},
                                    }
                                ],
                            },
                        }
                    ],
                }
            ],
        }
        raw = json.dumps(payload).encode("utf-8")
        return client.post(
            "/webhook",
            content=raw,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_payload(raw)},
        )

    with patch.object(whatsapp_service._session, "post", return_value=mock_resp) as mock_post:
        # Case A: New vehicle GAL 73937 (exact bug reproduction prompt) -> NOT Found, NO bank details
        resp_new = _send_webhook(
            "wamid.NADEEM_GAL73937",
            "923007776655",
            "Mra name nadeem ha ,tracker fueling krwni ha vehicle GAL 73937 number",
        )
        assert resp_new.status_code == 200
        reply_new = mock_post.call_args.kwargs["json"]["text"]["body"]
        assert "Nadeem" in reply_new
        assert "GAL 73937" in reply_new
        assert "Khata record mein maujood nahi hai" in reply_new
        assert "Kitne liter Diesel/Petrol chahiye?" in reply_new
        assert "PK44MEZN" not in reply_new
        assert "PK60HABB" not in reply_new

        # Case B: Existing registered vehicle GLT-4412 -> Found with balance, limit, last fueling
        resp_existing = _send_webhook(
            "wamid.TARIQ_GLT4412",
            "923007776655",
            "Vehicle GLT-4412 diesel fueling karwani hai",
        )
        assert resp_existing.status_code == 200
        reply_existing = mock_post.call_args.kwargs["json"]["text"]["body"]
        assert "CUST-001" in reply_existing
        assert "Chaudhry Tariq Gujjar" in reply_existing
        assert "Credit Limit" in reply_existing
        assert "Last Fueling" in reply_existing
        assert "Aaj kitne liter Diesel ya Petrol chahiye?" in reply_existing
        assert "PK44MEZN" not in reply_existing

        # Case C: Station location query does NOT leak bank accounts
        resp_loc = _send_webhook(
            "wamid.LOC_ONLY",
            "923007776655",
            "Pump location kahan hai?",
        )
        assert resp_loc.status_code == 200
        reply_loc = mock_post.call_args.kwargs["json"]["text"]["body"]
        assert "Kot Gujjran" in reply_loc
        assert "PK44MEZN" not in reply_loc


# 17. Payment slip image/PDF processing -> Meta media download + Gemini Vision -> Payment_Slips
def test_payment_slip_gemini_vision_and_sheet_logging(monkeypatch):
    monkeypatch.setattr(settings, "MESSAGING_MODE", MessagingMode.LIVE)
    monkeypatch.setattr(settings, "WHATSAPP_REPLY_ONLY", True)

    mock_media = (b"fake-image-bytes", "image/jpeg")
    extracted_vision = {
        "is_valid_payment_receipt": True,
        "rejection_reason": "",
        "amount_pkr": 25000,
        "amount_pkr_str": "25000.00",
        "bank_name": "Meezan Bank",
        "transaction_id": "TID-99887766",
        "date": "2026-12-02",
        "extraction_source": "gemini_vision",
    }
    mock_post_resp = MagicMock()
    mock_post_resp.status_code = 200
    mock_post_resp.json.return_value = {"messages": [{"id": "wamid.SLIP_ACK"}]}

    media_msg = {
        "from": "923000000001",
        "id": "wamid.SLIP_IMG_001",
        "timestamp": "1729854000",
        "type": "image",
        "image": {"id": "media_slip_001", "mime_type": "image/jpeg", "caption": "Bill payment slip"},
    }

    with (
        patch.object(whatsapp_service, "download_media", return_value=mock_media),
        patch("app.services.assistant_service.gemini_vision_service.extract_payment_slip", return_value=extracted_vision),
        patch.object(whatsapp_service._session, "post", return_value=mock_post_resp) as mock_post,
    ):
        res = whatsapp_service.process_inbound_message(media_msg)

    assert res["action"] == "RECEIPT_QUEUED"
    assert res["extracted"]["amount_pkr"] == 25000
    assert res["extracted"]["bank_name"] == "Meezan Bank"
    assert res["extracted"]["transaction_id"] == "TID-99887766"

    slips = sheets_service.read_records("Payment_Slips")
    slip = next((s for s in slips if s.get("id") == res["receipt_id"]), None)
    assert slip is not None
    assert slip["status"] == "Pending Verification"
    assert slip["amount_pkr"] == "25000.00"
    assert slip["bank_name"] == "Meezan Bank"
    assert slip["tid"] == "TID-99887766"

    sent_body = mock_post.call_args.kwargs["json"]["text"]["body"]
    assert "25,000.00" in sent_body
    assert "Meezan Bank" in sent_body
    assert "TID-99887766" in sent_body
    assert "Pending Verification" in sent_body


# 18. Live WhatsApp Chat Viewer: Webhook Auto-Logging & Admin Manual Reply
def test_chat_logs_and_admin_takeover_endpoints(client, monkeypatch):
    monkeypatch.setattr(settings, "MESSAGING_MODE", MessagingMode.LIVE)
    monkeypatch.setattr(settings, "WHATSAPP_REPLY_ONLY", True)

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"messages": [{"id": "wamid.CHAT_OUT_01"}]}

    inbound_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_ID",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"display_phone_number": "923009998888"},
                            "contacts": [
                                {"wa_id": "923111223344", "profile": {"name": "Bilal Gujjar"}}
                            ],
                            "messages": [
                                {
                                    "from": "923111223344",
                                    "id": "wamid.CHAT_IN_01",
                                    "timestamp": "1729855000",
                                    "type": "text",
                                    "text": {"body": "Aaj diesel ka rate kya hai?"},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    raw = json.dumps(inbound_payload).encode("utf-8")

    with patch.object(whatsapp_service._session, "post", return_value=mock_resp):
        wh_resp = client.post(
            "/webhook",
            content=raw,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_payload(raw)},
        )
        assert wh_resp.status_code == 200

        # Admin sends manual takeover reply
        headers = {"X-Dev-Manager-Secret": settings.ADMIN_SESSION_SECRET}
        reply_resp = client.post(
            "/api/admin/whatsapp-reply",
            json={"phone": "923111223344", "message": "Bilal sahab, tanki full karne ke liye pump aa jayein."},
            headers=headers,
        )
        assert reply_resp.status_code == 200
        assert reply_resp.json()["data"]["wamid"] == "wamid.CHAT_OUT_01"

    # Fetch grouped conversations
    headers = {"X-Dev-Manager-Secret": settings.ADMIN_SESSION_SECRET}
    chats_resp = client.get("/api/admin/whatsapp-chats", headers=headers)
    assert chats_resp.status_code == 200
    conversations = chats_resp.json()["data"]
    conv = next((c for c in conversations if c["phone"] == "923111223344"), None)
    assert conv is not None
    assert conv["customer_name"] == "Bilal Gujjar"
    sender_types = [m["sender_type"] for m in conv["messages"]]
    assert sender_types == ["Customer", "AI_Bot", "Admin_Manual"]
    assert conv["unread_count"] == 0


# 19. Strict Payment Receipt Validation: Reject Random/Job-Ad Images
def test_random_non_receipt_image_rejected_without_logging(client, monkeypatch):
    monkeypatch.setattr(settings, "MESSAGING_MODE", MessagingMode.LIVE)
    monkeypatch.setattr(settings, "WHATSAPP_REPLY_ONLY", True)
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-gemini-key")

    slips_before = len(sheets_service.read_records("Payment_Slips"))
    rcpts_before = len(sheets_service.read_records("ReceiptQueue"))

    gemini_mock_resp = MagicMock()
    gemini_mock_resp.status_code = 200
    gemini_mock_resp.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "text": json.dumps(
                                {
                                    "is_valid_payment_receipt": False,
                                    "rejection_reason": "Job advertisement poster (ویڈیو ایڈیٹر کی ضرورت ہے), not a bank receipt.",
                                    "amount_pkr": 0,
                                    "bank_name": "",
                                    "transaction_id": "",
                                    "date": "",
                                }
                            )
                        }
                    ]
                }
            }
        ]
    }

    wa_mock_resp = MagicMock()
    wa_mock_resp.status_code = 200
    wa_mock_resp.json.return_value = {"messages": [{"id": "wamid.REJECT_OUT_01"}]}

    poster_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "WABA_ID",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"display_phone_number": "923009998888"},
                            "contacts": [{"wa_id": "923005554433", "profile": {"name": "Ali"}}],
                            "messages": [
                                {
                                    "from": "923005554433",
                                    "id": "wamid.RANDOM_POSTER_01",
                                    "timestamp": "1729856000",
                                    "type": "image",
                                    "image": {"id": "media_poster_99", "mime_type": "image/jpeg"},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    raw = json.dumps(poster_payload).encode("utf-8")

    with (
        patch.object(whatsapp_service, "download_media", return_value=(b"fake-poster-bytes", "image/jpeg")),
        patch("app.services.gemini_service.requests.post", return_value=gemini_mock_resp),
        patch.object(whatsapp_service._session, "post", return_value=wa_mock_resp) as mock_wa_post,
    ):
        resp = client.post(
            "/webhook",
            content=raw,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": _sign_payload(raw)},
        )
        assert resp.status_code == 200

    # No receipt ID or sheet row should be created
    assert len(sheets_service.read_records("Payment_Slips")) == slips_before
    assert len(sheets_service.read_records("ReceiptQueue")) == rcpts_before

    sent_reply = mock_wa_post.call_args.kwargs["json"]["text"]["body"]
    assert "yeh bank transfer ya payment receipt nahi lag rahi" in sent_reply
    assert "RCPT-" not in sent_reply

    # Also verify Chat_Logs still recorded the customer message and rejection reply
    chats_resp = client.get(
        "/api/admin/whatsapp-chats",
        headers={"X-Dev-Manager-Secret": settings.ADMIN_SESSION_SECRET},
    )
    assert chats_resp.status_code == 200
    conv = next((c for c in chats_resp.json()["data"] if c["phone"] == "923005554433"), None)
    assert conv is not None
    assert [m["sender_type"] for m in conv["messages"]] == ["Customer", "AI_Bot"]

    # Also verify fail-closed when GEMINI_API_KEY is missing in LIVE mode
    monkeypatch.setattr(settings, "GEMINI_API_KEY", None)
    with patch.object(whatsapp_service, "download_media", return_value=(b"fake-poster-bytes", "image/jpeg")):
        with patch.object(whatsapp_service._session, "post", return_value=wa_mock_resp):
            res_unverified = whatsapp_service.process_inbound_message(
                {
                    "from": "923005554433",
                    "id": "wamid.RANDOM_POSTER_02",
                    "timestamp": "1729856005",
                    "type": "image",
                    "image": {"id": "media_poster_100", "mime_type": "image/jpeg"},
                }
            )
            assert res_unverified["action"] == "INVALID_RECEIPT_REJECTED"




