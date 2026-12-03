"""
Gemini Vision Service for Gujjar Petrolium Kot Gujjran.
Strictly validates whether an inbound WhatsApp image/PDF is a genuine payment receipt
and extracts Amount (PKR), Bank Name, Transaction ID (TID), and Date.
"""

import base64
import json
import logging
import re
from decimal import Decimal
from typing import Any, Dict, Optional

import requests

from app.core.config import settings
from app.core.constants import MessagingMode

logger = logging.getLogger(__name__)

_GEMINI_MODEL = "gemini-2.5-flash"
_GEMINI_ENDPOINT = (
    f"https://generativelanguage.googleapis.com/v1beta/models/{_GEMINI_MODEL}:generateContent"
)

_AMOUNT_RE = re.compile(
    r"(?:PKR|Rs\.?|Rs|Amount|Total)?\s*[:\-]?\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d{3,7}(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
_TID_RE = re.compile(
    r"(?:TID|Trx\s*ID|Transaction\s*ID|Ref(?:erence)?\s*(?:No|ID|#)?|Raast\s*ID)\s*[:\-#]?\s*([A-Za-z0-9\-]{5,30})",
    re.IGNORECASE,
)
_BANK_PATTERNS = [
    ("Meezan Bank", re.compile(r"\bmeezan\b", re.IGNORECASE)),
    ("HBL", re.compile(r"\b(hbl|habib\s*bank)\b", re.IGNORECASE)),
    ("JazzCash", re.compile(r"\bjazz\s*cash\b", re.IGNORECASE)),
    ("Easypaisa", re.compile(r"\beasy\s*paisa\b", re.IGNORECASE)),
    ("Bank Alfalah", re.compile(r"\balfalah\b", re.IGNORECASE)),
    ("UBL", re.compile(r"\b(ubl|united\s*bank)\b", re.IGNORECASE)),
    ("MCB", re.compile(r"\bmcb\b", re.IGNORECASE)),
    ("Allied Bank", re.compile(r"\b(abl|allied\s*bank)\b", re.IGNORECASE)),
    ("SadaPay", re.compile(r"\bsadapay\b", re.IGNORECASE)),
    ("NayaPay", re.compile(r"\bnayapay\b", re.IGNORECASE)),
    ("Raast", re.compile(r"\braast\b", re.IGNORECASE)),
]


def _normalize_amount(raw: Any) -> Decimal:
    if raw is None:
        return Decimal("0.00")
    cleaned = re.sub(r"[^\d.]", "", str(raw))
    if not cleaned:
        return Decimal("0.00")
    try:
        val = Decimal(cleaned).quantize(Decimal("0.01"))
        return val if val > Decimal("0.00") else Decimal("0.00")
    except Exception:
        return Decimal("0.00")


def _extract_caption_fallback(caption: str) -> Dict[str, Any]:
    """
    Caption-only fallback used ONLY in DRY_RUN unit tests when caption explicitly
    contains both a recognized bank/payment channel AND a positive amount.
    Never accepts random images or empty captions.
    """
    amount_val = Decimal("0.00")
    bank_name = ""
    transaction_id = ""

    if caption:
        for label, pattern in _BANK_PATTERNS:
            if pattern.search(caption):
                bank_name = label
                break

        tid_match = _TID_RE.search(caption)
        if tid_match:
            transaction_id = tid_match.group(1).strip()

        for m in _AMOUNT_RE.finditer(caption):
            candidate = _normalize_amount(m.group(1))
            if candidate > Decimal("0.00"):
                amount_val = candidate
                break

    is_dry_run_test_slip = (
        settings.MESSAGING_MODE == MessagingMode.DRY_RUN
        and bool(bank_name)
        and amount_val > Decimal("0.00")
    )

    return {
        "is_valid_payment_receipt": is_dry_run_test_slip,
        "rejection_reason": "" if is_dry_run_test_slip else "Image could not be verified as a bank transfer or payment receipt.",
        "amount_pkr": float(amount_val) if is_dry_run_test_slip else 0,
        "amount_pkr_str": str(amount_val),
        "bank_name": bank_name,
        "transaction_id": transaction_id,
        "date": "",
        "extraction_source": "dry_run_caption_fallback" if is_dry_run_test_slip else "rejected_unverified",
    }


class GeminiVisionService:
    """Validates and extracts structured receipt fields from payment slip media via Gemini Vision."""

    def extract_payment_slip(
        self,
        media_bytes: Optional[bytes],
        mime_type: str = "image/jpeg",
        caption: str = "",
    ) -> Dict[str, Any]:
        """
        Send image/PDF bytes to Gemini Vision with strict receipt validation JSON schema:
        {
          "is_valid_payment_receipt": true/false,
          "rejection_reason": "...",
          "amount_pkr": 0,
          "bank_name": "...",
          "transaction_id": "...",
          "date": "..."
        }
        Fails closed (is_valid_payment_receipt=False) if media is missing or image is not a real payment slip.
        """
        api_key = (settings.GEMINI_API_KEY or "").strip()

        if not media_bytes or not api_key:
            if not media_bytes:
                logger.warning("No media bytes available for payment receipt verification.")
            elif not api_key:
                logger.warning("GEMINI_API_KEY is not set; cannot run Gemini Vision receipt verification.")
            return _extract_caption_fallback(caption)

        encoded_data = base64.b64encode(media_bytes).decode("ascii")
        prompt = (
            "You are a strict financial receipt verifier for Gujjar Petrolium Kot Gujjran in Pakistan.\n"
            "Inspect the attached image/PDF carefully.\n"
            "Determine if it is a GENUINE bank transfer receipt, mobile wallet receipt "
            "(Meezan Bank, HBL, JazzCash, EasyPaisa, SadaPay, NayaPay, UBL, MCB, Allied Bank, Bank Alfalah, Raast), "
            "or official bank deposit/ATM transfer slip.\n"
            "REJECT (set is_valid_payment_receipt=false) for ANY non-receipt image such as: "
            "job posters/ads, social media banners, flyers, memes, selfies, vehicle photos, CNICs, or random text screenshots.\n\n"
            "Return ONLY valid JSON matching this exact schema:\n"
            "{\n"
            '  "is_valid_payment_receipt": true or false,\n'
            '  "rejection_reason": "short reason if false, empty string if true",\n'
            '  "amount_pkr": number (e.g. 25000 or 0 if invalid),\n'
            '  "bank_name": "e.g. Meezan Bank, HBL, JazzCash, EasyPaisa, or empty string",\n'
            '  "transaction_id": "TID / Reference / Raast ID string, or empty string",\n'
            '  "date": "YYYY-MM-DD or receipt date string, or empty string"\n'
            "}"
        )
        if caption:
            prompt += f"\nOptional user caption: {caption}"

        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {
                            "inline_data": {
                                "mime_type": mime_type or "image/jpeg",
                                "data": encoded_data,
                            }
                        },
                    ]
                }
            ],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
                "responseSchema": {
                    "type": "OBJECT",
                    "properties": {
                        "is_valid_payment_receipt": {"type": "BOOLEAN"},
                        "rejection_reason": {"type": "STRING"},
                        "amount_pkr": {"type": "NUMBER"},
                        "bank_name": {"type": "STRING"},
                        "transaction_id": {"type": "STRING"},
                        "date": {"type": "STRING"},
                    },
                    "required": [
                        "is_valid_payment_receipt",
                        "rejection_reason",
                        "amount_pkr",
                        "bank_name",
                        "transaction_id",
                        "date",
                    ],
                },
            },
        }

        try:
            resp = requests.post(
                _GEMINI_ENDPOINT,
                params={"key": api_key},
                json=payload,
                timeout=20.0,
            )
            if resp.status_code >= 400:
                logger.error("Gemini Vision API error (%d): %s", resp.status_code, resp.text[:300])
                return {
                    "is_valid_payment_receipt": False,
                    "rejection_reason": f"Gemini Vision API HTTP {resp.status_code}",
                    "amount_pkr": 0,
                    "amount_pkr_str": "0.00",
                    "bank_name": "",
                    "transaction_id": "",
                    "date": "",
                    "extraction_source": "gemini_error",
                }

            body = resp.json()
            candidates = body.get("candidates") or []
            if not candidates:
                return {
                    "is_valid_payment_receipt": False,
                    "rejection_reason": "Empty Gemini Vision response",
                    "amount_pkr": 0,
                    "amount_pkr_str": "0.00",
                    "bank_name": "",
                    "transaction_id": "",
                    "date": "",
                    "extraction_source": "gemini_empty",
                }

            parts = (candidates[0].get("content") or {}).get("parts") or []
            raw_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE).strip()

            parsed = json.loads(raw_text)
            is_valid = bool(parsed.get("is_valid_payment_receipt", False))
            rejection_reason = str(parsed.get("rejection_reason") or "").strip()
            amount_dec = _normalize_amount(parsed.get("amount_pkr"))
            bank_name = str(parsed.get("bank_name") or "").strip()
            transaction_id = str(parsed.get("transaction_id") or "").strip()
            receipt_date = str(parsed.get("date") or "").strip()

            # Extra sanity check: a valid payment slip should have a positive amount or bank/TID
            if is_valid and amount_dec <= Decimal("0.00") and not bank_name and not transaction_id:
                is_valid = False
                rejection_reason = rejection_reason or "No recognizable amount, bank, or transaction ID found."

            return {
                "is_valid_payment_receipt": is_valid,
                "rejection_reason": rejection_reason,
                "amount_pkr": float(amount_dec) if is_valid else 0,
                "amount_pkr_str": str(amount_dec) if is_valid else "0.00",
                "bank_name": bank_name,
                "transaction_id": transaction_id,
                "date": receipt_date,
                "extraction_source": "gemini_vision",
            }
        except Exception as exc:
            logger.error("Gemini Vision receipt verification failed: %s", exc, exc_info=True)
            return {
                "is_valid_payment_receipt": False,
                "rejection_reason": f"Verification error: {exc}",
                "amount_pkr": 0,
                "amount_pkr_str": "0.00",
                "bank_name": "",
                "transaction_id": "",
                "date": "",
                "extraction_source": "gemini_exception",
            }

    def parse_assistant_command(
        self,
        message: str = "",
        media_bytes: Optional[bytes] = None,
        media_mime_type: Optional[str] = None,
        audio_bytes: Optional[bytes] = None,
        audio_mime_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Multimodal Gemini intent + structured entity extractor for Dashboard AI Assistant.
        Supports Text, Voice/Audio upload, and Image (parchi/chit, meter, payment slip).
        Falls back cleanly to deterministic parsing if GEMINI_API_KEY is missing or offline.
        """
        clean_msg = (message or "").strip()
        api_key = (settings.GEMINI_API_KEY or "").strip()

        if api_key and (clean_msg or media_bytes or audio_bytes):
            prompt = (
                "You are the multimodal AI Pump Assistant parser for Gujjar Petrolium Kot Gujjran (Pakistan).\n"
                "Understand Urdu, Roman Urdu, and English text, voice audio, and images (handwritten fueling parchi/chit, "
                "dispenser meter reading, vehicle number plate, or bank payment slip).\n\n"
                "Classify the user request into ONE intent:\n"
                "- QUERY_KHATA: checking a customer's khata, balance, credit limit, vehicles, or status.\n"
                "- QUERY_PUMP_STATS: asking for today's total sales, total outstanding receivables, pump summary, revenue, pending receipts, or audit/overdue reports.\n"
                "- ADD_FUEL_ENTRY: recording a credit/cash fuel sale (diesel, petrol, mobil oil, liters, rate, vehicle, parchi/meter photo).\n"
                "- ADD_PAYMENT_SLIP: recording or verifying a bank transfer / JazzCash / EasyPaisa payment receipt.\n"
                "- GENERAL_HELP: greetings or unclear request.\n\n"
                "Return ONLY valid JSON with exact keys:\n"
                '{"intent": "...", "customer_query": "...", "vehicle_no": "...", "fuel_type": "Diesel|Petrol|Mobil|", '
                '"liters": 0, "rate": 0, "amount_pkr": 0, "date": "YYYY-MM-DD or empty", '
                '"bank_name": "...", "transaction_id": "...", "is_valid_payment_receipt": true/false, '
                '"transcribed_text": "...", "notes": "..."}'
            )
            if clean_msg:
                prompt += f"\nUser Text / Transcript: {clean_msg}"

            parts: list[Dict[str, Any]] = [{"text": prompt}]
            if media_bytes:
                parts.append({
                    "inline_data": {
                        "mime_type": media_mime_type or "image/jpeg",
                        "data": base64.b64encode(media_bytes).decode("ascii"),
                    }
                })
            if audio_bytes:
                parts.append({
                    "inline_data": {
                        "mime_type": audio_mime_type or "audio/webm",
                        "data": base64.b64encode(audio_bytes).decode("ascii"),
                    }
                })

            payload = {
                "contents": [{"parts": parts}],
                "generationConfig": {
                    "temperature": 0.0,
                    "responseMimeType": "application/json",
                    "responseSchema": {
                        "type": "OBJECT",
                        "properties": {
                            "intent": {"type": "STRING"},
                            "customer_query": {"type": "STRING"},
                            "vehicle_no": {"type": "STRING"},
                            "fuel_type": {"type": "STRING"},
                            "liters": {"type": "NUMBER"},
                            "rate": {"type": "NUMBER"},
                            "amount_pkr": {"type": "NUMBER"},
                            "date": {"type": "STRING"},
                            "bank_name": {"type": "STRING"},
                            "transaction_id": {"type": "STRING"},
                            "is_valid_payment_receipt": {"type": "BOOLEAN"},
                            "transcribed_text": {"type": "STRING"},
                            "notes": {"type": "STRING"},
                        },
                        "required": [
                            "intent",
                            "customer_query",
                            "vehicle_no",
                            "fuel_type",
                            "liters",
                            "rate",
                            "amount_pkr",
                            "date",
                            "bank_name",
                            "transaction_id",
                            "is_valid_payment_receipt",
                            "transcribed_text",
                            "notes",
                        ],
                    },
                },
            }

            try:
                resp = requests.post(
                    _GEMINI_ENDPOINT,
                    params={"key": api_key},
                    json=payload,
                    timeout=25.0,
                )
                if resp.status_code < 400:
                    body = resp.json()
                    cands = body.get("candidates") or []
                    if cands:
                        raw_parts = (cands[0].get("content") or {}).get("parts") or []
                        raw_txt = "".join(p.get("text", "") for p in raw_parts if isinstance(p, dict)).strip()
                        raw_txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_txt, flags=re.IGNORECASE).strip()
                        parsed = json.loads(raw_txt)
                        parsed["extraction_source"] = "gemini_multimodal"
                        return parsed
            except Exception as exc:
                logger.warning("Gemini multimodal command parse failed (%s); falling back to rules.", exc)

        return self._rule_based_command_parse(clean_msg, has_media=bool(media_bytes))

    def _rule_based_command_parse(self, text: str, has_media: bool = False) -> Dict[str, Any]:
        lower = text.lower()
        cust_id_m = re.search(r"\b(CUST-\d{1,5})\b", text, re.IGNORECASE)
        veh_m = re.search(r"\b([A-Za-z]{2,7})[\s-]?(\d{2,5})\b", text)
        vehicle_no = ""
        if veh_m and veh_m.group(1).upper() not in {"PKR", "CUST", "TXN", "RCPT"}:
            vehicle_no = f"{veh_m.group(1).upper()}-{veh_m.group(2)}"

        liters_m = re.search(r"(\d+(?:\.\d+)?)\s*(?:liters?|litres?|ltrs?|l\b|لیٹر)", text, re.IGNORECASE)
        rate_m = re.search(r"(?:rate|@|rs\.?|pkr)\s*(\d+(?:\.\d+)?)\s*(?:/l|per\s*liter)?", text, re.IGNORECASE)
        amt_m = re.search(r"(?:amount|total|pkr|rs\.?)\s*[:\-]?\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d{3,7}(?:\.\d{1,2})?)", text, re.IGNORECASE)

        liters = float(liters_m.group(1)) if liters_m else 0.0
        rate = float(rate_m.group(1)) if rate_m else 0.0
        amount_pkr = float(amt_m.group(1).replace(",", "")) if amt_m else 0.0

        fuel_type = ""
        if re.search(r"\b(diesel|hsd)\b|ڈیزل", text, re.IGNORECASE):
            fuel_type = "Diesel"
        elif re.search(r"\b(petrol|super)\b|پیٹرول|پٹرول", text, re.IGNORECASE):
            fuel_type = "Petrol"
        elif re.search(r"\b(mobil|lubricant|oil)\b|موبل", text, re.IGNORECASE):
            fuel_type = "Mobil"

        bank_name = ""
        for label, pat in _BANK_PATTERNS:
            if pat.search(text):
                bank_name = label
                break
        tid_m = _TID_RE.search(text)
        tid = tid_m.group(1) if tid_m else ""

        # Intent classification
        is_stats = bool(
            re.search(
                r"\b(total\s+sales|today'?s?\s+summary|pump\s+summary|revenue|receivables|overdue\s+report|audit|bank\s+balance|recovery\s+status|pending\s+receipts|daily\s+logs|summary)\b",
                lower,
            )
            or any(u in text for u in ("کل سیل", "مجموعی", "آج کا حساب", "ریونیو", "آڈٹ", "سمری"))
        )
        is_payment = bool(
            re.search(r"\b(payment\s+slip|verify\s+slip|verify\s+payment|receipt|bank\s+slip|paid|payment\s+entry|jama)\b", lower)
            or any(u in text for u in ("رسید", "ادائیگی", "جمع"))
        )
        is_fuel_entry = bool(
            (liters > 0 or (fuel_type and (amount_pkr > 0 or re.search(r"\b(add|record|entry|dal|fill|fueling|sale)\b|ڈال|اندراج", lower))))
        )
        is_khata = bool(
            re.search(r"\b(khata|balance|limit|check|status|account|vehicle)\b|کھاتہ|بیلنس|چیک", lower)
            or cust_id_m
            or vehicle_no
        )

        if is_payment or (has_media and not is_fuel_entry and (bank_name or tid)):
            intent = "ADD_PAYMENT_SLIP"
        elif is_fuel_entry:
            intent = "ADD_FUEL_ENTRY"
        elif is_stats:
            intent = "QUERY_PUMP_STATS"
        elif is_khata:
            intent = "QUERY_KHATA"
        else:
            intent = "GENERAL_HELP"

        customer_query = cust_id_m.group(1).upper() if cust_id_m else ""
        if not customer_query:
            # Extract probable customer name after "for", "of", or before "ka khata"
            for pat in [
                r"(?:for|of)\s+([A-Za-z][A-Za-z\s]{2,30}?)(?:\s+(?:vehicle|diesel|petrol|mobil|\d)|$)",
                r"^([A-Za-z][A-Za-z\s]{2,30}?)\s+(?:ka|ki|ke)\s+(?:khata|balance|limit|account)",
            ]:
                nm = re.search(pat, text, re.IGNORECASE)
                if nm:
                    customer_query = nm.group(1).strip()
                    break
            if not customer_query and intent == "QUERY_KHATA" and not vehicle_no:
                customer_query = text

        return {
            "intent": intent,
            "customer_query": customer_query,
            "vehicle_no": vehicle_no,
            "fuel_type": fuel_type,
            "liters": liters,
            "rate": rate,
            "amount_pkr": amount_pkr,
            "date": "",
            "bank_name": bank_name,
            "transaction_id": tid,
            "is_valid_payment_receipt": bool(bank_name or amount_pkr > 0),
            "transcribed_text": text,
            "notes": text,
            "extraction_source": "rule_fallback",
        }


gemini_vision_service = GeminiVisionService()
