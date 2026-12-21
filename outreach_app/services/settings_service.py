"""Settings store, Turkish timezone helpers, and default sector-specific Day 1/3/7/12 templates."""

from __future__ import annotations

import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from ..config import BRAND_NAME, NOTIFY_EMAIL, SENDER_NAME
from ..models import AppSetting, SectorTemplate

TR_TZ = timezone(timedelta(hours=3))

DEFAULT_SETTINGS: dict[str, str] = {
    "auto_send_enabled": "false",          # Varsayılan KAPALI (manuel taslak onayı)
    "business_hours_enabled": "true",
    "business_hours_start": "08:30",
    "business_hours_end": "17:30",
    "business_days": "1,2,3,4,5",          # Pzt-Cum (1=Pzt .. 7=Paz)
    "min_jitter_seconds": "180",           # 3 dk
    "max_jitter_seconds": "420",           # 7 dk
    "same_domain_cooldown_minutes": "180", # Aynı şirket alan adına (domain) iki e-posta arası min bekleme (dk)
    "default_daily_limit": "20",
    "daily_new_leads_limit": "3",          # Hesap başına günlük yeni adres (1. Gün) limiti
    "inbox_sync_interval_minutes": "5",
    "followup_day3_enabled": "true",       # 3. gün takip e-postası gönderilsin mi
    "followup_day7_enabled": "true",       # 7. gün takip e-postası gönderilsin mi
    "followup_day12_enabled": "true",      # 12. gün takip e-postası gönderilsin mi
    "archive_after_day12_days": "3",       # 12. gün gönderiminden 3 gün sonra arşivle
    "opt_out_footer": "",                  # Boş = 1-e-1 doğal görünüm (toplu mail sinyali vermez)
    "google_client_id": "",
    "google_client_secret": "",
    "millionverifier_api_key": "",
    "reply_notify_enabled": "true",        # Kampanya yanıtı gelince bildirim e-postası gönder
    "reply_notify_email": NOTIFY_EMAIL,    # Boş = .env OUTREACH_NOTIFY_EMAIL kullanılır
}

SECTOR_CATALOG = [
    ("genel", "Genel / Varsayılan"),
    ("insaat", "İnşaat, Müteahhitlik & Taahhüt"),
    ("mep_ges", "Elektrik, Mekanik (HVAC), Mühendislik & GES"),
    ("sanayi", "Sanayi, İmalat & Demir-Çelik / Makine"),
    ("makine_servis", "İş Makinesi, Vinç Kiralama & Endüstriyel Servis"),
]


def tr_now() -> datetime:
    return datetime.now(TR_TZ)


def tr_today_str() -> str:
    return tr_now().strftime("%Y-%m-%d")


def map_sector_to_key(sector_text: str | None) -> str:
    low = (sector_text or "").lower()
    if any(k in low for k in ("inşaat", "müteahhit", "taahhüt", "construction", "civil", "yapı", "beton")):
        return "insaat"
    if any(k in low for k in ("elektrik", "mekanik", "hvac", "ges", "enerji", "mühendislik", "renewables", "electrical")):
        return "mep_ges"
    if any(k in low for k in ("vinç", "iş makinesi", "servis", "kiralama", "lojistik", "jeneratör", "kompresör")):
        return "makine_servis"
    if any(k in low for k in ("sanayi", "imalat", "demir", "çelik", "metal", "makine", "manufacturing", "mining")):
        return "sanayi"
    return "genel"


def get_all_settings(db: Session) -> dict[str, str]:
    rows = db.query(AppSetting).all()
    merged = dict(DEFAULT_SETTINGS)
    for r in rows:
        merged[r.key] = r.value
    return merged


# Never returned by the API: only "is it stored?" is exposed
SECRET_SETTING_KEYS = ("google_client_secret", "millionverifier_api_key")


def get_public_settings(db: Session) -> dict[str, str]:
    """Settings for the UI: secrets are blanked and replaced by a '<key>_set' flag."""
    out = get_all_settings(db)
    for key in SECRET_SETTING_KEYS:
        out[f"{key}_set"] = "true" if (out.get(key) or "").strip() else "false"
        out[key] = ""
    return out


def get_setting(db: Session, key: str, default: str = "") -> str:
    row = db.query(AppSetting).filter(AppSetting.key == key).first()
    if row is not None:
        return row.value
    return DEFAULT_SETTINGS.get(key, default)


def set_setting(db: Session, key: str, value: str) -> None:
    row = db.query(AppSetting).filter(AppSetting.key == key).first()
    if row:
        row.value = str(value)
    else:
        db.add(AppSetting(key=key, value=str(value)))
    db.commit()


def parse_hhmm(value: str | None) -> int | None:
    """'08:30' -> minutes since midnight; None when it is not a valid HH:MM time."""
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", (value or "").strip())
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def business_window(settings: dict[str, str]) -> tuple[int, int]:
    """Sending window in minutes. A broken stored value falls back to the defaults, never to 'always open'."""
    start = parse_hhmm(settings.get("business_hours_start"))
    end = parse_hhmm(settings.get("business_hours_end"))
    if start is None or end is None or start >= end:
        start = parse_hhmm(DEFAULT_SETTINGS["business_hours_start"])
        end = parse_hhmm(DEFAULT_SETTINGS["business_hours_end"])
    return start, end


def is_within_business_hours(settings: dict[str, str]) -> bool:
    if settings.get("business_hours_enabled", "true").lower() != "true":
        return True
    now = tr_now()
    allowed_days = {int(x.strip()) for x in settings.get("business_days", "1,2,3,4,5").split(",") if x.strip().isdigit()}
    if now.isoweekday() not in allowed_days:
        return False
    start, end = business_window(settings)
    return start <= now.hour * 60 + now.minute <= end


def _default_templates_data() -> list[dict[str, Any]]:
    """Seed user's approved Turkish B2B templates for Day 1, 3, 7, 12 per sector."""
    records: list[dict[str, Any]] = []
    for key, label in SECTOR_CATALOG:
        records.extend([
            {
                "sector_key": key,
                "sector_label": label,
                "step_day": 1,
                "subject": "Tanışma",
                "body": (
                    "{Merhaba|Selamlar} {{hitap}},\n\n"
                    f"{BRAND_NAME} olarak yapay zeka destekli saha ve operasyon otomasyonu sunan bir çözüm ortağıyız.\n\n"
                    "Sahadan WhatsApp ile gelen fiş/ses kayıtlarının ve PDF faturaların saniyeler içinde işlenmesiyle "
                    "saha ile ön muhasebe arasındaki kopukluğu tek ekranda çözüyoruz. Satınalma süreçlerini hızlandırıp "
                    "projelerinizi ve masraflarınızı anlık takip edilebilir hale getiriyoruz.\n\n"
                    "{{isletme}} bünyesindeki çalışmalarınızı inceledim. Saha operasyonları, araç/ekipman bakımları ve "
                    "tedarikçi faturalarını Excel ve WhatsApp gruplarından takip etmek ciddi zaman ve maliyet kaybı yaratıyor. "
                    "Bunu sizin için {kolaylaştırabiliriz|sadeleştirebiliriz}.\n\n"
                    "{15 dakikalık kısa bir online görüşmede|Kısa bir 15 dakikalık görüşmede} nerede kesişebileceğimizi konuşabilir miyiz?\n\n"
                    f"{{İyi çalışmalar|Saygılarımla}},\n{SENDER_NAME}\n{BRAND_NAME}"
                ),
            },
            {
                "sector_key": key,
                "sector_label": label,
                "step_day": 3,
                "subject": "Re: Tanışma",
                "body": (
                    "{Merhaba|Selamlar} {{hitap}},\n\n"
                    "Geçtiğimiz günlerde ilettiğim mailin yoğunluğunuzda gözden kaçmış olabileceğini düşünerek "
                    "kısa bir hatırlatma yapmak istedim.\n\n"
                    "Yapay zeka destekli otomasyon çözümlerimizle satınalma süreçlerinizi hızlandırıp projelerinizi ve "
                    "masraflarınızı nasıl takip edilebilir hale getirebileceğimizi 15 dakikalık kısa bir online görüşmede "
                    "anlatmayı çok isterim.\n\n"
                    "Takviminizde uygun bir aralık var mıdır?\n\n"
                    f"{{İyi çalışmalar|Saygılarımla}},\n{SENDER_NAME}\n{BRAND_NAME}"
                ),
            },
            {
                "sector_key": key,
                "sector_label": label,
                "step_day": 7,
                "subject": "Re: Tanışma",
                "body": (
                    "{Merhaba|Selamlar} {{hitap}},\n\n"
                    "Elle fatura, fiş, depo girişleri ve satınalma işlemleri sizde haftada kaç saat alıyor? "
                    "Kısaca rakamı yazarsanız size ne kadar zaman ve maliyet kazandırabileceğimizi hesaplayayım.\n\n"
                    f"{{İyi çalışmalar|Saygılarımla}},\n{SENDER_NAME}\n{BRAND_NAME}"
                ),
            },
            {
                "sector_key": key,
                "sector_label": label,
                "step_day": 12,
                "subject": "Re: Tanışma",
                "body": (
                    "{Merhaba|Selamlar} {{hitap}},\n\n"
                    "Son mesajım. Şu an gündeminizde değilse hiç sorun değil, listeden çıkarıyorum. "
                    "İleride lazım olursa her zaman buradayım.\n\n"
                    f"{{İyi çalışmalar|Saygılarımla}},\n{SENDER_NAME}\n{BRAND_NAME}"
                ),
            },
        ])
    return records


def ensure_seed_data(db: Session) -> None:
    """Seed default settings and sector templates if missing."""
    for k, v in DEFAULT_SETTINGS.items():
        if not db.query(AppSetting).filter(AppSetting.key == k).first():
            db.add(AppSetting(key=k, value=v))

    for tpl in _default_templates_data():
        exists = (
            db.query(SectorTemplate)
            .filter(SectorTemplate.sector_key == tpl["sector_key"], SectorTemplate.step_day == tpl["step_day"])
            .first()
        )
        if not exists:
            db.add(SectorTemplate(**tpl))
    db.commit()


def render_template_text(text: str, variables: dict[str, str]) -> str:
    out = text or ""
    for k, v in variables.items():
        out = out.replace("{{" + k + "}}", (v or "").strip())
    # Support lightweight {opt1|opt2|opt3} spintax so outbound emails are not 100% identical
    out = re.sub(
        r"\{([^{}|]+\|[^{}]+)\}",
        lambda m: random.choice(m.group(1).split("|")),
        out,
    )
    return out
