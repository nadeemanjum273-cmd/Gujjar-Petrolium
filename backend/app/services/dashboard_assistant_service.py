"""
Multimodal AI Pump Assistant Service for Gujjar Petrolium Kot Gujjran.
Processes Text, Voice/Audio, Camera/Image inputs via Gemini, queries/updates the live
Google Sheet (`Customers`, `Transactions`, `ReceiptQueue`, `Payment_Slips`, `AuditLog`),
and strictly enforces RBAC between ADMIN/MANAGER and FUELER roles.
"""

import logging
import re
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from app.core.config import settings
from app.core.constants import (
    AuditAction,
    CustomerStatus,
    ReceiptStatus,
    TransactionStatus,
    TransactionType,
    UserRole,
)
from app.schemas.transaction import TransactionCreate
from app.services.assistant_service import get_fuel_rates
from app.services.audit_service import audit_service
from app.services.customer_service import customer_service
from app.services.gemini_service import gemini_vision_service
from app.services.ledger_service import ledger_service
from app.services.sheets import sheets_service

logger = logging.getLogger(__name__)


def _norm_plate(val: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", val or "").upper()


def _resolve_customer(
    customer_query: str = "",
    vehicle_no: str = "",
    raw_message: str = "",
) -> Optional[Any]:
    """Find customer directly from live Google Sheet `Customers` tab."""
    customers = customer_service.list_customers()
    if not customers:
        return None

    # 1. Exact CUST-xxx ID
    for candidate in (customer_query, raw_message):
        m = re.search(r"\b(CUST-\d{1,5})\b", candidate or "", re.IGNORECASE)
        if m:
            cid = m.group(1).upper()
            for c in customers:
                if c.id.upper() == cid:
                    return c

    # 2. Vehicle number match
    if vehicle_no:
        target_v = _norm_plate(vehicle_no)
        for c in customers:
            if any(_norm_plate(v) == target_v for v in (c.vehicle_numbers or [])):
                return c

    # 3. Substring / token overlap against customer name or phone
    search_text = (customer_query or raw_message or "").strip()
    if search_text:
        q_lower = search_text.lower()
        for c in customers:
            if c.name.lower() == q_lower or q_lower in c.name.lower():
                return c
            if c.name_ur and (c.name_ur == search_text or search_text in c.name_ur):
                return c

        ignore = {
            "check", "khata", "balance", "limit", "status", "customer", "fuel", "diesel",
            "petrol", "mobil", "for", "of", "ka", "ki", "ke", "btain", "batao", "batain",
            "add", "entry", "liters", "liter", "pkr", "rs", "vehicle", "number", "payment",
            "slip", "demo", "services", "transport", "goods",
        }
        q_tokens = [
            t.lower()
            for t in re.split(r"[\s\-(),.]+", search_text)
            if len(t) >= 3 and t.lower() not in ignore
        ]
        best_cust = None
        best_score = 0
        for c in customers:
            c_tokens = [
                t.lower()
                for t in re.split(r"[\s\-(),.]+", c.name)
                if len(t) >= 3 and t.lower() not in {"demo", "services", "transport", "goods"}
            ]
            score = sum(1 for qt in q_tokens if any(qt == ct or qt in ct for ct in c_tokens))
            if score > best_score:
                best_score = score
                best_cust = c
        if best_cust is not None and best_score > 0:
            return best_cust

    return None


def _map_fuel_label(raw_fuel: str) -> str:
    f = (raw_fuel or "").strip().lower()
    if "diesel" in f or "hsd" in f or "ڈیزل" in f:
        return "Diesel (ڈیزل)"
    if "mobil" in f or "oil" in f or "lubricant" in f or "موبل" in f:
        return "Mobil Oil (موبل آئل)"
    return "Super Petrol (پیٹرول)"


def _default_rate_for_fuel(fuel_label: str) -> Decimal:
    rates = get_fuel_rates()
    fl = fuel_label.lower()
    if "diesel" in fl:
        raw = rates.get("diesel", settings.DEFAULT_DIESEL_RATE_PKR)
    elif "mobil" in fl:
        raw = rates.get("mobil", settings.DEFAULT_MOBIL_RATE_PKR)
    else:
        raw = rates.get("petrol", settings.DEFAULT_PETROL_RATE_PKR)
    return Decimal(re.sub(r"[^\d.]", "", str(raw)) or "280.00")


class DashboardAssistantService:
    """RBAC-enforced multimodal AI Pump Assistant service."""

    def handle_command(
        self,
        *,
        current_user: dict,
        message: str = "",
        confirm: bool = False,
        pending_action: Optional[Dict[str, Any]] = None,
        media_bytes: Optional[bytes] = None,
        media_mime_type: Optional[str] = None,
        audio_bytes: Optional[bytes] = None,
        audio_mime_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        role_obj = current_user.get("role")
        user_role = role_obj.value if hasattr(role_obj, "value") else str(role_obj or "FUELER").upper()
        actor_name = current_user.get("name", "Staff")

        is_admin_or_manager = user_role in (UserRole.ADMIN.value, UserRole.MANAGER.value)
        is_fueler = user_role == UserRole.FUELER.value

        # =====================================================================
        # Step 2 (Confirm = True): Execute previously previewed write action
        # =====================================================================
        if confirm and pending_action:
            return self._execute_confirmed_action(
                pending_action=pending_action,
                user_role=user_role,
                actor_name=actor_name,
                is_admin_or_manager=is_admin_or_manager,
            )

        # =====================================================================
        # Step 1: Parse multimodal input via Gemini (or deterministic fallback)
        # =====================================================================
        parsed = gemini_vision_service.parse_assistant_command(
            message=message,
            media_bytes=media_bytes,
            media_mime_type=media_mime_type,
            audio_bytes=audio_bytes,
            audio_mime_type=audio_mime_type,
        )
        intent = str(parsed.get("intent") or "GENERAL_HELP").upper()
        effective_text = (message or parsed.get("transcribed_text") or "").strip()

        # ---------------------------------------------------------------------
        # Intent 1: QUERY_KHATA (Allowed for ADMIN, MANAGER, STAFF, FUELER)
        # ---------------------------------------------------------------------
        if intent == "QUERY_KHATA":
            cust = _resolve_customer(
                customer_query=str(parsed.get("customer_query") or ""),
                vehicle_no=str(parsed.get("vehicle_no") or ""),
                raw_message=effective_text,
            )
            if not cust:
                return {
                    "intent": "QUERY_KHATA",
                    "role": user_role,
                    "requires_confirmation": False,
                    "reply": (
                        "کسٹمر یا گاڑی نمبر لائیو Google Sheet میں نہیں ملا۔ "
                        "برائے مہربانی درست کسٹمر کا نام، ID (`CUST-001`) یا گاڑی نمبر لکھیں۔"
                    ),
                    "data": {"found": False},
                    "extracted": parsed,
                }

            ledger = ledger_service.get_customer_ledger(cust.id)
            sales = ledger_service.list_transactions(
                customer_id=cust.id,
                transaction_type=TransactionType.CREDIT_SALE,
            )
            last_sale = sales[-1] if sales else None
            vehicles_str = ", ".join(cust.vehicle_numbers or []) or "کوئی گاڑی درج نہیں"
            status_badge = "ACTIVE ✅" if cust.status == CustomerStatus.ACTIVE else f"{cust.status.value} ⛔"

            last_fuel_info = (
                f"{last_sale.transaction_date.strftime('%d-%b-%Y')} ({last_sale.fuel_type or 'Fuel'} {last_sale.liters or ''}L — PKR {last_sale.amount:,.2f})"
                if last_sale
                else "کوئی پچھلی فیولنگ موجود نہیں"
            )

            khata_data = {
                "found": True,
                "customer_id": cust.id,
                "customer_name": cust.name,
                "customer_name_ur": cust.name_ur,
                "status": cust.status.value,
                "vehicles": cust.vehicle_numbers or [],
                "outstanding_balance": str(ledger.outstanding_balance),
                "credit_limit": str(ledger.credit_limit),
                "available_credit": str(ledger.available_credit),
                "days_overdue": ledger.days_overdue,
                "last_fueling": last_fuel_info,
            }

            reply_lines = [
                f"📒 **{cust.name}** (`{cust.id}`) — اسٹیٹس: **{status_badge}**",
                f"• مجاز گاڑیاں: {vehicles_str}",
                f"• موجودہ بقایا: **PKR {ledger.outstanding_balance:,.2f}**",
                f"• کریڈٹ حد: PKR {ledger.credit_limit:,.2f} | باقی گنجائش: **PKR {ledger.available_credit:,.2f}**",
                f"• آخری فیولنگ: {last_fuel_info}",
            ]
            if cust.status == CustomerStatus.BLOCKED:
                reply_lines.append("⚠️ **تنبیہ:** یہ اکاؤنٹ BLOCKED ہے — ادھار فیولنگ ہرگز نہ کریں!")
            elif ledger.available_credit <= Decimal("0.00"):
                reply_lines.append("⚠️ **تنبیہ:** کریڈٹ حد مکمل ہو چکی ہے!")

            return {
                "intent": "QUERY_KHATA",
                "role": user_role,
                "requires_confirmation": False,
                "reply": "\n".join(reply_lines),
                "data": khata_data,
                "extracted": parsed,
            }

        # ---------------------------------------------------------------------
        # Intent 2: QUERY_PUMP_STATS (Strictly ADMIN / MANAGER only)
        # ---------------------------------------------------------------------
        if intent == "QUERY_PUMP_STATS":
            if not is_admin_or_manager:
                raise PermissionError(
                    "Access Denied (RBAC): Pump-wide financial revenue, total sales, bank balances, "
                    "settings, and audit logs are restricted to ADMIN / MANAGER only."
                )

            summary = ledger_service.calculate_pump_summary()
            overdue = ledger_service.generate_overdue_report(threshold_days=15)
            all_txns = ledger_service.list_transactions()
            approved_sales = sum(
                (t.amount for t in all_txns if t.type == TransactionType.CREDIT_SALE and t.status == TransactionStatus.APPROVED),
                Decimal("0.00"),
            )
            approved_payments = sum(
                (t.amount for t in all_txns if t.type == TransactionType.PAYMENT and t.status == TransactionStatus.APPROVED),
                Decimal("0.00"),
            )
            pending_txns_count = sum(1 for t in all_txns if t.status == TransactionStatus.PENDING)

            stats_data = {
                "total_receivables": str(summary.total_receivables),
                "total_approved_sales": str(approved_sales),
                "total_approved_payments": str(approved_payments),
                "total_active_customers": summary.total_active_customers,
                "total_overdue_customers": summary.total_overdue_customers,
                "overdue_amount": str(overdue.total_overdue_amount),
                "total_pending_receipts_amount": str(summary.total_pending_receipts_amount),
                "pending_transactions_count": pending_txns_count,
            }

            reply = (
                f"📊 **گجر پیٹرولیم لائیو پمپ خلاصہ (Google Sheets)**\n"
                f"• کل واجب الادا بقایا (Receivables): **PKR {summary.total_receivables:,.2f}**\n"
                f"• کل منظور شدہ سیلز: PKR {approved_sales:,.2f}\n"
                f"• کل منظور شدہ وصولیاں: PKR {approved_payments:,.2f}\n"
                f"• فعال کسٹمرز: {summary.total_active_customers} | اوورڈیو کھاتے: {summary.total_overdue_customers}\n"
                f"• زیرِ تصدیق رسیدیں: PKR {summary.total_pending_receipts_amount:,.2f} | پینڈنگ فیول انٹریز: {pending_txns_count}"
            )
            return {
                "intent": "QUERY_PUMP_STATS",
                "role": user_role,
                "requires_confirmation": False,
                "reply": reply,
                "data": stats_data,
                "extracted": parsed,
            }

        # ---------------------------------------------------------------------
        # Intent 3: ADD_FUEL_ENTRY (Preview Card before writing to Sheet)
        # ---------------------------------------------------------------------
        if intent == "ADD_FUEL_ENTRY":
            cust = _resolve_customer(
                customer_query=str(parsed.get("customer_query") or ""),
                vehicle_no=str(parsed.get("vehicle_no") or ""),
                raw_message=effective_text,
            )
            if not cust:
                return {
                    "intent": "ADD_FUEL_ENTRY",
                    "role": user_role,
                    "requires_confirmation": False,
                    "reply": (
                        "فیول انٹری تیار کرنے کے لیے کسٹمر کا نام، ID (`CUST-001`) یا گاڑی نمبر واضح لکھیں "
                        "جو لائیو `Customers` شیٹ میں موجود ہو۔"
                    ),
                    "data": None,
                    "extracted": parsed,
                }

            if cust.status == CustomerStatus.BLOCKED:
                return {
                    "intent": "ADD_FUEL_ENTRY",
                    "role": user_role,
                    "requires_confirmation": False,
                    "reply": (
                        f"⛔ **انٹری روک دی گئی:** کسٹمر **{cust.name}** (`{cust.id}`) کا اکاؤنٹ **BLOCKED** ہے۔ "
                        f"نیا ادھار فیول درج نہیں کیا جا سکتا۔"
                    ),
                    "data": {"blocked": True, "customer_id": cust.id},
                    "extracted": parsed,
                }

            fuel_label = _map_fuel_label(str(parsed.get("fuel_type") or "Diesel"))
            rate_dec = Decimal(str(parsed.get("rate") or 0))
            if rate_dec <= Decimal("0"):
                rate_dec = _default_rate_for_fuel(fuel_label)

            liters_dec = Decimal(str(parsed.get("liters") or 0))
            amount_dec = Decimal(str(parsed.get("amount_pkr") or 0))

            if liters_dec > Decimal("0") and amount_dec <= Decimal("0"):
                amount_dec = (liters_dec * rate_dec).quantize(Decimal("0.01"))
            elif amount_dec > Decimal("0") and liters_dec <= Decimal("0") and rate_dec > Decimal("0"):
                liters_dec = (amount_dec / rate_dec).quantize(Decimal("0.01"))

            if amount_dec <= Decimal("0"):
                return {
                    "intent": "ADD_FUEL_ENTRY",
                    "role": user_role,
                    "requires_confirmation": False,
                    "reply": "برائے مہربانی لیٹر کی مقدار یا کل رقم (PKR) واضح بتائیں تاکہ پری ویو کارڈ بن سکے۔",
                    "data": None,
                    "extracted": parsed,
                }

            target_status = TransactionStatus.APPROVED.value if is_admin_or_manager else TransactionStatus.PENDING.value
            vehicle_display = str(parsed.get("vehicle_no") or (cust.vehicle_numbers[0] if cust.vehicle_numbers else ""))
            date_str = str(parsed.get("date") or datetime.utcnow().strftime("%Y-%m-%d"))

            confirmation_card = {
                "action_type": "ADD_FUEL_ENTRY",
                "customer_id": cust.id,
                "customer_name": cust.name,
                "vehicle_no": vehicle_display,
                "fuel_type": fuel_label,
                "liters": str(liters_dec.quantize(Decimal("0.01"))) if liters_dec > 0 else "0.00",
                "rate": str(rate_dec.quantize(Decimal("0.01"))),
                "amount_pkr": str(amount_dec.quantize(Decimal("0.01"))),
                "date": date_str,
                "target_status": target_status,
                "notes": str(parsed.get("notes") or effective_text or "AI Assistant Fuel Entry"),
            }

            status_note = (
                "منیجر/ایڈمن کی حیثیت سے براہِ راست **APPROVED** درج ہوگی۔"
                if is_admin_or_manager
                else "فیولر رول کے تحت یہ انٹری **PENDING** اسٹیٹس کے ساتھ منیجر کی منظوری کے لیے درج ہوگی۔"
            )
            return {
                "intent": "ADD_FUEL_ENTRY",
                "role": user_role,
                "requires_confirmation": True,
                "confirmation_card": confirmation_card,
                "reply": (
                    f"⛽ **فیول انٹری کا پیش نظارہ (Preview Card)**\n"
                    f"برائے مہربانی تفصیلات چیک کر کے **Confirm & Save to Sheet** دبائیں:\n"
                    f"• کسٹمر: **{cust.name}** (`{cust.id}`)\n"
                    f"• گاڑی: {vehicle_display or 'N/A'} | فیول: {fuel_label}\n"
                    f"• مقدار: {confirmation_card['liters']} L @ PKR {confirmation_card['rate']}\n"
                    f"• کل رقم: **PKR {amount_dec:,.2f}**\n"
                    f"• اسٹیٹس: `{target_status}` ({status_note})"
                ),
                "extracted": parsed,
            }

        # ---------------------------------------------------------------------
        # Intent 4: ADD_PAYMENT_SLIP (Preview Card before writing to Sheet)
        # ---------------------------------------------------------------------
        if intent == "ADD_PAYMENT_SLIP":
            if media_bytes and not parsed.get("is_valid_payment_receipt", True):
                return {
                    "intent": "ADD_PAYMENT_SLIP",
                    "role": user_role,
                    "requires_confirmation": False,
                    "reply": (
                        "معذرت! یہ تصویر بینک ٹرانسفر یا ادائیگی کی اصل رسید نہیں لگ رہی۔ "
                        "برائے مہربانی Meezan Bank، HBL، JazzCash یا EasyPaisa کی واضح رسید اپ لوڈ کریں۔"
                    ),
                    "data": {"is_valid_payment_receipt": False},
                    "extracted": parsed,
                }

            cust = _resolve_customer(
                customer_query=str(parsed.get("customer_query") or ""),
                vehicle_no=str(parsed.get("vehicle_no") or ""),
                raw_message=effective_text,
            )
            amount_dec = Decimal(str(parsed.get("amount_pkr") or 0)).quantize(Decimal("0.01"))
            if amount_dec <= Decimal("0") and not cust:
                return {
                    "intent": "ADD_PAYMENT_SLIP",
                    "role": user_role,
                    "requires_confirmation": False,
                    "reply": "ادائیگی کی رسید درج کرنے کے لیے کسٹمر کا نام اور رقم (PKR) واضح بتائیں یا رسید کی صاف تصویر بھیجیں۔",
                    "data": None,
                    "extracted": parsed,
                }

            bank_name = str(parsed.get("bank_name") or "Bank Transfer")
            tid = str(parsed.get("transaction_id") or f"SLIP-{uuid.uuid4().hex[:6].upper()}")
            date_str = str(parsed.get("date") or datetime.utcnow().strftime("%Y-%m-%d"))

            # Fuelers can ONLY submit PENDING receipts; Admin/Manager can approve on confirmation
            target_status = ReceiptStatus.APPROVED.value if is_admin_or_manager else ReceiptStatus.PENDING_VERIFICATION.value

            confirmation_card = {
                "action_type": "ADD_PAYMENT_SLIP",
                "customer_id": cust.id if cust else "UNREGISTERED",
                "customer_name": cust.name if cust else (str(parsed.get("customer_query") or "Unknown Customer")),
                "bank_name": bank_name,
                "transaction_id": tid,
                "amount_pkr": str(amount_dec),
                "date": date_str,
                "target_status": target_status,
                "notes": str(parsed.get("notes") or effective_text or "AI Assistant Payment Slip"),
            }

            return {
                "intent": "ADD_PAYMENT_SLIP",
                "role": user_role,
                "requires_confirmation": True,
                "confirmation_card": confirmation_card,
                "reply": (
                    f"🧾 **ادائیگی رسید کا پیش نظارہ (Preview Card)**\n"
                    f"• کسٹمر: **{confirmation_card['customer_name']}** (`{confirmation_card['customer_id']}`)\n"
                    f"• بینک: {bank_name} | TID: `{tid}`\n"
                    f"• رقم: **PKR {amount_dec:,.2f}**\n"
                    f"• اسٹیٹس: `{target_status}`\n"
                    f"محفوظ کرنے کے لیے **Confirm & Save to Sheet** پر کلک کریں۔"
                ),
                "extracted": parsed,
            }

        # ---------------------------------------------------------------------
        # Fallback: Role-aware Help
        # ---------------------------------------------------------------------
        if is_fueler:
            help_msg = (
                "⛽ **گجر پیٹرولیم AI اسسٹنٹ (Fueler Mode)**\n"
                "آپ یہ کام کر سکتے ہیں:\n"
                "1️⃣ کسی کسٹمر کا کھاتہ/لمٹ چیک کریں (مثلاً: *'Tariq ka khata check karein'* یا *'Check CUST-001'*)\n"
                "2️⃣ نئی کریڈٹ فیولنگ انٹری (Pending منظوری کیلئے) درج کریں یا پرچی کی تصویر بھیجیں (مثلاً: *'50 liter Diesel for CUST-001 vehicle LES-4512'*)"
            )
        else:
            help_msg = (
                "⛽ **گجر پیٹرولیم AI اسسٹنٹ (Admin / Manager Mode)**\n"
                "آپ ٹیکسٹ، آواز یا تصویر کے ذریعے یہ کام کر سکتے ہیں:\n"
                "1️⃣ پمپ کی مجموعی سیلز/خلاصہ دیکھیں (*'Today's total summary'*)\n"
                "2️⃣ کسی کسٹمر کا کھاتہ چیک کریں (*'Check CUST-001 balance'*)\n"
                "3️⃣ فیول سیل یا ادائیگی رسید کی تصویر/پرچی اسکین کر کے Google Sheet میں درج کریں۔"
            )

        return {
            "intent": "GENERAL_HELP",
            "role": user_role,
            "requires_confirmation": False,
            "reply": help_msg,
            "data": None,
            "extracted": parsed,
        }

    def _execute_confirmed_action(
        self,
        *,
        pending_action: Dict[str, Any],
        user_role: str,
        actor_name: str,
        is_admin_or_manager: bool,
    ) -> Dict[str, Any]:
        action_type = str(pending_action.get("action_type") or "").upper()

        if action_type == "ADD_FUEL_ENTRY":
            cust_id = str(pending_action.get("customer_id") or "").strip()
            amount_dec = Decimal(str(pending_action.get("amount_pkr") or "0"))
            liters_val = Decimal(str(pending_action.get("liters") or "0"))
            rate_val = Decimal(str(pending_action.get("rate") or "0"))
            fuel_type = str(pending_action.get("fuel_type") or "Diesel (ڈیزل)")
            vehicle_no = str(pending_action.get("vehicle_no") or "").strip() or None
            notes = str(pending_action.get("notes") or "AI Assistant Credit Sale")

            # Strict RBAC: Fuelers NEVER create APPROVED transactions
            effective_actor_role = "MANAGER" if is_admin_or_manager else user_role

            txn_data = TransactionCreate(
                customer_id=cust_id,
                type=TransactionType.CREDIT_SALE,
                amount=amount_dec,
                description=f"{fuel_type} ({liters_val}L) — {notes}"[:240],
                fuel_type=fuel_type,
                liters=liters_val if liters_val > 0 else None,
                rate_per_liter=rate_val if rate_val > 0 else None,
                vehicle_number=vehicle_no,
                idempotency_key=f"ai-fuel-{uuid.uuid4().hex[:12]}",
            )
            created = ledger_service.create_transaction(
                txn_data,
                actor_name=actor_name,
                actor_role=effective_actor_role,
            )

            return {
                "intent": "ADD_FUEL_ENTRY",
                "role": user_role,
                "requires_confirmation": False,
                "confirmed": True,
                "reply": (
                    f"✅ **فیول انٹری Google Sheet میں محفوظ ہو گئی!**\n"
                    f"• ٹرانزیکشن ID: `{created.id}`\n"
                    f"• کسٹمر: `{created.customer_id}` | گاڑی: {created.vehicle_number or 'N/A'}\n"
                    f"• رقم: **PKR {created.amount:,.2f}**\n"
                    f"• اسٹیٹس: **{created.status.value}**"
                ),
                "data": created.model_dump(mode="json"),
            }

        if action_type == "ADD_PAYMENT_SLIP":
            cust_id = str(pending_action.get("customer_id") or "").strip()
            amount_dec = Decimal(str(pending_action.get("amount_pkr") or "0")).quantize(Decimal("0.01"))
            bank_name = str(pending_action.get("bank_name") or "Bank Transfer")
            tid = str(pending_action.get("transaction_id") or f"SLIP-{uuid.uuid4().hex[:6].upper()}")
            date_str = str(pending_action.get("date") or datetime.utcnow().strftime("%Y-%m-%d"))
            notes = str(pending_action.get("notes") or "AI Assistant Payment Slip")
            now_iso = datetime.utcnow().isoformat()

            existing_rcpts = sheets_service.read_records("ReceiptQueue")
            existing_nums = [
                int(r["id"].split("-")[1])
                for r in existing_rcpts
                if r.get("id", "").startswith("RCPT-") and r.get("id", "").split("-")[1].isdigit()
            ]
            rcpt_id = f"RCPT-{max(existing_nums, default=0) + 1:03d}"

            # Strict RBAC: Fueler can ONLY submit PENDING_VERIFICATION
            if is_admin_or_manager and amount_dec > Decimal("0") and cust_id not in ("", "UNREGISTERED"):
                receipt_status = ReceiptStatus.APPROVED.value
                payment_txn = ledger_service.create_transaction(
                    TransactionCreate(
                        customer_id=cust_id,
                        type=TransactionType.PAYMENT,
                        amount=amount_dec,
                        description=f"Verified payment via {bank_name} (TID: {tid})",
                        slip_number=tid,
                        idempotency_key=f"ai-pay-{tid}",
                    ),
                    actor_name=actor_name,
                    actor_role="MANAGER",
                )
                resulting_txn_id = payment_txn.id
            else:
                receipt_status = ReceiptStatus.PENDING_VERIFICATION.value
                resulting_txn_id = ""

            sheets_service.append_record("ReceiptQueue", {
                "id": rcpt_id,
                "customer_id": cust_id,
                "claimed_amount": str(amount_dec),
                "payment_date": date_str,
                "channel": bank_name,
                "transaction_reference": tid,
                "receipt_image_url": "",
                "notes": notes,
                "status": receipt_status,
                "resulting_txn_id": resulting_txn_id,
            })

            sheets_service.log_payment_slip(
                slip_id=rcpt_id,
                customer_id=cust_id,
                sender_phone=actor_name,
                amount_pkr=str(amount_dec),
                bank_name=bank_name,
                tid=tid,
                receipt_date=date_str,
                media_id="",
                status="Approved" if receipt_status == ReceiptStatus.APPROVED.value else "Pending Verification",
                extraction_source="dashboard_assistant",
                notes=notes,
                submitted_at=now_iso,
            )

            audit_service.log_event(
                action=AuditAction.APPROVE if receipt_status == ReceiptStatus.APPROVED.value else AuditAction.CREATE,
                entity_type="RECEIPT",
                entity_id=rcpt_id,
                actor_name=actor_name,
                actor_role=user_role,
                details=f"Assistant payment slip {rcpt_id}: PKR {amount_dec} via {bank_name} ({receipt_status})",
                details_ur=f"اسسٹنٹ کے ذریعے ادائیگی رسید {rcpt_id} ({receipt_status}) درج کی گئی",
            )

            return {
                "intent": "ADD_PAYMENT_SLIP",
                "role": user_role,
                "requires_confirmation": False,
                "confirmed": True,
                "reply": (
                    f"✅ **ادائیگی رسید Google Sheet میں محفوظ ہو گئی!**\n"
                    f"• رسید ID: `{rcpt_id}` | بینک: {bank_name} | TID: `{tid}`\n"
                    f"• رقم: **PKR {amount_dec:,.2f}**\n"
                    f"• اسٹیٹس: **{receipt_status}**"
                    + (f" (Transaction: `{resulting_txn_id}`)" if resulting_txn_id else "")
                ),
                "data": {
                    "receipt_id": rcpt_id,
                    "status": receipt_status,
                    "resulting_transaction_id": resulting_txn_id or None,
                },
            }

        raise ValueError(f"Unsupported confirmation action_type: '{action_type}'")


dashboard_assistant_service = DashboardAssistantService()
