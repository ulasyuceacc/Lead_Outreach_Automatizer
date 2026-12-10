"""Deterministic 100-Point Lead Scoring Engine (6 Pillars + Auto-Disqualifiers + Notes Builder)."""

from __future__ import annotations

import re
from typing import Any

from .state_manager import normalize_phone


FREE_MAIL_DOMAINS = {"gmail.com", "hotmail.com", "outlook.com", "yahoo.com", "yandex.com", "live.com", "icloud.com"}
ROLE_EMAIL_PREFIXES = ("proje", "satinalma", "satin.alma", "teklif", "muhendislik", "teknik", "operasyon", "mudur", "yonetim")


def _is_turkish_mobile(phone: str | None) -> bool:
    d = normalize_phone(phone)
    return len(d) == 10 and d.startswith("5")


def score_company(
    raw: dict[str, Any],
    enr: dict[str, Any],
    city: str,
    config: dict[str, Any],
) -> dict[str, Any]:
    title = (raw.get("title") or "").strip()
    category = (raw.get("categoryName") or "").strip()
    categories_all = " ".join(raw.get("categories") or [])
    address = (raw.get("address") or "").strip()
    phone = (raw.get("phone") or raw.get("phoneUnformatted") or "").strip()
    website = (raw.get("website") or "").strip()
    reviews_count = int(raw.get("reviewsCount") or 0)
    rating = float(raw.get("totalScore") or 0.0)
    place_id = (raw.get("placeId") or "").strip()
    maps_url = (raw.get("url") or "").strip()

    sector_name = raw.get("_sector_name") or config["sectors"][0]["name"]
    gtm_pts = int(raw.get("_gtm_priority_points") or 3)

    meta_text = f"{title} {category} {categories_all} {address}".lower()
    kw = config["keywords"]

    # --- Disqualifier checks ---
    disqualified = False
    disqualify_reason = ""
    penalty = 0

    if raw.get("permanentlyClosed") or raw.get("temporarilyClosed"):
        disqualified = True
        disqualify_reason = "Kapalı işletme"

    if not disqualified:
        for ent in kw["enterprise_disqualifiers"]:
            if ent in title.lower():
                disqualified = True
                disqualify_reason = f"Kurumsal dev / kamu ({ent})"
                penalty -= 30
                break

    is_corp_entity = bool(re.search(r"\b(a\.ş\.?|ltd\.?|şti\.?|san\.?|tic\.?|müh\.?|grup|group)\b", title.lower()))
    has_strong_industrial_title = any(
        k in title.lower()
        for k in ("endüstriyel", "sanayi", "mühendislik", "taahhüt", "inşaat", "beton", "demir", "çelik", "metal", "makine", "makina", "vinç", "hafriyat", "enerji")
    )

    if not disqualified:
        b2c_hits = [b for b in kw["b2c_disqualifiers"] if b in meta_text]
        b2b_hits_meta = [b for b in kw["b2b_industrial"] if b in meta_text]
        b2b_hits_web = enr.get("matched_b2b_keywords") or []
        # Never wrongly disqualify a registered A.Ş./Ltd. or industrial company just because Google tagged it "nalbur"
        if b2c_hits and not (is_corp_entity and has_strong_industrial_title) and len(b2b_hits_meta) == 0 and len(b2b_hits_web) < 2:
            if not (b2c_hits == ["nalbur"] and (is_corp_entity or has_strong_industrial_title)):
                disqualified = True
                disqualify_reason = f"B2C / bireysel usta ({b2c_hits[0]})"
                penalty -= 50

    if not disqualified and not phone and not website and not (enr.get("emails") or []):
        disqualified = True
        disqualify_reason = "İletişim bilgisi yok"

    # Heavy ERP lock-in penalty (not full elimination, just flexibility penalty)
    heavy_erp_hits = enr.get("matched_heavy_erp") or []
    if heavy_erp_hits:
        penalty -= 15

    # --- Pillar 1: ICP Fit (22 pts) ---
    if is_corp_entity and enr.get("web_ok"):
        p1_scale = 10
    elif is_corp_entity:
        p1_scale = 7
    elif enr.get("web_ok"):
        p1_scale = 5
    else:
        p1_scale = 3

    all_b2b = set([k for k in kw["b2b_industrial"] if k in meta_text] + (enr.get("matched_b2b_keywords") or []))
    p1_b2b = 7 if len(all_b2b) >= 2 else (4 if len(all_b2b) == 1 else 0)

    has_projects_or_fleet = (
        len(enr.get("matched_momentum") or []) >= 2
        or has_strong_industrial_title
        or any(k in (enr.get("matched_b2b_keywords") or []) for k in ("iş makinesi", "vinç", "forklift", "jeneratör", "proje", "beton", "fabrika"))
    )
    p1_saha = 5 if (enr.get("web_ok") and has_projects_or_fleet) else (3 if has_projects_or_fleet else 0)
    pillar1 = min(22, p1_scale + p1_b2b + p1_saha)

    # --- Pillar 2: OSB / Büyük Sanayi Gücü & Sürekli İş İvmesi (18 pts) ---
    osb_in_addr = any(k in address.lower() for k in ("osb", "organize sanayi", "sanayi sitesi", "sanayi mah", "karosb", "eskipazar"))
    osb_exact_addr = ("organize sanayi" in address.lower()) or ("osb" in address.lower())
    osb_web = enr.get("matched_osb_refs") or []
    if len(osb_web) >= 2 or (osb_exact_addr and is_corp_entity):
        p2_osb = 7
    elif osb_in_addr or len(osb_web) == 1:
        p2_osb = 4
    else:
        p2_osb = 0

    mom_hits = enr.get("matched_momentum") or []
    p2_momentum = (
        5 if any(y in mom_hits for y in ("2025", "2026", "devam eden proje", "devreye alındı"))
        else (3 if len(mom_hits) >= 2 else (2 if enr.get("pages_crawled", 0) >= 3 else 0))
    )

    cert_hits = enr.get("matched_certifications") or []
    p2_cert = 4 if len(cert_hits) >= 2 else (2 if len(cert_hits) == 1 else 0)

    fair_hits = enr.get("matched_fairs_image") or []
    p2_image = 2 if len(fair_hits) >= 1 else 0
    pillar2 = min(18, p2_osb + p2_momentum + p2_cert + p2_image)

    # --- Pillar 3: Teknolojiye Açıklık, Dijital Olgunluk & Esneklik (18 pts) ---
    cloud_mail = enr.get("cloud_mail", "none")
    if cloud_mail in ("Google Workspace", "Microsoft 365"):
        p3_saas = 5
    elif cloud_mail in ("Yandex Kurumsal", "Zoho Mail", "Diğer/Kendi Sunucusu"):
        p3_saas = 3
    else:
        p3_saas = 0

    modern_signals = sum([
        bool(enr.get("has_whatsapp_widget")),
        bool(enr.get("has_quote_form")),
        bool(enr.get("has_modern_analytics")),
    ])
    p3_modern = 4 if modern_signals >= 2 else (2 if modern_signals == 1 else (1 if enr.get("ssl_ok") else 0))

    tech_team_hits = enr.get("matched_tech_team") or []
    if len(tech_team_hits) >= 2 or (enr.get("has_linkedin_link") and len(tech_team_hits) >= 1):
        p3_tech_team = 5
    elif enr.get("has_linkedin_link") or len(tech_team_hits) >= 1 or any(k in title.lower() for k in ("mühendislik", "otomasyon", "metalurji", "enerji")):
        p3_tech_team = 3
    elif enr.get("web_ok"):
        p3_tech_team = 1
    else:
        p3_tech_team = 0

    # Organizational agility: independent single-center SME (not locked into heavy ERP)
    p3_flex = 4 if (not heavy_erp_hits and "şube" not in title.lower()) else 1
    pillar3 = min(18, p3_saas + p3_modern + p3_tech_team + p3_flex)

    # --- Pillar 4: Ulaşılabilirlik & İletişim Kanalları (18 pts) ---
    has_mobile_or_wa = _is_turkish_mobile(phone) or bool(enr.get("has_whatsapp_widget")) or bool(enr.get("mobile_phones_web"))
    p4_phone = 7 if has_mobile_or_wa else (5 if phone else 0)

    emails = enr.get("emails") or []
    corp_emails = [e for e in emails if e.split("@", 1)[1] not in FREE_MAIL_DOMAINS]
    role_corp_emails = [e for e in corp_emails if any(e.startswith(p) for p in ROLE_EMAIL_PREFIXES)]
    if role_corp_emails:
        p4_email = 6
    elif corp_emails:
        p4_email = 5
    elif emails:
        p4_email = 2
    else:
        p4_email = 0

    p4_web = (
        5 if (enr.get("web_ok") and enr.get("ssl_ok"))
        else (3 if enr.get("web_ok") else (2 if enr.get("domain") and cloud_mail not in ("none", "unknown") else 0))
    )
    pillar4 = min(18, p4_phone + p4_email + p4_web)

    # --- Pillar 5: Karar Verici Erişimi & Büyüme Sinyali (16 pts) ---
    web_dms = enr.get("web_decision_makers") or []
    if web_dms:
        p5_dm = 8 if any(k in meta_text for k in ("mühendislik", "müh.", "sanayi", "inşaat")) else 6
    elif enr.get("has_linkedin_link"):
        p5_dm = 4
    elif is_corp_entity and enr.get("web_ok"):
        p5_dm = 3
    else:
        p5_dm = 0

    p5_maps = 4 if (reviews_count >= 10 and rating >= 4.0) else (3 if reviews_count >= 3 else (1 if reviews_count >= 1 else 0))
    p5_hiring = (
        4 if any(k in tech_team_hits for k in ("kariyer", "açık pozisyon", "insan kaynakları", "proje mühendisi", "saha mühendisi"))
        else (2 if (enr.get("has_instagram_link") or enr.get("has_linkedin_link")) else (1 if enr.get("pages_crawled", 0) >= 3 else 0))
    )
    pillar5 = min(16, p5_dm + p5_maps + p5_hiring)

    # --- Pillar 6: Sektör GTM Öncelik Puanı (8 pts) ---
    pillar6 = min(8, gtm_pts)

    total_score = max(0, min(100, pillar1 + pillar2 + pillar3 + pillar4 + pillar5 + pillar6 + penalty))
    if disqualified:
        total_score = 0

    # --- Build concise, high-value 'onemli notlar' ---
    notes: list[str] = []
    if disqualified:
        notes.append(f"ELENDİ: {disqualify_reason}")
    else:
        if osb_web:
            notes.append(f"OSB/Sanayi ref: {', '.join(osb_web[:3])}")
        elif osb_in_addr:
            notes.append("OSB/Sanayi lokasyonunda")
        if cert_hits:
            notes.append(f"Belgeler: {', '.join(c.upper() for c in cert_hits[:3])}")
        if cloud_mail in ("Google Workspace", "Microsoft 365"):
            notes.append(f"Bulut SaaS: {cloud_mail}")
        if enr.get("has_whatsapp_widget"):
            notes.append("WhatsApp aktif")
        if enr.get("has_quote_form"):
            notes.append("Online teklif formu")
        if corp_emails:
            notes.append(f"Kurumsal e-posta ({len(corp_emails)})")
        if web_dms:
            notes.append(f"Web karar verici: {web_dms[0]['name']} ({web_dms[0]['role']})")
        if reviews_count > 0:
            notes.append(f"Google: {rating:.1f}★ ({reviews_count} yorum)")
        if heavy_erp_hits:
            notes.append(f"Dikkat: Ağır ERP ({heavy_erp_hits[0]})")
        if not notes:
            notes.append("Temel Google Maps kaydı (web/dijital iz zayıf)")

    # --- Transparent score/disqualification explanation ---
    reasons: list[str] = []
    if disqualified:
        reasons.append(f"OTOMATİK ELENDİ: {disqualify_reason}")
    else:
        # Missing/weak points explanation (helps understand why a strong offline company scored low)
        gaps: list[str] = []
        if not website:
            gaps.append("Web sitesi yok")
        elif not enr.get("web_ok"):
            gaps.append("Web sitesi boş/erişilemedi")
        if not emails:
            gaps.append("E-posta bulunamadı")
        if not has_mobile_or_wa:
            gaps.append("Cep/WhatsApp yok (sadece sabit hat)" if phone else "Telefon yok")
        if reviews_count == 0:
            gaps.append("Google yorumu yok")
        if not cert_hits and not osb_web:
            gaps.append("Web'de OSB/ISO belgesi görünmüyor")
        if heavy_erp_hits:
            gaps.append(f"Ağır ERP cezası (-15: {heavy_erp_hits[0]})")

        pk_str = (
            f"ICP:{pillar1}/22, OSB:{pillar2}/18, Tek:{pillar3}/18, "
            f"Ulaş:{pillar4}/18, KV/Büy:{pillar5}/16, Sektör:{pillar6}/8"
        )
        reasons.append(pk_str)
        if gaps:
            reasons.append("Eksikler: " + ", ".join(gaps[:4]))

    segment = (
        "Elenmiş" if disqualified
        else (
            "A-Tier (Sıcak)" if total_score >= 80
            else (
                "B-Tier (Yüksek)" if total_score >= 60
                else ("C-Tier (Orta)" if total_score >= 40 else "D-Tier (Düşük Dijital İz)")
            )
        )
    )

    return {
        "ad": title,
        "sektor": sector_name,
        "sehir": city,
        "puan": total_score,
        "segment": segment,
        "onemli_notlar": " | ".join(notes),
        "puan_aciklamasi": " | ".join(reasons),
        "disqualified": disqualified,
        "disqualify_reason": disqualify_reason,
        "telefon": phone,
        "web": website,
        "domain": enr.get("domain", ""),
        "epostalar": ", ".join(emails),
        "bulut_mail": cloud_mail,
        "adres": address,
        "google_puan": rating,
        "google_yorum": reviews_count,
        "linkedin_url": enr.get("linkedin_url", ""),
        "place_id": place_id,
        "maps_url": maps_url,
        "web_decision_makers": web_dms,
        "puan_kirilimi": {
            "icp_22": pillar1,
            "osb_sanayi_18": pillar2,
            "teknoloji_esneklik_18": pillar3,
            "ulasilabilirlik_18": pillar4,
            "karar_verici_buyume_16": pillar5,
            "sektor_gtm_8": pillar6,
            "ceza": penalty,
        },
    }
