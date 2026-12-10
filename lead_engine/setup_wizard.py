"""Interactive Setup Wizard for Lead_Outreach_Automatizer (config.json + .env).

Run manually anytime with:
    python -m lead_engine.run --setup
Or runs automatically on first launch if config.json or .env is missing.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any


LEAD_ENGINE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = LEAD_ENGINE_DIR.parent
CONFIG_PATH = LEAD_ENGINE_DIR / "config.json"
EXAMPLE_CONFIG_PATH = LEAD_ENGINE_DIR / "config.example.json"
ENV_PATH = PROJECT_ROOT / ".env"


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    val = input(f"{prompt}{suffix}: ").strip()
    return val if val else default


def _ask_yes_no(prompt: str, default_yes: bool = True) -> bool:
    hint = "E/h" if default_yes else "e/H"
    val = input(f"{prompt} ({hint}): ").strip().lower()
    if not val:
        return default_yes
    return val in ("e", "evet", "y", "yes", "1", "true")


def _ask_csv_list(prompt: str, default_items: list[str]) -> list[str]:
    default_str = ", ".join(default_items)
    raw = _ask(prompt, default_str)
    return [x.strip() for x in raw.split(",") if x.strip()]


def _load_base_config() -> dict[str, Any]:
    for p in (CONFIG_PATH, EXAMPLE_CONFIG_PATH):
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
    return {
        "version": "2.0.0",
        "apify": {
            "maps_actor": "compass/crawler-google-places",
            "search_actor": "apify/google-search-scraper",
            "max_places_per_query": 50,
            "language": "tr",
            "country_code": "tr",
            "exclude_datasets_enabled": True,
        },
        "regions": {"hedef_bolge": ["Istanbul", "Ankara"]},
        "sectors": [],
        "keywords": {
            "b2b_industrial": [],
            "osb_industrial_refs": [],
            "certifications": ["iso 9001", "iso 45001"],
            "project_momentum": ["referanslar", "projelerimiz", "2025", "2026"],
            "fairs_and_image": ["fuar", "katalog", "kurumsal"],
            "tech_modern_web": ["teklif al", "whatsapp", "wa.me", "googletagmanager"],
            "tech_team_signals": ["kariyer", "erp", "crm", "proje mühendisi"],
            "b2c_disqualifiers": [],
            "enterprise_disqualifiers": [],
            "heavy_erp_lockin": ["sap s/4hana", "sap erp", "oracle erp", "ifs erp"],
        },
        "decision_maker_roles": ["Kurucu", "Ortak", "Genel Müdür", "IT Müdürü", "Satın Alma Müdürü"],
        "top_percent_for_dm": 0.35,
    }


def _load_existing_env() -> dict[str, str]:
    vals: dict[str, str] = {}
    if ENV_PATH.exists():
        for ln in ENV_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#") and "=" in ln:
                k, v = ln.split("=", 1)
                vals[k.strip()] = v.strip()
    return vals


def run_setup_wizard(*, interactive: bool = True) -> dict[str, Any]:
    """Guides a new user through configuring lead_engine/config.json and .env."""
    print("\n" + "=" * 70)
    print("Lead_Outreach_Automatizer — İlk Kurulum & Konfigürasyon Sihirbazı")
    print("=" * 70)

    base = _load_base_config()
    if not interactive:
        if not CONFIG_PATH.exists():
            CONFIG_PATH.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
        return base

    # 1. Language, Country & Apify limits
    print("\n[1/5] Genel & Bölge Ayarları")
    country = _ask("Hedef ülke kodu (tr, us, de, gb vb.)", base["apify"].get("country_code", "tr")).lower()
    lang = _ask("Arama dili (tr, en, de vb.)", base["apify"].get("language", "tr")).lower()
    max_places = int(_ask("Sorgu başına maksimum Google Maps kaydı", str(base["apify"].get("max_places_per_query", 50))))
    top_pct_str = _ask("Karar verici çıkarımı için en üst yüzde (ör. 0.35 = %35)", str(base.get("top_percent_for_dm", 0.35)))
    try:
        top_pct = max(0.05, min(1.0, float(top_pct_str)))
    except ValueError:
        top_pct = 0.35

    base["apify"]["country_code"] = country
    base["apify"]["language"] = lang
    base["apify"]["max_places_per_query"] = max_places
    base["top_percent_for_dm"] = top_pct

    # 2. Target Regions
    print("\n[2/5] Hedef Bölgeler ve Şehirler")
    if _ask_yes_no("Varsayılan bölge/şehir listesini koruyup sadece kendi bölgenizi eklemek ister misiniz?", True):
        custom_region = _ask("Özel bölge anahtarı adı (atlamak için boş bırakın)", "")
        if custom_region:
            cities = _ask_csv_list(f"'{custom_region}' bölgesi şehirleri (virgülle)", ["Istanbul", "Ankara"])
            base["regions"][custom_region.lower().replace(" ", "_")] = cities
    else:
        reg_name = _ask("Ana bölge adı", "ana_bolge").lower().replace(" ", "_")
        cities = _ask_csv_list("Hedef şehirler (virgülle)", ["Istanbul", "Ankara", "Izmir"])
        base["regions"] = {reg_name: cities}

    # 3. Target Sectors & Queries
    print("\n[3/5] Hedef Sektörler ve Arama Sorguları")
    if _ask_yes_no("Mevcut sektör tanımlarını özelleştirmek / sıfırdan girmek ister misiniz?", False):
        sec_count = int(_ask("Kaç sektör tanımlamak istiyorsunuz?", "2"))
        new_sectors = []
        for i in range(1, max(1, sec_count) + 1):
            print(f"\n  --- Sektör {i} ---")
            sec_name = _ask("  Sektör görünen adı", f"Sektör {i}")
            sec_id = _ask("  Kısa ID (ingilizce/küçük harf)", f"sector_{i}").lower().replace(" ", "_")
            gtm_pts = int(_ask("  GTM Öncelik Puanı (1-8)", "8"))
            queries = _ask_csv_list("  Google Maps arama terimleri (virgülle)", ["mühendislik", "taahhüt"])
            new_sectors.append(
                {
                    "id": sec_id,
                    "name": sec_name,
                    "gtm_priority_points": max(1, min(8, gtm_pts)),
                    "queries": queries,
                }
            )
        base["sectors"] = new_sectors

    # 4. Keywords & Decision Maker Roles
    print("\n[4/5] Puanlama Anahtar Kelimeleri & Karar Verici Unvanları")
    if _ask_yes_no("B2B anahtar kelimelerini / eleme kelimelerini güncellemek ister misiniz?", False):
        base["keywords"]["b2b_industrial"] = _ask_csv_list(
            "B2B / Hedef anahtar kelimeler", base["keywords"].get("b2b_industrial", [])
        )
        base["keywords"]["osb_industrial_refs"] = _ask_csv_list(
            "Yüksek bütçe / Sanayi referans kelimeleri", base["keywords"].get("osb_industrial_refs", [])
        )
        base["keywords"]["b2c_disqualifiers"] = _ask_csv_list(
            "Otomatik elenecek B2C / küçük esnaf kelimeleri", base["keywords"].get("b2c_disqualifiers", [])
        )
    if _ask_yes_no("Hedef karar verici unvanlarını güncellemek ister misiniz?", False):
        base["decision_maker_roles"] = _ask_csv_list(
            "Karar verici unvanları", base.get("decision_maker_roles", [])
        )

    # Save config.json (backup old if exists)
    if CONFIG_PATH.exists():
        backup = LEAD_ENGINE_DIR / "config.backup.json"
        shutil.copy2(CONFIG_PATH, backup)
        print(f"\n  [BİLGİ] Önceki config yedeklendi: {backup.name}")
    CONFIG_PATH.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  [OK] Kaydedildi: {CONFIG_PATH}")

    # 5. .env API Keys
    print("\n[5/5] API Anahtarları (.env)")
    env_vals = _load_existing_env()
    apify_cur = env_vals.get("APIFY_API_TOKEN", "")
    gemini_cur = env_vals.get("GEMINI_API_KEY", "")

    apify_new = _ask(
        "APIFY_API_TOKEN (Sadece Google Maps taraması için gerekir, boş geçilebilir)",
        "***mevcut***" if apify_cur else "",
    )
    if apify_new and apify_new != "***mevcut***":
        env_vals["APIFY_API_TOKEN"] = apify_new

    gemini_new = _ask(
        "GEMINI_API_KEY (AI kişiselleştirme için gerekir, boş geçilebilir)",
        "***mevcut***" if gemini_cur else "",
    )
    if gemini_new and gemini_new != "***mevcut***":
        env_vals["GEMINI_API_KEY"] = gemini_new

    env_vals.setdefault("OUTREACH_HOST", "127.0.0.1")
    env_vals.setdefault("OUTREACH_PORT", "8050")

    env_text = "\n".join(f"{k}={v}" for k, v in env_vals.items()) + "\n"
    ENV_PATH.write_text(env_text, encoding="utf-8")
    print(f"  [OK] .env güncellendi: {ENV_PATH}")
    print("\nKurulum tamamlandı! Artık `python -m lead_engine.run --city \"...\"` veya `--from-apollo-csv ...` kullanabilirsiniz.\n")
    return base
