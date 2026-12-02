"""
Gemini Vision Service for Gujjar Petrolium Kot Gujjran.
Extracts structured payment slip fields (Amount in PKR, Bank Name, Transaction ID / TID)
from WhatsApp payment receipt images and PDFs.
"""

import base64
import json
import logging
import re
from decimal import Decimal
from typing import Any, Dict, Optional

import requests

from app.core.config import settings

logger = logging.getLogger(__name__)

_GEMINI_MODEL = "gemini-2.5-flash"
_GEMINI_ENDPOINT = (
    f"https://generativelanguage.googleapis.com/v1beta/models/{_GEMINI_MODEL}:generateContent"
)

_AMOUNT_RE = re.compile(r"(?:PKR|Rs\.?|Rs|Amount|Total)?\s*[:\-]?\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d{3,7}(?:\.\d{1,2})?)", re.IGNORECASE)
_TID_RE = re.compile(r"(?:TID|Trx\s*ID|Transaction\s*ID|Ref(?:erence)?\s*(?:No|ID|#)?|Raast\s*ID)\s*[:\-#]?\s*([A-Za-z0-9\-]{5,30})", re.IGNORECASE)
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


def _normalize_amount(raw: Any) -> str:
    if raw is None:
        return "0.00"
    cleaned = re.sub(r"[^\d.]", "", str(raw))
    if not cleaned:
        return "0.00"
    try:
        val = Decimal(cleaned).quantize(Decimal("0.01"))
        return str(val) if val > Decimal("0.00") else "0.00"
    except Exception:
        return "0.00"


def _extract_from_text_fallback(text: str) -> Dict[str, str]:
    amount_pkr = "0.00"
    bank_name = ""
    transaction_id = ""

    if text:
        for label, pattern in _BANK_PATTERNS:
            if pattern.search(text):
                bank_name = label
                break

        tid_match = _TID_RE.search(text)
        if tid_match:
            transaction_id = tid_match.group(1).strip()

        for m in _AMOUNT_RE.finditer(text):
            candidate = _normalize_amount(m.group(1))
            if Decimal(candidate) > Decimal("0.00"):
                amount_pkr = candidate
                break

    return {
        "amount_pkr": amount_pkr,
        "bank_name": bank_name,
        "transaction_id": transaction_id,
        "extraction_source": "caption_fallback",
    }


class GeminiVisionService:
    """Extracts Amount (PKR), Bank Name, and TID from payment slip media via Gemini Vision."""

    def extract_payment_slip(
        self,
        media_bytes: Optional[bytes],
        mime_type: str = "image/jpeg",
        caption: str = "",
    ) -> Dict[str, str]:
        """
        Pass payment slip image/PDF bytes to Gemini Vision when GEMINI_API_KEY is available.
        Falls back safely to caption regex parsing if media or API key is unavailable.
        """
        fallback = _extract_from_text_fallback(caption)
        api_key = (settings.GEMINI_API_KEY or "").strip()

        if not api_key or not media_bytes:
            return fallback

        encoded_data = base64.b64encode(media_bytes).decode("ascii")
        prompt = (
            "You are a Pakistani bank payment receipt parser for Gujjar Petrolium. "
            "Extract ONLY valid JSON with keys: "
            '"amount_pkr" (numeric string like "25000.00" or "0.00" if unreadable), '
            '"bank_name" (e.g. "Meezan Bank", "HBL", "Easypaisa", "JazzCash", or ""), '
            '"transaction_id" (the TID / Reference / Raast ID string, or ""). '
            "Do not include markdown fences or any extra commentary."
        )
        if caption:
            prompt += f"\nUser caption context: {caption}"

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
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }

        try:
            resp = requests.post(
                _GEMINI_ENDPOINT,
                params={"key": api_key},
                json=payload,
                timeout=15.0,
            )
            if resp.status_code >= 400:
                logger.warning("Gemini Vision API error (%d); using fallback extraction.", resp.status_code)
                return fallback

            body = resp.json()
            candidates = body.get("candidates") or []
            if not candidates:
                return fallback

            parts = (candidates[0].get("content") or {}).get("parts") or []
            raw_text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE).strip()

            parsed = json.loads(raw_text)
            amount_pkr = _normalize_amount(parsed.get("amount_pkr"))
            bank_name = str(parsed.get("bank_name") or "").strip() or fallback["bank_name"]
            transaction_id = str(parsed.get("transaction_id") or "").strip() or fallback["transaction_id"]

            if amount_pkr == "0.00" and fallback["amount_pkr"] != "0.00":
                amount_pkr = fallback["amount_pkr"]

            return {
                "amount_pkr": amount_pkr,
                "bank_name": bank_name,
                "transaction_id": transaction_id,
                "extraction_source": "gemini_vision",
            }
        except Exception as exc:
            logger.warning("Gemini Vision extraction failed (%s); using caption fallback.", exc)
            return fallback


gemini_vision_service = GeminiVisionService()
