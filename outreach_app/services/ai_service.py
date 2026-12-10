"""Optional 1-click Gemini personalization for cold email drafts (preserves exact template structure & tone)."""

from __future__ import annotations

import requests

from ..config import BRAND_DOMAIN, BRAND_NAME, SENDER_NAME, load_gemini_api_key
from .name_gender import resolve_hitap


def personalize_draft_with_gemini(
    *,
    subject: str,
    body: str,
    contact_name: str,
    company_name: str,
    role: str,
    sector: str,
    city: str,
    notes: str,
) -> dict[str, str]:
    api_key = load_gemini_api_key()
    if not api_key:
        raise ValueError("GEMINI_API_KEY bulunamadı (.env içinde tanımlı olmalı).")

    hitap = resolve_hitap(contact_name, company_name)

    prompt = (
        "Sen deneyimli bir B2B kurucu ortaksın. Aşağıdaki mevcut soğuk e-posta taslağını, "
        "YAPISINI, TONUNU, UZUNLUĞUNU ve İMZASINI BOZMADAN yalnızca şirket bilgilerine göre hafifçe kişiselleştir.\n\n"
        "KESİN KURALLAR:\n"
        f"1. Konu satırını AYNEN koru: '{subject}'\n"
        f"2. İlk satır hitabı AYNEN şöyle olsun: 'Merhaba {hitap},'\n"
        f"3. Son imza bloğunu ('İyi çalışmalar,\\n{SENDER_NAME}\\n{BRAND_DOMAIN}') AYNEN koru.\n"
        f"4. E-postanın genel akışını ve {BRAND_NAME} tanımını bozma; yalnızca şirketle ilgili orta paragrafta "
        "(ve gerekirse 1 cümlede) verilen sektör/şehir/not bilgisinden somut 1 detay (ör. vinç filosu, şantiye, "
        "OSB üretimi, mekanik taahhüt, saha ekibi vb.) geçir.\n"
        "5. Asla yapay övgü ('yüksek müşteri memnuniyetinizi ilgiyle inceledik' gibi klişeler) yazma; "
        "doğal, kısa (90-115 kelime), sade ve net ol.\n\n"
        f"Kişi: {contact_name} ({role})\n"
        f"Şirket: {company_name} | Şehir: {city} | Sektör: {sector}\n"
        f"Şirket Notları: {notes}\n\n"
        f"Mevcut Gövde:\n{body}\n\n"
        "Sadece kişiselleştirilmiş e-posta gövdesini döndür (başka açıklama veya markdown ekleme)."
    )

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent?key={api_key}"
    resp = requests.post(
        url,
        json={"contents": [{"parts": [{"text": prompt}]}]},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    parts = data["candidates"][0]["content"].get("parts", [])
    text = "\n".join(p["text"] for p in parts if isinstance(p, dict) and p.get("text") and not p.get("thought")).strip()

    # Clean accidental code fences if any
    if text.startswith("```"):
        text = text.strip("`").strip()

    return {"subject": subject, "body": text or body}
