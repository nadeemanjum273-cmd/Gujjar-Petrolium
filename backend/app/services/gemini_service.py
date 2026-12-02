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


gemini_vision_service = GeminiVisionService()
