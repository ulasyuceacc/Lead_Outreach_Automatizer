"""CSV & Excel (.xlsx) Lead/Decision-Maker Importer with generic email filtering & deduplication."""

from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from sqlalchemy.orm import Session

from ..models import Lead, VerifiedEmailCache


GENERIC_PREFIXES = (
    "info", "bilgi", "iletisim", "contact", "destek", "support", "ofis", "office",
    "satis", "sales", "muhasebe", "ik", "hr", "kvkk", "admin", "webmaster",
    "hello", "merhaba", "genel", "sekreter", "musteri", "pazarlama", "marketing",
    "destek", "servis", "teklif",
)


def is_generic_email(email: str) -> bool:
    if not email or "@" not in email:
        return True
    local = email.split("@", 1)[0].lower().strip()
    return any(
        local == g or local.startswith(g + ".") or local.startswith(g + "_") or local.startswith(g + "-")
        for g in GENERIC_PREFIXES
    )


def _pick(row: dict[str, Any], *keys: str) -> str:
    low_map = {str(k).strip().lower(): ("" if v is None else str(v).strip()) for k, v in row.items() if k is not None}
    for k in keys:
        val = low_map.get(k.lower(), "")
        if val:
            return val
    return ""


def _parse_int(val: str) -> int:
    d = re.sub(r"[^\d]", "", val or "")
    return int(d) if d else 0


def _read_rows_from_bytes(filename: str, content: bytes) -> list[dict[str, Any]]:
    ext = Path(filename).suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        ws = wb.active
        it = ws.iter_rows(values_only=True)
        headers = [str(h).strip() if h is not None else "" for h in next(it, [])]
        rows = []
        for vals in it:
            if not any(vals):
                continue
            rows.append({headers[i]: (vals[i] if i < len(vals) else "") for i in range(len(headers)) if headers[i]})
        return rows

    # CSV
    for enc in ("utf-8-sig", "utf-8", "cp1254", "latin-1"):
        try:
            text = content.decode(enc)
            return list(csv.DictReader(io.StringIO(text)))
        except UnicodeDecodeError:
            continue
    return []


def import_leads_from_bytes(
    db: Session,
    *,
    filename: str,
    content: bytes,
    exclude_generic_emails: bool = True,
) -> dict[str, Any]:
    rows = _read_rows_from_bytes(filename, content)
    existing_emails = {e[0].lower() for e in db.query(Lead.email).all() if e[0]}
    cache_map = {
        c.email.lower(): (c.status, c.subresult, c.verified_at)
        for c in db.query(VerifiedEmailCache).all()
    }

    imported = 0
    skipped_generic = 0
    skipped_duplicate = 0
    skipped_no_email = 0

    for r in rows:
        email = _pick(r, "e-posta", "eposta", "email", "email address", "work_email", "e-postalar").lower()
        # Handle comma-separated email lists (from company sheets) by picking best non-generic first
        if "," in email:
            parts = [p.strip() for p in email.split(",") if "@" in p]
            personal = [p for p in parts if not is_generic_email(p)]
            email = personal[0] if personal else (parts[0] if parts else "")

        if not email or "@" not in email:
            skipped_no_email += 1
            continue

        generic = is_generic_email(email)
        if exclude_generic_emails and generic:
            skipped_generic += 1
            continue

        if email in existing_emails:
            skipped_duplicate += 1
            continue

        first = _pick(r, "first name", "first_name")
        last = _pick(r, "last name", "last_name")
        full_name = _pick(r, "karar verici adı", "karar verici", "full name", "name", "ad soyad") or f"{first} {last}".strip()
        company = _pick(r, "şirket adı", "işletme", "company name", "company", "ad")
        if not full_name:
            full_name = "(Yetkili)"
        role = _pick(r, "rol / unvan", "rol", "title", "job title", "headline")
        sector = _pick(r, "sektör", "sektor", "industry")
        city = _pick(r, "şehir", "sehir", "company city", "person city", "city")
        score = _parse_int(_pick(r, "şirket puanı", "puan", "score"))
        phone = _pick(r, "telefon", "phone", "company phone number", "mobile phone")
        linkedin = _pick(r, "linkedin", "linkedin url", "person linkedin url")
        website = _pick(r, "web sitesi", "web", "company website", "website")
        cloud_mail = _pick(r, "bulut mail", "bulut mail (mx)")
        notes = _pick(r, "önemli notlar", "onemli notlar", "notlar", "puan / elenme açıklaması")

        cached_mv = cache_map.get(email)
        db.add(
            Lead(
                full_name=full_name,
                company_name=company or "(İşletme)",
                role=role,
                email=email,
                email_type="Genel Kurumsal" if generic else "Doğrudan Kişisel",
                phone=phone,
                linkedin_url=linkedin,
                website=website,
                sector=sector,
                city=city,
                score=score,
                cloud_mail=cloud_mail,
                notes=notes,
                source_file=filename,
                mv_status=cached_mv[0] if cached_mv else "unverified",
                mv_subresult=cached_mv[1] if cached_mv else "",
                mv_verified_at=cached_mv[2] if cached_mv else None,
            )
        )
        existing_emails.add(email)
        imported += 1

    db.commit()
    return {
        "filename": filename,
        "total_rows": len(rows),
        "imported": imported,
        "skipped_generic": skipped_generic,
        "skipped_duplicate": skipped_duplicate,
        "skipped_no_email": skipped_no_email,
    }


def import_leads_from_path(db: Session, path: Path, *, exclude_generic_emails: bool = True) -> dict[str, Any]:
    return import_leads_from_bytes(
        db,
        filename=path.name,
        content=path.read_bytes(),
        exclude_generic_emails=exclude_generic_emails,
    )
