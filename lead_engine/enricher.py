"""Zero-cost local Website Crawler + DNS/MX Cloud SaaS Detector (Google Workspace / Microsoft 365)."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import urljoin, urlparse

import dns.resolver
import requests
import urllib3
from bs4 import BeautifulSoup

from .state_manager import normalize_domain, normalize_email

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
}

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
PHONE_TR_RE = re.compile(r"(?:\+?90|0)?\s*\(?5\d{2}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}")

IGNORED_EMAIL_DOMAINS = {
    "sentry.io", "wixpress.com", "example.com", "domain.com", "email.com",
    "wordpress.org", "w3.org", "schema.org", "googleapis.com", "cloudflare.com",
}
IGNORED_EMAIL_PREFIXES = ("noreply", "no-reply", "donotreply", "mailer-daemon", "postmaster")

SUBPAGE_HINTS = (
    "hakkimizda", "hakkımızda", "kurumsal", "about",
    "proje", "referans", "galeri", "makine", "filo", "ekipman",
    "iletisim", "iletişim", "contact",
    "belge", "sertifika", "kalite", "kariyer", "ik", "ekibimiz", "yonetim",
)


def detect_cloud_mail_provider(domain: str) -> tuple[str, list[str]]:
    """Free DNS MX check to detect Google Workspace or Microsoft 365 usage."""
    if not domain:
        return "none", []
    try:
        resolver = dns.resolver.Resolver()
        resolver.lifetime = 3.0
        resolver.timeout = 2.0
        answers = resolver.resolve(domain, "MX")
        mx_hosts = sorted([str(r.exchange).lower().rstrip(".") for r in answers])
        joined = " ".join(mx_hosts)
        if any(k in joined for k in ("aspmx.l.google.com", "googlemail.com", "smtp.google.com")):
            return "Google Workspace", mx_hosts
        if any(k in joined for k in ("protection.outlook.com", "mail.eo.outlook.com", "office365")):
            return "Microsoft 365", mx_hosts
        if any(k in joined for k in ("yandex.net", "yandex.ru")):
            return "Yandex Kurumsal", mx_hosts
        if any(k in joined for k in ("zoho.com", "zoho.eu")):
            return "Zoho Mail", mx_hosts
        return "Diğer/Kendi Sunucusu", mx_hosts
    except Exception:
        return "unknown", []


def _extract_emails(text: str, soup: BeautifulSoup | None = None) -> list[str]:
    found: set[str] = set()
    for m in EMAIL_RE.findall(text or ""):
        e = normalize_email(m)
        if not e or "@" not in e:
            continue
        local, dom = e.split("@", 1)
        if any(dom == bad or dom.endswith("." + bad) for bad in IGNORED_EMAIL_DOMAINS) or any(
            local.startswith(p) for p in IGNORED_EMAIL_PREFIXES
        ):
            continue
        if dom.endswith((".png", ".jpg", ".jpeg", ".webp", ".svg", ".css", ".js")):
            continue
        found.add(e)
    if soup is not None:
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href.lower().startswith("mailto:"):
                raw = href[7:].split("?")[0].strip()
                e = normalize_email(raw)
                if e and "@" in e and e.split("@", 1)[1] not in IGNORED_EMAIL_DOMAINS:
                    found.add(e)
    return sorted(found)


def _read_bounded_text(resp: requests.Response, max_bytes: int = 350_000) -> str:
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size=16_384):
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total >= max_bytes:
            break
    raw = b"".join(chunks)
    if not raw:
        return ""
    enc = resp.encoding or "utf-8"
    try:
        return raw.decode(enc, errors="replace")
    except Exception:
        return raw.decode("utf-8", errors="replace")


def _fetch_html(url: str, timeout: float = 10.0, retries: int = 1) -> tuple[str | None, bool, str]:
    """Returns (html_text, ssl_ok, final_url) with bounded read & connect/read timeouts."""
    t_tuple = (min(3.5, timeout), timeout)
    for attempt in range(retries + 1):
        try:
            with requests.get(url, headers=HEADERS, timeout=t_tuple, allow_redirects=True, verify=True, stream=True) as resp:
                if resp.status_code < 400 and "text/html" in (resp.headers.get("Content-Type", "").lower() or "text/html"):
                    txt = _read_bounded_text(resp)
                    if txt:
                        return txt, resp.url.startswith("https://"), resp.url
        except requests.exceptions.SSLError:
            try:
                with requests.get(url, headers=HEADERS, timeout=t_tuple, allow_redirects=True, verify=False, stream=True) as resp:
                    if resp.status_code < 400:
                        txt = _read_bounded_text(resp)
                        if txt:
                            return txt, False, resp.url
            except Exception:
                pass
        except Exception:
            pass
    return None, False, url


def _find_relevant_subpages(base_url: str, soup: BeautifulSoup, max_pages: int = 5) -> list[str]:
    base_dom = normalize_domain(base_url)
    candidates: list[str] = []
    seen: set[str] = {base_url.rstrip("/")}
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        full = urljoin(base_url, href).split("#")[0].rstrip("/")
        if normalize_domain(full) != base_dom or full in seen:
            continue
        if full.lower().endswith((".pdf", ".jpg", ".jpeg", ".png", ".zip", ".mp4", ".webp")):
            continue
        link_text = (a.get_text(" ", strip=True) or "").lower()
        path_lower = urlparse(full).path.lower()
        if any(h in path_lower or h in link_text for h in SUBPAGE_HINTS):
            seen.add(full)
            candidates.append(full)
            if len(candidates) >= max_pages:
                break
    return candidates


def _extract_web_decision_makers(text: str, roles: list[str]) -> list[dict[str, str]]:
    """Extract named decision makers mentioned near strict executive role titles on company web pages."""
    found: list[dict[str, str]] = []
    seen_names: set[str] = set()
    # Use strict multi-word or unambiguous role titles to avoid matching "çözüm ortağınız" or "il müdürlüğü"
    strict_roles = [
        "Yönetim Kurulu Başkanı", "Genel Müdür Yardımcısı", "Genel Müdür",
        "IT Müdürü", "Bilgi İşlem Müdürü", "Satın Alma Müdürü", "Satınalma Müdürü",
        "Teknik Müdür", "Operasyon Müdürü", "Proje Müdürü", "Kurucu Ortak",
        "Şirket Sahibi", "Kurucu",
    ]
    bad_words = {
        "genel", "müdür", "müdürlüğü", "satın", "alma", "yönetim", "kurulu", "kurucu",
        "teknik", "insan", "kaynakları", "kalite", "proje", "sanayi", "ticaret",
        "limited", "anonim", "mühendislik", "taahhüt", "karabük", "safranbolu",
        "türkiye", "hakkımızda", "iletişim", "gizlilik", "çerez", "kvkk", "makine",
        "elektrik", "mekanik", "enerji", "teknolojik", "altyapı", "dijital",
        "kolaylığı", "tesisat", "işleri", "tamamlanmış", "uygunluk", "belgesi",
        "verilmiştir", "çözüm", "hizmet", "güvenlik", "sistem", "hizmetleri",
        "inşaat", "vinç", "kiralama", "platform", "fabrika", "organize", "bölgesi",
    }
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines() if ln.strip()]
    name_re = re.compile(r"\b([A-ZÇĞİÖŞÜ][a-zçğıöşü]{2,15}\s+[A-ZÇĞİÖŞÜ][a-zçğıöşü]{2,15}(?:\s+[A-ZÇĞİÖŞÜ][a-zçğıöşü]{2,15})?)\b")

    for i, line in enumerate(lines):
        low = line.lower()
        if "müdürlüğü" in low or "çözüm ortağ" in low:
            continue
        matched_role = None
        for r in strict_roles:
            if r.lower() in low:
                matched_role = r
                break
        if not matched_role:
            continue
        window = " | ".join(lines[max(0, i - 1): min(len(lines), i + 2)])
        for m in name_re.findall(window):
            cand = m.strip()
            words = cand.lower().split()
            if any(w in bad_words for w in words):
                continue
            if cand not in seen_names:
                seen_names.add(cand)
                found.append({"name": cand, "role": matched_role, "source": "website"})
                if len(found) >= 4:
                    return found
    return found


def enrich_single_company(
    raw_item: dict[str, Any],
    config: dict[str, Any],
    *,
    max_subpages: int = 5,
    timeout: float = 10.0,
    retries: int = 1,
) -> dict[str, Any]:
    """Enrich a single Google Maps record with website crawl + DNS/MX check."""
    website = (raw_item.get("website") or "").strip()
    domain = normalize_domain(website)

    enrichment: dict[str, Any] = {
        "domain": domain,
        "web_ok": False,
        "ssl_ok": False,
        "cloud_mail": "none",
        "mx_hosts": [],
        "emails": [],
        "mobile_phones_web": [],
        "has_whatsapp_widget": False,
        "has_quote_form": False,
        "has_modern_analytics": False,
        "has_linkedin_link": False,
        "has_instagram_link": False,
        "linkedin_url": "",
        "instagram_url": "",
        "pages_crawled": 0,
        "matched_b2b_keywords": [],
        "matched_osb_refs": [],
        "matched_certifications": [],
        "matched_momentum": [],
        "matched_fairs_image": [],
        "matched_tech_team": [],
        "matched_heavy_erp": [],
        "web_decision_makers": [],
        "combined_text_len": 0,
    }

    if domain:
        cloud_mail, mx_hosts = detect_cloud_mail_provider(domain)
        enrichment["cloud_mail"] = cloud_mail
        enrichment["mx_hosts"] = mx_hosts

    if website and domain and not any(
        social in domain for social in ("instagram.com", "facebook.com", "linkedin.com", "twitter.com", "youtube.com")
    ):
        url_to_fetch = website if website.startswith(("http://", "https://")) else f"https://{website}"
        html, ssl_ok, final_url = _fetch_html(url_to_fetch, timeout=timeout, retries=retries)
        if html:
            enrichment["web_ok"] = True
            enrichment["ssl_ok"] = ssl_ok
            enrichment["pages_crawled"] = 1

            soup = BeautifulSoup(html, "html.parser")
            all_html = [html]
            all_texts = [soup.get_text("\n", strip=True)]
            all_emails = set(_extract_emails(html, soup))

            subpages = _find_relevant_subpages(final_url, soup, max_pages=max_subpages)
            for sp in subpages:
                sp_html, _, _ = _fetch_html(sp, timeout=min(timeout, 5.0), retries=0)
                if sp_html:
                    enrichment["pages_crawled"] += 1
                    sp_soup = BeautifulSoup(sp_html, "html.parser")
                    all_html.append(sp_html)
                    all_texts.append(sp_soup.get_text("\n", strip=True))
                    all_emails.update(_extract_emails(sp_html, sp_soup))

            joined_html = "\n".join(all_html).lower()
            joined_text_raw = "\n".join(all_texts)
            joined_text = joined_text_raw.lower()
            enrichment["combined_text_len"] = len(joined_text)
            enrichment["emails"] = sorted(all_emails)

            # Mobile phones found on site
            enrichment["mobile_phones_web"] = sorted(set(PHONE_TR_RE.findall(joined_text_raw)))[:5]

            # Social links
            li_m = re.search(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/(?:company|in)/[a-zA-Z0-9\-_%]+", joined_html)
            if li_m:
                enrichment["has_linkedin_link"] = True
                enrichment["linkedin_url"] = li_m.group(0)
            ig_m = re.search(r"https?://(?:www\.)?instagram\.com/[a-zA-Z0-9._]+", joined_html)
            if ig_m:
                enrichment["has_instagram_link"] = True
                enrichment["instagram_url"] = ig_m.group(0)

            # WhatsApp, quote form, modern analytics
            enrichment["has_whatsapp_widget"] = any(
                k in joined_html for k in ("wa.me/", "api.whatsapp.com", "whatsapp-widget", "whatsapp")
            )
            enrichment["has_quote_form"] = any(
                k in joined_text for k in ("teklif al", "keşif formu", "online teklif", "hızlı teklif", "fiyat teklifi")
            )
            enrichment["has_modern_analytics"] = any(
                k in joined_html for k in ("gtag(", "googletagmanager.com", "fbevents.js", "snap.licdn.com", "tawk.to", "crisp.chat")
            )

            kw = config["keywords"]
            enrichment["matched_b2b_keywords"] = [k for k in kw["b2b_industrial"] if k in joined_text]
            enrichment["matched_osb_refs"] = [k for k in kw["osb_industrial_refs"] if k in joined_text]
            enrichment["matched_certifications"] = [k for k in kw["certifications"] if k in joined_text]
            enrichment["matched_momentum"] = [k for k in kw["project_momentum"] if k in joined_text]
            enrichment["matched_fairs_image"] = [k for k in kw["fairs_and_image"] if k in joined_text]
            enrichment["matched_tech_team"] = [k for k in kw["tech_team_signals"] if k in joined_text]
            enrichment["matched_heavy_erp"] = [k for k in kw["heavy_erp_lockin"] if k in joined_text]

            enrichment["web_decision_makers"] = _extract_web_decision_makers(
                joined_text_raw, config["decision_maker_roles"]
            )

    return enrichment


def enrich_companies_batch(
    raw_items: list[dict[str, Any]],
    config: dict[str, Any],
    max_workers: int = 12,
    *,
    max_subpages: int = 5,
    timeout: float = 10.0,
    retries: int = 1,
    progress_every: int = 0,
) -> dict[int, dict[str, Any]]:
    results: dict[int, dict[str, Any]] = {}
    total = len(raw_items)
    done_cnt = 0
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_map = {
            executor.submit(
                enrich_single_company,
                item,
                config,
                max_subpages=max_subpages,
                timeout=timeout,
                retries=retries,
            ): idx
            for idx, item in enumerate(raw_items)
        }
        for fut in as_completed(future_map):
            idx = future_map[fut]
            try:
                results[idx] = fut.result()
            except Exception:
                results[idx] = {"domain": "", "web_ok": False, "emails": []}
            done_cnt += 1
            if progress_every and (done_cnt % progress_every == 0 or done_cnt == total):
                print(f"      İlerleme: {done_cnt}/{total} şirket tarandı...")
    return results
