"""Apollo / LeadMash CSV Importer, Company-Level Local Enricher (Web + DNS/MX), and 100-Point Scorer."""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Any

from .enricher import enrich_companies_batch
from .exporter import export_companies, export_cost_report, export_decision_makers
from .scorer import score_company
from .state_manager import OUTPUT_ROOT, StateManager, normalize_domain, normalize_email


GENERIC_EMAIL_PREFIXES = (
    "info", "bilgi", "iletisim", "contact", "destek", "support", "ofis", "office",
    "satis", "sales", "muhasebe", "ik", "hr", "kvkk", "admin", "webmaster",
    "hello", "merhaba", "genel", "sekreter", "musteri", "pazarlama", "marketing",
)


def _classify_email_type(email: str, status_raw: str) -> tuple[str, bool]:
    """Returns (label, is_personal_direct)."""
    if not email or "@" not in email:
        return "E-posta Yok", False
    local = email.split("@", 1)[0].lower().strip()
    is_generic = any(local == g or local.startswith(g + ".") or local.startswith(g + "_") or local.startswith(g + "-") for g in GENERIC_EMAIL_PREFIXES)
    if is_generic:
        return f"Genel Kurumsal ({status_raw})", False
    return f"Doğrudan Kişisel ({status_raw})", True


def _pick(row: dict[str, str], *candidates: str) -> str:
    lower_map = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
    for c in candidates:
        val = lower_map.get(c.lower(), "")
        if val:
            return val
    return ""


def _parse_int(val: str) -> int:
    digits = re.sub(r"[^\d]", "", val or "")
    return int(digits) if digits else 0


def _map_industry_to_gtm(industry: str) -> tuple[str, int]:
    low = (industry or "").lower()
    if any(k in low for k in ("construction", "civil engineering", "building materials", "architecture")):
        return "İnşaat, Müteahhitlik & Taahhüt", 8
    if any(k in low for k in ("electrical", "mechanical", "industrial engineering", "renewables", "utilities", "energy")):
        return "Elektrik, Mekanik (HVAC), Mühendislik & GES", 8
    if any(k in low for k in ("machinery", "mining", "metals", "manufacturing", "industrial automation", "steel")):
        return "Sanayi, İmalat & Demir-Çelik / Makine", 7
    if any(k in low for k in ("logistics", "supply chain", "transportation", "equipment")):
        return "İş Makinesi, Vinç Kiralama & Endüstriyel Servis", 6
    if any(k in low for k in ("telecommunications", "facilities", "environmental")):
        return "Altyapı, Hafriyat & Peyzaj Müteahhitliği", 5
    return (industry.strip() or "Sanayi & B2B"), 5


def process_apollo_csv(
    csv_path: Path,
    config: dict[str, Any],
    state: StateManager,
    *,
    batch_name: str | None = None,
    top_percent: float = 0.35,
    skip_seen_global: bool = True,
) -> dict[str, Any]:
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV dosyası bulunamadı: {csv_path}")

    slug = re.sub(r"[^a-z0-9_]+", "_", (batch_name or csv_path.stem).lower()).strip("_") or "apollo_batch"
    out_dir = OUTPUT_ROOT / slug
    out_dir.mkdir(parents=True, exist_ok=True)

    # Read CSV gracefully (UTF-8-SIG or fallback cp1254/latin1)
    rows: list[dict[str, str]] = []
    for enc in ("utf-8-sig", "utf-8", "cp1254", "latin-1"):
        try:
            with csv_path.open("r", encoding=enc, newline="") as f:
                rows = list(csv.DictReader(f))
            break
        except UnicodeDecodeError:
            continue

    print(f"\n{'=' * 70}")
    print(f"[LEAD ENGINE — APOLLO/LEADMASH CSV] Dosya: {csv_path.name} ({len(rows)} satır)")
    print(f"{'=' * 70}")

    # Group people by unique company (domain or normalized company name)
    companies_map: dict[str, dict[str, Any]] = {}
    people_by_comp: dict[str, list[dict[str, Any]]] = {}
    skipped_dup_emails = 0
    batch_seen_emails: set[str] = set()

    for r in rows:
        first = _pick(r, "first name", "first_name", "firstname")
        last = _pick(r, "last name", "last_name", "lastname")
        full_name = _pick(r, "full name", "name", "full_name") or f"{first} {last}".strip()
        title = _pick(r, "title", "job title", "job_title", "headline")
        email = normalize_email(_pick(r, "email", "email address", "work_email", "email_address", "personal email"))
        email_status_raw = _pick(r, "email status", "email_status", "verification_status") or "Apollo Verified"
        email_label, is_personal_email = _classify_email_type(email, email_status_raw)
        person_li = _pick(r, "linkedin url", "person linkedin url", "linkedin_url", "linkedin")
        phone = _pick(
            r,
            "mobile phone", "work direct phone", "company phone number",
            "corporate phone", "company phone", "first phone", "phone",
        )

        comp_name = _pick(r, "company name", "company", "company_name", "organization_name", "account name")
        website = _pick(r, "company website", "website", "organization_website_url", "company domain", "company_domain", "domain")
        comp_li = _pick(r, "company linkedin url", "organization_linkedin_url")
        industry = _pick(r, "industry", "company industry", "organization_industry")
        employees = _parse_int(
            _pick(r, "employee size", "# employees", "employees", "estimated num employees", "organization_num_employees", "company_size")
        )
        founded_year = _parse_int(_pick(r, "company founded year", "founded year", "founded_year"))
        city = _pick(r, "company city", "person city", "city", "company state", "person state", "state") or "Türkiye"
        address = _pick(r, "company address", "address", "company street") or city

        if not comp_name and not website:
            continue

        if email:
            if (skip_seen_global and state.is_email_seen(email)) or email in batch_seen_emails:
                skipped_dup_emails += 1
                continue
            batch_seen_emails.add(email)

        dom = normalize_domain(website) or (email.split("@", 1)[1] if email and "@" in email else "")
        comp_key = dom or comp_name.lower().strip()

        if comp_key not in companies_map:
            sector_name, gtm_pts = _map_industry_to_gtm(industry)
            companies_map[comp_key] = {
                "title": comp_name or dom,
                "categoryName": industry,
                "categories": [industry] if industry else [],
                "address": address,
                "phone": phone,
                "website": website or (f"https://{dom}" if dom else ""),
                "reviewsCount": 0,
                "totalScore": 0.0,
                "placeId": f"apollo:{comp_key}",
                "url": comp_li or "",
                "_sector_name": sector_name,
                "_gtm_priority_points": gtm_pts,
                "_city": city,
                "_employees": employees,
                "_founded_year": founded_year,
                "_company_linkedin": comp_li,
            }
            people_by_comp[comp_key] = []

        people_by_comp[comp_key].append(
            {
                "name": full_name or "(Yetkili)",
                "role": title or "Yönetici",
                "email": email,
                "email_status": email_label,
                "is_personal_email": is_personal_email,
                "phone": phone,
                "linkedin": person_li or comp_li,
            }
        )

    comp_keys = list(companies_map.keys())
    raw_comp_list = [companies_map[k] for k in comp_keys]
    print(f"[1/3] Tekil şirket: {len(raw_comp_list)} | Tekrar e-posta atlandı: {skipped_dup_emails}")
    print(f"[2/3] Yerel Web + DNS/MX zenginleştirme çalışıyor ({len(raw_comp_list)} şirket, $0.00 maliyet)...")

    # Fast high-concurrency crawl for large Apollo/LeadMash batches
    fast_mode = len(raw_comp_list) >= 300
    enr_map = enrich_companies_batch(
        raw_comp_list,
        config,
        max_workers=80 if fast_mode else 16,
        max_subpages=1 if fast_mode else 4,
        timeout=4.5 if fast_mode else 10.0,
        retries=0 if fast_mode else 1,
        progress_every=250 if fast_mode else 50,
    )

    scored_companies: list[dict[str, Any]] = []
    scored_by_key: dict[str, dict[str, Any]] = {}

    for idx, comp_key in enumerate(comp_keys):
        raw = raw_comp_list[idx]
        enr = enr_map.get(idx, {})
        people = people_by_comp[comp_key]

        # Inject Apollo-verified decision makers & LinkedIn into enrichment so scorer credits them
        enr["web_decision_makers"] = [
            {"name": p["name"], "role": p["role"], "source": "apollo"} for p in people[:3]
        ]
        if raw.get("_company_linkedin") and not enr.get("has_linkedin_link"):
            enr["has_linkedin_link"] = True
            enr["linkedin_url"] = raw["_company_linkedin"]
        apollo_emails = [p["email"] for p in people if p["email"]]
        enr["emails"] = sorted(set((enr.get("emails") or []) + apollo_emails))

        sc = score_company(raw, enr, raw["_city"], config)

        # Refine score with Apollo's authoritative employee count
        emp = int(raw.get("_employees") or 0)
        if emp >= 500 and not sc["disqualified"]:
            sc["disqualified"] = True
            sc["disqualify_reason"] = f"Büyük kurumsal ({emp} çalışan)"
            sc["puan"] = 0
            sc["segment"] = "Elenmiş"
            sc["onemli_notlar"] = f"ELENDİ: Büyük kurumsal ({emp} çalışan)"
        elif emp > 0 and not sc["disqualified"]:
            emp_note = f"Çalışan: {emp}"
            if 10 <= emp <= 150:
                sc["puan"] = min(100, sc["puan"] + 4)
            sc["onemli_notlar"] = f"{emp_note} | {sc['onemli_notlar']}"
            sc["segment"] = (
                "A-Tier (Sıcak)" if sc["puan"] >= 80
                else ("B-Tier (Yüksek)" if sc["puan"] >= 60 else ("C-Tier (Orta)" if sc["puan"] >= 40 else "D-Tier (Düşük Dijital İz)"))
            )

        scored_companies.append(sc)
        scored_by_key[comp_key] = sc

    comp_files = export_companies(scored_companies, out_dir, slug)

    # Build full scored decision-maker list (all eligible + Top 35% file)
    all_dm_rows: list[dict[str, Any]] = []
    for comp_key, people in people_by_comp.items():
        sc = scored_by_key[comp_key]
        if sc["disqualified"] or sc["puan"] <= 0:
            continue
        for p in people:
            if not p["email"]:
                continue
            all_dm_rows.append(
                {
                    "sirket_adi": sc["ad"],
                    "sektor": sc["sektor"],
                    "sehir": sc["sehir"],
                    "sirket_puani": sc["puan"],
                    "karar_verici_adi": p["name"],
                    "rol": p["role"],
                    "eposta": p["email"],
                    "eposta_durumu": p["email_status"],
                    "_is_personal": p["is_personal_email"],
                    "telefon": p["phone"] or sc["telefon"],
                    "linkedin": p["linkedin"],
                    "web": sc["web"],
                    "bulut_mail": sc["bulut_mail"],
                    "onemli_notlar": sc["onemli_notlar"],
                }
            )
            state.mark_email_seen(p["email"])

    # Prioritize direct personal emails + highest company score
    all_dm_rows.sort(key=lambda x: (x.get("_is_personal", False), x["sirket_puani"]), reverse=True)
    personal_dm_rows = [r for r in all_dm_rows if r.get("_is_personal", False)]
    top_count = max(1, int(len(all_dm_rows) * top_percent + 0.999)) if all_dm_rows else 0
    top_dm_rows = all_dm_rows[:top_count]

    dm_all_files = export_decision_makers(all_dm_rows, out_dir, f"{slug}_tum")
    dm_top_files = export_decision_makers(top_dm_rows, out_dir, slug)
    state.flush_seen()

    eligible_cnt = sum(1 for c in scored_companies if not c["disqualified"] and c["puan"] > 0)
    report = {
        "source": str(csv_path),
        "batch_name": slug,
        "counts": {
            "raw_csv_rows": len(rows),
            "unique_companies": len(scored_companies),
            "eligible_companies": eligible_cnt,
            "disqualified_companies": len(scored_companies) - eligible_cnt,
            "emailable_decision_makers_total": len(all_dm_rows),
            "top_35_percent_decision_makers": len(top_dm_rows),
            "skipped_duplicate_emails": skipped_dup_emails,
        },
        "costs_usd": {
            "apify_cost_usd": 0.0,
            "local_web_dns_enrichment_usd": 0.0,
            "total_engine_cost_usd": 0.0,
        },
        "files": {
            "companies_xlsx": str(comp_files["xlsx"]),
            "companies_csv": str(comp_files["csv"]),
            "decision_makers_top35_xlsx": str(dm_top_files["xlsx"]),
            "decision_makers_all_xlsx": str(dm_all_files["xlsx"]),
        },
    }
    report_path = export_cost_report(report, out_dir, slug)

    print(f"[3/3] TAMAMLANDI ($0.00 motor maliyeti):")
    print(f"      - Puanlanan geçerli şirket   : {eligible_cnt} / {len(scored_companies)}")
    print(f"      - Toplam e-postalı karar ver.: {len(all_dm_rows)}")
    print(f"      - En üst %{int(top_percent * 100)} karar verici     : {len(top_dm_rows)}")
    print(f"      - Şirketler Excel            : {comp_files['xlsx']}")
    print(f"      - Top %35 Karar Vericiler    : {dm_top_files['xlsx']}")
    print(f"      - Rapor                      : {report_path}")
    return report
