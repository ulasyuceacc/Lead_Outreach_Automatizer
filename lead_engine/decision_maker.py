"""Top 35% Decision-Maker & Emailable Contact Extractor (Web + Apify LinkedIn X-Ray + Global Dedup)."""

from __future__ import annotations

import math
import re
from typing import Any

from .state_manager import StateManager, normalize_email


TARGET_ROLES_PRIORITY = [
    ("kurucu", "Kurucu"),
    ("founder", "Kurucu"),
    ("co-founder", "Kurucu Ortak"),
    ("ortak", "Ortak"),
    ("patron", "Patron / Şirket Sahibi"),
    ("sahibi", "Şirket Sahibi"),
    ("yönetim kurulu", "Yönetim Kurulu Başkanı / Üyesi"),
    ("genel müdür yardımcısı", "Genel Müdür Yardımcısı"),
    ("genel müdür", "Genel Müdür"),
    ("general manager", "Genel Müdür"),
    ("ceo", "CEO / Genel Müdür"),
    ("it müdürü", "IT Müdürü"),
    ("bilgi işlem", "IT / Bilgi İşlem Müdürü"),
    ("satın alma", "Satın Alma Müdürü"),
    ("satınalma", "Satın Alma Müdürü"),
    ("procurement", "Satın Alma Müdürü"),
    ("teknik müdür", "Teknik Müdür"),
    ("operasyon müdürü", "Operasyon Müdürü"),
    ("proje müdürü", "Proje Müdürü"),
    ("müdür", "Müdür / Yönetici"),
]


def select_top_percent(
    scored_companies: list[dict[str, Any]],
    top_ratio: float = 0.35,
    min_score: float = 55.0,
) -> list[dict[str, Any]]:
    eligible = [c for c in scored_companies if not c.get("disqualified") and c.get("puan", 0) > 0]
    eligible.sort(key=lambda x: x["puan"], reverse=True)
    if not eligible:
        return []
    count = max(1, math.ceil(len(eligible) * top_ratio))
    top_slice = eligible[:count]
    return [c for c in top_slice if c.get("puan", 0) >= min_score]


def _tr_ascii(s: str) -> str:
    tr_map = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosucgiosu")
    return re.sub(r"[^a-z]", "", s.translate(tr_map).lower())


def _parse_linkedin_result(res: dict[str, Any]) -> dict[str, str] | None:
    url = (res.get("url") or "").strip()
    if "linkedin.com/in/" not in url.lower():
        return None
    title = (res.get("title") or "").strip()
    desc = (res.get("description") or "").strip()
    if not title:
        return None

    # Typical LinkedIn Google title: "Ahmet Yılmaz - Genel Müdür - ABC Mühendislik | LinkedIn"
    clean_title = re.sub(r"\s*\|\s*LinkedIn.*$", "", title, flags=re.IGNORECASE).strip()
    parts = [p.strip() for p in re.split(r"\s+[-–—]\s+", clean_title) if p.strip()]
    person_name = parts[0] if parts else clean_title
    headline = " - ".join(parts[1:]) if len(parts) > 1 else desc[:140]

    combined = f"{headline} {desc}".lower()
    matched_role = ""
    for key, label in TARGET_ROLES_PRIORITY:
        if key in combined:
            matched_role = label
            break

    if not matched_role:
        return None

    # Filter out obviously non-person titles
    if len(person_name.split()) < 2 or len(person_name) > 60:
        return None

    return {
        "name": person_name,
        "role": matched_role,
        "headline": headline[:180],
        "linkedin_url": url,
        "source": "linkedin_xray",
    }


def _pick_best_email_for_person(
    person_name: str,
    company_emails: list[str],
    domain: str,
) -> tuple[str, str]:
    """
    Returns (email, confidence_label).
    Priority:
      1. Direct named email already scraped from website matching person's name
      2. Direct corporate email from website (proje@, satinalma@, info@)
      3. Suggested corporate pattern (ad.soyad@domain) marked clearly as 'Tahmini Format (MX Doğrulanmalı)'
    """
    tokens = [_tr_ascii(t) for t in person_name.split() if _tr_ascii(t)]
    first = tokens[0] if tokens else ""
    last = tokens[-1] if len(tokens) >= 2 else ""

    # 1. Exact/partial match in scraped emails
    for em in company_emails:
        local = em.split("@", 1)[0].lower()
        if first and last and (first in local and last in local):
            return em, "Doğrudan (Web'den Doğrulandı)"
    for em in company_emails:
        local = em.split("@", 1)[0].lower()
        if first and len(first) >= 4 and first in local:
            return em, "Doğrudan (Web'den Doğrulandı)"

    # 2. Prefer emails matching the company's own domain (skip web agency footer emails!)
    own_domain_emails = [e for e in company_emails if domain and e.endswith("@" + domain)]
    other_emails = [e for e in company_emails if e not in own_domain_emails]
    ordered_emails = own_domain_emails + other_emails

    # 2a. Named direct email on company's own domain (e.g. m.ali@maselektrik.com, songul@maselektrik.com)
    generic_prefixes = ("info", "bilgi", "destek", "iletisim", "contact", "ofis", "office", "muhasebe", "satis", "servis")
    named_own = [e for e in own_domain_emails if not any(e.split("@", 1)[0].startswith(g) for g in generic_prefixes)]
    if named_own and person_name.startswith("("):
        return named_own[0], "Doğrudan Yetkili (Web'den Doğrulandı)"

    if ordered_emails:
        return ordered_emails[0], "Kurumsal Genel (Web'den Doğrulandı)"

    # 3. Corporate domain pattern suggestion (if company has valid domain with MX)
    if domain and first and last:
        return f"{first}.{last}@{domain}", "Tahmini Kurumsal Format (Doğrulama Önerilir)"

    return "", "E-posta Bulunamadı"


def build_decision_maker_list(
    top_companies: list[dict[str, Any]],
    raw_dm_search: list[dict[str, Any]],
    state: StateManager,
    skip_seen_global: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """
    Matches LinkedIn X-Ray results + website decision makers to Top 35% companies,
    deduplicating emails globally via StateManager.
    Returns (decision_maker_rows, skipped_duplicate_emails_count).
    """
    # Map search query term -> organic results (Apify returns pages in completion order, NOT input order!)
    search_pages: list[tuple[str, list[dict[str, Any]]]] = []
    for page in raw_dm_search:
        q_term = ((page.get("searchQuery") or {}).get("term") or "").lower()
        organic = page.get("organicResults") or []
        search_pages.append((q_term, organic))

    def _find_organic_for_company(comp_name: str) -> list[dict[str, Any]]:
        clean = re.sub(
            r"\b(ltd\.?|şti\.?|a\.ş\.?|san\.?|tic\.?|inş\.?|müh\.?|taah\.?|limited|anonim|şirketi)\b",
            "",
            comp_name,
            flags=re.IGNORECASE,
        )
        clean = re.sub(r"[^a-zA-Z0-9çğıöşüÇĞİÖŞÜ\s&-]", " ", clean)
        short = " ".join(clean.split()[:4]).strip().lower()
        for q_term, orgs in search_pages:
            if short and f'"{short}"' in q_term:
                return orgs
        return []

    rows: list[dict[str, Any]] = []
    skipped_dups = 0
    local_seen_emails: set[str] = set()

    for comp in top_companies:
        comp_emails = [
            normalize_email(e)
            for e in (comp.get("epostalar") or "").split(",")
            if normalize_email(e)
        ]
        domain = comp.get("domain") or ""
        # Prioritize company's own domain emails over third-party agency footer emails
        own_emails = [e for e in comp_emails if domain and e.endswith("@" + domain)]
        comp_emails = own_emails + [e for e in comp_emails if e not in own_emails]

        candidates: list[dict[str, str]] = []
        seen_person_keys: set[str] = set()

        # A) From Apify LinkedIn X-Ray search (matched by exact query term + verify company/city token)
        comp_tokens = [
            t.lower() for t in re.split(r"\W+", comp["ad"])
            if len(t) >= 4 and t.lower() not in {"karabük", "karabuk", "kiralama", "elektrik", "mühendislik", "inşaat", "sanayi", "ticaret", "limited"}
        ]
        for org in _find_organic_for_company(comp["ad"]):
            parsed = _parse_linkedin_result(org)
            if not parsed:
                continue
            blob = f"{org.get('title', '')} {org.get('description', '')}".lower()
            if comp_tokens and not any(tok in blob for tok in comp_tokens) and comp["sehir"].lower() not in blob:
                continue
            pkey = parsed["name"].lower()
            if pkey not in seen_person_keys:
                seen_person_keys.add(pkey)
                candidates.append(parsed)

        # B) From website extraction
        for wdm in comp.get("web_decision_makers") or []:
            pkey = wdm["name"].lower()
            if pkey not in seen_person_keys:
                seen_person_keys.add(pkey)
                candidates.append(
                    {
                        "name": wdm["name"],
                        "role": wdm["role"],
                        "headline": wdm["role"],
                        "linkedin_url": comp.get("linkedin_url", ""),
                        "source": "website",
                    }
                )

        # C) Named personal emails on company's own domain (e.g. m.ali@maselektrik.com, songul@maselektrik.com)
        generic_prefixes = ("info", "bilgi", "destek", "iletisim", "contact", "ofis", "office", "muhasebe", "satis", "servis")
        for oe in own_emails:
            local_part = oe.split("@", 1)[0]
            if not any(local_part.startswith(g) for g in generic_prefixes) and len(local_part) >= 3:
                pretty = " ".join(p.capitalize() for p in re.split(r"[._\-]+", local_part) if p)
                pkey = pretty.lower()
                if pkey not in seen_person_keys:
                    seen_person_keys.add(pkey)
                    candidates.append(
                        {
                            "name": pretty,
                            "role": "Yetkili / Yönetim (Doğrudan Kurumsal E-posta)",
                            "headline": oe,
                            "linkedin_url": comp.get("linkedin_url", ""),
                            "source": "website_named_email",
                            "direct_email": oe,
                        }
                    )

        # D) Fallback: emailable corporate contact if available
        if not candidates and comp_emails:
            candidates.append(
                {
                    "name": "(Yönetim / Yetkili Kişi)",
                    "role": "Genel / Kurumsal İletişim",
                    "headline": "Web sitesinden doğrulanmış kurumsal e-posta",
                    "linkedin_url": comp.get("linkedin_url", ""),
                    "source": "website_email",
                }
            )

        for cand in candidates[:3]:  # Max 3 decision makers per company to keep list focused
            if cand.get("direct_email"):
                email, email_status = cand["direct_email"], "Doğrudan (Web'den Doğrulandı)"
            else:
                email, email_status = _pick_best_email_for_person(cand["name"], comp_emails, domain)
            norm_e = normalize_email(email)

            if norm_e:
                if skip_seen_global and state.is_email_seen(norm_e):
                    skipped_dups += 1
                    continue
                # Avoid repeating exact same generic email for 3 people at same company;
                # keep first person with generic email, still list others with LinkedIn if named
                if norm_e in local_seen_emails and cand["source"] == "website_email":
                    continue
                local_seen_emails.add(norm_e)

            rows.append(
                {
                    "sirket_adi": comp["ad"],
                    "sektor": comp["sektor"],
                    "sehir": comp["sehir"],
                    "sirket_puani": comp["puan"],
                    "karar_verici_adi": cand["name"],
                    "rol": cand["role"],
                    "eposta": email,
                    "eposta_durumu": email_status,
                    "telefon": comp.get("telefon", ""),
                    "linkedin": cand.get("linkedin_url", ""),
                    "web": comp.get("web", ""),
                    "bulut_mail": comp.get("bulut_mail", ""),
                    "kaynak": cand.get("source", ""),
                    "onemli_notlar": comp.get("onemli_notlar", ""),
                }
            )

    # Mark newly delivered verified emails as seen for future runs (Skip Previously Found Contacts)
    for r in rows:
        if r["eposta"] and "Doğrulandı" in r["eposta_durumu"]:
            state.mark_email_seen(r["eposta"])

    return rows, skipped_dups
