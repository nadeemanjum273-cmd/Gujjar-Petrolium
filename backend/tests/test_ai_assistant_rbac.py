"""
Comprehensive RBAC & Multimodal AI Pump Assistant Tests.
Covers:
- Manager creating FUELER user via /api/admin/staff & Fueler login
- FUELER allowed to query customer khata (QUERY_KHATA)
- FUELER strictly blocked (403) from QUERY_PUMP_STATS, /reports/summary, /audit, /settings
- 2-step ADD_FUEL_ENTRY preview -> confirm: PENDING for FUELER, APPROVED for MANAGER
- Multipart image + text upload for ADD_PAYMENT_SLIP via /api/assistant/command
"""

import json
from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.config import settings
from app.services.sheets import sheets_service


@pytest.fixture
def client():
    return TestClient(app)


def _login(client: TestClient, username: str, password: str) -> str:
    resp = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["access_token"]


def test_manager_creates_fueler_and_fueler_rbac(client):
    mgr_token = _login(client, settings.MANAGER_USERNAME, settings.MANAGER_PASSWORD)
    mgr_headers = {"Authorization": f"Bearer {mgr_token}"}

    # Create a Fueler login
    create_resp = client.post(
        "/api/admin/staff",
        json={
            "username": "bilal_fueler_test",
            "name": "Bilal Fueler",
            "password": "FuelerTest@2026",
            "role": "FUELER",
        },
        headers=mgr_headers,
    )
    assert create_resp.status_code == 201
    assert create_resp.json()["data"]["role"] == "FUELER"

    # Fueler logs in
    fueler_token = _login(client, "bilal_fueler_test", "FuelerTest@2026")
    fueler_headers = {"Authorization": f"Bearer {fueler_token}"}

    # Fueler cannot create staff accounts
    assert (
        client.post(
            "/api/admin/staff",
            json={"username": "x123", "name": "X", "password": "Password1", "role": "FUELER"},
            headers=fueler_headers,
        ).status_code
        == 403
    )

    # Fueler strictly blocked from pump-wide revenue, audit logs, and settings
    assert client.get("/api/v1/reports/summary", headers=fueler_headers).status_code == 403
    assert client.get("/api/v1/audit", headers=fueler_headers).status_code == 403
    assert client.get("/api/v1/settings", headers=fueler_headers).status_code == 403

    # Fueler blocked from QUERY_PUMP_STATS via AI Assistant
    stats_resp = client.post(
        "/api/assistant/command",
        json={"message": "Today's total summary"},
        headers=fueler_headers,
    )
    assert stats_resp.status_code == 403

    # Fueler ALLOWED to query customer khata
    khata_resp = client.post(
        "/api/assistant/command",
        json={"message": "Check CUST-001 khata"},
        headers=fueler_headers,
    )
    assert khata_resp.status_code == 200
    k_data = khata_resp.json()["data"]
    assert k_data["intent"] == "QUERY_KHATA"
    assert k_data["data"]["customer_id"] == "CUST-001"
    assert k_data["data"]["status"] == "ACTIVE"


def test_fuel_entry_two_step_preview_and_role_status(client):
    mgr_token = _login(client, settings.MANAGER_USERNAME, settings.MANAGER_PASSWORD)
    fueler_token = _login(client, settings.FUELER_USERNAME, settings.FUELER_PASSWORD)
    mgr_headers = {"Authorization": f"Bearer {mgr_token}"}
    fueler_headers = {"Authorization": f"Bearer {fueler_token}"}

    txns_before = len(sheets_service.read_records("Transactions"))

    # 1. Fueler previews fuel entry (must NOT write to sheet yet)
    preview_resp = client.post(
        "/api/assistant/command",
        json={"message": "50 liter Diesel for CUST-001 vehicle GLT-4412", "confirm": False},
        headers=fueler_headers,
    )
    assert preview_resp.status_code == 200
    p_data = preview_resp.json()["data"]
    assert p_data["requires_confirmation"] is True
    card = p_data["confirmation_card"]
    assert card["action_type"] == "ADD_FUEL_ENTRY"
    assert card["target_status"] == "PENDING"
    assert len(sheets_service.read_records("Transactions")) == txns_before

    # 2. Fueler confirms -> written as PENDING
    confirm_resp = client.post(
        "/api/assistant/command",
        json={"confirm": True, "pending_action": card},
        headers=fueler_headers,
    )
    assert confirm_resp.status_code == 200
    c_data = confirm_resp.json()["data"]
    assert c_data["confirmed"] is True
    assert c_data["data"]["status"] == "PENDING"
    assert len(sheets_service.read_records("Transactions")) == txns_before + 1

    # 3. Manager queries pump summary -> ALLOWED
    mgr_stats = client.post(
        "/api/assistant/command",
        json={"message": "Today's total summary"},
        headers=mgr_headers,
    )
    assert mgr_stats.status_code == 200
    assert mgr_stats.json()["data"]["intent"] == "QUERY_PUMP_STATS"

    # 4. Manager previews and confirms fuel entry -> written as APPROVED
    mgr_preview = client.post(
        "/api/assistant/command",
        json={"message": "20 liter Petrol for CUST-002", "confirm": False},
        headers=mgr_headers,
    )
    mgr_card = mgr_preview.json()["data"]["confirmation_card"]
    assert mgr_card["target_status"] == "APPROVED"

    mgr_confirm = client.post(
        "/api/assistant/command",
        json={"confirm": True, "pending_action": mgr_card},
        headers=mgr_headers,
    )
    assert mgr_confirm.status_code == 200
    assert mgr_confirm.json()["data"]["data"]["status"] == "APPROVED"


def test_multipart_payment_slip_assistant_flow(client):
    mgr_token = _login(client, settings.MANAGER_USERNAME, settings.MANAGER_PASSWORD)
    mgr_headers = {"Authorization": f"Bearer {mgr_token}"}

    mock_parsed = {
        "intent": "ADD_PAYMENT_SLIP",
        "customer_query": "CUST-001",
        "vehicle_no": "",
        "fuel_type": "",
        "liters": 0,
        "rate": 0,
        "amount_pkr": 15000,
        "date": "2026-12-03",
        "bank_name": "Meezan Bank",
        "transaction_id": "TID-AI-554433",
        "is_valid_payment_receipt": True,
        "transcribed_text": "",
        "notes": "Meezan Bank slip photo",
        "extraction_source": "gemini_multimodal",
    }

    with patch("app.services.dashboard_assistant_service.gemini_vision_service.parse_assistant_command", return_value=mock_parsed):
        preview_resp = client.post(
            "/api/assistant/command",
            data={"message": "Verify this payment slip for CUST-001", "confirm": "false"},
            files={"image": ("slip.jpg", b"fake-jpeg-bytes", "image/jpeg")},
            headers=mgr_headers,
        )
    assert preview_resp.status_code == 200
    card = preview_resp.json()["data"]["confirmation_card"]
    assert card["action_type"] == "ADD_PAYMENT_SLIP"
    assert card["transaction_id"] == "TID-AI-554433"

    confirm_resp = client.post(
        "/api/assistant/command",
        json={"confirm": True, "pending_action": card},
        headers=mgr_headers,
    )
    assert confirm_resp.status_code == 200
    assert confirm_resp.json()["data"]["data"]["status"] == "APPROVED"
