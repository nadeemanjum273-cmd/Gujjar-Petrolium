"""
Gujjar Petrolium Kot Gujjran — WhatsApp Conversational Assistant Service.
Handles inbound customer messages in natural Urdu and Roman Urdu for:
- Fuel rates (Super Petrol, High Speed Diesel, Mobil Oil)
- Customer credit / khata inquiries (strictly authenticated by registered phone)
- Station info (location, 24/7 timings, manager contact, bank payment accounts)
- Opt-out / Opt-in (STOP / START) and payment receipt slip intake
"""

import re
import uuid
import logging
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, Optional

from app.core.config import settings
from app.core.constants import CustomerStatus, ReceiptStatus, AuditAction
from app.services.sheets import sheets_service
from app.services.customer_service import customer_service
from app.services.ledger_service import ledger_service
from app.services.sample_data import SAMPLE_SETTINGS

logger = logging.getLogger(__name__)

_URDU_SCRIPT_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")

_STOP_LATIN_RE = re.compile(r"\b(stop|unsubscribe|opt[\s-]?out|band\s+karo|band\s+kardo|roko)\b", re.IGNORECASE)
_START_LATIN_RE = re.compile(r"\b(start|subscribe|opt[\s-]?in|shuru|chalu|on\s+karo)\b", re.IGNORECASE)

_KHATA_LATIN_RE = re.compile(
    r"\b(ledger|khata|khaata|udhar|udhaar|udhhar|balance|bal|hisab|hisaab|baqaya|baqya|baqi|due|dues|credit|limit|statement|outstanding|payable|kharcha)\b",
    re.IGNORECASE,
)
_RATE_LATIN_RE = re.compile(
    r"\b(rate|rates|price|prices|qeemat|qimat|kimat|bhav|bhaw|petrol|super|diesel|hsd|mobil|lubricant|oil|fuel|liter|litre|kitne\s+ka|kitny\s+ka|kya\s+rate|kia\s+rate)\b",
    re.IGNORECASE,
)
_EXPLICIT_RATE_LATIN_RE = re.compile(
    r"\b(rate|rates|price|prices|qeemat|qimat|kimat|bhav|bhaw|kitne\s+ka|kitny\s+ka)\b",
    re.IGNORECASE,
)
_STATION_LATIN_RE = re.compile(
    r"\b(station|pump|location|address|map|directions|kahan|kidhar|timing|timings|hours|open|close|khula|contact|phone|number|manager|asad|bank|iban|meezan|hbl|jazzcash|easypaisa|raast|info|details|about|maloomat)\b",
    re.IGNORECASE,
)
_HELP_LATIN_RE = re.compile(r"\b(help|menu|commands|madad|guide|options)\b", re.IGNORECASE)
_GREETING_LATIN_RE = re.compile(
    r"\b(salam|salaam|assalam(?:[\s-]*o[\s-]*alaikum)?|assalamu[\s-]*alaikum|aoa|hello|hi|hey)\b",
    re.IGNORECASE,
)


def is_urdu_script(text: str) -> bool:
    """Return True if the message contains Urdu/Arabic script characters."""
    return bool(_URDU_SCRIPT_RE.search(text or ""))


def _contains_any(text: str, terms: tuple[str, ...]) -> bool:
    return any(term in text for term in terms)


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
    """Fetch current fuel rates from Settings sheet with safe defaults."""
    smap = settings_map if settings_map is not None else _get_settings_map()
    petrol = _format_rate(
        smap.get("petrol_rate") or smap.get("super_petrol_rate") or smap.get("petrol_price"),
        settings.DEFAULT_PETROL_RATE_PKR,
    )
    diesel = _format_rate(
        smap.get("diesel_rate") or smap.get("hsd_rate") or smap.get("diesel_price"),
        settings.DEFAULT_DIESEL_RATE_PKR,
    )
    mobil = _format_rate(
        smap.get("mobil_rate") or smap.get("mobil_oil_rate") or smap.get("lubricant_rate"),
        settings.DEFAULT_MOBIL_RATE_PKR,
    )
    return {
        "petrol": petrol,
        "diesel": diesel,
        "mobil": mobil,
    }


def get_station_metadata(settings_map: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Fetch pump metadata and bank payment details."""
    smap = settings_map if settings_map is not None else _get_settings_map()
    contact_phone = smap.get("contact_phone", "").strip()
    if not contact_phone or contact_phone == "+923000000000":
        contact_phone = smap.get("manager_phone", "").strip() or "پمپ آفس / منیجر"

    return {
        "business_name": smap.get("business_name") or settings.BUSINESS_NAME,
        "business_name_ur": smap.get("business_name_ur") or settings.BUSINESS_NAME_UR,
        "manager_name": smap.get("manager_name") or settings.MANAGER_NAME,
        "location": smap.get("location") or "Kot Gujjran, Punjab, Pakistan",
        "location_ur": smap.get("location_ur") or "کوٹ گجراں، پنجاب، پاکستان",
        "timings_en": smap.get("operating_hours") or smap.get("timings") or "Open 24/7 (Rozana 24 ghante)",
        "timings_ur": smap.get("operating_hours_ur") or "روزانہ 24 گھنٹے کھلا ہے",
        "contact_phone": contact_phone,
        "bank_accounts": SAMPLE_SETTINGS.bank_accounts,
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
        f"Miyaari aur poora paimana fuel 24 ghante dastiyab hai. Khata check karne ke liye 'KHATA' likhein."
    )


def _build_station_info_reply(info: Dict[str, Any], urdu: bool) -> str:
    banks_lines_ur = []
    banks_lines_roman = []
    for acct in info["bank_accounts"]:
        banks_lines_ur.append(f"  - {acct.bank_name_ur or acct.bank_name}: `{acct.account_number}` ({acct.account_title})")
        banks_lines_roman.append(f"  - {acct.bank_name}: `{acct.account_number}` ({acct.account_title})")

    if urdu:
        contact_line = info["contact_phone"]
        return (
            f"📍 *{info['business_name_ur']}*\n"
            f"• مقام: {info['location_ur']}\n"
            f"• اوقاتِ کار: {info['timings_ur']}\n"
            f"• مجاز منیجر: {info['manager_name']}\n"
            f"• رابطہ: {contact_line}\n\n"
            f"🏦 *بینک ادائیگی کے اکاؤنٹس:*\n"
            + "\n".join(banks_lines_ur)
            + "\n\nادائیگی کے بعد رسید کی تصویر یا PDF اسی نمبر پر بھیجیں۔ شکریہ!"
        )

    contact_line = (
        info["contact_phone"]
        if info["contact_phone"] != "پمپ آفس / منیجر"
        else "Pump Office / Manager se rabta karein"
    )
    return (
        f"📍 *{info['business_name']}*\n"
        f"• Location: {info['location']}\n"
        f"• Timings: {info['timings_en']}\n"
        f"• Manager: {info['manager_name']}\n"
        f"• Contact: {contact_line}\n\n"
        f"🏦 *Bank Payment Accounts:*\n"
        + "\n".join(banks_lines_roman)
        + "\n\nPayment karne ke baad slip ki photo ya PDF isi WhatsApp par bhej dein. Shukriya!"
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
            f"1️⃣ فیول ریٹس جاننے کے لیے لکھیں: *ریٹ* یا *پیٹرول/ڈیزل ریٹ*\n"
            f"2️⃣ اپنا کھاتہ اور بقایا دیکھنے کے لیے لکھیں: *کھاتہ* یا *LEDGER*\n"
            f"3️⃣ پمپ کا پتہ، ٹائمنگ اور بینک تفصیلات کے لیے لکھیں: *پمپ معلومات* یا *بینک*\n"
            f"4️⃣ ادائیگی کی رسید جمع کرانے کے لیے رسید کی *تصویر* بھیجیں\n"
            f"5️⃣ ریمائنڈرز بند کرنے کے لیے *STOP* لکھیں"
        )

    header = (
        f"Assalam-o-Alaikum! *{settings.BUSINESS_NAME}* mein khush amdeed.\n"
        if greeting
        else f"*{settings.BUSINESS_NAME}* — Customer Assistant:\n"
    )
    return (
        f"{header}"
        f"Aap niche di gayi maloomat pooch sakte hain:\n"
        f"1️⃣ Aaj ke fuel rates ke liye likhein: *Petrol rate* ya *Diesel rate*\n"
        f"2️⃣ Apna khata / baqaya dekhne ke liye likhein: *Khata* ya *Balance*\n"
        f"3️⃣ Station address, timings aur bank details ke liye likhein: *Location* ya *Bank*\n"
        f"4️⃣ Payment slip bhejne ke liye uski *photo/PDF* yahan send karein\n"
        f"5️⃣ Reminders band karne ke liye *STOP* likhein"
    )


class GujjarAssistantService:
    """Natural Urdu & Roman Urdu assistant for Gujjar Petrolium Kot Gujjran."""

    def handle_inbound_message(
        self,
        message_payload: Dict[str, Any],
        sender_phone: str,
        matched_customer: Optional[Any],
    ) -> Dict[str, Any]:
        """
        Process an inbound WhatsApp message and return the reply text and action metadata.
        Does not send outbound messages directly; the caller dispatches the reply.
        """
        msg_type = str(message_payload.get("type", "")).strip().lower()

        # Media intake (Payment Receipt Slip)
        if msg_type in ("image", "document"):
            media_info = message_payload.get(msg_type, {}) or {}
            media_id = media_info.get("id", "")
            caption = (media_info.get("caption") or "").strip()
            urdu = is_urdu_script(caption)

            cust_id = matched_customer.id if matched_customer else f"UNREG-{sender_phone}"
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
                "claimed_amount": "0.00",
                "payment_date": now_iso,
                "channel": "WHATSAPP",
                "transaction_reference": f"WA-MEDIA-{media_id}",
                "receipt_image_url": f"https://graph.facebook.com/{settings.WHATSAPP_API_VERSION}/{media_id}",
                "notes": caption or "رسید بذریعہ واٹس ایپ",
                "status": ReceiptStatus.PENDING_VERIFICATION.value,
            }
            sheets_service.append_record("ReceiptQueue", rcpt_entry)

            if urdu:
                reply_text = (
                    f"محترم کسٹمر، آپ کی ادائیگی کی رسید ({rcpt_id}) موصول ہو گئی ہے۔ "
                    "ہماری انتظامیہ تصدیق کے بعد رقم آپ کے کھاتے میں جمع کر لے گی۔ شکریہ!\n"
                    f"— {settings.BUSINESS_NAME_UR}"
                )
            else:
                reply_text = (
                    f"Mohtaram customer, aap ki payment slip ({rcpt_id}) mosool ho gayi hai. "
                    f"Manager {settings.MANAGER_NAME} tasdeeq ke baad raqam aap ke khate mein jama kar dein ge. Shukriya!\n"
                    f"— {settings.BUSINESS_NAME}"
                )

            return {
                "action": "RECEIPT_QUEUED",
                "receipt_id": rcpt_id,
                "customer_id": cust_id,
                "media_id": media_id,
                "reply_text": reply_text,
            }

        # Ignore non-text / system / reaction / unsupported events safely
        if msg_type != "text":
            logger.info("Ignoring unsupported inbound WhatsApp message type '%s' from %s", msg_type, sender_phone)
            return {"action": "IGNORED_UNSUPPORTED_TYPE", "message_type": msg_type, "reply_text": None}

        text_body = (message_payload.get("text", {}) or {}).get("body", "").strip()
        if not text_body:
            return {"action": "IGNORED_EMPTY_TEXT", "reply_text": None}

        urdu = is_urdu_script(text_body)
        settings_map = _get_settings_map()

        # 1. Opt-out (STOP)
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

        # 2. Opt-in (START)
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

        has_khata = bool(_KHATA_LATIN_RE.search(text_body)) or _contains_any(
            text_body, ("کھاتہ", "کھاتا", "ادھار", "بیلنس", "حساب", "بقایا", "باقی", "واجب الادا", "لمٹ", "کریڈٹ", "اسٹیٹمنٹ")
        )
        has_rate = bool(_RATE_LATIN_RE.search(text_body)) or _contains_any(
            text_body, ("ریٹ", "قیمت", "بھاؤ", "پیٹرول", "پٹرول", "ڈیزل", "موبل", "تیل", "فیول", "لیٹر")
        )
        has_explicit_rate = bool(_EXPLICIT_RATE_LATIN_RE.search(text_body)) or _contains_any(
            text_body, ("ریٹ", "قیمت", "بھاؤ", "کتنے کا")
        )
        has_station = bool(_STATION_LATIN_RE.search(text_body)) or _contains_any(
            text_body, ("پمپ", "اسٹیشن", "مقام", "پتہ", "ایڈریس", "لوکیشن", "کہاں", "کدھر", "ٹائمنگ", "وقت", "کھلا", "رابطہ", "فون", "نمبر", "منیجر", "بینک", "اکاؤنٹ", "معلومات")
        )
        has_help = bool(_HELP_LATIN_RE.search(text_body)) or _contains_any(text_body, ("مدد", "رہنمائی", "مینو"))
        has_greeting = bool(_GREETING_LATIN_RE.search(text_body)) or _contains_any(
            text_body, ("السلام علیکم", "اسلام علیکم", "سلام", "ہیلو")
        )

        # 3. Customer Credit / Khata Inquiry
        if has_khata:
            if not matched_customer:
                reply = (
                    "معذرت! آپ کا یہ فون نمبر گجر پیٹرولیم کوٹ گجراں کے کسٹمر سسٹم میں رجسٹرڈ نہیں ہے۔ "
                    f"کھاتہ کھولنے یا تفصیلات کے لیے منیجر {settings.MANAGER_NAME} سے رابطہ کریں۔"
                    if urdu
                    else
                    f"Maazrat! Aap ka yeh phone number {settings.BUSINESS_NAME} ke khata system mein registered nahi hai. "
                    f"Khata khulwane ya maloomat ke liye Manager {settings.MANAGER_NAME} se rabta karein."
                )
                return {
                    "action": "UNAUTHORIZED_LEDGER_REQUEST",
                    "phone": sender_phone,
                    "reply_text": reply,
                }

            cust_id = matched_customer.id
            ledger = ledger_service.get_customer_ledger(cust_id)
            bal_pkr = f"PKR {ledger.outstanding_balance:,.2f}"
            limit_pkr = f"PKR {ledger.credit_limit:,.2f}"
            avail_pkr = f"PKR {ledger.available_credit:,.2f}"

            if urdu:
                cust_name = matched_customer.name_ur or matched_customer.name
                status_note = ""
                if matched_customer.status == CustomerStatus.BLOCKED:
                    status_note = "\n⚠️ نوٹ: حد سے تجاوز یا تاخیر کی وجہ سے ادھار عارضی طور پر بند ہے۔ برائے مہربانی جلد ادائیگی فرمائیں۔"
                pending_note = (
                    f"\n• زیرِ تصدیق ادائیگیاں: {ledger.pending_payments_count} (PKR {ledger.pending_payments_amount:,.2f})"
                    if ledger.pending_payments_count > 0
                    else ""
                )
                reply = (
                    f"📒 *محترم {cust_name} صاحب — کھاتہ خلاصہ*\n"
                    f"• موجودہ بقایا: {bal_pkr}\n"
                    f"• کریڈٹ حد (Limit): {limit_pkr}\n"
                    f"• دستیاب کریڈٹ: {avail_pkr}\n"
                    f"• تاخیر: {ledger.days_overdue} دن"
                    f"{pending_note}"
                    f"{status_note}\n"
                    f"تفصیلی اسٹیٹمنٹ کے لیے پمپ تشریف لائیں یا رسید بھیجیں۔ شکریہ!"
                )
            else:
                cust_name = matched_customer.name
                status_note = ""
                if matched_customer.status == CustomerStatus.BLOCKED:
                    status_note = "\n⚠️ Note: Aap ka credit account filhal blocked hai. Barae meherbani baqaya jald clear karein."
                pending_note = (
                    f"\n• Pending Payments (Tasdeeq baqi): {ledger.pending_payments_count} (PKR {ledger.pending_payments_amount:,.2f})"
                    if ledger.pending_payments_count > 0
                    else ""
                )
                reply = (
                    f"📒 *Mohtaram {cust_name} — Khata Summary*\n"
                    f"• Mojooda Baqaya: {bal_pkr}\n"
                    f"• Credit Limit: {limit_pkr}\n"
                    f"• Dastiyab Credit: {avail_pkr}\n"
                    f"• Overdue Din: {ledger.days_overdue} din"
                    f"{pending_note}"
                    f"{status_note}\n"
                    f"Tafseeli statement ke liye pump tashreef layein ya payment slip bhejein. Shukriya!"
                )

            if has_explicit_rate:
                rates = get_fuel_rates(settings_map)
                reply = f"{reply}\n\n{_build_fuel_rates_reply(rates, urdu)}"

            return {"action": "LEDGER_SENT", "customer_id": cust_id, "reply_text": reply}

        # 4. Fuel Rates Inquiry
        if has_rate:
            rates = get_fuel_rates(settings_map)
            reply = _build_fuel_rates_reply(rates, urdu)
            return {"action": "FUEL_RATES_SENT", "phone": sender_phone, "rates": rates, "reply_text": reply}

        # 5. Station Info / Location / Timings / Bank Accounts
        if has_station:
            info = get_station_metadata(settings_map)
            reply = _build_station_info_reply(info, urdu)
            return {"action": "STATION_INFO_SENT", "phone": sender_phone, "reply_text": reply}

        # 6. Greeting / Help Fallback
        if has_greeting and not has_help:
            return {"action": "GREETING_SENT", "phone": sender_phone, "reply_text": _build_help_reply(urdu, greeting=True)}

        return {"action": "HELP_SENT", "phone": sender_phone, "reply_text": _build_help_reply(urdu, greeting=False)}


assistant_service = GujjarAssistantService()
