"""
Gujjar Petrolium Kot Gujjran — Smart Intent & Khata Lookup Assistant Service.
Follows the strict conversation decision tree in natural Urdu and Roman Urdu:
  (a) Vehicle / Khata / Fueling Queries (extracts vehicle plate, account ID, or name -> Sheet lookup)
  (b) Live Fuel Rates Inquiry (reads Fuel_Rates tab in Google Sheets with safe defaults)
  (c) Bank Account / Payment Details (ONLY when explicitly requested)
  (d) Payment Slip Image / PDF Processing (Meta Graph media download -> Gemini Vision -> Payment_Slips tab)
"""

import re
import uuid
import logging
from datetime import datetime
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.core.config import settings
from app.core.constants import (
    CustomerStatus,
    ReceiptStatus,
    AuditAction,
    TransactionType,
    DEFAULT_BANK_ACCOUNTS,
)
from app.services.sheets import sheets_service
from app.services.customer_service import customer_service
from app.services.ledger_service import ledger_service
from app.services.gemini_service import gemini_vision_service

logger = logging.getLogger(__name__)

_URDU_SCRIPT_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")

_STOP_LATIN_RE = re.compile(r"\b(stop|unsubscribe|opt[\s-]?out|band\s+karo|band\s+kardo|roko)\b", re.IGNORECASE)
_START_LATIN_RE = re.compile(r"\b(start|subscribe|opt[\s-]?in|shuru|chalu|on\s+karo)\b", re.IGNORECASE)

# Explicit-only bank account / payment details trigger
_BANK_LATIN_RE = re.compile(
    r"\b("
    r"bank\s*account|bank\s*details?|bank\s*info|account\s*number|account\s*no|acct\s*no|"
    r"iban|payment\s*details?|payment\s*method|payment\s*account|"
    r"meezan|hbl|raast|jazz\s*cash|easy\s*paisa|"
    r"pay\s+(?:my\s+)?bill|bill\s+pay|payment\s+karni|bill\s+jama|paise\s+bhejn[ea]"
    r")\b",
    re.IGNORECASE,
)

# Vehicle / Khata / Fueling intents
_KHATA_LATIN_RE = re.compile(
    r"\b(ledger|khata|khaata|udhar|udhaar|udhhar|balance|bal|hisab|hisaab|baqaya|baqya|baqi|due|dues|credit|limit|statement|outstanding|payable|kharcha)\b",
    re.IGNORECASE,
)
_FUELING_LATIN_RE = re.compile(
    r"\b(fueling|fuelling|refuel|refueling|krwni|karwani|karwana|dalwana|dalwani|bharwana|bharwani|chahiye|chaiye|tracker|tractor|harvester|truck|gaari|gari|vehicle|tanki|tank)\b",
    re.IGNORECASE,
)
_RATE_LATIN_RE = re.compile(
    r"\b(rate|rates|price|prices|qeemat|qimat|kimat|bhav|bhaw|petrol|super|diesel|hsd|mobil|lubricant|oil|fuel|liter|litre|kitne\s+ka|kitny\s+ka|kya\s+rate|kia\s+rate)\b",
    re.IGNORECASE,
)
_EXPLICIT_RATE_LATIN_RE = re.compile(
    r"\b(rate|rates|price|prices|qeemat|qimat|kimat|bhav|bhaw|kitne\s+ka|kitny\s+ka|kya\s+rate|kia\s+rate)\b",
    re.IGNORECASE,
)

# Station info (location, timings, manager contact — WITHOUT bank details)
_STATION_LATIN_RE = re.compile(
    r"\b(location|address|map|directions|kahan|kidhar|timing|timings|hours|open|close|khula|contact|manager|asad|pump\s+info|station\s+info)\b",
    re.IGNORECASE,
)
_HELP_LATIN_RE = re.compile(r"\b(help|menu|commands|madad|guide|options)\b", re.IGNORECASE)
_GREETING_LATIN_RE = re.compile(
    r"\b(salam|salaam|assalam(?:[\s-]*o[\s-]*alaikum)?|assalamu[\s-]*alaikum|aoa|hello|hi|hey)\b",
    re.IGNORECASE,
)

# Entity extraction regexes
_ACCOUNT_ID_RE = re.compile(r"\b(CUST-\d{1,5})\b", re.IGNORECASE)
_VEHICLE_RE = re.compile(r"\b([A-Za-z]{2,7})[\s-]?(\d{2,5})\b")
_VEHICLE_PREFIX_STOPWORDS = {"PKR", "USD", "CUST", "RCPT", "TXN", "REM", "AUD", "SLIP", "WAMID", "HTTP", "HTTPS"}
_NAME_EXTRACT_RE = re.compile(
    r"(?:mra\s+name|mera\s+name|mera\s+naam|my\s+name\s+is|name\s+is|naam)\s+([A-Za-z\u0600-\u06FF]{2,25}(?:\s+[A-Za-z\u0600-\u06FF]{2,25})?)",
    re.IGNORECASE,
)
_NAME_TRAILING_STOPWORDS = {"ha", "hai", "he", "hun", "hoon", "hy", "sahab", "sb", "from", "and", "or", "tracker", "tractor", "vehicle"}


def is_urdu_script(text: str) -> bool:
    """Return True if the message contains Urdu/Arabic script characters."""
    return bool(_URDU_SCRIPT_RE.search(text or ""))


def _contains_any(text: str, terms: Tuple[str, ...]) -> bool:
    return any(term in text for term in terms)


def _normalize_plate(plate: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", plate or "").upper()


def extract_vehicle_numbers(text: str) -> List[str]:
    """Extract Pakistani vehicle plate numbers such as 'GAL 73937', 'GLT-4412', 'Tractor-04'."""
    found: List[str] = []
    seen_norm = set()
    for match in _VEHICLE_RE.finditer(text or ""):
        prefix = match.group(1)
        digits = match.group(2)
        if prefix.upper() in _VEHICLE_PREFIX_STOPWORDS:
            continue
        display = f"{prefix.upper()} {digits}" if " " in match.group(0) else f"{prefix.upper()}-{digits}" if "-" in match.group(0) else f"{prefix.upper()} {digits}"
        norm = _normalize_plate(display)
        if norm not in seen_norm:
            seen_norm.add(norm)
            found.append(display)
    return found


def extract_account_id(text: str) -> Optional[str]:
    m = _ACCOUNT_ID_RE.search(text or "")
    return m.group(1).upper() if m else None


def extract_customer_name(text: str) -> Optional[str]:
    m = _NAME_EXTRACT_RE.search(text or "")
    if not m:
        return None
    words = m.group(1).strip().split()
    cleaned = []
    for w in words:
        if w.lower() in _NAME_TRAILING_STOPWORDS:
            break
        cleaned.append(w)
    if not cleaned:
        return None
    return " ".join(w.capitalize() if w.isascii() else w for w in cleaned)


def _get_settings_map() -> Dict[str, str]:
    try:
        rows = sheets_service.read_records("Settings")
        return {
            str(r.get("key", "")).strip().lower(): str(r.get("value", "")).strip()
            for r in rows
            if r.get("key")
        }
    except Exception as exc:
        logger.warning("Failed to read Settings sheet for assistant; using defaults: %s", exc)
        return {}


def _format_rate(raw_value: Optional[str], fallback: str) -> str:
    candidate = (raw_value or fallback).strip()
    try:
        cleaned = re.sub(r"[^\d.]", "", candidate)
        return f"{Decimal(cleaned):,.2f}" if cleaned else fallback
    except Exception:
        return fallback


def get_fuel_rates(settings_map: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """
    Fetch live fuel rates from `Fuel_Rates` tab in Google Sheets.
    Falls back gracefully to `Settings` tab and configured defaults if `Fuel_Rates` is empty/absent.
    """
    rates = {
        "petrol": _format_rate(None, settings.DEFAULT_PETROL_RATE_PKR),
        "diesel": _format_rate(None, settings.DEFAULT_DIESEL_RATE_PKR),
        "mobil": _format_rate(None, settings.DEFAULT_MOBIL_RATE_PKR),
    }

    # 1. Primary source: Fuel_Rates tab
    fuel_rows = sheets_service.read_optional_records("Fuel_Rates")
    if fuel_rows:
        for row in fuel_rows:
            ftype = str(row.get("fuel_type") or row.get("item") or row.get("name") or "").lower()
            raw_rate = row.get("rate_pkr") or row.get("rate") or row.get("price_pkr") or row.get("price")
            if not raw_rate:
                continue
            if "petrol" in ftype or "super" in ftype:
                rates["petrol"] = _format_rate(str(raw_rate), rates["petrol"])
            elif "diesel" in ftype or "hsd" in ftype:
                rates["diesel"] = _format_rate(str(raw_rate), rates["diesel"])
            elif "mobil" in ftype or "lubricant" in ftype or "oil" in ftype:
                rates["mobil"] = _format_rate(str(raw_rate), rates["mobil"])
        return rates

    # 2. Fallback: Settings sheet
    smap = settings_map if settings_map is not None else _get_settings_map()
    rates["petrol"] = _format_rate(
        smap.get("petrol_rate") or smap.get("super_petrol_rate") or smap.get("petrol_price"),
        rates["petrol"],
    )
    rates["diesel"] = _format_rate(
        smap.get("diesel_rate") or smap.get("hsd_rate") or smap.get("diesel_price"),
        rates["diesel"],
    )
    rates["mobil"] = _format_rate(
        smap.get("mobil_rate") or smap.get("mobil_oil_rate") or smap.get("lubricant_rate"),
        rates["mobil"],
    )
    return rates


def get_station_metadata(settings_map: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Fetch pump metadata and bank payment details."""
    smap = settings_map if settings_map is not None else _get_settings_map()
    contact_phone = smap.get("contact_phone", "").strip()
    if not contact_phone or contact_phone == "+923000000000":
        contact_phone = smap.get("manager_phone", "").strip() or "Pump Office / Manager"

    return {
        "business_name": smap.get("business_name") or settings.BUSINESS_NAME,
        "business_name_ur": smap.get("business_name_ur") or settings.BUSINESS_NAME_UR,
        "manager_name": smap.get("manager_name") or settings.MANAGER_NAME,
        "location": smap.get("location") or "Kot Gujjran, Punjab, Pakistan",
        "location_ur": smap.get("location_ur") or "کوٹ گجراں، پنجاب، پاکستان",
        "timings_en": smap.get("operating_hours") or smap.get("timings") or "Open 24/7 (Rozana 24 ghante)",
        "timings_ur": smap.get("operating_hours_ur") or "روزانہ 24 گھنٹے کھلا ہے",
        "contact_phone": contact_phone,
        "bank_accounts": DEFAULT_BANK_ACCOUNTS,
    }


def _build_fuel_rates_reply(rates: Dict[str, str], urdu: bool) -> str:
    if urdu:
        return (
            f"⛽ *{settings.BUSINESS_NAME_UR} — آج کے فیول ریٹس*\n"
            f"• سپر پیٹرول (Super Petrol): PKR {rates['petrol']} / لیٹر\n"
            f"• ہائی اسپیڈ ڈیزل (HSD): PKR {rates['diesel']} / لیٹر\n"
            f"• موبل آئل (Mobil Lubricant): PKR {rates['mobil']} / لیٹر\n\n"
            f"معیاری اور پورا پیمانہ پیٹرول و ڈیزل روزانہ 24 گھنٹے دستیاب ہے۔"
        )
    return (
        f"⛽ *{settings.BUSINESS_NAME} — Aaj ke Fuel Rates*\n"
        f"• Super Petrol: PKR {rates['petrol']} / Liter\n"
        f"• High Speed Diesel (HSD): PKR {rates['diesel']} / Liter\n"
        f"• Mobil Oil (Lubricant): PKR {rates['mobil']} / Liter\n\n"
        f"Miyaari aur poora paimana fuel 24 ghante dastiyab hai. Khata check karne ke liye apna gaari number ya 'KHATA' likhein."
    )


def _build_bank_details_reply(info: Dict[str, Any], urdu: bool) -> str:
    banks_lines_ur = [
        f"• {acct.get('bank_name_ur') or acct['bank_name']}: `{acct['account_number']}` ({acct['account_title']})"
        for acct in info["bank_accounts"]
    ]
    banks_lines_roman = [
        f"• {acct['bank_name']}: `{acct['account_number']}` ({acct['account_title']})"
        for acct in info["bank_accounts"]
    ]

    if urdu:
        return (
            f"🏦 *{info['business_name_ur']} — بینک ادائیگی کی تفصیلات:*\n"
            + "\n".join(banks_lines_ur)
            + "\n\nادائیگی کے بعد رسید کی تصویر یا PDF اسی واٹس ایپ پر بھیج دیں تاکہ تصدیق ہو سکے۔ شکریہ!"
        )
    return (
        f"🏦 *{info['business_name']} — Bank Payment Details:*\n"
        + "\n".join(banks_lines_roman)
        + "\n\nPayment karne ke baad slip ki photo ya PDF isi WhatsApp par bhej dein taake tasdeeq ho sake. Shukriya!"
    )


def _build_station_info_reply(info: Dict[str, Any], urdu: bool) -> str:
    """Station location, timings, and manager contact (intentionally excludes bank account numbers)."""
    if urdu:
        return (
            f"📍 *{info['business_name_ur']}*\n"
            f"• مقام: {info['location_ur']}\n"
            f"• اوقاتِ کار: {info['timings_ur']}\n"
            f"• مجاز منیجر: {info['manager_name']}\n"
            f"• رابطہ: {info['contact_phone']}\n\n"
            f"فیول ریٹس کے لیے 'ریٹ' یا کھاتہ چیک کرنے کے لیے گاڑی نمبر لکھیں۔"
        )
    return (
        f"📍 *{info['business_name']}*\n"
        f"• Location: {info['location']}\n"
        f"• Timings: {info['timings_en']}\n"
        f"• Manager: {info['manager_name']}\n"
        f"• Contact: {info['contact_phone']}\n\n"
        f"Fuel rates ke liye 'Petrol rate' ya khata check karne ke liye apna gaari number likhein."
    )


def _build_help_reply(urdu: bool, greeting: bool = False) -> str:
    if urdu:
        header = (
            f"السلام علیکم! *{settings.BUSINESS_NAME_UR}* میں خوش آمدید۔\n"
            if greeting
            else f"*{settings.BUSINESS_NAME_UR}* — کسٹمر اسسٹنٹ:\n"
        )
        return (
            f"{header}"
            f"آپ درج ذیل معلومات حاصل کر سکتے ہیں:\n"
            f"1️⃣ گاڑی یا کھاتہ چیک کرنے / فیولنگ کے لیے اپنا *گاڑی نمبر* یا *کھاتہ* لکھیں\n"
            f"2️⃣ آج کے فیول ریٹس جاننے کے لیے لکھیں: *ریٹ* یا *پیٹرول/ڈیزل ریٹ*\n"
            f"3️⃣ پمپ کا پتہ اور ٹائمنگ جاننے کے لیے لکھیں: *لوکیشن* یا *ٹائمنگ*\n"
            f"4️⃣ بل ادائیگی کے بینک اکاؤنٹس کے لیے لکھیں: *بینک اکاؤنٹ*\n"
            f"5️⃣ ادائیگی کی رسید جمع کرانے کے لیے رسید کی *تصویر/PDF* بھیجیں"
        )

    header = (
        f"Assalam-o-Alaikum! *{settings.BUSINESS_NAME}* mein khush amdeed.\n"
        if greeting
        else f"*{settings.BUSINESS_NAME}* — Customer Assistant:\n"
    )
    return (
        f"{header}"
        f"Aap niche di gayi maloomat pooch sakte hain:\n"
        f"1️⃣ Gaari fueling ya khata check karne ke liye apna *Gaari Number* ya *Khata* likhein\n"
        f"2️⃣ Aaj ke fuel rates ke liye likhein: *Petrol rate* ya *Diesel rate*\n"
        f"3️⃣ Pump address aur timings ke liye likhein: *Location* ya *Timing*\n"
        f"4️⃣ Bill payment ke liye likhein: *Bank account*\n"
        f"5️⃣ Payment slip bhejne ke liye uski *photo/PDF* yahan send karein"
    )


def _lookup_customer_and_khata(
    account_id: Optional[str],
    vehicles: List[str],
    extracted_name: Optional[str],
    text_body: str,
    matched_phone_customer: Optional[Any],
) -> Tuple[Optional[Any], Optional[Dict[str, Any]], bool]:
    """
    Search Customers and optional Khata_Ledger tab by Account ID, Vehicle Number,
    Customer Name, or registered phone.
    Returns (customer_obj, khata_ledger_row, explicit_identifier_missed).
    """
    customers = customer_service.list_customers()
    explicit_identifier_given = bool(account_id or vehicles or extracted_name)

    # 1. Exact Account ID match
    if account_id:
        for cust in customers:
            if cust.id.upper() == account_id.upper():
                return cust, None, False

    # 2. Vehicle Number match in Customers
    if vehicles:
        target_norms = {_normalize_plate(v) for v in vehicles}
        for cust in customers:
            cust_norms = {_normalize_plate(cv) for cv in (cust.vehicle_numbers or [])}
            if target_norms & cust_norms:
                return cust, None, False

        # Also check optional Khata_Ledger tab if present in live Google Sheets
        khata_rows = sheets_service.read_optional_records("Khata_Ledger")
        for row in khata_rows:
            row_veh = _normalize_plate(str(row.get("vehicle_number") or row.get("vehicle_no") or row.get("vehicles") or ""))
            if row_veh and row_veh in target_norms:
                return None, row, False

    # 3. Customer Name match (explicit extracted name or direct name token overlap)
    if extracted_name:
        q_name = extracted_name.lower()
        for cust in customers:
            if q_name in cust.name.lower() or (cust.name_ur and extracted_name in cust.name_ur):
                return cust, None, False
    else:
        # Score customers by matching distinctive name tokens so multi-word queries resolve accurately
        text_lower = text_body.lower()
        ignore_tokens = {"khan", "sons", "goods", "transport", "service", "services", "demo", "khata", "btain", "batao", "batain"}
        best_cust = None
        best_score = 0
        for cust in customers:
            clean_name = re.sub(r"\(demo\)", "", cust.name, flags=re.IGNORECASE).strip()
            tokens = [t.lower() for t in re.split(r"[\s\-()]+", clean_name) if len(t) >= 4 and t.lower() not in ignore_tokens]
            score = sum(1 for tok in tokens if re.search(rf"\b{re.escape(tok)}\b", text_lower))
            if score > best_score:
                best_score = score
                best_cust = cust
        if best_cust is not None and best_score > 0:
            return best_cust, None, False

    # 4. If user explicitly supplied a vehicle/account/name and it wasn't found, do NOT substitute phone customer
    if explicit_identifier_given:
        return None, None, True

    # 5. Otherwise fall back to phone-matched registered customer
    if matched_phone_customer:
        return matched_phone_customer, None, False

    return None, None, False


class GujjarAssistantService:
    """Smart WhatsApp conversational assistant for Gujjar Petrolium Kot Gujjran."""

    def handle_inbound_message(
        self,
        message_payload: Dict[str, Any],
        sender_phone: str,
        matched_customer: Optional[Any],
        media_downloader: Optional[Callable[[str], Tuple[Optional[bytes], Optional[str]]]] = None,
    ) -> Dict[str, Any]:
        """
        Process an inbound WhatsApp message via the 4-branch decision tree and return reply + metadata.
        """
        msg_type = str(message_payload.get("type", "")).strip().lower()

        # =====================================================================
        # Branch (d): Payment Slip Image / PDF Processing
        # =====================================================================
        if msg_type in ("image", "document"):
            media_info = message_payload.get(msg_type, {}) or {}
            media_id = str(media_info.get("id", "")).strip()
            mime_type = str(media_info.get("mime_type") or ("application/pdf" if msg_type == "document" else "image/jpeg"))
            caption = (media_info.get("caption") or "").strip()
            urdu = is_urdu_script(caption)

            media_bytes: Optional[bytes] = None
            if media_id and media_downloader:
                media_bytes, downloaded_mime = media_downloader(media_id)
                if downloaded_mime:
                    mime_type = downloaded_mime

            extracted = gemini_vision_service.extract_payment_slip(
                media_bytes=media_bytes,
                mime_type=mime_type,
                caption=caption,
            )

            # Strict payment receipt check: reject random posters/ads/non-receipts immediately
            if not extracted.get("is_valid_payment_receipt", False):
                rejection_reason = str(extracted.get("rejection_reason") or "Not a valid payment receipt.")
                logger.info(
                    "Rejected non-receipt media '%s' from %s (%s)",
                    media_id,
                    sender_phone,
                    rejection_reason,
                )
                reply_text = (
                    "معذرت! یہ بینک ٹرانسفر یا ادائیگی کی رسید نہیں لگ رہی۔ "
                    "برائے مہربانی میزان بینک، ایچ بی ایل، جیز کیش یا ایزی پیسہ کی اصل ادائیگی کی رسید کی صاف تصویر بھیجیں۔"
                    if urdu
                    else
                    "Maaf kijiyega, yeh bank transfer ya payment receipt nahi lag rahi. "
                    "Baraye meherbani Meezan Bank, HBL, JazzCash ya EasyPaisa ki asal payment slip ki saaf tasveer bhejein."
                )
                return {
                    "action": "INVALID_RECEIPT_REJECTED",
                    "media_id": media_id,
                    "rejection_reason": rejection_reason,
                    "extracted": extracted,
                    "reply_text": reply_text,
                }

            amount_pkr = str(extracted.get("amount_pkr_str") or extracted.get("amount_pkr") or "0.00")
            try:
                amount_dec = Decimal(re.sub(r"[^\d.]", "", amount_pkr) or "0.00").quantize(Decimal("0.01"))
            except Exception:
                amount_dec = Decimal("0.00")
            amount_pkr = str(amount_dec)

            bank_name = str(extracted.get("bank_name") or "").strip()
            tid = str(extracted.get("transaction_id") or "").strip()
            receipt_date = str(extracted.get("date") or "").strip()
            extraction_source = str(extracted.get("extraction_source") or "gemini_vision")

            cust_id = matched_customer.id if matched_customer else f"UNREG-{sender_phone}"

            try:
                existing_rcpts = sheets_service.read_records("ReceiptQueue")
                existing_nums = [
                    int(r["id"].split("-")[1])
                    for r in existing_rcpts
                    if r.get("id", "").startswith("RCPT-") and r.get("id", "").split("-")[1].isdigit()
                ]
                next_num = max(existing_nums, default=0) + 1
                rcpt_id = f"RCPT-{next_num:03d}"

                now_iso = datetime.utcnow().isoformat()
                rcpt_entry = {
                    "id": rcpt_id,
                    "customer_id": cust_id,
                    "claimed_amount": amount_pkr,
                    "payment_date": receipt_date or now_iso,
                    "channel": bank_name or "WHATSAPP",
                    "transaction_reference": tid or f"WA-MEDIA-{media_id}",
                    "receipt_image_url": f"https://graph.facebook.com/{settings.WHATSAPP_API_VERSION}/{media_id}",
                    "notes": caption or "رسید بذریعہ واٹس ایپ",
                    "status": ReceiptStatus.PENDING_VERIFICATION.value,
                }
                sheets_service.append_record("ReceiptQueue", rcpt_entry)

                # Log into Payment_Slips tab as Pending Verification
                sheets_service.log_payment_slip(
                    slip_id=rcpt_id,
                    customer_id=cust_id,
                    sender_phone=sender_phone,
                    amount_pkr=amount_pkr,
                    bank_name=bank_name or "Unknown",
                    tid=tid or f"WA-MEDIA-{media_id}",
                    receipt_date=receipt_date or now_iso[:10],
                    media_id=media_id,
                    status="Pending Verification",
                    extraction_source=extraction_source,
                    notes=caption or "WhatsApp Payment Slip",
                    submitted_at=now_iso,
                )

                # Record in AuditLog
                sheets_service.append_record("AuditLog", {
                    "id": f"AUD-{uuid.uuid4().hex[:8].upper()}",
                    "timestamp": now_iso,
                    "actor_name": f"WHATSAPP-{cust_id}",
                    "actor_role": "CUSTOMER",
                    "action": AuditAction.CREATE.value,
                    "entity_type": "PAYMENT_SLIP",
                    "entity_id": rcpt_id,
                    "details": f"Verified WhatsApp receipt {rcpt_id}: PKR {amount_pkr}, Bank={bank_name or 'N/A'}, TID={tid or 'N/A'}",
                    "details_ur": f"واٹس ایپ رسید {rcpt_id} ({bank_name or 'بینک'} - PKR {amount_pkr}) تصدیق کے لیے درج کی گئی",
                })
            except Exception as exc:
                logger.error("Google Sheets error while saving verified payment slip from %s: %s", sender_phone, exc, exc_info=True)
                err_reply = (
                    "معذرت! آپ کی رسید کی تصدیق ہو گئی تھی مگر سسٹم ریکارڈ میں محفوظ کرتے وقت تکنیکی خرابی پیش آئی۔ "
                    f"برائے مہربانی منیجر {settings.MANAGER_NAME} سے رابطہ کریں۔"
                    if urdu
                    else
                    "Maaf kijiyega! Aap ki payment slip record mein save karte waqt technical masla aaya hai. "
                    f"Baraye meherbani dobara bhejein ya Manager {settings.MANAGER_NAME} se rabta karein."
                )
                return {
                    "action": "RECEIPT_SHEET_ERROR",
                    "customer_id": cust_id,
                    "media_id": media_id,
                    "error": str(exc),
                    "reply_text": err_reply,
                }

            amt_display = f"PKR {amount_dec:,.2f}" if amount_dec > Decimal("0") else ("تصدیق طلب" if urdu else "Tasdeeq talab")
            bank_display = bank_name or ("واٹس ایپ رسید" if urdu else "Bank tasdeeq baqi")
            tid_display = tid or media_id or rcpt_id

            if urdu:
                reply_text = (
                    f"🧾 *ادائیگی کی رسید موصول ہو گئی ({rcpt_id})*\n"
                    f"• رقم: {amt_display}\n"
                    f"• بینک: {bank_display}\n"
                    f"• ٹرانزیکشن آئی ڈی (TID): {tid_display}\n"
                    f"• اسٹیٹس: Pending Verification\n\n"
                    f"ہماری انتظامیہ تصدیق کے بعد رقم آپ کے کھاتے میں جمع کر لے گی۔ شکریہ!\n"
                    f"— {settings.BUSINESS_NAME_UR}"
                )
            else:
                reply_text = (
                    f"🧾 *Payment Slip Mosool Ho Gayi ({rcpt_id})*\n"
                    f"• Amount: {amt_display}\n"
                    f"• Bank: {bank_display}\n"
                    f"• Transaction ID (TID): {tid_display}\n"
                    f"• Status: Pending Verification\n\n"
                    f"Manager {settings.MANAGER_NAME} tasdeeq ke baad raqam aap ke khate mein jama kar dein ge. Shukriya!\n"
                    f"— {settings.BUSINESS_NAME}"
                )

            return {
                "action": "RECEIPT_QUEUED",
                "receipt_id": rcpt_id,
                "customer_id": cust_id,
                "media_id": media_id,
                "extracted": extracted,
                "reply_text": reply_text,
            }

        # Ignore non-text events safely
        if msg_type != "text":
            logger.info("Ignoring unsupported inbound WhatsApp message type '%s' from %s", msg_type, sender_phone)
            return {"action": "IGNORED_UNSUPPORTED_TYPE", "message_type": msg_type, "reply_text": None}

        text_body = (message_payload.get("text", {}) or {}).get("body", "").strip()
        if not text_body:
            return {"action": "IGNORED_EMPTY_TEXT", "reply_text": None}

        urdu = is_urdu_script(text_body)
        settings_map = _get_settings_map()

        # Opt-out (STOP)
        if _STOP_LATIN_RE.search(text_body) or _contains_any(text_body, ("بند", "روکو", "میسج بند")):
            if matched_customer:
                cust_id = matched_customer.id
                sheets_service.update_cell_by_id("Customers", cust_id, "whatsapp_consent", "FALSE")
                try:
                    sheets_service.append_record("AuditLog", {
                        "id": f"AUD-{uuid.uuid4().hex[:8].upper()}",
                        "timestamp": datetime.utcnow().isoformat(),
                        "actor_name": f"CUSTOMER-{cust_id}",
                        "actor_role": "CUSTOMER",
                        "action": AuditAction.UPDATE.value,
                        "entity_type": "CUSTOMER",
                        "entity_id": cust_id,
                        "details": "Customer opted out of WhatsApp reminders (STOP command)",
                        "details_ur": "کسٹمر نے واٹس ایپ ریمائنڈرز بند کرنے کی درخواست کی (STOP)",
                    })
                except Exception:
                    pass

            reply = (
                "آپ کو واٹس ایپ وصولی ریمائنڈرز کی فہرست سے نکال دیا گیا ہے۔ "
                "دوبارہ فعال کرنے کے لیے کسی بھی وقت 'START' لکھ کر بھیجیں۔ شکریہ!"
                if urdu
                else
                "Aap ko WhatsApp recovery reminders ki list se nikal diya gaya hai. "
                "Dobara shuru karne ke liye kisi bhi waqt 'START' likh kar bhejein. Shukriya!"
            )
            return {"action": "OPT_OUT", "phone": sender_phone, "reply_text": reply}

        # Opt-in (START)
        if _START_LATIN_RE.search(text_body) or _contains_any(text_body, ("شروع", "چالو")):
            if matched_customer:
                cust_id = matched_customer.id
                sheets_service.update_cell_by_id("Customers", cust_id, "whatsapp_consent", "TRUE")
                try:
                    sheets_service.append_record("AuditLog", {
                        "id": f"AUD-{uuid.uuid4().hex[:8].upper()}",
                        "timestamp": datetime.utcnow().isoformat(),
                        "actor_name": f"CUSTOMER-{cust_id}",
                        "actor_role": "CUSTOMER",
                        "action": AuditAction.UPDATE.value,
                        "entity_type": "CUSTOMER",
                        "entity_id": cust_id,
                        "details": "Customer opted into WhatsApp notifications (START command)",
                        "details_ur": "کسٹمر نے واٹس ایپ اطلاعات فعال کیں (START)",
                    })
                except Exception:
                    pass

            reply = (
                "خوش آمدید! آپ کے نمبر پر گجر پیٹرولیم کی واٹس ایپ اطلاعات دوبارہ فعال کر دی گئی ہیں۔ شکریہ!"
                if urdu
                else
                f"Khush amdeed! Aap ke number par {settings.BUSINESS_NAME} ki WhatsApp maloomat dobara faal kar di gayi hain. Shukriya!"
            )
            return {"action": "OPT_IN", "phone": sender_phone, "reply_text": reply}

        # =====================================================================
        # Branch (c): Strict Bank Account / Payment Details (Explicit Only)
        # =====================================================================
        has_bank_request = bool(_BANK_LATIN_RE.search(text_body)) or _contains_any(
            text_body, ("بینک اکاؤنٹ", "اکاؤنٹ نمبر", "ادائیگی کی تفصیل", "بل جمع", "پیسے بھیجنے")
        )
        if has_bank_request:
            info = get_station_metadata(settings_map)
            return {
                "action": "BANK_DETAILS_SENT",
                "phone": sender_phone,
                "reply_text": _build_bank_details_reply(info, urdu),
            }

        # Extract entities for smart routing
        vehicles = extract_vehicle_numbers(text_body)
        account_id = extract_account_id(text_body)
        extracted_name = extract_customer_name(text_body)

        has_khata = bool(_KHATA_LATIN_RE.search(text_body)) or _contains_any(
            text_body, ("کھاتہ", "کھاتا", "ادھار", "بیلنس", "حساب", "بقایا", "باقی", "واجب الادا", "لمٹ", "کریڈٹ", "اسٹیٹمنٹ")
        )
        has_fueling = bool(_FUELING_LATIN_RE.search(text_body)) or _contains_any(
            text_body, ("فیولنگ", "ڈلوانا", "ڈلوانی", "بھروانا", "بھروانی", "ٹریکٹر", "گاڑی", "چاہیے")
        )
        has_explicit_rate = bool(_EXPLICIT_RATE_LATIN_RE.search(text_body)) or _contains_any(
            text_body, ("ریٹ", "قیمت", "بھاؤ", "کتنے کا")
        )
        has_rate = bool(_RATE_LATIN_RE.search(text_body)) or _contains_any(
            text_body, ("ریٹ", "قیمت", "بھاؤ", "پیٹرول", "پٹرول", "ڈیزل", "موبل", "تیل", "فیول", "لیٹر")
        )
        has_station = bool(_STATION_LATIN_RE.search(text_body)) or _contains_any(
            text_body, ("لوکیشن", "مقام", "پتہ", "ایڈریس", "کہاں", "کدھر", "ٹائمنگ", "وقت", "کھلا", "رابطہ")
        )
        has_help = bool(_HELP_LATIN_RE.search(text_body)) or _contains_any(text_body, ("مدد", "رہنمائی", "مینو"))
        has_greeting = bool(_GREETING_LATIN_RE.search(text_body)) or _contains_any(
            text_body, ("السلام علیکم", "اسلام علیکم", "سلام", "ہیلو")
        )

        # =====================================================================
        # Branch (b): Pure Fuel Rates Inquiry (No vehicle/khata/fueling order)
        # =====================================================================
        if has_explicit_rate and not (vehicles or account_id or has_khata or has_fueling):
            rates = get_fuel_rates(settings_map)
            return {
                "action": "FUEL_RATES_SENT",
                "phone": sender_phone,
                "rates": rates,
                "reply_text": _build_fuel_rates_reply(rates, urdu),
            }

        # =====================================================================
        # Branch (a): Vehicle / Khata / Fueling Query
        # =====================================================================
        found_cust, found_khata_row, explicit_missed = _lookup_customer_and_khata(
            account_id=account_id,
            vehicles=vehicles,
            extracted_name=extracted_name,
            text_body=text_body,
            matched_phone_customer=matched_customer,
        )

        is_vehicle_or_khata_query = bool(
            vehicles
            or account_id
            or has_khata
            or has_fueling
            or (found_cust is not None and not has_station and not has_rate)
            or (found_khata_row is not None)
        )

        if is_vehicle_or_khata_query:
            if found_cust is not None:
                cust_id = found_cust.id
                ledger = ledger_service.get_customer_ledger(cust_id)
                bal_pkr = f"PKR {ledger.outstanding_balance:,.2f}"
                limit_pkr = f"PKR {ledger.credit_limit:,.2f}"
                vehicles_str = ", ".join(found_cust.vehicle_numbers or []) or "N/A"

                # Last fueling entry
                sales = ledger_service.list_transactions(
                    customer_id=cust_id,
                    transaction_type=TransactionType.CREDIT_SALE,
                )
                last_sale = sales[-1] if sales else None
                if last_sale:
                    date_str = last_sale.transaction_date.strftime("%d-%b-%Y")
                    fuel_str = last_sale.fuel_type or "Fuel"
                    liters_str = f"{last_sale.liters} L" if last_sale.liters else ""
                    last_fuel_str = f"{date_str} — {fuel_str} {liters_str} (PKR {last_sale.amount:,.2f})".strip()
                else:
                    last_fuel_str = "کوئی پچھلی فیولنگ موجود نہیں" if urdu else "Koi pichli fueling entry maujood nahi"

                if urdu:
                    cust_name = found_cust.name_ur or found_cust.name
                    status_note = ""
                    if found_cust.status == CustomerStatus.BLOCKED:
                        status_note = "\n⚠️ نوٹ: کریڈٹ حد مکمل یا تاخیر کی وجہ سے ادھار عارضی طور پر بند ہے۔"
                    reply = (
                        f"📒 *محترم {cust_name} صاحب — کھاتہ تفصیل*\n"
                        f"• اکاؤنٹ / گاڑی آئی ڈی: {cust_id} ({vehicles_str})\n"
                        f"• موجودہ بقایا: {bal_pkr}\n"
                        f"• کریڈٹ حد (Limit): {limit_pkr}\n"
                        f"• آخری فیولنگ: {last_fuel_str}"
                        f"{status_note}\n\n"
                        f"آج کتنے لیٹر ڈیزل یا پیٹرول چاہیے؟"
                    )
                else:
                    status_note = ""
                    if found_cust.status == CustomerStatus.BLOCKED:
                        status_note = "\n⚠️ Note: Aap ka credit account filhal blocked hai."
                    reply = (
                        f"📒 *Mohtaram {found_cust.name} — Khata Summary*\n"
                        f"• Account / Vehicle ID: {cust_id} ({vehicles_str})\n"
                        f"• Mojooda Baqaya: {bal_pkr}\n"
                        f"• Credit Limit: {limit_pkr}\n"
                        f"• Last Fueling: {last_fuel_str}"
                        f"{status_note}\n\n"
                        f"Aaj kitne liter Diesel ya Petrol chahiye?"
                    )

                if has_explicit_rate:
                    rates = get_fuel_rates(settings_map)
                    reply = f"{reply}\n\n{_build_fuel_rates_reply(rates, urdu)}"

                return {"action": "LEDGER_SENT", "customer_id": cust_id, "reply_text": reply}

            if found_khata_row is not None:
                row_acc = found_khata_row.get("account_id") or found_khata_row.get("customer_id") or "N/A"
                row_veh = found_khata_row.get("vehicle_number") or found_khata_row.get("vehicle_no") or ", ".join(vehicles)
                row_name = found_khata_row.get("customer_name") or found_khata_row.get("name") or (extracted_name or "Customer")
                row_bal = found_khata_row.get("outstanding_balance") or found_khata_row.get("balance") or "0.00"
                row_lim = found_khata_row.get("credit_limit") or "N/A"
                row_last = found_khata_row.get("last_fueling") or "N/A"
                reply = (
                    f"📒 *Mohtaram {row_name} — Khata Summary*\n"
                    f"• Account / Vehicle ID: {row_acc} ({row_veh})\n"
                    f"• Mojooda Baqaya: PKR {row_bal}\n"
                    f"• Credit Limit: PKR {row_lim}\n"
                    f"• Last Fueling: {row_last}\n\n"
                    f"Aaj kitne liter Diesel ya Petrol chahiye?"
                )
                return {"action": "LEDGER_SENT", "customer_id": row_acc, "reply_text": reply}

            # Not Found in Khata record
            if vehicles or has_fueling or explicit_missed:
                veh_label = vehicles[0] if vehicles else (account_id or "")
                salutation_roman = f"Salam {extracted_name} sahab!" if extracted_name else "Salam!"
                salutation_ur = f"سلام {extracted_name} صاحب!" if extracted_name else "السلام علیکم!"

                if urdu:
                    target_ur = f"گاڑی نمبر {veh_label}" if veh_label else "آپ کا کھاتہ"
                    reply = (
                        f"{salutation_ur} {target_ur} ہمارے کھاتہ ریکارڈ میں موجود نہیں ہے۔ "
                        f"کیا آپ کیش/آن لائن ادائیگی پر فیولنگ کروانا چاہتے ہیں یا نیا کھاتہ اکاؤنٹ کھلوانا ہے؟ "
                        f"کتنے لیٹر ڈیزل/پیٹرول چاہیے؟"
                    )
                else:
                    target_roman = f"Gaari number {veh_label}" if veh_label else "Aap ka account"
                    reply = (
                        f"{salutation_roman} {target_roman} hamare Khata record mein maujood nahi hai. "
                        f"Kya aap cash/online payment par fueling karwana chahte hain ya naya khata account khulwana hai? "
                        f"Kitne liter Diesel/Petrol chahiye?"
                    )
                return {
                    "action": "VEHICLE_OR_KHATA_NOT_FOUND",
                    "vehicle": veh_label or None,
                    "customer_name": extracted_name,
                    "phone": sender_phone,
                    "reply_text": reply,
                }

            # Unregistered phone asking generically for LEDGER / balance without vehicle
            reply = (
                "معذرت! آپ کا یہ فون نمبر گجر پیٹرولیم کوٹ گجراں کے کسٹمر سسٹم میں رجسٹرڈ نہیں ہے۔ "
                f"برائے مہربانی اپنا گاڑی نمبر لکھیں یا کھاتہ کھولنے کے لیے منیجر {settings.MANAGER_NAME} سے رابطہ کریں۔"
                if urdu
                else
                f"Maazrat! Aap ka yeh phone number {settings.BUSINESS_NAME} ke khata system mein registered nahi hai. "
                f"Barae meherbani apna gaari number likhein ya khata khulwane ke liye Manager {settings.MANAGER_NAME} se rabta karein."
            )
            return {
                "action": "UNAUTHORIZED_LEDGER_REQUEST",
                "phone": sender_phone,
                "reply_text": reply,
            }

        # Fallback Fuel Rates if user just wrote "petrol" / "diesel"
        if has_rate:
            rates = get_fuel_rates(settings_map)
            return {
                "action": "FUEL_RATES_SENT",
                "phone": sender_phone,
                "rates": rates,
                "reply_text": _build_fuel_rates_reply(rates, urdu),
            }

        # Station location / timings (no bank details)
        if has_station:
            info = get_station_metadata(settings_map)
            return {
                "action": "STATION_INFO_SENT",
                "phone": sender_phone,
                "reply_text": _build_station_info_reply(info, urdu),
            }

        # Greeting / Help Fallback
        if has_greeting and not has_help:
            return {"action": "GREETING_SENT", "phone": sender_phone, "reply_text": _build_help_reply(urdu, greeting=True)}

        return {"action": "HELP_SENT", "phone": sender_phone, "reply_text": _build_help_reply(urdu, greeting=False)}


assistant_service = GujjarAssistantService()
