"""Cold Email Outreach, Unified Inbox & 6-Column CRM Tracking FastAPI Application."""

from __future__ import annotations

import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from googleapiclient.discovery import build
from pydantic import BaseModel
from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from .config import APP_BASE_URL, BASE_DIR
from .crypto import encrypt_secret
from .database import Base, SessionLocal, engine, get_db
from .security import LocalRequestGuard
from .models import AbTest, DraftMessage, EmailAccount, InboxMessage, Lead, OutreachCampaign, SectorTemplate, VerifiedEmailCache
from .services.ai_service import personalize_draft_with_gemini
from .services.email_service import (
    backfill_conversations,
    build_google_oauth_flow,
    log_outbound_message,
    repair_orphan_links,
    send_email_via_account,
    sync_account_inbox,
)
from .services.import_service import import_leads_from_bytes, import_leads_from_path
from .services.scheduler_service import (
    UNCERTAIN_PREFIX,
    ab_sent_count,
    cancel_bulk_send_job,
    enroll_leads_into_campaigns,
    generate_due_followup_drafts_and_archive,
    get_auto_send_status,
    get_bulk_send_status,
    reactivate_sequence,
    recover_interrupted_sends,
    release_account,
    reset_daily_counters_if_needed,
    run_periodic_tick,
    schedule_next_step,
    send_draft_now,
    start_bulk_send_job,
    sync_ab_test_queued_drafts,
)
from .services.settings_service import (
    DEFAULT_SETTINGS,
    SECRET_SETTING_KEYS,
    TR_TZ,
    ensure_seed_data,
    get_all_settings,
    get_public_settings,
    parse_hhmm,
    set_setting,
    tr_today_str,
)
from .services.verifier_service import get_mv_credits, get_mv_job_status, start_mv_verification_job, verify_leads_with_millionverifier

# Allow OAuth2 on http://127.0.0.1 for local desktop usage
os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

_oauth_states: dict[str, dict[str, Any]] = {}
OAUTH_STATE_TTL_SECONDS = 600
_scheduler = BackgroundScheduler(daemon=True)


def _scheduled_job() -> None:
    db = SessionLocal()
    try:
        run_periodic_tick(db)
    except Exception as exc:
        print(f"[SCHEDULER WARN] {exc}")
    finally:
        db.close()


def _run_sqlite_migrations() -> None:
    """Safely add new columns to existing SQLite tables without losing data."""
    with engine.begin() as conn:
        cols = {row[1] for row in conn.execute(text("PRAGMA table_info(leads)")).fetchall()}
        if "mv_status" not in cols:
            conn.execute(text("ALTER TABLE leads ADD COLUMN mv_status VARCHAR(40) NOT NULL DEFAULT 'unverified'"))
        if "mv_subresult" not in cols:
            conn.execute(text("ALTER TABLE leads ADD COLUMN mv_subresult VARCHAR(120) DEFAULT ''"))
        if "mv_verified_at" not in cols:
            conn.execute(text("ALTER TABLE leads ADD COLUMN mv_verified_at DATETIME"))
        if "is_archived" not in cols:
            conn.execute(text("ALTER TABLE leads ADD COLUMN is_archived BOOLEAN NOT NULL DEFAULT 0"))

        camp_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(outreach_campaigns)")).fetchall()}
        if "ab_test_id" not in camp_cols:
            conn.execute(text("ALTER TABLE outreach_campaigns ADD COLUMN ab_test_id INTEGER"))
        if "ab_variant" not in camp_cols:
            conn.execute(text("ALTER TABLE outreach_campaigns ADD COLUMN ab_variant VARCHAR(4) DEFAULT ''"))

        draft_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(draft_messages)")).fetchall()}
        if "ab_test_id" not in draft_cols:
            conn.execute(text("ALTER TABLE draft_messages ADD COLUMN ab_test_id INTEGER"))
        if "ab_variant" not in draft_cols:
            conn.execute(text("ALTER TABLE draft_messages ADD COLUMN ab_variant VARCHAR(4) DEFAULT ''"))

        if "is_edited" not in draft_cols:
            conn.execute(text("ALTER TABLE draft_messages ADD COLUMN is_edited BOOLEAN NOT NULL DEFAULT 0"))

        acc_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(email_accounts)")).fetchall()}
        if "is_deleted" not in acc_cols:
            conn.execute(text("ALTER TABLE email_accounts ADD COLUMN is_deleted BOOLEAN NOT NULL DEFAULT 0"))

        inbox_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(inbox_messages)")).fetchall()}
        if "is_discarded" not in inbox_cols:
            conn.execute(text("ALTER TABLE inbox_messages ADD COLUMN is_discarded BOOLEAN NOT NULL DEFAULT 0"))
        if "is_starred" not in inbox_cols:
            conn.execute(text("ALTER TABLE inbox_messages ADD COLUMN is_starred BOOLEAN NOT NULL DEFAULT 0"))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    Base.metadata.create_all(bind=engine)
    _run_sqlite_migrations()
    db = SessionLocal()
    try:
        ensure_seed_data(db)
        reset_daily_counters_if_needed(db)
        recover_interrupted_sends(db)
        try:
            repair_orphan_links(db)
            backfill_conversations(db)
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            print(f"[startup] Konuşma geçmişi onarılamadı: {exc!r}")
    finally:
        db.close()

    if not _scheduler.running:
        _scheduler.add_job(
            _scheduled_job,
            "interval",
            minutes=2,
            id="outreach_tick",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=120,
        )
        _scheduler.start()
    yield
    if _scheduler.running:
        _scheduler.shutdown(wait=False)


app = FastAPI(title="Lead_Outreach_Automatizer", version="1.0.0", lifespan=lifespan)
app.add_middleware(LocalRequestGuard)


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------

class SmtpAccountCreate(BaseModel):
    email: str
    display_name: str = ""
    password: str
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    daily_limit: int = 20
    signature: str = ""


class AccountUpdate(BaseModel):
    display_name: str | None = None
    daily_limit: int | None = None
    is_active: bool | None = None
    signature: str | None = None


class EnrollRequest(BaseModel):
    lead_ids: list[int]
    sector_key: str | None = None
    account_id: int | None = None


class ManualCampaignCreate(BaseModel):
    contact_name: str
    company_name: str
    contact_email: str = ""
    contact_phone: str = ""
    channel: str = "WhatsApp"
    stage: str = "yazildi"
    next_step_at: str | None = None
    notes: str = ""


class CampaignUpdate(BaseModel):
    channel: str | None = None
    stage: str | None = None
    next_step_at: str | None = None
    sequence_status: str | None = None
    notes: str | None = None
    account_id: int | None = None


class DraftUpdate(BaseModel):
    subject: str | None = None
    body: str | None = None
    account_id: int | None = None


class BulkSendRequest(BaseModel):
    draft_ids: list[int]
    clean_campaign: bool = False


class SeedTestRequest(BaseModel):
    to_emails: list[str]
    account_id: int | None = None
    subject: str = ""
    body: str = ""


class InboxReplyRequest(BaseModel):
    body: str


class TemplateUpsert(BaseModel):
    sector_key: str
    sector_label: str
    step_day: int
    subject: str
    body: str


class SettingsUpdate(BaseModel):
    values: dict[str, str]
    clear_secrets: list[str] = []


class VerifyMvRequest(BaseModel):
    lead_ids: list[int] | None = None
    max_api_calls: int = 100


class BulkLeadIdsRequest(BaseModel):
    lead_ids: list[int]
    archive: bool = True


class AbTestCreate(BaseModel):
    name: str
    sector_key: str = "all"
    target_total_sends: int = 100
    subject_a: str
    body_a: str
    subject_b: str
    body_b: str


class AbTestPatch(BaseModel):
    status: str | None = None
    name: str | None = None
    sector_key: str | None = None
    target_total_sends: int | None = None
    subject_a: str | None = None
    body_a: str | None = None
    subject_b: str | None = None
    body_b: str | None = None
    sync_queued_drafts: bool = False
    dry_run: bool = False  # only report how many queued drafts would change


class AbTestApplyWinner(BaseModel):
    variant: str  # "A" or "B"
    sector_key: str | None = None


# ---------------------------------------------------------------------------
# UI Entry Point
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def index_page():
    html_path = BASE_DIR / "templates" / "index.html"
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Dashboard Stats & Settings
# ---------------------------------------------------------------------------

@app.get("/api/dashboard")
def get_dashboard(db: Session = Depends(get_db)):
    reset_daily_counters_if_needed(db)
    now = datetime.now(timezone.utc)
    settings = get_all_settings(db)
    accounts = db.query(EmailAccount).filter(EmailAccount.is_deleted == False).all()  # noqa: E712
    total_daily_cap = sum(a.daily_limit for a in accounts if a.is_active)
    sent_today = sum(a.sent_today for a in accounts)

    campaigns = db.query(OutreachCampaign).all()
    overdue_count = 0
    stage_counts: dict[str, int] = {}
    for c in campaigns:
        stage_counts[c.stage] = stage_counts.get(c.stage, 0) + 1
        if c.stage not in ("arsivlendi", "bounce") and c.next_step_at:
            ns = c.next_step_at if c.next_step_at.tzinfo else c.next_step_at.replace(tzinfo=timezone.utc)
            if ns <= now:
                overdue_count += 1

    pending_drafts = db.query(DraftMessage).filter(DraftMessage.status == "draft").count()
    unread_replies = (
        db.query(InboxMessage)
        .filter(
            InboxMessage.is_campaign_reply == True,  # noqa: E712
            InboxMessage.is_read == False,           # noqa: E712
            InboxMessage.is_discarded == False,      # noqa: E712
        )
        .count()
    )
    total_leads = db.query(Lead).count()

    return {
        "auto_send_enabled": settings.get("auto_send_enabled", "false").lower() == "true",
        "connected_accounts": len(accounts),
        "active_accounts": sum(1 for a in accounts if a.is_active),
        "sent_today": sent_today,
        "total_daily_cap": total_daily_cap,
        "pending_drafts": pending_drafts,
        "overdue_count": overdue_count,
        "unread_replies": unread_replies,
        "total_leads": total_leads,
        "total_campaigns": len(campaigns),
        "stage_counts": stage_counts,
    }


@app.get("/api/settings")
def api_get_settings(db: Session = Depends(get_db)):
    return get_public_settings(db)


def _validated_settings(db: Session, payload: SettingsUpdate) -> dict[str, str]:
    """Checks the whole update before anything is written."""
    values = {k: v for k, v in payload.values.items() if k != "apply_daily_limit_to_all"}
    for key in SECRET_SETTING_KEYS:
        values.pop(f"{key}_set", None)
        if not (values.get(key) or "").strip():
            values.pop(key, None)  # blank field = keep the stored secret
    for key in payload.clear_secrets:
        if key in SECRET_SETTING_KEYS:
            values[key] = ""

    hours = ("business_hours_start", "business_hours_end")
    if any(k in values for k in hours):
        stored = get_all_settings(db)
        minutes = []
        for k in hours:
            m = parse_hhmm(values[k] if k in values else stored.get(k))
            if m is None and k not in values:
                m = parse_hhmm(DEFAULT_SETTINGS[k])  # an old broken value must not block saving the other field
            if m is None:
                raise HTTPException(status_code=400, detail="Mesai saati SS:DD biçiminde olmalı (ör. 08:30).")
            if k in values:
                values[k] = f"{m // 60:02d}:{m % 60:02d}"
            minutes.append(m)
        if minutes[0] >= minutes[1]:
            raise HTTPException(status_code=400, detail="Mesai başlangıcı bitişten önce olmalı.")
    return values


@app.put("/api/settings")
def api_update_settings(payload: SettingsUpdate, db: Session = Depends(get_db)):
    apply_all = payload.values.get("apply_daily_limit_to_all", "false").lower() == "true"
    for k, v in _validated_settings(db, payload).items():
        set_setting(db, k, v)
    if apply_all and "default_daily_limit" in payload.values:
        try:
            lim = max(1, min(500, int(payload.values["default_daily_limit"])))
            db.query(EmailAccount).update({"daily_limit": lim}, synchronize_session=False)
            db.commit()
        except Exception:
            pass
    return {"ok": True, "settings": get_public_settings(db)}


@app.post("/api/scheduler/tick")
def api_manual_tick(db: Session = Depends(get_db)):
    """Manually trigger inbox sync + due follow-up draft generation + auto-archive."""
    return run_periodic_tick(db)


# ---------------------------------------------------------------------------
# Accounts: Gmail OAuth2 (Primary) + SMTP/IMAP (Fallback)
# ---------------------------------------------------------------------------

@app.get("/api/accounts")
def list_accounts(db: Session = Depends(get_db)):
    reset_daily_counters_if_needed(db)
    accs = (
        db.query(EmailAccount)
        .filter(EmailAccount.is_deleted == False)  # noqa: E712
        .order_by(EmailAccount.id.asc())
        .all()
    )
    return [
        {
            "id": a.id,
            "email": a.email,
            "display_name": a.display_name,
            "provider": a.provider,
            "is_active": a.is_active,
            "daily_limit": a.daily_limit,
            "sent_today": a.sent_today,
            "signature": a.signature,
            "smtp_host": a.smtp_host,
            "smtp_port": a.smtp_port,
            "imap_host": a.imap_host,
            "imap_port": a.imap_port,
            "last_sync_at": _iso_utc(a.last_sync_at),
            "last_send_at": _iso_utc(a.last_send_at),
            "status_message": a.status_message,
        }
        for a in accs
    ]


@app.get("/api/oauth/google/start")
def google_oauth_start(daily_limit: int = 20, db: Session = Depends(get_db)):
    try:
        state_token = secrets.token_urlsafe(24)
        flow = build_google_oauth_flow(db, state=state_token)
        auth_url, _ = flow.authorization_url(
            access_type="offline",
            include_granted_scopes="true",
            prompt="consent select_account",
        )
        now_ts = time.time()
        for old in [k for k, v in _oauth_states.items() if now_ts - v["created"] > OAUTH_STATE_TTL_SECONDS]:
            _oauth_states.pop(old, None)
        _oauth_states[state_token] = {"daily_limit": daily_limit, "created": now_ts}
        return {"auth_url": auth_url}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/oauth/google/callback")
def google_oauth_callback(request: Request, db: Session = Depends(get_db)):
    state_token = request.query_params.get("state", "")
    code = request.query_params.get("code", "")
    err = request.query_params.get("error", "")
    if err or not code:
        return RedirectResponse(url=f"/?oauth_error={err or 'missing_code'}#accounts")

    meta = _oauth_states.pop(state_token, None)
    if meta is None or time.time() - meta["created"] > OAUTH_STATE_TTL_SECONDS:
        # Not started from this panel (or too old): never attach that mailbox as a sender
        return RedirectResponse(url="/?oauth_error=gecersiz_veya_suresi_dolmus_istek#accounts")
    try:
        flow = build_google_oauth_flow(db, state=state_token)
        flow.fetch_token(code=code)
        creds = flow.credentials

        oauth2_srv = build("oauth2", "v2", credentials=creds, cache_discovery=False)
        user_info = oauth2_srv.userinfo().get().execute()
        email_addr = (user_info.get("email") or "").lower().strip()
        display_name = user_info.get("name") or email_addr

        if not email_addr:
            raise ValueError("Google hesabının e-posta adresi alınamadı.")

        acc = db.query(EmailAccount).filter(EmailAccount.email == email_addr).first()
        if acc:
            acc.provider = "gmail_oauth"
            acc.display_name = display_name
            acc.encrypted_oauth_json = encrypt_secret(creds.to_json())
            acc.is_active = True
            acc.status_message = "Gmail OAuth2 bağlı"
            release_account(acc.id)
            _restore_deleted_account(db, acc)
        else:
            acc = EmailAccount(
                email=email_addr,
                display_name=display_name,
                provider="gmail_oauth",
                is_active=True,
                daily_limit=int(meta.get("daily_limit", 20)),
                sent_today=0,
                sent_today_date=tr_today_str(),
                encrypted_oauth_json=encrypt_secret(creds.to_json()),
                status_message="Gmail OAuth2 bağlı",
            )
            db.add(acc)
        db.commit()
        return RedirectResponse(url=f"/?oauth_ok={email_addr}#accounts")
    except Exception as exc:
        return RedirectResponse(url=f"/?oauth_error={str(exc)[:120]}#accounts")


@app.post("/api/accounts/smtp")
def add_smtp_account(payload: SmtpAccountCreate, db: Session = Depends(get_db)):
    email_addr = payload.email.lower().strip()
    if "@" not in email_addr:
        raise HTTPException(status_code=400, detail="Geçersiz e-posta adresi.")
    acc = db.query(EmailAccount).filter(EmailAccount.email == email_addr).first()
    if acc:
        acc.display_name = payload.display_name or acc.display_name
        acc.provider = "smtp_imap"
        acc.smtp_host = payload.smtp_host
        acc.smtp_port = payload.smtp_port
        acc.imap_host = payload.imap_host
        acc.imap_port = payload.imap_port
        acc.daily_limit = payload.daily_limit
        acc.signature = payload.signature
        acc.encrypted_password = encrypt_secret(payload.password)
        acc.is_active = True
        acc.status_message = "SMTP/IMAP bağlı"
        release_account(acc.id)  # credentials changed: try again right away
        _restore_deleted_account(db, acc)
    else:
        acc = EmailAccount(
            email=email_addr,
            display_name=payload.display_name or email_addr,
            provider="smtp_imap",
            is_active=True,
            daily_limit=payload.daily_limit,
            sent_today=0,
            sent_today_date=tr_today_str(),
            signature=payload.signature,
            smtp_host=payload.smtp_host,
            smtp_port=payload.smtp_port,
            imap_host=payload.imap_host,
            imap_port=payload.imap_port,
            encrypted_password=encrypt_secret(payload.password),
            status_message="SMTP/IMAP bağlı",
        )
        db.add(acc)
    db.commit()
    return {"ok": True, "id": acc.id, "email": acc.email}


@app.patch("/api/accounts/{account_id}")
def update_account(account_id: int, payload: AccountUpdate, db: Session = Depends(get_db)):
    acc = db.query(EmailAccount).filter(EmailAccount.id == account_id).first()
    if not acc or acc.is_deleted:
        raise HTTPException(status_code=404, detail="Hesap bulunamadı.")
    if payload.display_name is not None:
        acc.display_name = payload.display_name
    if payload.daily_limit is not None:
        acc.daily_limit = max(1, min(500, payload.daily_limit))
    if payload.is_active is not None:
        acc.is_active = payload.is_active
    if payload.signature is not None:
        acc.signature = payload.signature
    db.commit()
    return {"ok": True}


@app.post("/api/accounts/seed-test")
def run_seed_test(payload: SeedTestRequest, db: Session = Depends(get_db)):
    recipients = [e.strip().lower() for e in payload.to_emails if e and "@" in e.strip()]
    if not recipients:
        raise HTTPException(status_code=400, detail="En az 1 geçerli test e-posta adresi girin.")

    if payload.account_id:
        accounts = db.query(EmailAccount).filter(EmailAccount.id == payload.account_id, EmailAccount.is_active == True).all()  # noqa: E712
    else:
        accounts = db.query(EmailAccount).filter(EmailAccount.is_active == True).all()  # noqa: E712
    if not accounts:
        raise HTTPException(status_code=400, detail="Aktif gönderici hesap bulunamadı.")

    subj_tpl = payload.subject.strip()
    body_tpl = payload.body.strip()
    if not subj_tpl or not body_tpl:
        tpl = db.query(SectorTemplate).filter(SectorTemplate.sector_key == "genel", SectorTemplate.step_day == 1).first()
        if tpl:
            from .services.settings_service import render_template_text
            sample_vars = {
                "hitap": "Ahmet Bey",
                "ad": "Ahmet",
                "firma": "Örnek Firma A.Ş.",
                "sektor": "genel",
                "unvan": "Genel Müdür",
            }
            if not subj_tpl:
                subj_tpl = render_template_text(tpl.subject, sample_vars)
            if not body_tpl:
                body_tpl = render_template_text(tpl.body, sample_vars)
        if not subj_tpl:
            subj_tpl = "Kısa bir merhaba"
        if not body_tpl:
            body_tpl = "Merhaba,\n\nBu bir teslimat ve gelen kutusu yerleşim testidir.\n\nİyi çalışmalar."

    results = []
    sent_cnt = 0
    failed_cnt = 0
    for acc in accounts:
        for rcpt in recipients:
            try:
                res = send_email_via_account(
                    acc,
                    db,
                    to_email=rcpt,
                    subject=f"{subj_tpl}",
                    body_text=body_tpl,
                )
                sent_cnt += 1
                results.append({"account": acc.email, "to": rcpt, "ok": True, "message_id": res.get("gmail_message_id", "")})
            except Exception as exc:
                failed_cnt += 1
                results.append({"account": acc.email, "to": rcpt, "ok": False, "error": str(exc)[:200]})
    return {"ok": True, "sent": sent_cnt, "failed": failed_cnt, "results": results}


ACCOUNT_REMOVED_NOTE = "[HESAP SİLİNDİ]"


def _account_removal_impact(db: Session, acc: EmailAccount) -> dict[str, int]:
    return {
        "followups_stopped": db.query(OutreachCampaign)
        .filter(
            OutreachCampaign.account_id == acc.id,
            OutreachCampaign.sequence_status == "active",
            OutreachCampaign.day1_sent_at.isnot(None),
        )
        .count(),
        "day1_moved": db.query(DraftMessage)
        .filter(DraftMessage.account_id == acc.id, DraftMessage.step_day == 1, DraftMessage.status == "draft")
        .count(),
        "messages_kept": db.query(InboxMessage).filter(InboxMessage.account_id == acc.id).count(),
    }


@app.get("/api/accounts/{account_id}/delete-impact")
def account_delete_impact(account_id: int, db: Session = Depends(get_db)):
    acc = db.query(EmailAccount).filter(EmailAccount.id == account_id).first()
    if not acc or acc.is_deleted:
        raise HTTPException(status_code=404, detail="Hesap bulunamadı.")
    return _account_removal_impact(db, acc)


@app.delete("/api/accounts/{account_id}")
def delete_account(account_id: int, db: Session = Depends(get_db)):
    """
    Removes a sender account. Its mails and tracking history stay: the row is hidden and its credentials are
    wiped. Queued Day 1 drafts move to other accounts; follow-ups stop (they must come from the same address).
    """
    acc = db.query(EmailAccount).filter(EmailAccount.id == account_id).first()
    if not acc or acc.is_deleted:
        raise HTTPException(status_code=404, detail="Hesap bulunamadı.")
    if db.query(DraftMessage.id).filter(DraftMessage.account_id == acc.id, DraftMessage.status == "sending").first():
        raise HTTPException(status_code=409, detail="Bu hesaptan şu anda e-posta gönderiliyor; birazdan tekrar deneyin.")
    impact = _account_removal_impact(db, acc)

    unsent = DraftMessage.status.in_(("draft", "failed"))
    db.query(DraftMessage).filter(DraftMessage.account_id == acc.id, DraftMessage.step_day == 1, unsent).update(
        {"account_id": None}, synchronize_session=False
    )
    db.query(DraftMessage).filter(DraftMessage.account_id == acc.id, DraftMessage.step_day > 1, unsent).update(
        {"status": "cancelled", "error_message": "Gönderen hesap silindi"}, synchronize_session=False
    )
    for c in db.query(OutreachCampaign).filter(OutreachCampaign.account_id == acc.id).all():
        if c.day1_sent_at is None:
            c.account_id = None
        elif c.sequence_status == "active":
            c.sequence_status = "paused"
            c.next_step_at = None
            c.notes = (c.notes + "\n" if c.notes else "") + f"{ACCOUNT_REMOVED_NOTE} {acc.email}"
    db.flush()

    has_history = bool(
        impact["messages_kept"]
        or db.query(DraftMessage.id).filter(DraftMessage.account_id == acc.id).first()
        or db.query(OutreachCampaign.id).filter(OutreachCampaign.account_id == acc.id).first()
    )
    if has_history:
        acc.is_active = False
        acc.is_deleted = True
        acc.encrypted_password = ""
        acc.encrypted_oauth_json = ""
        acc.status_message = "Silindi"
    else:
        db.delete(acc)
    db.commit()
    return {"ok": True, "history_kept": has_history, **impact}


def _restore_deleted_account(db: Session, acc: EmailAccount) -> None:
    """The same address was connected again: show it and continue the follow-ups its removal had stopped."""
    if not acc.is_deleted:
        return
    acc.is_deleted = False
    paused = (
        db.query(OutreachCampaign)
        .filter(OutreachCampaign.account_id == acc.id, OutreachCampaign.sequence_status == "paused")
        .all()
    )
    for c in paused:
        if ACCOUNT_REMOVED_NOTE in (c.notes or ""):
            c.notes = c.notes.replace(ACCOUNT_REMOVED_NOTE, "[HESAP YENİDEN BAĞLANDI]")
            c.sequence_status = "active"
            schedule_next_step(db, c)


@app.post("/api/accounts/{account_id}/sync")
def sync_one_account(account_id: int, db: Session = Depends(get_db)):
    acc = db.query(EmailAccount).filter(EmailAccount.id == account_id).first()
    if not acc or acc.is_deleted:
        raise HTTPException(status_code=404, detail="Hesap bulunamadı.")
    return sync_account_inbox(acc, db)


# ---------------------------------------------------------------------------
# Tracking Panel (6 Columns + Red Overdue Pinning)
# ---------------------------------------------------------------------------

@app.get("/api/tracking")
def list_tracking(
    stage: str = Query("all"),
    stages: str = Query(""),         # comma-separated multi-stage filter
    q: str = Query(""),
    ad_q: str = Query(""),
    isletme_q: str = Query(""),
    channel: str = Query(""),
    step_filter: str = Query("all"), # all | 0 | 1 | 3 | 7 | 12
    due_filter: str = Query("all"),  # all | overdue | upcoming | none
    account_id: str = Query(""),
    include_archived: bool = Query(False),
    db: Session = Depends(get_db),
):
    query = db.query(OutreachCampaign)
    selected_stages = [s.strip() for s in stages.split(",") if s.strip()]
    if selected_stages:
        query = query.filter(OutreachCampaign.stage.in_(selected_stages))
    elif stage != "all":
        query = query.filter(OutreachCampaign.stage == stage)
    elif not include_archived:
        query = query.filter(OutreachCampaign.stage.notin_(("arsivlendi", "bounce")))

    if q.strip():
        like = f"%{q.strip()}%"
        query = query.filter(
            or_(
                OutreachCampaign.contact_name.ilike(like),
                OutreachCampaign.company_name.ilike(like),
                OutreachCampaign.contact_email.ilike(like),
                OutreachCampaign.notes.ilike(like),
            )
        )
    if ad_q.strip():
        like_ad = f"%{ad_q.strip()}%"
        query = query.filter(
            or_(OutreachCampaign.contact_name.ilike(like_ad), OutreachCampaign.contact_email.ilike(like_ad))
        )
    if isletme_q.strip():
        like_is = f"%{isletme_q.strip()}%"
        query = query.filter(
            or_(OutreachCampaign.company_name.ilike(like_is), OutreachCampaign.contact_role.ilike(like_is))
        )
    if channel.strip():
        query = query.filter(OutreachCampaign.channel == channel.strip())
    if step_filter != "all" and step_filter.isdigit():
        query = query.filter(OutreachCampaign.current_step_day == int(step_filter))
    if account_id and account_id.strip().isdigit():
        query = query.filter(OutreachCampaign.account_id == int(account_id.strip()))

    rows = query.all()
    now = datetime.now(timezone.utc)
    acc_map = {a.id: a.email for a in db.query(EmailAccount).all()}

    items = []
    for c in rows:
        ns = c.next_step_at
        if ns and ns.tzinfo is None:
            ns = ns.replace(tzinfo=timezone.utc)
        is_overdue = bool(ns and ns <= now and c.stage not in ("arsivlendi", "bounce"))
        if due_filter == "overdue" and not is_overdue:
            continue
        if due_filter == "upcoming" and (is_overdue or not ns):
            continue
        if due_filter == "none" and ns is not None:
            continue
        items.append(
            {
                "id": c.id,
                "ad": c.contact_name,
                "isletme": c.company_name,
                "email": c.contact_email,
                "telefon": c.contact_phone,
                "rol": c.contact_role,
                "kanal": c.channel,
                "son_mesaj_tarihi": _iso_utc(c.last_message_at),
                "asama": c.stage,
                "sonraki_adim_tarihi": _iso_utc(ns),
                "is_overdue": is_overdue,
                "sequence_status": c.sequence_status,
                "current_step_day": c.current_step_day,
                "account_id": c.account_id,
                "account_email": acc_map.get(c.account_id, ""),
                "sector_key": c.sector_key,
                "notes": c.notes,
            }
        )

    # Pin overdue rows at the very top (earliest overdue first), then upcoming next_step_at
    items.sort(
        key=lambda x: (
            0 if x["is_overdue"] else 1,
            x["sonraki_adim_tarihi"] or "9999-12-31",
            -x["id"],
        )
    )
    return items


@app.post("/api/tracking")
def create_manual_tracking(payload: ManualCampaignCreate, db: Session = Depends(get_db)):
    ns = None
    if payload.next_step_at:
        try:
            ns = datetime.fromisoformat(payload.next_step_at)
        except Exception:
            ns = datetime.now(timezone.utc)
        if ns.year < 2000 or ns.year > 2100:
            raise HTTPException(status_code=400, detail="Geçerli bir yıl seçin (2000–2100).")
        if ns.tzinfo is None:
            ns = ns.replace(tzinfo=timezone.utc)
    c = OutreachCampaign(
        contact_name=payload.contact_name.strip(),
        company_name=payload.company_name.strip(),
        contact_email=payload.contact_email.lower().strip(),
        contact_phone=payload.contact_phone.strip(),
        channel=payload.channel,
        stage=payload.stage,
        last_message_at=datetime.now(timezone.utc),
        next_step_at=ns,
        sequence_status="paused" if payload.channel != "Email" else "active",
        notes=payload.notes,
    )
    db.add(c)
    db.commit()
    return {"ok": True, "id": c.id}


@app.patch("/api/tracking/{campaign_id}")
def update_tracking(campaign_id: int, payload: CampaignUpdate, db: Session = Depends(get_db)):
    c = db.query(OutreachCampaign).filter(OutreachCampaign.id == campaign_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Takip kaydı bulunamadı.")
    if payload.channel is not None:
        c.channel = payload.channel
    notice = ""
    if payload.stage is not None:
        previous_stage = c.stage
        c.stage = payload.stage
        if payload.stage in ("cevap_geldi", "cevap_verildi", "gorusme", "deneme", "odeme"):
            c.sequence_status = "replied"
            db.query(DraftMessage).filter(
                DraftMessage.campaign_id == c.id, DraftMessage.status == "draft"
            ).update({"status": "cancelled", "error_message": f"Aşama '{payload.stage}' olarak güncellendi"})
        elif payload.stage == "arsivlendi":
            c.sequence_status = "archived"
            c.next_step_at = None
            db.query(DraftMessage).filter(
                DraftMessage.campaign_id == c.id, DraftMessage.status == "draft"
            ).update({"status": "cancelled", "error_message": "Arşivlendiği için takip iptal edildi"})
        elif payload.stage == "bounce":
            c.sequence_status = "bounced"
            c.next_step_at = None
            db.query(DraftMessage).filter(
                DraftMessage.campaign_id == c.id, DraftMessage.status == "draft"
            ).update({"status": "cancelled", "error_message": "Bounce nedeniyle iptal edildi"})
            if c.contact_email:
                db.query(Lead).filter(Lead.email == c.contact_email.lower().strip()).update(
                    {"mv_status": "invalid", "mv_subresult": "Bounce (Teslim Edilemedi)"},
                    synchronize_session=False,
                )
        elif payload.stage in ("yazildi", "mail_gonderildi") and c.channel == "Email":
            notice = _resume_after_stage_change(db, c, previous_stage)
    if payload.next_step_at is not None:
        if payload.next_step_at == "":
            c.next_step_at = None
        else:
            try:
                dt = datetime.fromisoformat(payload.next_step_at)
            except ValueError:
                raise HTTPException(status_code=400, detail="Geçersiz tarih formatı.")
            if dt.year < 2000 or dt.year > 2100:
                raise HTTPException(status_code=400, detail="Geçerli bir yıl seçin (2000–2100).")
            c.next_step_at = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    if payload.sequence_status is not None:
        c.sequence_status = payload.sequence_status
    if payload.notes is not None:
        c.notes = payload.notes
    if payload.account_id is not None:
        c.account_id = payload.account_id
    db.commit()
    return {"ok": True, "notice": notice}


def _resume_after_stage_change(db: Session, c: OutreachCampaign, previous_stage: str) -> str:
    """Stage set back to a sending stage: restart the sequence if it had been stopped by the stage."""
    if c.sequence_status == "unsubscribed":
        return "Bu kişi abonelikten çıktığı için takip e-postaları yeniden başlatılmadı."
    if c.sequence_status not in ("replied", "archived", "bounced"):
        return ""
    has_reply = (
        db.query(InboxMessage.id)
        .filter(InboxMessage.campaign_id == c.id, InboxMessage.is_campaign_reply == True)  # noqa: E712
        .first()
    )
    if has_reply:
        c.sequence_status = "replied"
        return "Bu kişi daha önce yanıt verdiği için otomatik takipler yeniden başlatılmadı."
    sender = db.query(EmailAccount).filter(EmailAccount.id == c.account_id).first() if c.account_id else None
    if c.day1_sent_at and sender and sender.is_deleted:
        return f"Gönderen hesap ({sender.email}) silindiği için takipler yeniden başlatılmadı; önce hesabı yeniden bağlayın."
    reactivate_sequence(db, c)
    if previous_stage == "bounce":
        return "Takip yeniden başladı. Adres hâlâ 'geçersiz' işaretli; doğruluğundan emin olun."
    return "Takip e-postaları yeniden başlatıldı." if c.sequence_status == "active" else ""


@app.delete("/api/tracking/{campaign_id}")
def delete_tracking(campaign_id: int, db: Session = Depends(get_db)):
    c = db.query(OutreachCampaign).filter(OutreachCampaign.id == campaign_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Takip kaydı bulunamadı.")
    res = _remove_from_sequence(db, [c])
    if res["busy"]:
        db.rollback()
        raise HTTPException(status_code=409, detail="Bu kişiye şu anda e-posta gönderiliyor; birazdan tekrar deneyin.")
    db.commit()
    return {"ok": True, **res}


# ---------------------------------------------------------------------------
# Draft & Approval Queue (Manual Send now, Auto-Send toggleable)
# ---------------------------------------------------------------------------

def _tr_day(dt: datetime) -> str:
    """TR calendar day (YYYY-MM-DD) of a stored UTC datetime."""
    aware = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return aware.astimezone(TR_TZ).strftime("%Y-%m-%d")


def _tr_range(date_str: str, days: int) -> tuple[datetime, datetime, date]:
    """[start, end) in naive UTC (as SQLite stores it) for `days` TR days ending on date_str (inclusive)."""
    try:
        last = date.fromisoformat((date_str or "").strip())
    except ValueError:
        last = datetime.now(TR_TZ).date()
    days = max(1, min(int(days or 1), 366))
    first = last - timedelta(days=days - 1)
    start = datetime(first.year, first.month, first.day, tzinfo=TR_TZ).astimezone(timezone.utc).replace(tzinfo=None)
    end = datetime(last.year, last.month, last.day, tzinfo=TR_TZ).astimezone(timezone.utc).replace(tzinfo=None) + timedelta(days=1)
    return start, end, last


def _draft_row(d: DraftMessage, c: OutreachCampaign | None, acc_map: dict[int, str]) -> dict[str, Any]:
    return {
        "id": d.id,
        "campaign_id": d.campaign_id,
        "account_id": d.account_id,
        "account_email": acc_map.get(d.account_id, "(Hesap atanmadı)"),
        "contact_name": c.contact_name if c else "",
        "company_name": c.company_name if c else "",
        "sector_key": c.sector_key if c else "genel",
        "step_day": d.step_day,
        "to_email": d.to_email,
        "subject": d.subject,
        "body": d.body,
        "status": d.status,
        "scheduled_for": _iso_utc(d.scheduled_for),
        "sent_at": _iso_utc(d.sent_at),
        "updated_at": _iso_utc(d.updated_at),
        "error_message": d.error_message,
        "uncertain": (d.error_message or "").startswith(UNCERTAIN_PREFIX),
        "ai_personalized": d.ai_personalized,
        "ab_test_id": d.ab_test_id,
        "ab_variant": d.ab_variant or "",
    }


@app.get("/api/drafts")
def list_drafts(
    status: str = Query("draft"),
    date_str: str = Query("", alias="date"),
    days: int = Query(1),
    step: str = Query(""),
    db: Session = Depends(get_db),
):
    q = db.query(DraftMessage)
    if status == "cancelled":
        q = q.filter(DraftMessage.status.in_(("cancelled", "skipped")))
    elif status != "all":
        q = q.filter(DraftMessage.status == status)
    if step.strip().isdigit():
        q = q.filter(DraftMessage.step_day == int(step.strip()))
    if status in ("sent", "failed", "cancelled"):
        # Date filter applies to finished drafts only (by send / last-attempt time, TR calendar day)
        ts_col = DraftMessage.sent_at if status == "sent" else DraftMessage.updated_at
        if date_str.strip():
            start, end, _ = _tr_range(date_str, days)
            q = q.filter(ts_col >= start, ts_col < end)
            rows = q.order_by(ts_col.desc(), DraftMessage.id.desc()).all()
        else:
            rows = q.order_by(ts_col.desc(), DraftMessage.id.desc()).limit(300).all()
    else:
        rows = q.order_by(DraftMessage.scheduled_for.asc(), DraftMessage.id.desc()).limit(300).all()
    acc_map = {a.id: a.email for a in db.query(EmailAccount).all()}
    camp_ids = {d.campaign_id for d in rows}
    camp_map = {c.id: c for c in db.query(OutreachCampaign).filter(OutreachCampaign.id.in_(camp_ids)).all()} if camp_ids else {}
    return [_draft_row(d, camp_map.get(d.campaign_id), acc_map) for d in rows]


@app.get("/api/drafts/digest")
def drafts_digest(date_str: str = Query("", alias="date"), days: int = Query(1), db: Session = Depends(get_db)):
    """Day summary for the draft queue: what went out (by sequence step) and, for today, what is still planned and why."""
    days = max(1, min(int(days or 1), 366))
    start, end, last = _tr_range(date_str, days)
    sent = (
        db.query(DraftMessage)
        .filter(DraftMessage.status == "sent", DraftMessage.sent_at >= start, DraftMessage.sent_at < end)
        .all()
    )
    by_step: dict[str, int] = {"1": 0, "3": 0, "7": 0, "12": 0}
    step_window: dict[str, list[str]] = {}
    for d in sent:
        k = str(d.step_day)
        by_step[k] = by_step.get(k, 0) + 1
        iso = _iso_utc(d.sent_at)
        w = step_window.setdefault(k, [iso, iso])
        w[0], w[1] = min(w[0], iso), max(w[1], iso)
    failed = (
        db.query(DraftMessage)
        .filter(DraftMessage.status == "failed", DraftMessage.updated_at >= start, DraftMessage.updated_at < end)
        .count()
    )
    today = datetime.now(TR_TZ).date()
    out: dict[str, Any] = {
        "date": last.isoformat(),
        "days": days,
        "is_today": days == 1 and last == today,
        "sent_total": len(sent),
        "by_step": by_step,
        "step_window": step_window,
        "failed": failed,
        "plan": None,
    }
    if not out["is_today"]:
        return out

    st = get_auto_send_status(db)
    settings = get_all_settings(db)
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    pending = db.query(DraftMessage).filter(DraftMessage.status == "draft").all()
    pend_by_step: dict[str, int] = {}
    due_by_step: dict[str, int] = {}
    next_due = None
    for d in pending:
        k = str(d.step_day)
        pend_by_step[k] = pend_by_step.get(k, 0) + 1
        sf = d.scheduled_for.replace(tzinfo=None) if d.scheduled_for else None
        if sf is None or sf <= now_naive:
            due_by_step[k] = due_by_step.get(k, 0) + 1
        elif next_due is None or sf < next_due:
            next_due = sf

    new_limit = int(settings.get("daily_new_leads_limit", "3") or 3)
    hours_on = settings.get("business_hours_enabled", "true").lower() == "true"
    reasons: list[str] = []
    if not st["enabled"]:
        reasons.append("Otomatik gönderim kapalı; taslaklar siz 'Gönder' demeden çıkmaz.")
    elif not st["within_hours"]:
        reasons.append(f"Mesai saatleri dışındayız ({settings.get('business_hours_start', '08:30')}–{settings.get('business_hours_end', '17:30')}).")
    day1_due = due_by_step.get("1", 0)
    day1_cap = sum(a["day1_left"] for a in st["per_account"])
    if day1_due and day1_cap == 0:
        reasons.append(
            f"{day1_due} adet 1. gün taslağı bekliyor: {len(st['per_account'])} hesabın günlük yeni kişi kotası "
            f"(hesap başına {new_limit}) doldu."
        )
    elif day1_due > day1_cap:
        reasons.append(f"Bugün {day1_cap} yeni kişiye daha gönderilebilir; kalan {day1_due - day1_cap} adet 1. gün taslağı sonraki günlere kalacak.")
    full_accounts = [
        a.email
        for a in db.query(EmailAccount).filter(EmailAccount.is_active == True).all()  # noqa: E712
        if a.sent_today >= a.daily_limit
    ]
    if full_accounts:
        reasons.append(f"Günlük toplam limiti dolan hesap: {', '.join(full_accounts)}.")
    on_hold = [a for a in st["per_account"] if a["hold_minutes"]]
    if on_hold:
        reasons.append(
            "Bağlantı veya giriş hatası nedeniyle bekletilen hesap: "
            + ", ".join(f"{a['email']} ({a['hold_minutes']} dk)" for a in on_hold)
            + "."
        )
    failed_open = db.query(DraftMessage).filter(DraftMessage.status == "failed").count()
    if failed_open:
        reasons.append(f"{failed_open} hatalı taslak karar bekliyor: 'Hatalılar' listesinden tekrar deneyin veya silin.")
    not_due = sum(pend_by_step.values()) - sum(due_by_step.values())
    if not_due and next_due:
        reasons.append(f"{not_due} taslağın vadesi henüz gelmedi (ilki {_iso_utc(next_due)}).")
    if st["remaining_today"] == 0 and sum(pend_by_step.values()):
        when = (
            f"bir sonraki mesai başlangıcında ({settings.get('business_hours_start', '08:30')})"
            if hours_on
            else "gece yarısından (00:00) sonra"
        )
        reasons.append(f"Kuyruktaki taslaklar {when} gönderilmeye devam edecek.")

    out["plan"] = {
        "enabled": st["enabled"],
        "within_hours": st["within_hours"],
        "remaining_today": st["remaining_today"],
        "pending_total": st["pending_total"],
        "pending_by_step": pend_by_step,
        "due_by_step": due_by_step,
        "next_send_at": st["next_send_at"],
        "daily_new_leads_limit": new_limit,
        "business_hours_enabled": hours_on,
        "per_account": st["per_account"],
        "reasons": reasons,
    }
    return out


def _norm_text(value: str | None) -> str:
    return (value or "").replace("\r\n", "\n").strip()


@app.patch("/api/drafts/{draft_id}")
def update_draft(draft_id: int, payload: DraftUpdate, db: Session = Depends(get_db)):
    d = db.query(DraftMessage).filter(DraftMessage.id == draft_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Taslak bulunamadı.")
    if d.status != "draft":
        raise HTTPException(status_code=409, detail="Bu taslak artık düzenlenemez (gönderilmiş, gönderiliyor veya iptal edilmiş).")
    for field in ("subject", "body"):
        new = getattr(payload, field)
        # The panel saves the whole card (also right before "Gönder"); only a real change counts as an edit
        if new is not None and _norm_text(new) != _norm_text(getattr(d, field)):
            setattr(d, field, new)
            d.is_edited = True
    if payload.account_id is not None:
        d.account_id = payload.account_id
        c = db.query(OutreachCampaign).filter(OutreachCampaign.id == d.campaign_id).first()
        if c and not c.gmail_thread_id:
            c.account_id = payload.account_id
    db.commit()
    return {"ok": True}


@app.post("/api/drafts/{draft_id}/send")
def api_send_draft(draft_id: int, db: Session = Depends(get_db)):
    res = send_draft_now(db, draft_id)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "Gönderim başarısız."))
    return res


@app.post("/api/drafts/{draft_id}/retry")
def api_retry_draft(draft_id: int, db: Session = Depends(get_db)):
    """Puts a failed draft back into the queue."""
    changed = (
        db.query(DraftMessage)
        .filter(DraftMessage.id == draft_id, DraftMessage.status == "failed")
        .update({"status": "draft", "error_message": ""}, synchronize_session=False)
    )
    db.commit()
    if not changed:
        raise HTTPException(status_code=409, detail="Yalnızca hatalı taslaklar tekrar denenebilir.")
    return {"ok": True}


@app.post("/api/drafts/send-bulk")
def api_send_bulk(payload: BulkSendRequest, db: Session = Depends(get_db)):
    return start_bulk_send_job(db, payload.draft_ids)


@app.get("/api/drafts/send-bulk/status")
def api_send_bulk_status():
    return get_bulk_send_status()


@app.get("/api/auto-send/status")
def api_auto_send_status(db: Session = Depends(get_db)):
    return get_auto_send_status(db)


@app.post("/api/drafts/send-bulk/cancel")
def api_send_bulk_cancel():
    return cancel_bulk_send_job()


def _remove_from_sequence(db: Session, campaigns: list[OutreachCampaign]) -> dict[str, int]:
    """
    Take people out of the sequence (caller commits).
    - Never mailed: the record is deleted and the lead returns to "Hazır".
    - Already mailed: the record is archived, so the person cannot be enrolled and mailed again by mistake
      and reports / daily quotas keep the send.
    - A mail is being sent right now: left alone ("busy").
    """
    res = {"removed": 0, "archived": 0, "busy": 0}
    ids = [c.id for c in campaigns]
    if not ids:
        return res

    def having(status: str) -> set[int]:
        rows = db.query(DraftMessage.campaign_id).filter(DraftMessage.campaign_id.in_(ids), DraftMessage.status == status)
        return {cid for (cid,) in rows}

    # Cancel first: this takes the write lock, so no draft can be claimed for sending between check and delete
    db.query(DraftMessage).filter(
        DraftMessage.campaign_id.in_(ids), DraftMessage.status.in_(("draft", "failed"))
    ).update({"status": "cancelled", "error_message": "Kişi sekanstan çıkarıldı"}, synchronize_session=False)
    sending, sent = having("sending"), having("sent")
    for c in campaigns:
        if c.id in sending:
            res["busy"] += 1
        elif c.day1_sent_at is not None or c.id in sent:
            c.stage = "arsivlendi"
            if c.sequence_status in ("active", "paused"):
                c.sequence_status = "archived"
            c.next_step_at = None
            res["archived"] += 1
        else:
            if c.lead_id is not None:
                db.query(Lead).filter(Lead.id == c.lead_id).update({"is_enrolled": False}, synchronize_session=False)
            db.query(InboxMessage).filter(InboxMessage.campaign_id == c.id).update(
                {"campaign_id": None}, synchronize_session=False
            )
            db.delete(c)
            res["removed"] += 1
    db.flush()
    return res


def _discard_drafts(db: Session, drafts: list[DraftMessage], *, clean_campaign: bool) -> dict[str, int]:
    """
    Delete unsent drafts (caller commits). Every change is conditional on the status we saw, so a draft that
    auto-send claims at the same moment is left alone.
    - Day 1 draft of someone never mailed: the person leaves the sequence (nothing would ever be sent).
    - Follow-up draft: only that step is skipped, the later steps continue.
    """
    res = {"deleted": 0, "skipped_steps": 0, "busy": 0}
    touched: set[int] = set()
    day1_campaigns: set[int] = set()
    for d in drafts:
        did, step, status = d.id, d.step_day, d.status
        if status in ("sent", "sending"):
            res["busy"] += 1
            continue
        camp = db.query(OutreachCampaign).filter(OutreachCampaign.id == d.campaign_id).first()
        row = db.query(DraftMessage).filter(DraftMessage.id == did, DraftMessage.status == status)
        skip_step = bool(
            not clean_campaign and step > 1 and status in ("draft", "failed") and camp and camp.sequence_status == "active"
        )
        if skip_step:
            n = row.update(
                {"status": "skipped", "error_message": "Bu adım kullanıcı tarafından atlandı"}, synchronize_session=False
            )
        else:
            n = row.delete(synchronize_session=False)
        if not n:
            res["busy"] += 1
            continue
        res["deleted"] += 1
        if camp:
            touched.add(camp.id)
            if step == 1:
                day1_campaigns.add(camp.id)
            if skip_step and camp.current_step_day < step:
                camp.current_step_day = step
                schedule_next_step(db, camp)
                res["skipped_steps"] += 1
    db.flush()
    db.expire_all()

    targets = []
    if clean_campaign and touched:
        targets = db.query(OutreachCampaign).filter(OutreachCampaign.id.in_(touched)).all()
    elif day1_campaigns:
        rows = db.query(DraftMessage.campaign_id).filter(DraftMessage.campaign_id.in_(day1_campaigns))
        has_draft = {cid for (cid,) in rows}
        targets = (
            db.query(OutreachCampaign)
            .filter(
                OutreachCampaign.id.in_(day1_campaigns - has_draft),
                OutreachCampaign.stage == "yazildi",
                OutreachCampaign.day1_sent_at.is_(None),
            )
            .all()
        )
    cleaned = _remove_from_sequence(db, targets)
    res["busy"] += cleaned["busy"]
    res["campaigns_cleaned"] = cleaned["removed"]
    res["campaigns_archived"] = cleaned["archived"]
    return res


@app.post("/api/drafts/delete-bulk")
def api_delete_bulk_drafts(payload: BulkSendRequest, db: Session = Depends(get_db)):
    drafts = []
    if payload.draft_ids:
        drafts = (
            db.query(DraftMessage)
            .filter(DraftMessage.id.in_(payload.draft_ids), DraftMessage.status != "sent")
            .all()
        )
    res = _discard_drafts(db, drafts, clean_campaign=payload.clean_campaign)
    db.commit()
    return {"ok": True, **res}


@app.post("/api/drafts/{draft_id}/ai-personalize")
def api_ai_personalize(draft_id: int, db: Session = Depends(get_db)):
    d = db.query(DraftMessage).filter(DraftMessage.id == draft_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Taslak bulunamadı.")
    if d.status != "draft":
        raise HTTPException(status_code=409, detail="Yalnızca bekleyen taslaklar kişiselleştirilebilir.")
    c = db.query(OutreachCampaign).filter(OutreachCampaign.id == d.campaign_id).first()
    lead = db.query(Lead).filter(Lead.id == c.lead_id).first() if (c and c.lead_id) else None
    try:
        res = personalize_draft_with_gemini(
            subject=d.subject,
            body=d.body,
            contact_name=c.contact_name if c else "",
            company_name=c.company_name if c else "",
            role=c.contact_role if c else "",
            sector=(lead.sector if lead else (c.sector_key if c else "")),
            city=(lead.city if lead else ""),
            notes=(lead.notes if lead else (c.notes if c else "")),
        )
        # Gemini takes a while: the draft may have been sent meanwhile
        changed = (
            db.query(DraftMessage)
            .filter(DraftMessage.id == draft_id, DraftMessage.status == "draft")
            .update({"subject": res["subject"], "body": res["body"], "ai_personalized": True}, synchronize_session=False)
        )
        db.commit()
        if not changed:
            raise ValueError("Taslak bu sırada gönderildi veya iptal edildi.")
        return {"ok": True, "subject": res["subject"], "body": res["body"]}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/drafts/{draft_id}")
def delete_draft(draft_id: int, db: Session = Depends(get_db)):
    d = db.query(DraftMessage).filter(DraftMessage.id == draft_id).first()
    if not d:
        raise HTTPException(status_code=404, detail="Taslak bulunamadı.")
    res = _discard_drafts(db, [d], clean_campaign=False)
    if not res["deleted"]:
        db.rollback()
        raise HTTPException(status_code=409, detail="Bu taslak gönderildi veya şu anda gönderiliyor; silinemez.")
    db.commit()
    return {"ok": True, **res}


@app.post("/api/drafts/generate-due")
def api_generate_due(db: Session = Depends(get_db)):
    return generate_due_followup_drafts_and_archive(db)


# ---------------------------------------------------------------------------
# Unified Inbox (All 5 Accounts — Campaign Replies + All Mail + Reply)
# ---------------------------------------------------------------------------

@app.get("/api/inbox")
def list_inbox(
    tab: str = Query("replies"),  # replies | all | sent | everything | bounces
    account_id: int | None = Query(None),
    q: str = Query(""),
    db: Session = Depends(get_db),
):
    query = db.query(InboxMessage).filter(InboxMessage.is_discarded == False)  # noqa: E712
    if tab == "replies":
        query = query.filter(InboxMessage.is_campaign_reply == True)  # noqa: E712
    elif tab == "all":
        query = query.filter(InboxMessage.is_outbound == False)  # noqa: E712
    elif tab == "sent":
        query = query.filter(InboxMessage.is_outbound == True)  # noqa: E712
    elif tab == "bounces":
        query = query.filter(or_(InboxMessage.is_bounce == True, InboxMessage.is_auto_reply == True))  # noqa: E712
    if account_id:
        query = query.filter(InboxMessage.account_id == account_id)
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.filter(
            or_(
                InboxMessage.from_email.ilike(like),
                InboxMessage.from_name.ilike(like),
                InboxMessage.to_email.ilike(like),
                InboxMessage.subject.ilike(like),
                InboxMessage.snippet.ilike(like),
            )
        )

    rows = query.order_by(InboxMessage.is_starred.desc(), InboxMessage.received_at.desc()).limit(200).all()
    acc_map = {a.id: a.email for a in db.query(EmailAccount).all()}
    return [_inbox_row(m, acc_map) for m in rows]


def _inbox_row(m: InboxMessage, acc_map: dict[int, str]) -> dict:
    return {
        "id": m.id,
        "account_id": m.account_id,
        "account_email": acc_map.get(m.account_id, ""),
        "thread_id": m.thread_id,
        "from_email": m.from_email,
        "from_name": m.from_name,
        "to_email": m.to_email,
        "subject": m.subject,
        "snippet": m.snippet,
        "body_text": m.body_text,
        "received_at": _iso_utc(m.received_at),
        "is_read": m.is_read,
        "is_outbound": m.is_outbound,
        "campaign_id": m.campaign_id,
        "is_campaign_reply": m.is_campaign_reply,
        "is_bounce": m.is_bounce,
        "is_auto_reply": m.is_auto_reply,
        "is_starred": bool(m.is_starred),
    }


def _iso_utc(dt: datetime | None) -> str | None:
    """Stored datetimes are UTC but come back naive from SQLite; mark them as UTC for the browser."""
    if not dt:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


def _sort_key(m: InboxMessage) -> datetime:
    dt = m.received_at or datetime.min
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@app.get("/api/inbox/conversations")
def list_conversations(
    account_id: int | None = Query(None),
    q: str = Query(""),
    db: Session = Depends(get_db),
):
    """One entry per campaign that got at least one real reply: the full back-and-forth lives in it."""
    camp_ids = [
        cid
        for (cid,) in db.query(InboxMessage.campaign_id)
        .filter(
            InboxMessage.is_campaign_reply == True,  # noqa: E712
            InboxMessage.is_discarded == False,  # noqa: E712
            InboxMessage.campaign_id.isnot(None),
        )
        .distinct()
        .all()
    ]
    if not camp_ids:
        return []
    camps = {c.id: c for c in db.query(OutreachCampaign).filter(OutreachCampaign.id.in_(camp_ids)).all()}
    acc_map = {a.id: a.email for a in db.query(EmailAccount).all()}
    msgs_by_camp: dict[int, list[InboxMessage]] = {}
    for m in (
        db.query(InboxMessage)
        .filter(InboxMessage.campaign_id.in_(camp_ids), InboxMessage.is_discarded == False)  # noqa: E712
        .all()
    ):
        msgs_by_camp.setdefault(m.campaign_id, []).append(m)

    needle = q.strip().lower()
    out = []
    for cid, msgs in msgs_by_camp.items():
        c = camps.get(cid)
        if not c or not msgs:
            continue
        msgs.sort(key=_sort_key)
        last = msgs[-1]
        if account_id and not any(m.account_id == account_id for m in msgs):
            continue
        if needle:
            hay = " ".join(
                [c.contact_name or "", c.contact_email or "", c.company_name or ""]
                + [m.subject or "" for m in msgs]
            ).lower()
            if needle not in hay:
                continue
        out.append(
            {
                "campaign_id": cid,
                "contact_name": c.contact_name,
                "contact_email": c.contact_email,
                "company_name": c.company_name,
                "stage": c.stage,
                "account_email": acc_map.get(last.account_id, ""),
                "last_at": _iso_utc(last.received_at),
                "last_subject": last.subject,
                "last_snippet": (last.snippet or last.body_text or "")[:140],
                "last_is_outbound": bool(last.is_outbound),
                "message_count": len(msgs),
                "unread_count": sum(1 for m in msgs if not m.is_read and not m.is_outbound),
                "is_starred": any(m.is_starred for m in msgs),
            }
        )
    out.sort(key=lambda x: (0 if x["is_starred"] else 1, -(datetime.fromisoformat(x["last_at"]).timestamp() if x["last_at"] else 0)))
    return out


@app.get("/api/inbox/conversation")
def get_conversation(
    campaign_id: int | None = Query(None),
    msg_id: int | None = Query(None),
    db: Session = Depends(get_db),
):
    """Whole conversation, oldest first: by campaign when known, otherwise by mail thread."""
    acc_map = {a.id: a.email for a in db.query(EmailAccount).all()}
    msgs: list[InboxMessage] = []
    if not campaign_id and msg_id:
        anchor = db.query(InboxMessage).filter(InboxMessage.id == msg_id).first()
        if not anchor:
            raise HTTPException(status_code=404, detail="Mesaj bulunamadı.")
        if anchor.campaign_id:
            campaign_id = anchor.campaign_id
        else:
            keys = {k for k in (anchor.thread_id, anchor.message_id_header) if k}
            if keys:
                msgs = (
                    db.query(InboxMessage)
                    .filter(
                        InboxMessage.account_id == anchor.account_id,
                        InboxMessage.is_discarded == False,  # noqa: E712
                        or_(InboxMessage.thread_id.in_(keys), InboxMessage.message_id_header.in_(keys)),
                    )
                    .all()
                )
            if anchor not in msgs:
                msgs.append(anchor)
    camp = None
    if campaign_id:
        camp = db.query(OutreachCampaign).filter(OutreachCampaign.id == campaign_id).first()
        msgs = (
            db.query(InboxMessage)
            .filter(InboxMessage.campaign_id == campaign_id, InboxMessage.is_discarded == False)  # noqa: E712
            .all()
        )
    if not msgs and not camp:
        raise HTTPException(status_code=404, detail="Konuşma bulunamadı.")
    msgs.sort(key=_sort_key)
    return {
        "campaign": (
            {
                "id": camp.id,
                "contact_name": camp.contact_name,
                "contact_email": camp.contact_email,
                "company_name": camp.company_name,
                "stage": camp.stage,
                "account_email": acc_map.get(camp.account_id, ""),
            }
            if camp
            else None
        ),
        "messages": [_inbox_row(m, acc_map) for m in msgs],
    }


@app.post("/api/inbox/conversation/mark-read")
def mark_conversation_read(ids: list[int] = Body(..., embed=True), db: Session = Depends(get_db)):
    if ids:
        db.query(InboxMessage).filter(InboxMessage.id.in_(ids)).update(
            {"is_read": True}, synchronize_session=False
        )
        db.commit()
    return {"ok": True}


@app.post("/api/inbox/conversation/star")
def toggle_conversation_star(
    payload: dict = Body(...),
    db: Session = Depends(get_db),
):
    campaign_id = payload.get("campaign_id")
    msg_id = payload.get("msg_id")
    desired = payload.get("starred")
    if campaign_id:
        q = db.query(InboxMessage).filter(
            InboxMessage.campaign_id == int(campaign_id),
            InboxMessage.is_discarded == False,  # noqa: E712
        )
        rows = q.all()
        if not rows:
            raise HTTPException(status_code=404, detail="Konuşma bulunamadı.")
        new_val = (not any(m.is_starred for m in rows)) if desired is None else bool(desired)
        q.update({"is_starred": new_val}, synchronize_session=False)
        db.commit()
        return {"ok": True, "is_starred": new_val}
    if msg_id:
        m = db.query(InboxMessage).filter(InboxMessage.id == int(msg_id)).first()
        if not m:
            raise HTTPException(status_code=404, detail="Mesaj bulunamadı.")
        new_val = (not bool(m.is_starred)) if desired is None else bool(desired)
        m.is_starred = new_val
        db.commit()
        return {"ok": True, "is_starred": new_val}
    raise HTTPException(status_code=400, detail="campaign_id veya msg_id gerekli.")


@app.post("/api/inbox/sync-all")
def sync_all_inboxes(db: Session = Depends(get_db)):
    results = []
    for acc in db.query(EmailAccount).filter(EmailAccount.is_active == True).all():  # noqa: E712
        r = sync_account_inbox(acc, db)
        results.append({"email": acc.email, **r})
    return {"results": results}


@app.post("/api/inbox/{msg_id}/reply")
def reply_inbox_message(msg_id: int, payload: InboxReplyRequest, db: Session = Depends(get_db)):
    msg = db.query(InboxMessage).filter(InboxMessage.id == msg_id).first()
    if not msg:
        raise HTTPException(status_code=404, detail="Mesaj bulunamadı.")
    acc = db.query(EmailAccount).filter(EmailAccount.id == msg.account_id).first()
    if not acc:
        raise HTTPException(status_code=400, detail="Gönderici hesap bulunamadı.")
    subj = msg.subject if msg.subject.lower().startswith("re:") else f"Re: {msg.subject}"
    # Replying to one of our own sent mails continues the thread towards its recipient
    reply_to = msg.to_email if msg.is_outbound else msg.from_email
    if not reply_to:
        raise HTTPException(status_code=400, detail="Yanıtlanacak adres bulunamadı.")
    try:
        sent = send_email_via_account(
            acc,
            db,
            to_email=reply_to,
            subject=subj,
            body_text=payload.body,
            thread_id=msg.thread_id or "",
            in_reply_to=msg.message_id_header or "",
        )
        msg.is_read = True
        now = datetime.now(timezone.utc)
        if msg.campaign_id:
            camp = db.query(OutreachCampaign).filter(OutreachCampaign.id == msg.campaign_id).first()
            if camp:
                camp.last_message_at = now
        # Log outbound reply in unified inbox (Giden)
        log_outbound_message(
            db,
            acc,
            sent,
            to_email=reply_to,
            subject=subj,
            body_text=payload.body,
            thread_id=msg.thread_id or "",
            campaign_id=msg.campaign_id,
        )
        db.commit()
        return {"ok": True}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/inbox/{msg_id}/mark-read")
def mark_inbox_read(msg_id: int, db: Session = Depends(get_db)):
    msg = db.query(InboxMessage).filter(InboxMessage.id == msg_id).first()
    if msg:
        msg.is_read = True
        db.commit()
    return {"ok": True}


@app.delete("/api/inbox/{msg_id}")
def discard_inbox_message(msg_id: int, db: Session = Depends(get_db)):
    msg = db.query(InboxMessage).filter(InboxMessage.id == msg_id).first()
    if not msg:
        raise HTTPException(status_code=404, detail="Mesaj bulunamadı.")
    msg.is_discarded = True
    msg.is_read = True
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Lead & Decision-Maker Importer + Search Explorer
# ---------------------------------------------------------------------------

@app.post("/api/leads/import")
async def api_import_leads(
    file: UploadFile = File(...),
    exclude_generic_emails: bool = Form(True),
    db: Session = Depends(get_db),
):
    content = await file.read()
    return import_leads_from_bytes(
        db,
        filename=file.filename or "leads.csv",
        content=content,
        exclude_generic_emails=exclude_generic_emails,
    )


@app.post("/api/leads/import-preset")
def api_import_preset(db: Session = Depends(get_db)):
    """One-click import of generated Top 35% decision-maker spreadsheets from lead_engine/outputs."""
    root = BASE_DIR.parent / "lead_engine" / "outputs"
    candidates = sorted(root.glob("*/*_karar_vericiler_top35.xlsx")) if root.exists() else []
    results = []
    for p in candidates:
        if p.exists():
            results.append(import_leads_from_path(db, p, exclude_generic_emails=True))
    return {"results": results}


@app.get("/api/leads/filter-options")
def leads_filter_options(db: Session = Depends(get_db)):
    """Distinct sorted dropdown options (with counts) for every select-filter column."""
    from collections import Counter

    rows = db.query(Lead.city, Lead.sector, Lead.role, Lead.cloud_mail).all()
    cities = Counter((r[0] or "").strip() for r in rows if (r[0] or "").strip())
    sectors = Counter((r[1] or "").strip() for r in rows if (r[1] or "").strip())
    roles = Counter((r[2] or "").strip() for r in rows if (r[2] or "").strip())
    clouds = Counter((r[3] or "").strip() for r in rows if (r[3] or "").strip())

    return {
        "cities": [{"value": k, "count": v} for k, v in cities.most_common()],
        "sectors": [{"value": k, "count": v} for k, v in sectors.most_common()],
        "roles": [{"value": k, "count": v} for k, v in roles.most_common(120)],
        "cloud_mails": [{"value": k, "count": v} for k, v in clouds.most_common()],
    }


@app.get("/api/leads")
def search_leads(
    q: str = Query(""),
    name_q: str = Query(""),
    company_q: str = Query(""),
    role: str = Query(""),
    city: str = Query(""),
    sector: str = Query(""),
    cloud_mail: str = Query(""),
    score_band: str = Query("all"),       # all | 80+ | 60-79 | 40-59 | 60+ | 0-39
    min_score: int = Query(0),
    email_type: str = Query("all"),       # all | personal | generic
    mv_status: str = Query("all"),        # all | unverified | ok | catch_all | invalid | disposable | unknown
    enrolled: str = Query("all"),         # all | not_enrolled | enrolled
    limit: int = Query(200),
    offset: int = Query(0),
    db: Session = Depends(get_db),
):
    query = db.query(Lead)
    if q.strip() and len(q.strip()) >= 3:
        like = f"%{q.strip()}%"
        query = query.filter(
            or_(
                Lead.full_name.ilike(like),
                Lead.company_name.ilike(like),
                Lead.email.ilike(like),
                Lead.role.ilike(like),
                Lead.city.ilike(like),
                Lead.sector.ilike(like),
                Lead.notes.ilike(like),
            )
        )
    if name_q.strip() and len(name_q.strip()) >= 3:
        query = query.filter(Lead.full_name.ilike(f"%{name_q.strip()}%"))
    if company_q.strip() and len(company_q.strip()) >= 3:
        query = query.filter(Lead.company_name.ilike(f"%{company_q.strip()}%"))
    if role.strip():
        query = query.filter(Lead.role == role.strip())
    if city.strip():
        query = query.filter(Lead.city == city.strip())
    if sector.strip():
        query = query.filter(Lead.sector == sector.strip())
    if cloud_mail.strip():
        query = query.filter(Lead.cloud_mail == cloud_mail.strip())

    if score_band == "80+":
        query = query.filter(Lead.score >= 80)
    elif score_band == "60-79":
        query = query.filter(Lead.score >= 60, Lead.score <= 79)
    elif score_band == "40-59":
        query = query.filter(Lead.score >= 40, Lead.score <= 59)
    elif score_band == "60+":
        query = query.filter(Lead.score >= 60)
    elif score_band == "0-39":
        query = query.filter(Lead.score <= 39)
    elif min_score > 0:
        query = query.filter(Lead.score >= min_score)

    if email_type == "personal":
        query = query.filter(Lead.email_type == "Doğrudan Kişisel")
    elif email_type == "generic":
        query = query.filter(Lead.email_type == "Genel Kurumsal")

    if mv_status != "all":
        if mv_status == "invalid_any":
            query = query.filter(Lead.mv_status.in_(("invalid", "disposable")))
        else:
            query = query.filter(Lead.mv_status == mv_status)

    if enrolled == "archived":
        query = query.filter(Lead.is_archived == True)  # noqa: E712
    else:
        query = query.filter(Lead.is_archived == False)  # noqa: E712
        if enrolled == "not_enrolled":
            query = query.filter(Lead.is_enrolled == False)  # noqa: E712
        elif enrolled == "enrolled":
            query = query.filter(Lead.is_enrolled == True)  # noqa: E712

    total_matched = query.count()
    safe_limit = max(1, min(limit, 500))
    safe_offset = max(0, offset)
    rows = query.order_by(Lead.score.desc(), Lead.id.asc()).offset(safe_offset).limit(safe_limit).all()
    return {
        "total_matched": total_matched,
        "limit": safe_limit,
        "offset": safe_offset,
        "items": [
            {
                "id": l.id,
                "full_name": l.full_name,
                "company_name": l.company_name,
                "role": l.role,
                "email": l.email,
                "email_type": l.email_type,
                "phone": l.phone,
                "linkedin_url": l.linkedin_url,
                "website": l.website,
                "sector": l.sector,
                "city": l.city,
                "score": l.score,
                "cloud_mail": l.cloud_mail,
                "notes": l.notes,
                "source_file": l.source_file,
                "is_enrolled": l.is_enrolled,
                "is_archived": bool(l.is_archived),
                "mv_status": l.mv_status or "unverified",
                "mv_subresult": l.mv_subresult or "",
                "mv_verified_at": _iso_utc(l.mv_verified_at),
            }
            for l in rows
        ],
    }


@app.get("/api/mv/credits")
def api_mv_credits(db: Session = Depends(get_db)):
    try:
        return get_mv_credits(db)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/leads/verify-mv")
def api_verify_leads_mv(payload: VerifyMvRequest, db: Session = Depends(get_db)):
    try:
        return start_mv_verification_job(
            db,
            lead_ids=payload.lead_ids,
            max_api_calls=max(1, min(500, payload.max_api_calls)),
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/leads/verify-mv/status")
def api_verify_leads_mv_status():
    return get_mv_job_status()


# ---------------------------------------------------------------------------
# Reports & Analytics Overview
# ---------------------------------------------------------------------------

@app.get("/api/reports/overview")
def api_reports_overview(db: Session = Depends(get_db)):
    from collections import Counter
    from datetime import timedelta

    reset_daily_counters_if_needed(db)
    now = datetime.now(timezone.utc)

    sent_drafts = db.query(DraftMessage).filter(DraftMessage.status == "sent").all()
    pending_drafts = db.query(DraftMessage).filter(DraftMessage.status == "draft").count()
    campaigns = db.query(OutreachCampaign).all()
    accounts = [a for a in db.query(EmailAccount).order_by(EmailAccount.id.asc()).all() if not a.is_deleted]
    leads = db.query(Lead).all()
    cached_verified_total = db.query(VerifiedEmailCache).count()

    total_sent = len(sent_drafts)
    replied_campaigns = [
        c for c in campaigns
        if c.sequence_status == "replied" or c.stage in ("cevap_geldi", "cevap_verildi", "gorusme", "deneme", "odeme")
    ]
    bounced_campaigns = [c for c in campaigns if c.sequence_status == "bounced"]
    contacted_campaigns = [c for c in campaigns if c.current_step_day >= 1 or c.last_message_at is not None]

    denom_reply = max(1, len(contacted_campaigns))
    reply_rate = round((len(replied_campaigns) / denom_reply) * 100, 1) if contacted_campaigns else 0.0
    bounce_rate = round((len(bounced_campaigns) / max(1, total_sent)) * 100, 1) if total_sent else 0.0

    stage_order = ["yazildi", "mail_gonderildi", "cevap_geldi", "cevap_verildi", "gorusme", "deneme", "odeme", "bounce", "arsivlendi"]
    stage_cnt = Counter(c.stage for c in campaigns)
    stages = [{"stage": s, "count": stage_cnt.get(s, 0)} for s in stage_order]

    mv_cnt = Counter((l.mv_status or "unverified") for l in leads)
    mv_breakdown = {
        "ok": mv_cnt.get("ok", 0),
        "catch_all": mv_cnt.get("catch_all", 0),
        "invalid": mv_cnt.get("invalid", 0) + mv_cnt.get("disposable", 0),
        "unknown": mv_cnt.get("unknown", 0),
        "unverified": mv_cnt.get("unverified", 0),
        "permanent_cache_total": cached_verified_total,
    }

    # Per-account stats
    sent_by_acc = Counter(d.account_id for d in sent_drafts)
    reply_by_acc = Counter(c.account_id for c in replied_campaigns)
    bounce_by_acc = Counter(c.account_id for c in bounced_campaigns)
    contacted_by_acc = Counter(c.account_id for c in contacted_campaigns)
    by_account = []
    for a in accounts:
        c_cnt = contacted_by_acc.get(a.id, 0)
        r_cnt = reply_by_acc.get(a.id, 0)
        by_account.append(
            {
                "id": a.id,
                "email": a.email,
                "is_active": a.is_active,
                "sent_today": a.sent_today,
                "daily_limit": a.daily_limit,
                "total_sent": sent_by_acc.get(a.id, 0),
                "replies": r_cnt,
                "reply_rate_pct": round((r_cnt / c_cnt) * 100, 1) if c_cnt else 0.0,
                "bounces": bounce_by_acc.get(a.id, 0),
            }
        )

    # By step day (1, 3, 7, 12)
    step_cnt = Counter(d.step_day for d in sent_drafts)
    by_step = [{"step_day": day, "sent": step_cnt.get(day, 0)} for day in (1, 3, 7, 12)]

    # By sector
    sector_stats: dict[str, dict[str, int]] = {}
    for c in campaigns:
        sk = c.sector_key or "genel"
        if sk not in sector_stats:
            sector_stats[sk] = {"total": 0, "replied": 0, "meetings": 0, "trials": 0, "paid": 0}
        sector_stats[sk]["total"] += 1
        if c.sequence_status == "replied" or c.stage in ("cevap_geldi", "cevap_verildi", "gorusme", "deneme", "odeme"):
            sector_stats[sk]["replied"] += 1
        if c.stage == "gorusme":
            sector_stats[sk]["meetings"] += 1
        elif c.stage == "deneme":
            sector_stats[sk]["trials"] += 1
        elif c.stage == "odeme":
            sector_stats[sk]["paid"] += 1
    by_sector = [{"sector_key": k, **v} for k, v in sorted(sector_stats.items(), key=lambda x: x[1]["total"], reverse=True)]

    # Last 14 days daily trend
    daily_sent: Counter[str] = Counter()
    for d in sent_drafts:
        if d.sent_at:
            daily_sent[_tr_day(d.sent_at)] += 1
    daily_replies: Counter[str] = Counter()
    for m in db.query(InboxMessage).filter(InboxMessage.is_campaign_reply == True).all():  # noqa: E712
        if m.received_at:
            daily_replies[_tr_day(m.received_at)] += 1

    daily_trend = []
    for i in range(13, -1, -1):
        day_str = (now.astimezone(TR_TZ) - timedelta(days=i)).strftime("%Y-%m-%d")
        daily_trend.append(
            {
                "date": day_str,
                "sent": daily_sent.get(day_str, 0),
                "replies": daily_replies.get(day_str, 0),
            }
        )

    return {
        "summary": {
            "total_sent": total_sent,
            "total_contacted_people": len(contacted_campaigns),
            "total_replied": len(replied_campaigns),
            "reply_rate_pct": reply_rate,
            "total_bounced": len(bounced_campaigns),
            "bounce_rate_pct": bounce_rate,
            "active_campaigns": sum(1 for c in campaigns if c.stage != "arsivlendi"),
            "archived_campaigns": stage_cnt.get("arsivlendi", 0),
            "pending_drafts": pending_drafts,
            "total_leads": len(leads),
            "enrolled_leads": sum(1 for l in leads if l.is_enrolled),
        },
        "stages": stages,
        "mv_breakdown": mv_breakdown,
        "by_account": by_account,
        "by_step": by_step,
        "by_sector": by_sector,
        "daily_trend": daily_trend,
        "ab_tests": [_compute_ab_test_stats(db, t) for t in db.query(AbTest).order_by(AbTest.id.desc()).all()],
    }


@app.post("/api/leads/enroll")
def api_enroll_leads(payload: EnrollRequest, db: Session = Depends(get_db)):
    return enroll_leads_into_campaigns(
        db,
        payload.lead_ids,
        sector_key_override=payload.sector_key or None,
        account_id_override=payload.account_id or None,
    )


@app.post("/api/leads/archive")
def api_archive_leads(payload: BulkLeadIdsRequest, db: Session = Depends(get_db)):
    if not payload.lead_ids:
        return {"updated": 0}
    updated = (
        db.query(Lead)
        .filter(Lead.id.in_(payload.lead_ids))
        .update({"is_archived": bool(payload.archive)}, synchronize_session=False)
    )
    db.commit()
    return {"ok": True, "updated": updated, "archived": bool(payload.archive)}


@app.post("/api/leads/delete")
def api_delete_leads(payload: BulkLeadIdsRequest, db: Session = Depends(get_db)):
    if not payload.lead_ids:
        return {"deleted": 0}
    # Detach lead_id from any existing campaigns so tracking history stays intact
    db.query(OutreachCampaign).filter(OutreachCampaign.lead_id.in_(payload.lead_ids)).update(
        {"lead_id": None}, synchronize_session=False
    )
    deleted = db.query(Lead).filter(Lead.id.in_(payload.lead_ids)).delete(synchronize_session=False)
    db.commit()
    return {"ok": True, "deleted": deleted}


# ---------------------------------------------------------------------------
# Sector-Specific Templates (Day 1, 3, 7, 12)
# ---------------------------------------------------------------------------

@app.get("/api/templates")
def list_templates(db: Session = Depends(get_db)):
    rows = db.query(SectorTemplate).order_by(SectorTemplate.sector_key.asc(), SectorTemplate.step_day.asc()).all()
    return [
        {
            "id": t.id,
            "sector_key": t.sector_key,
            "sector_label": t.sector_label,
            "step_day": t.step_day,
            "subject": t.subject,
            "body": t.body,
        }
        for t in rows
    ]


@app.put("/api/templates")
def upsert_template(payload: TemplateUpsert, db: Session = Depends(get_db)):
    tpl = (
        db.query(SectorTemplate)
        .filter(SectorTemplate.sector_key == payload.sector_key, SectorTemplate.step_day == payload.step_day)
        .first()
    )
    if tpl:
        tpl.sector_label = payload.sector_label
        tpl.subject = payload.subject
        tpl.body = payload.body
    else:
        tpl = SectorTemplate(
            sector_key=payload.sector_key.strip().lower(),
            sector_label=payload.sector_label.strip(),
            step_day=payload.step_day,
            subject=payload.subject,
            body=payload.body,
        )
        db.add(tpl)
    db.commit()
    return {"ok": True, "id": tpl.id}


# ---------------------------------------------------------------------------
# A/B Testing (Day 1 Cold Email)
# ---------------------------------------------------------------------------

def _compute_ab_test_stats(db: Session, test: AbTest) -> dict[str, Any]:
    drafts = (
        db.query(DraftMessage)
        .filter(DraftMessage.ab_test_id == test.id, DraftMessage.step_day == 1)
        .all()
    )
    campaigns = db.query(OutreachCampaign).filter(OutreachCampaign.ab_test_id == test.id).all()

    stats: dict[str, dict[str, Any]] = {
        "A": {"drafted": 0, "sent": 0, "replied": 0, "meetings": 0, "trials": 0, "paid": 0, "bounced": 0, "reply_rate_pct": 0.0},
        "B": {"drafted": 0, "sent": 0, "replied": 0, "meetings": 0, "trials": 0, "paid": 0, "bounced": 0, "reply_rate_pct": 0.0},
    }
    for d in drafts:
        v = d.ab_variant
        if v not in stats:
            continue
        if d.status != "cancelled":
            stats[v]["drafted"] += 1
        if d.status == "sent":
            stats[v]["sent"] += 1

    for c in campaigns:
        v = c.ab_variant
        if v not in stats:
            continue
        if c.sequence_status == "bounced":
            stats[v]["bounced"] += 1
        if c.sequence_status == "replied" or c.stage in ("cevap_geldi", "cevap_verildi", "gorusme", "deneme", "odeme"):
            stats[v]["replied"] += 1
        if c.stage == "gorusme":
            stats[v]["meetings"] += 1
        elif c.stage == "deneme":
            stats[v]["trials"] += 1
        elif c.stage == "odeme":
            stats[v]["paid"] += 1

    for v in ("A", "B"):
        s_cnt = stats[v]["sent"]
        stats[v]["reply_rate_pct"] = round((stats[v]["replied"] / s_cnt) * 100, 1) if s_cnt else 0.0

    total_sent = stats["A"]["sent"] + stats["B"]["sent"]
    winner = ""
    if total_sent >= 10:
        if stats["A"]["reply_rate_pct"] > stats["B"]["reply_rate_pct"]:
            winner = "A"
        elif stats["B"]["reply_rate_pct"] > stats["A"]["reply_rate_pct"]:
            winner = "B"
        elif stats["A"]["meetings"] + stats["A"]["trials"] > stats["B"]["meetings"] + stats["B"]["trials"]:
            winner = "A"
        elif stats["B"]["meetings"] + stats["B"]["trials"] > stats["A"]["meetings"] + stats["A"]["trials"]:
            winner = "B"

    return {
        "id": test.id,
        "name": test.name,
        "sector_key": test.sector_key,
        "target_total_sends": test.target_total_sends,
        "total_sent": total_sent,
        "text_locked": _ab_text_locked(db, test.id),
        "status": test.status,
        "subject_a": test.subject_a,
        "body_a": test.body_a,
        "subject_b": test.subject_b,
        "body_b": test.body_b,
        "stats": stats,
        "winner": winner,
        "created_at": _iso_utc(test.created_at),
        "completed_at": _iso_utc(test.completed_at),
    }


@app.get("/api/ab-tests")
def api_list_ab_tests(db: Session = Depends(get_db)):
    tests = db.query(AbTest).order_by(AbTest.id.desc()).all()
    return [_compute_ab_test_stats(db, t) for t in tests]


@app.post("/api/ab-tests")
def api_create_ab_test(payload: AbTestCreate, db: Session = Depends(get_db)):
    # Pause any other active test for the same sector (or global) so only 1 active test runs at a time
    db.query(AbTest).filter(AbTest.status == "active").update({"status": "paused"}, synchronize_session=False)
    t = AbTest(
        name=payload.name.strip() or "1. Gün A/B Testi",
        sector_key=(payload.sector_key or "all").strip(),
        target_total_sends=max(2, min(5000, int(payload.target_total_sends))),
        status="active",
        subject_a=payload.subject_a.strip(),
        body_a=payload.body_a.strip(),
        subject_b=payload.subject_b.strip(),
        body_b=payload.body_b.strip(),
    )
    db.add(t)
    db.flush()
    synced = sync_ab_test_queued_drafts(db, t)
    db.commit()
    db.refresh(t)
    res = _compute_ab_test_stats(db, t)
    res["synced_drafts"] = synced["updated"]
    res["protected_drafts"] = synced["protected"]
    return res


def _ab_text_locked(db: Session, test_id: int) -> bool:
    """Once a variant has been mailed, changing its text would credit old results to the new text."""
    return (
        db.query(DraftMessage.id)
        .filter(DraftMessage.ab_test_id == test_id, DraftMessage.status.in_(("sent", "sending")))
        .first()
        is not None
    )


@app.patch("/api/ab-tests/{test_id}")
def api_patch_ab_test(test_id: int, payload: AbTestPatch, db: Session = Depends(get_db)):
    t = db.query(AbTest).filter(AbTest.id == test_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="A/B testi bulunamadı.")
    if payload.status is not None and payload.status not in ("active", "paused", "completed"):
        raise HTTPException(status_code=400, detail="Geçersiz test durumu.")
    texts = {}
    for field in ("subject_a", "body_a", "subject_b", "body_b"):
        new = (getattr(payload, field) or "").strip()
        if new and _norm_text(new) != _norm_text(getattr(t, field)):
            texts[field] = new
    if texts and _ab_text_locked(db, test_id):
        raise HTTPException(
            status_code=409,
            detail="Bu testten e-posta gönderildiği için metinler değiştirilemez; sonuçlar karışır. Testi kopyalayıp yeni test başlatın.",
        )
    if payload.status is not None:
        if payload.status == "active":
            db.query(AbTest).filter(AbTest.id != test_id, AbTest.status == "active").update(
                {"status": "paused"}, synchronize_session=False
            )
        t.status = payload.status
    if payload.name is not None and payload.name.strip():
        t.name = payload.name.strip()
    if payload.sector_key is not None and payload.sector_key.strip():
        t.sector_key = payload.sector_key.strip()
    if payload.target_total_sends is not None:
        old_target = t.target_total_sends
        t.target_total_sends = max(2, min(5000, int(payload.target_total_sends)))
        if (
            payload.status is None
            and t.status == "completed"
            and t.target_total_sends > old_target
            and t.target_total_sends > ab_sent_count(db, test_id)
        ):
            # Raising the target of a finished test continues it
            db.query(AbTest).filter(AbTest.id != test_id, AbTest.status == "active").update(
                {"status": "paused"}, synchronize_session=False
            )
            t.status = "active"
    if t.status != "completed":
        t.completed_at = None
    for field, value in texts.items():
        setattr(t, field, value)
    synced = {"updated": 0, "protected": 0}
    if payload.sync_queued_drafts:
        synced = sync_ab_test_queued_drafts(db, t)
    if payload.dry_run:
        db.rollback()
        return {"dry_run": True, "synced_drafts": synced["updated"], "protected_drafts": synced["protected"]}
    db.commit()
    res = _compute_ab_test_stats(db, t)
    res["synced_drafts"] = synced["updated"]
    res["protected_drafts"] = synced["protected"]
    return res


@app.delete("/api/ab-tests/{test_id}")
def api_delete_ab_test(test_id: int, db: Session = Depends(get_db)):
    t = db.query(AbTest).filter(AbTest.id == test_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="A/B testi bulunamadı.")
    # Delete unsent Day 1 drafts linked to this A/B test (and clean up unmailed campaigns/leads).
    # Sent, sending, or failed drafts are preserved with their A/B references cleared.
    unsent_drafts = (
        db.query(DraftMessage)
        .filter(
            DraftMessage.ab_test_id == test_id,
            DraftMessage.step_day == 1,
            DraftMessage.status == "draft",
        )
        .all()
    )
    discarded = _discard_drafts(db, unsent_drafts, clean_campaign=False)
    # SQLite may give the next test the same id: leave no reference behind on remaining rows
    for model in (DraftMessage, OutreachCampaign):
        db.query(model).filter(model.ab_test_id == test_id).update(
            {"ab_test_id": None, "ab_variant": ""}, synchronize_session=False
        )
    db.delete(t)
    db.commit()
    return {
        "ok": True,
        "deleted_drafts": discarded["deleted"],
        "campaigns_cleaned": discarded["campaigns_cleaned"],
        "busy": discarded["busy"],
    }


@app.post("/api/ab-tests/{test_id}/apply-winner")
def api_apply_ab_winner(test_id: int, payload: AbTestApplyWinner, db: Session = Depends(get_db)):
    t = db.query(AbTest).filter(AbTest.id == test_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="A/B testi bulunamadı.")
    v = payload.variant.upper()
    if v not in ("A", "B"):
        raise HTTPException(status_code=400, detail="Varyant 'A' veya 'B' olmalı.")
    win_subj = t.subject_a if v == "A" else t.subject_b
    win_body = t.body_a if v == "A" else t.body_b

    target_sector = payload.sector_key or (t.sector_key if t.sector_key != "all" else "all")
    q = db.query(SectorTemplate).filter(SectorTemplate.step_day == 1)
    if target_sector != "all":
        q = q.filter(SectorTemplate.sector_key == target_sector)
    updated = q.update({"subject": win_subj, "body": win_body}, synchronize_session=False)
    t.status = "completed"
    db.commit()
    return {"ok": True, "updated_templates": updated, "variant": v}
