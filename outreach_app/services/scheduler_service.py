"""Sequence scheduler: Day 1/3/7/12 draft generation, sticky sender, auto-archive, manual/auto send."""

from __future__ import annotations

import logging
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from ..models import AbTest, DraftMessage, EmailAccount, Lead, OutreachCampaign, SectorTemplate
from .email_service import (
    NotSentError,
    UncertainSendError,
    log_outbound_message,
    send_email_via_account,
    sync_account_inbox,
)
from .name_gender import resolve_hitap
from .settings_service import (
    get_all_settings,
    is_within_business_hours,
    map_sector_to_key,
    render_template_text,
    tr_today_str,
)


logger = logging.getLogger(__name__)

STEP_SEQUENCE = [1, 3, 7, 12]
# Minimum days since the previous mail actually went out. One day shorter than the planned gap, so the
# normal 3/7/12 calendar is untouched and only a late step pushes the following ones back.
MIN_GAP_DAYS = {7: 3, 12: 4}
STOPPED_SEQUENCE = ("archived", "bounced", "replied", "unsubscribed", "completed")
UNCERTAIN_PREFIX = "BELİRSİZ: "  # failed drafts that may have been delivered (UI warns before a retry)
ACCOUNT_HOLD_SECONDS = 30 * 60


def enabled_followup_days(settings: dict[str, str] | None = None) -> set[int]:
    """Return enabled sequence days (Day 1 is always enabled; Day 3/7/12 are configurable in Settings)."""
    s = settings or {}
    days = {1}
    if s.get("followup_day3_enabled", "true").lower() == "true":
        days.add(3)
    if s.get("followup_day7_enabled", "true").lower() == "true":
        days.add(7)
    if s.get("followup_day12_enabled", "true").lower() == "true":
        days.add(12)
    return days


def _next_step_day(current_day: int, enabled_days: set[int] | None = None) -> int | None:
    if current_day <= 0:
        return 1
    for d in STEP_SEQUENCE:
        if d > current_day and (enabled_days is None or d in enabled_days):
            return d
    return None


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def followup_due_at(camp: OutreachCampaign, step_day: int, last_sent_at: datetime | None) -> datetime | None:
    """Due time of a follow-up: Day 1 + N days, but never sooner than MIN_GAP_DAYS after the last real send."""
    d1 = _utc(camp.day1_sent_at)
    if not d1:
        return None
    due = d1 + timedelta(days=step_day)
    last = _utc(last_sent_at)
    if last and step_day in MIN_GAP_DAYS:
        due = max(due, last + timedelta(days=MIN_GAP_DAYS[step_day]))
    return due


def last_sequence_send_at(db: Session, campaign_id: int) -> datetime | None:
    return (
        db.query(func.max(DraftMessage.sent_at))
        .filter(DraftMessage.campaign_id == campaign_id, DraftMessage.status == "sent", DraftMessage.step_day > 0)
        .scalar()
    )


def schedule_next_step(db: Session, camp: OutreachCampaign) -> None:
    """Recompute next_step_at from the campaign's current step (after a skip or a reactivation)."""
    settings = get_all_settings(db)
    nxt = _next_step_day(camp.current_step_day, enabled_followup_days(settings))
    if nxt == 1:
        camp.next_step_at = datetime.now(timezone.utc)
    elif nxt:
        camp.next_step_at = followup_due_at(camp, nxt, last_sequence_send_at(db, camp.id))
    else:
        wait_days = int(settings.get("archive_after_day12_days", "3") or 3)
        base_dt = _utc(camp.day12_sent_at) or last_sequence_send_at(db, camp.id) or datetime.now(timezone.utc)
        camp.next_step_at = base_dt + timedelta(days=wait_days)


def reactivate_sequence(db: Session, camp: OutreachCampaign) -> None:
    """Stage was set back to 'yazildi' / 'mail_gonderildi': let the remaining steps run again."""
    if camp.current_step_day >= 12:
        camp.sequence_status = "completed"  # nothing left to send; 'active' would auto-archive it right away
        camp.next_step_at = None
        return
    camp.sequence_status = "active"
    if camp.current_step_day <= 0:
        cancelled = (
            db.query(DraftMessage)
            .filter(
                DraftMessage.campaign_id == camp.id,
                DraftMessage.step_day == 1,
                DraftMessage.status == "cancelled",
            )
            .order_by(DraftMessage.id.desc())
            .first()
        )
        if cancelled:
            cancelled.status = "draft"
            cancelled.error_message = ""
    schedule_next_step(db, camp)


# --- Accounts whose mail server is unreachable / rejects the login are paused for a while, so an
# internet outage does not run through the whole queue.
_hold_lock = threading.Lock()
_account_hold_until: dict[int, float] = {}


def hold_account(account_id: int) -> None:
    with _hold_lock:
        _account_hold_until[account_id] = time.time() + ACCOUNT_HOLD_SECONDS


def release_account(account_id: int) -> None:
    with _hold_lock:
        _account_hold_until.pop(account_id, None)


def account_hold_seconds(account_id: int | None) -> int:
    with _hold_lock:
        return max(0, int(_account_hold_until.get(account_id or 0, 0) - time.time()))


def recover_interrupted_sends(db: Session) -> int:
    """Startup: a draft still 'sending' belongs to a process that died mid-send. Never resend it automatically."""
    n = (
        db.query(DraftMessage)
        .filter(DraftMessage.status == "sending")
        .update(
            {
                "status": "failed",
                "error_message": UNCERTAIN_PREFIX
                + "Uygulama gönderim sırasında kapandı; e-posta gitmiş olabilir. Önce Giden kutusunu kontrol edin.",
            },
            synchronize_session=False,
        )
    )
    db.commit()
    return n


def reset_daily_counters_if_needed(db: Session) -> None:
    today = tr_today_str()
    accounts = db.query(EmailAccount).all()
    changed = False
    for acc in accounts:
        if acc.sent_today_date != today:
            acc.sent_today = 0
            acc.sent_today_date = today
            changed = True
    if changed:
        db.commit()


def pick_sender_account_for_company(db: Session, company_name: str) -> EmailAccount | None:
    """
    Pick an active sender account with lowest usage today,
    preferring a DIFFERENT sender account than other contacts already enrolled at the same company.
    """
    reset_daily_counters_if_needed(db)
    active_accounts = (
        db.query(EmailAccount)
        .filter(EmailAccount.is_active == True)  # noqa: E712
        .all()
    )
    if not active_accounts:
        return None

    # Find accounts already used for other contacts at the same company
    used_for_company = {
        c.account_id
        for c in db.query(OutreachCampaign)
        .filter(OutreachCampaign.company_name == company_name, OutreachCampaign.account_id.isnot(None))
        .all()
    }

    # Prefer accounts NOT already used for this company
    unused_for_comp = [a for a in active_accounts if a.id not in used_for_company]
    candidates = unused_for_comp if unused_for_comp else active_accounts

    # Balance by queued (unsent) workload + today's sends, so a bulk enroll is spread
    # evenly across ALL accounts instead of piling onto the one with the lowest sent_today.
    db.flush()
    pending_by_acc = {
        acc_id: cnt
        for acc_id, cnt in db.query(DraftMessage.account_id, func.count(DraftMessage.id))
        .filter(DraftMessage.status == "draft", DraftMessage.account_id.isnot(None))
        .group_by(DraftMessage.account_id)
        .all()
    }
    candidates.sort(key=lambda a: (pending_by_acc.get(a.id, 0) + a.sent_today, a.sent_today, a.id))
    return candidates[0]


def _reassign_day1_draft(db: Session, draft: DraftMessage, acc: EmailAccount) -> None:
    """Move an unsent Day-1 draft (no thread yet) to another sender account."""
    draft.account_id = acc.id
    camp = db.query(OutreachCampaign).filter(OutreachCampaign.id == draft.campaign_id).first()
    if camp and not camp.gmail_thread_id:
        camp.account_id = acc.id


def get_template_for_step(db: Session, sector_key: str, step_day: int) -> SectorTemplate | None:
    tpl = (
        db.query(SectorTemplate)
        .filter(SectorTemplate.sector_key == sector_key, SectorTemplate.step_day == step_day)
        .first()
    )
    if tpl:
        return tpl
    return (
        db.query(SectorTemplate)
        .filter(SectorTemplate.sector_key == "genel", SectorTemplate.step_day == step_day)
        .first()
    )


def _template_vars(campaign: OutreachCampaign, lead: Lead | None) -> dict[str, str]:
    first_name = (campaign.contact_name or "").strip().split()[0] if campaign.contact_name else "Yetkili"
    return {
        "hitap": resolve_hitap(campaign.contact_name, campaign.company_name),
        "ad": first_name,
        "tam_ad": campaign.contact_name or "",
        "isletme": campaign.company_name or "",
        "rol": campaign.contact_role or (lead.role if lead else ""),
        "sehir": (lead.city if lead else "") or "Türkiye",
        "sektor": (lead.sector if lead else "") or campaign.sector_key,
        "onemli_not": (lead.notes if lead else "") or campaign.notes or "",
    }


def _pick_ab_variant(db: Session, sector_key: str) -> tuple[AbTest, str] | tuple[None, str]:
    """
    Finds an active A/B test matching this sector ('all' or exact sector_key) whose
    assigned/sent count has not yet reached target_total_sends, and picks 'A' or 'B'
    using balanced randomization so final split is 50/50.
    """
    test = (
        db.query(AbTest)
        .filter(AbTest.status == "active", AbTest.sector_key.in_(("all", sector_key)))
        .order_by(AbTest.id.desc())
        .first()
    )
    if not test:
        return None, ""

    sent_total = (
        db.query(DraftMessage)
        .filter(
            DraftMessage.ab_test_id == test.id,
            DraftMessage.step_day == 1,
            DraftMessage.status == "sent",
        )
        .count()
    )
    if sent_total >= test.target_total_sends:
        test.status = "completed"
        test.completed_at = datetime.now(timezone.utc)
        db.flush()  # callers commit
        return None, ""

    # Count non-cancelled drafts assigned so far for balanced 50/50 randomization
    assigned_a = (
        db.query(DraftMessage)
        .filter(
            DraftMessage.ab_test_id == test.id,
            DraftMessage.step_day == 1,
            DraftMessage.ab_variant == "A",
            DraftMessage.status != "cancelled",
        )
        .count()
    )
    assigned_b = (
        db.query(DraftMessage)
        .filter(
            DraftMessage.ab_test_id == test.id,
            DraftMessage.step_day == 1,
            DraftMessage.ab_variant == "B",
            DraftMessage.status != "cancelled",
        )
        .count()
    )
    target_a = (test.target_total_sends + 1) // 2
    target_b = test.target_total_sends // 2
    rem_a = max(0, target_a - assigned_a)
    rem_b = max(0, target_b - assigned_b)

    if rem_a == 0 and rem_b == 0:
        # Enough drafts are assigned. The test stays active until they are sent; new leads use the template.
        return None, ""
    elif rem_a == 0:
        variant = "B"
    elif rem_b == 0:
        variant = "A"
    else:
        variant = random.choices(["A", "B"], weights=[rem_a, rem_b], k=1)[0]

    return test, variant


def ab_sent_count(db: Session, test_id: int) -> int:
    db.flush()
    return (
        db.query(DraftMessage)
        .filter(DraftMessage.ab_test_id == test_id, DraftMessage.step_day == 1, DraftMessage.status == "sent")
        .count()
    )


def sync_ab_test_queued_drafts(db: Session, test: AbTest) -> dict[str, int]:
    """
    Re-render unsent Day 1 drafts already assigned to `test`, and (if `test` is active) assign unassigned
    ones matching its sector until the test has enough drafts for its target.
    Drafts personalized by AI or edited by hand are never touched. Caller commits.
    Returns {"updated", "protected"}.
    """
    db.flush()  # autoflush is off: the queries below must see the edited test (sector, target, status)
    updated = protected = 0

    def render(d: DraftMessage, camp: OutreachCampaign, variant: str) -> bool:
        lead = db.query(Lead).filter(Lead.id == camp.lead_id).first() if camp.lead_id else None
        v = _template_vars(camp, lead)
        subj = render_template_text(test.subject_a if variant == "A" else test.subject_b, v)
        body = render_template_text(test.body_a if variant == "A" else test.body_b, v)
        changed = (d.subject, d.body, d.ab_test_id, d.ab_variant) != (subj, body, test.id, variant)
        d.subject, d.body, d.ab_test_id, d.ab_variant = subj, body, test.id, variant
        camp.thread_subject, camp.ab_test_id, camp.ab_variant = subj, test.id, variant
        return changed

    def queued(*conds):
        return (
            db.query(DraftMessage, OutreachCampaign)
            .join(OutreachCampaign, OutreachCampaign.id == DraftMessage.campaign_id)
            .filter(DraftMessage.step_day == 1, DraftMessage.status == "draft", *conds)
            .order_by(DraftMessage.id.asc())
            .all()
        )

    for d, camp in queued(DraftMessage.ab_test_id == test.id):
        if d.is_edited or d.ai_personalized:
            protected += 1
        elif render(d, camp, d.ab_variant if d.ab_variant in ("A", "B") else "A"):
            updated += 1

    if test.status == "active":
        for d, camp in queued(DraftMessage.ab_test_id.is_(None)):
            sec_key = camp.sector_key or "genel"
            if test.sector_key not in ("all", sec_key):
                continue
            if d.is_edited or d.ai_personalized:
                protected += 1
                continue
            ab_test, variant = _pick_ab_variant(db, sec_key)
            if not ab_test or ab_test.id != test.id:
                break  # target reached
            render(d, camp, variant)
            db.flush()
            updated += 1

    return {"updated": updated, "protected": protected}


def enroll_leads_into_campaigns(
    db: Session,
    lead_ids: list[int],
    *,
    sector_key_override: str | None = None,
    account_id_override: int | None = None,
) -> dict[str, Any]:
    """Enroll selected leads into outreach campaigns and immediately queue Day 1 drafts."""
    created_campaigns = 0
    created_drafts = 0
    skipped = 0
    now = datetime.now(timezone.utc)

    for lid in lead_ids:
        lead = db.query(Lead).filter(Lead.id == lid).first()
        if not lead or not lead.email:
            skipped += 1
            continue
        if lead.mv_status in ("invalid", "disposable"):
            skipped += 1
            continue

        # Global deduplication: never create a second active campaign for the same email
        existing = (
            db.query(OutreachCampaign)
            .filter(OutreachCampaign.contact_email == lead.email.lower().strip())
            .first()
        )
        if existing:
            lead.is_enrolled = True
            skipped += 1
            continue

        sec_key = sector_key_override or map_sector_to_key(lead.sector)
        if account_id_override:
            acc = db.query(EmailAccount).filter(EmailAccount.id == account_id_override).first()
        else:
            acc = pick_sender_account_for_company(db, lead.company_name)

        campaign = OutreachCampaign(
            lead_id=lead.id,
            account_id=acc.id if acc else None,
            contact_name=lead.full_name or "(Yetkili)",
            company_name=lead.company_name or "(İşletme)",
            contact_email=lead.email.lower().strip(),
            contact_phone=lead.phone or "",
            contact_role=lead.role or "",
            sector_key=sec_key,
            channel="Email",
            stage="yazildi",
            sequence_status="active",
            current_step_day=0,
            next_step_at=now,
            notes=lead.notes or "",
        )
        db.add(campaign)
        db.flush()
        lead.is_enrolled = True
        created_campaigns += 1

        # Create Day 1 draft (either from active A/B test or default sector template)
        ab_test, ab_variant = _pick_ab_variant(db, sec_key)
        if ab_test and ab_variant in ("A", "B"):
            raw_subj = ab_test.subject_a if ab_variant == "A" else ab_test.subject_b
            raw_body = ab_test.body_a if ab_variant == "A" else ab_test.body_b
            v = _template_vars(campaign, lead)
            subj = render_template_text(raw_subj, v)
            body = render_template_text(raw_body, v)
            campaign.thread_subject = subj
            campaign.ab_test_id = ab_test.id
            campaign.ab_variant = ab_variant
            draft = DraftMessage(
                campaign_id=campaign.id,
                account_id=acc.id if acc else None,
                step_day=1,
                to_email=campaign.contact_email,
                subject=subj,
                body=body,
                status="draft",
                scheduled_for=now,
                ab_test_id=ab_test.id,
                ab_variant=ab_variant,
            )
            db.add(draft)
            created_drafts += 1
        else:
            tpl = get_template_for_step(db, sec_key, 1)
            if tpl:
                v = _template_vars(campaign, lead)
                subj = render_template_text(tpl.subject, v)
                body = render_template_text(tpl.body, v)
                campaign.thread_subject = subj
                draft = DraftMessage(
                    campaign_id=campaign.id,
                    account_id=acc.id if acc else None,
                    step_day=1,
                    to_email=campaign.contact_email,
                    subject=subj,
                    body=body,
                    status="draft",
                    scheduled_for=now,
                )
                db.add(draft)
                created_drafts += 1

    db.commit()
    return {
        "created_campaigns": created_campaigns,
        "created_drafts": created_drafts,
        "skipped": skipped,
    }


def generate_due_followup_drafts_and_archive(db: Session) -> dict[str, int]:
    """
    1. Generates Day 3, Day 7, Day 12 drafts when due (measured from Day 1 sent date).
       Uses the SAME sticky sender account and SAME thread subject!
    2. Auto-archives campaigns where Day 12 was sent >= archive_after_day12_days (default 3) ago with no reply.
    """
    now = datetime.now(timezone.utc)
    settings = get_all_settings(db)
    archive_wait_days = int(settings.get("archive_after_day12_days", "3") or 3)
    enabled_days = enabled_followup_days(settings)

    active_campaigns = (
        db.query(OutreachCampaign)
        .filter(
            OutreachCampaign.sequence_status == "active",
            OutreachCampaign.channel == "Email",
            OutreachCampaign.stage.in_(("yazildi", "mail_gonderildi")),
        )
        .all()
    )

    drafts_created = 0
    archived_count = 0

    for camp in active_campaigns:
        next_day = _next_step_day(camp.current_step_day, enabled_days)

        # Case A: No remaining enabled follow-up steps -> check auto-archive after archive_wait_days
        if next_day is None:
            if camp.current_step_day <= 0 or not camp.day1_sent_at:
                continue
            d12 = _utc(camp.day12_sent_at)
            # Day 12 skipped or disabled: next_step_at holds the archive date (or compute from last send)
            archive_at = d12 + timedelta(days=archive_wait_days) if d12 else _utc(camp.next_step_at)
            if not archive_at:
                base_dt = last_sequence_send_at(db, camp.id) or _utc(camp.day1_sent_at) or now
                archive_at = base_dt + timedelta(days=archive_wait_days)
                camp.next_step_at = archive_at
            if archive_at and now >= archive_at:
                camp.stage = "arsivlendi"
                camp.sequence_status = "archived"
                camp.next_step_at = None
                reason_label = (
                    f"12. gün takibinden {archive_wait_days} gün sonra yanıt gelmedi."
                    if camp.current_step_day >= 12
                    else f"{camp.current_step_day}. gün sonrası aktif takip adımı kalmadığı için {archive_wait_days} gün sonra arşivlendi."
                )
                camp.notes = (camp.notes + "\n" if camp.notes else "") + f"[OTO-ARŞİV] {reason_label}"
                archived_count += 1
            continue

        # Case B: Check if next enabled follow-up (Day 3, 7, 12) is due
        if next_day == 1:
            continue
        if not camp.day1_sent_at:
            continue

        # Day 1 is sent on day 0 -> Day 3 (+3 days), Day 7 (+7 days), Day 12 (+12 days) from Day 1,
        # with a minimum gap after the previous mail (see MIN_GAP_DAYS)
        if now < followup_due_at(camp, next_day, None):
            continue
        due_at = followup_due_at(camp, next_day, last_sequence_send_at(db, camp.id))
        if now < due_at:
            camp.next_step_at = due_at
            continue

        # One draft per step. 'failed' counts too: it waits for a manual retry instead of being recreated each tick
        existing_draft = (
            db.query(DraftMessage)
            .filter(
                DraftMessage.campaign_id == camp.id,
                DraftMessage.step_day == next_day,
                DraftMessage.status.in_(("draft", "sending", "sent", "failed", "skipped")),
            )
            .first()
        )
        if existing_draft:
            continue

        tpl = get_template_for_step(db, camp.sector_key or "genel", next_day)
        if not tpl:
            continue

        lead = db.query(Lead).filter(Lead.id == camp.lead_id).first() if camp.lead_id else None
        v = _template_vars(camp, lead)
        # Keep exact same thread subject ("Re: <original>") so Gmail keeps it in 1 thread!
        base_subj = camp.thread_subject or render_template_text(tpl.subject, v)
        subj = base_subj if base_subj.lower().startswith("re:") else f"Re: {base_subj}"
        body = render_template_text(tpl.body, v)

        draft = DraftMessage(
            campaign_id=camp.id,
            account_id=camp.account_id,  # Sticky sender!
            step_day=next_day,
            to_email=camp.contact_email,
            subject=subj,
            body=body,
            status="draft",
            scheduled_for=due_at,
        )
        db.add(draft)
        camp.next_step_at = due_at
        drafts_created += 1

    db.commit()
    return {"drafts_created": drafts_created, "archived_count": archived_count}


def count_day1_sent_today(db: Session, account_id: int) -> int:
    """Count how many NEW addresses (Day 1 emails) were sent today by this account."""
    today = tr_today_str()
    rows = (
        db.query(DraftMessage)
        .filter(
            DraftMessage.account_id == account_id,
            DraftMessage.step_day == 1,
            DraftMessage.status == "sent",
            DraftMessage.sent_at.isnot(None),
        )
        .all()
    )
    cnt = 0
    for r in rows:
        dt = r.sent_at
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt.astimezone(timezone(timedelta(hours=3))).strftime("%Y-%m-%d") == today:
            cnt += 1
    return cnt


FREE_MAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "hotmail.com", "hotmail.com.tr",
    "outlook.com", "outlook.com.tr", "live.com", "msn.com",
    "yahoo.com", "yahoo.com.tr", "yandex.com", "yandex.com.tr",
    "icloud.com", "me.com", "mail.com", "gmx.com", "proton.me", "protonmail.com",
})


def email_domain(email: str | None) -> str:
    if not email or "@" not in email:
        return ""
    return email.strip().lower().rsplit("@", 1)[-1]


def _domain_cooldown_seconds(settings: dict[str, str]) -> int:
    try:
        mins = int(settings.get("same_domain_cooldown_minutes", "180") or 0)
    except ValueError:
        mins = 180
    return max(0, mins * 60)


def _is_domain_cooling_down(
    db: Session, to_email: str | None, cooldown_seconds: int, now: datetime
) -> bool:
    """True when another email was sent (or is being sent) to the same corporate domain recently."""
    if cooldown_seconds <= 0:
        return False
    dom = email_domain(to_email)
    if not dom or dom in FREE_MAIL_DOMAINS:
        return False
    cutoff = now - timedelta(seconds=cooldown_seconds)
    recent = (
        db.query(DraftMessage.id)
        .filter(
            or_(
                DraftMessage.status == "sending",
                and_(DraftMessage.status == "sent", DraftMessage.sent_at >= cutoff),
            ),
            DraftMessage.to_email.ilike(f"%@{dom}"),
        )
        .first()
    )
    return recent is not None


def _domain_cooldown_until(
    db: Session, to_email: str | None, cooldown_seconds: int, now: datetime
) -> datetime | None:
    """When the same-domain cooldown expires (UTC), or None if ready to send now."""
    if cooldown_seconds <= 0:
        return None
    dom = email_domain(to_email)
    if not dom or dom in FREE_MAIL_DOMAINS:
        return None
    cutoff = now - timedelta(seconds=cooldown_seconds)
    recent = (
        db.query(DraftMessage.status, DraftMessage.sent_at)
        .filter(
            or_(
                DraftMessage.status == "sending",
                and_(DraftMessage.status == "sent", DraftMessage.sent_at >= cutoff),
            ),
            DraftMessage.to_email.ilike(f"%@{dom}"),
        )
        .order_by(DraftMessage.sent_at.desc())
        .first()
    )
    if not recent:
        return None
    status, sent_at = recent
    if status == "sending" or not sent_at:
        return now + timedelta(seconds=cooldown_seconds)
    s_utc = sent_at if sent_at.tzinfo else sent_at.replace(tzinfo=timezone.utc)
    return s_utc + timedelta(seconds=cooldown_seconds)


def _first_domain_ready_draft(
    db: Session, candidates: list[DraftMessage], cooldown_seconds: int, now: datetime
) -> DraftMessage | None:
    for cand in candidates:
        if not _is_domain_cooling_down(db, cand.to_email, cooldown_seconds, now):
            return cand
    return None


def _sequence_stopped(campaign: OutreachCampaign) -> bool:
    return campaign.stage in ("arsivlendi", "bounce") or campaign.sequence_status in STOPPED_SEQUENCE


def _cancel_stopped(db: Session, draft: DraftMessage, campaign: OutreachCampaign) -> dict[str, Any]:
    draft.status = "cancelled"
    draft.error_message = f"Kayıt '{campaign.stage}' durumunda olduğu için gönderilmedi."
    db.commit()
    return {"ok": False, "error": f"Bu kayıt '{campaign.stage}' durumunda; takip e-postası gönderilmez."}


def send_draft_now(db: Session, draft_id: int, *, bypass_limit: bool = False) -> dict[str, Any]:
    """Sends a single draft via its assigned sender account (sticky thread) and updates campaign state.

    Auto-send, bulk send and the "Gönder" button may pick the same draft at the same time: the draft is
    claimed with one conditional UPDATE, so exactly one of them sends it.
    """
    reset_daily_counters_if_needed(db)
    # populate_existing: the session may hold an older copy of these rows
    draft = db.query(DraftMessage).populate_existing().filter(DraftMessage.id == draft_id).first()
    if not draft:
        return {"ok": False, "error": "Taslak bulunamadı."}
    if draft.status == "sent":
        return {"ok": False, "error": "Bu taslak zaten gönderilmiş."}
    if draft.status != "draft":
        return {"ok": False, "error": "Bu taslak şu an gönderilemez (gönderiliyor, iptal edilmiş veya hatalı)."}

    campaign = (
        db.query(OutreachCampaign).populate_existing().filter(OutreachCampaign.id == draft.campaign_id).first()
    )
    if not campaign:
        return {"ok": False, "error": "İlgili takip kaydı bulunamadı."}
    if draft.step_day > 0 and _sequence_stopped(campaign):
        return _cancel_stopped(db, draft, campaign)

    # Ensure account assigned (sticky sender!)
    acc = None
    if draft.account_id:
        acc = db.query(EmailAccount).populate_existing().filter(EmailAccount.id == draft.account_id).first()
    elif campaign.account_id:
        acc = db.query(EmailAccount).populate_existing().filter(EmailAccount.id == campaign.account_id).first()
    if not acc:
        acc = pick_sender_account_for_company(db, campaign.company_name)
        if acc:
            draft.account_id = acc.id
            campaign.account_id = acc.id
    if not acc:
        return {"ok": False, "error": "Bağlı aktif bir e-posta hesabı yok. Önce Hesaplar sekmesinden bir e-posta hesabı bağlayın."}
    if not acc.is_active:
        return {"ok": False, "error": f"{acc.email} hesabı pasif durumda."}
    if not bypass_limit:
        new_limit = int(get_all_settings(db).get("daily_new_leads_limit", "3") or 3)
        acc_over_total = acc.sent_today >= acc.daily_limit
        acc_over_day1 = (draft.step_day == 1) and (count_day1_sent_today(db, acc.id) >= new_limit)

        # For unsent Day-1 drafts (no thread yet), auto-rebalance to another active account with Day-1 capacity!
        if (acc_over_total or acc_over_day1) and draft.step_day == 1 and not campaign.gmail_thread_id:
            candidates = (
                db.query(EmailAccount)
                .filter(EmailAccount.is_active == True, EmailAccount.id != acc.id)  # noqa: E712
                .all()
            )
            eligible = [
                a for a in candidates
                if a.sent_today < a.daily_limit and count_day1_sent_today(db, a.id) < new_limit
            ]
            if eligible:
                eligible.sort(key=lambda a: (count_day1_sent_today(db, a.id), a.sent_today, a.id))
                acc = eligible[0]
                draft.account_id = acc.id
                campaign.account_id = acc.id
                acc_over_total = False
                acc_over_day1 = False

        if acc_over_total:
            return {"ok": False, "error": f"{acc.email} günlük toplam gönderim limitine ({acc.daily_limit}) ulaştı."}
        if acc_over_day1:
            return {
                "ok": False,
                "error": f"{acc.email} günlük yeni adres (1. Gün) limitine ({new_limit}) ulaştı. Kalan kota 3/7/12. gün takiplerine ayrıldı.",
            }

    # Atomic claim: only one sender can turn 'draft' into 'sending'
    db.flush()
    claimed = (
        db.query(DraftMessage)
        .filter(DraftMessage.id == draft_id, DraftMessage.status == "draft")
        .update({"status": "sending"}, synchronize_session=False)
    )
    db.commit()  # also expires the loaded rows, so the checks below read fresh values
    if claimed != 1:
        return {"ok": False, "error": "Bu taslak şu anda başka bir işlem tarafından gönderiliyor veya değişti."}
    if draft.step_day > 0 and _sequence_stopped(campaign):
        return _cancel_stopped(db, draft, campaign)

    acc_id, acc_email = acc.id, acc.email
    try:
        result = send_email_via_account(
            acc,
            db,
            to_email=draft.to_email,
            subject=draft.subject,
            body_text=draft.body,
            thread_id=campaign.gmail_thread_id or "",
            in_reply_to=campaign.last_message_id_header or "",
        )
    except NotSentError as exc:
        # Never reached the server: keep it in the queue and give the account a break
        hold_account(acc_id)
        _finish_unsent(db, draft_id, "draft", str(exc))
        return {"ok": False, "retry_later": True, "error": f"{exc} (Taslak kuyrukta kaldı.)"}
    except UncertainSendError as exc:
        error = f"{UNCERTAIN_PREFIX}{exc} E-posta gitmiş olabilir; tekrar denemeden önce Giden kutusunu kontrol edin."
        _finish_unsent(db, draft_id, "failed", error)
        return {"ok": False, "error": error}
    except Exception as exc:  # noqa: BLE001
        _finish_unsent(db, draft_id, "failed", str(exc))
        return {"ok": False, "error": str(exc)}

    release_account(acc_id)
    return _record_sent(db, draft_id, acc_id, acc_email, result, datetime.now(timezone.utc))


def _finish_unsent(db: Session, draft_id: int, status: str, error: str) -> None:
    db.rollback()
    db.query(DraftMessage).filter(DraftMessage.id == draft_id).update(
        {"status": status, "error_message": error[:500]}, synchronize_session=False
    )
    db.commit()


def _record_sent(
    db: Session, draft_id: int, acc_id: int, acc_email: str, result: dict[str, str], now: datetime
) -> dict[str, Any]:
    """The mail is out. Whatever happens here, the draft must never look unsent (that would cause a resend)."""
    for attempt in range(3):
        try:
            thread_id = _apply_sent(db, draft_id, acc_id, result, now)
            db.commit()
            return {"ok": True, "draft_id": draft_id, "account": acc_email, "thread_id": thread_id}
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            logger.exception("[send] Taslak %s gönderildi ama kayıt yazılamadı (deneme %s): %s", draft_id, attempt + 1, exc)
            time.sleep(0.5 * (attempt + 1))
    warning = "E-posta gönderildi ama takip kaydı eksik yazıldı; kaydı Takip Paneli'nden kontrol edin."
    try:
        db.query(DraftMessage).filter(DraftMessage.id == draft_id).update(
            {"status": "sent", "sent_at": now, "error_message": warning}, synchronize_session=False
        )
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()  # stays 'sending'; startup recovery flags it as uncertain
    return {"ok": True, "draft_id": draft_id, "account": acc_email, "thread_id": "", "warning": warning}


def _apply_sent(db: Session, draft_id: int, acc_id: int, result: dict[str, str], now: datetime) -> str:
    draft = db.query(DraftMessage).populate_existing().filter(DraftMessage.id == draft_id).one()
    campaign = db.query(OutreachCampaign).populate_existing().filter(OutreachCampaign.id == draft.campaign_id).one()
    acc = db.query(EmailAccount).populate_existing().filter(EmailAccount.id == acc_id).one()

    draft.status = "sent"
    draft.sent_at = now
    draft.account_id = acc.id
    draft.gmail_message_id = result.get("gmail_message_id", "")
    draft.gmail_thread_id = result.get("gmail_thread_id", "")
    draft.error_message = ""

    log_outbound_message(
        db,
        acc,
        result,
        to_email=draft.to_email,
        subject=draft.subject,
        body_text=draft.body,
        thread_id=campaign.gmail_thread_id or "",
        campaign_id=campaign.id,
    )

    acc.sent_today += 1
    acc.sent_today_date = tr_today_str()
    acc.last_send_at = now

    # Update campaign tracking record
    campaign.account_id = acc.id
    campaign.last_message_at = now
    if campaign.stage == "yazildi":
        campaign.stage = "mail_gonderildi"
    if result.get("gmail_thread_id"):
        campaign.gmail_thread_id = result["gmail_thread_id"]
    if result.get("message_id_header"):
        campaign.last_message_id_header = result["message_id_header"]

    if draft.step_day == 1:
        campaign.day1_sent_at = now
        campaign.thread_subject = draft.subject
    elif draft.step_day == 12:
        campaign.day12_sent_at = now
    if draft.step_day in STEP_SEQUENCE:
        campaign.current_step_day = draft.step_day
        # A reply or a stage change that arrived while we were sending keeps its own next_step_at
        if not _sequence_stopped(campaign):
            db.flush()
            schedule_next_step(db, campaign)

    # Auto-complete A/B test once target_total_sends Day-1 emails have been sent
    if draft.step_day == 1 and draft.ab_test_id:
        ab = db.query(AbTest).filter(AbTest.id == draft.ab_test_id, AbTest.status == "active").first()
        if ab and ab_sent_count(db, ab.id) >= ab.target_total_sends:
            ab.status = "completed"
            ab.completed_at = now
    return campaign.gmail_thread_id or ""


_auto_lock = threading.Lock()
_auto_state: dict[str, Any] = {
    "last_tick_at": None,
    "last_sent_at": None,
    "last_sent_info": "",
    "last_error": "",
}

TICK_INTERVAL_SECONDS = 120


def get_auto_send_status(db: Session) -> dict[str, Any]:
    """Today's auto-send progress: sent so far vs. what can still be sent today under current limits."""
    reset_daily_counters_if_needed(db)
    settings = get_all_settings(db)
    now = datetime.now(timezone.utc)
    enabled = settings.get("auto_send_enabled", "false").lower() == "true"
    within_hours = is_within_business_hours(settings)
    new_limit = int(settings.get("daily_new_leads_limit", "3") or 3)
    min_j = int(settings.get("min_jitter_seconds", "180") or 180)

    enabled_followups = [d for d in enabled_followup_days(settings) if d > 1]
    domain_cooldown_sec = _domain_cooldown_seconds(settings)
    accounts = db.query(EmailAccount).filter(EmailAccount.is_active == True).all()  # noqa: E712

    # Day-1 drafts form a shared pool: any account with Day-1 capacity can send them
    due_day1_emails = [
        em
        for (em,) in db.query(DraftMessage.to_email)
        .filter(
            DraftMessage.status == "draft",
            DraftMessage.step_day == 1,
            DraftMessage.scheduled_for <= now,
        )
        .all()
    ]
    due_day1_total = len(due_day1_emails)
    day1_ready_at = None
    if due_day1_emails:
        day1_times = [
            _domain_cooldown_until(db, em, domain_cooldown_sec, now) or now
            for em in due_day1_emails
        ]
        day1_ready_at = min(day1_times)

    sent_today = 0
    followup_sendable = 0
    day1_capacity = 0
    per_account = []
    next_send_candidates: list[datetime] = []
    for acc in accounts:
        sent_today += acc.sent_today
        total_left = max(0, acc.daily_limit - acc.sent_today)
        day1_left = max(0, new_limit - count_day1_sent_today(db, acc.id))
        due_followup_emails = (
            [
                em
                for (em,) in db.query(DraftMessage.to_email)
                .filter(
                    DraftMessage.status == "draft",
                    DraftMessage.account_id == acc.id,
                    DraftMessage.step_day.in_(enabled_followups),
                    DraftMessage.scheduled_for <= now,
                )
                .all()
            ]
            if enabled_followups
            else []
        )
        due_followups = len(due_followup_emails)
        f_send = min(total_left, due_followups)
        d1_cap = min(total_left - f_send, day1_left)
        followup_sendable += f_send
        day1_capacity += d1_cap
        hold = account_hold_seconds(acc.id)
        per_account.append(
            {
                "email": acc.email,
                "sent_today": acc.sent_today,
                "day1_left": d1_cap,
                "followups_due": f_send,
                "hold_minutes": (hold + 59) // 60,
            }
        )
        if not hold:
            last = acc.last_send_at
            if last and last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            acc_ready = max(now, last + timedelta(seconds=min_j)) if last else now
            draft_times = []
            if f_send > 0:
                draft_times.append(
                    min(_domain_cooldown_until(db, em, domain_cooldown_sec, now) or now for em in due_followup_emails)
                )
            if d1_cap > 0 and day1_ready_at is not None:
                draft_times.append(day1_ready_at)
            if draft_times:
                next_send_candidates.append(max(acc_ready, min(draft_times)))

    remaining_today = followup_sendable + min(day1_capacity, due_day1_total)

    pending_total = db.query(DraftMessage).filter(DraftMessage.status == "draft").count()
    domain_cooldown_count = 0
    if domain_cooldown_sec > 0 and pending_total > 0:
        due_drafts = db.query(DraftMessage.to_email).filter(
            DraftMessage.status == "draft",
            DraftMessage.scheduled_for <= now,
        ).all()
        domain_cooldown_count = sum(
            1 for (to_em,) in due_drafts if _is_domain_cooling_down(db, to_em, domain_cooldown_sec, now)
        )

    if not enabled:
        reason = "Otomatik gönderim KAPALI."
    elif not within_hours:
        reason = "Mesai saatleri dışında; gönderim bekliyor."
    elif remaining_today == 0 and pending_total > 0:
        reason = "Bugünkü limitler doldu; kalan taslaklar yarın gönderilecek."
    elif remaining_today == 0:
        reason = "Kuyrukta gönderilecek taslak yok."
    else:
        reason = ""

    next_send_at = None
    if enabled and within_hours and next_send_candidates:
        nxt = min(next_send_candidates)
        with _auto_lock:
            last_tick = _auto_state["last_tick_at"]
        if last_tick:
            tick_dt = datetime.fromisoformat(last_tick)
            while tick_dt < nxt:
                tick_dt += timedelta(seconds=TICK_INTERVAL_SECONDS)
            nxt = tick_dt
        next_send_at = nxt.isoformat()

    with _auto_lock:
        st = dict(_auto_state)
    return {
        "enabled": enabled,
        "within_hours": within_hours,
        "active": enabled and within_hours and remaining_today > 0,
        "sent_today": sent_today,
        "remaining_today": remaining_today,
        "planned_today": sent_today + remaining_today,
        "pending_total": pending_total,
        "domain_cooldown_count": domain_cooldown_count,
        "domain_cooldown_minutes": domain_cooldown_sec // 60,
        "next_send_at": next_send_at,
        "reason": reason,
        "per_account": per_account,
        **st,
    }


def run_periodic_tick(db: Session) -> dict[str, Any]:
    """
    Background scheduler tick (runs every 2 minutes):
      1. Reset daily counters at midnight TR time.
      2. Sync all active accounts' inboxes (if sync interval elapsed) -> detect replies & bounces.
      3. Generate due Day 3/7/12 follow-up drafts & auto-archive Day 12+3.
      4. ONLY IF auto_send_enabled == 'true' AND within business hours: send 1 due draft per eligible account respecting random jitter!
    """
    reset_daily_counters_if_needed(db)
    settings = get_all_settings(db)
    now = datetime.now(timezone.utc)

    # 1) Sync inboxes
    sync_interval = int(settings.get("inbox_sync_interval_minutes", "5") or 5)
    synced = 0
    for acc in db.query(EmailAccount).filter(EmailAccount.is_active == True).all():  # noqa: E712
        last_s = acc.last_sync_at
        if last_s and last_s.tzinfo is None:
            last_s = last_s.replace(tzinfo=timezone.utc)
        if not last_s or (now - last_s) >= timedelta(minutes=sync_interval):
            sync_account_inbox(acc, db)
            synced += 1

    # 2) Generate due follow-up drafts & auto-archive
    gen_res = generate_due_followup_drafts_and_archive(db)

    # 3) Auto-send ONLY when explicitly enabled by user!
    auto_sent = 0
    if settings.get("auto_send_enabled", "false").lower() == "true" and is_within_business_hours(settings):
        min_j = int(settings.get("min_jitter_seconds", "180") or 180)
        max_j = int(settings.get("max_jitter_seconds", "420") or 420)
        required_gap = random.randint(min(min_j, max_j), max(min_j, max_j))
        domain_cooldown = _domain_cooldown_seconds(settings)

        for acc in db.query(EmailAccount).filter(EmailAccount.is_active == True).all():  # noqa: E712
            if acc.sent_today >= acc.daily_limit or account_hold_seconds(acc.id):
                continue
            last_send = acc.last_send_at
            if last_send and last_send.tzinfo is None:
                last_send = last_send.replace(tzinfo=timezone.utc)
            if last_send and (now - last_send).total_seconds() < required_gap:
                continue

            # Prioritize enabled follow-ups (Day 3/7/12) first, then Day 1 new addresses up to daily_new_leads_limit
            new_limit = int(settings.get("daily_new_leads_limit", "3") or 3)
            day1_sent = count_day1_sent_today(db, acc.id)
            enabled_followups = [d for d in enabled_followup_days(settings) if d > 1]
            tick_now = datetime.now(timezone.utc)

            followup_candidates = (
                db.query(DraftMessage)
                .filter(
                    DraftMessage.status == "draft",
                    DraftMessage.account_id == acc.id,
                    DraftMessage.step_day.in_(enabled_followups),
                    DraftMessage.scheduled_for <= now,
                )
                .order_by(DraftMessage.scheduled_for.asc(), DraftMessage.id.asc())
                .limit(50)
                .all()
                if enabled_followups
                else []
            )
            next_draft = _first_domain_ready_draft(db, followup_candidates, domain_cooldown, tick_now)
            if not next_draft and day1_sent < new_limit:
                day1_candidates = (
                    db.query(DraftMessage)
                    .filter(
                        DraftMessage.status == "draft",
                        DraftMessage.account_id == acc.id,
                        DraftMessage.step_day == 1,
                        DraftMessage.scheduled_for <= now,
                    )
                    .order_by(DraftMessage.scheduled_for.asc(), DraftMessage.id.asc())
                    .limit(50)
                    .all()
                )
                next_draft = _first_domain_ready_draft(db, day1_candidates, domain_cooldown, tick_now)
            if not next_draft and day1_sent < new_limit:
                # Borrow an unsent Day-1 draft (no thread yet) from another account's queue
                borrow_candidates = (
                    db.query(DraftMessage)
                    .join(OutreachCampaign, OutreachCampaign.id == DraftMessage.campaign_id)
                    .filter(
                        DraftMessage.status == "draft",
                        DraftMessage.step_day == 1,
                        DraftMessage.scheduled_for <= now,
                        or_(OutreachCampaign.gmail_thread_id.is_(None), OutreachCampaign.gmail_thread_id == ""),
                    )
                    .order_by(DraftMessage.scheduled_for.asc(), DraftMessage.id.asc())
                    .limit(50)
                    .all()
                )
                next_draft = _first_domain_ready_draft(db, borrow_candidates, domain_cooldown, tick_now)
                if next_draft:
                    _reassign_day1_draft(db, next_draft, acc)
                    db.commit()
            if next_draft:
                r = send_draft_now(db, next_draft.id)
                if r.get("ok"):
                    auto_sent += 1
                    with _auto_lock:
                        _auto_state["last_sent_at"] = datetime.now(timezone.utc).isoformat()
                        _auto_state["last_sent_info"] = f"{r.get('account')} → {next_draft.to_email}"
                else:
                    with _auto_lock:
                        _auto_state["last_error"] = str(r.get("error", ""))[:300]

    with _auto_lock:
        _auto_state["last_tick_at"] = now.isoformat()

    return {
        "accounts_synced": synced,
        "drafts_generated": gen_res["drafts_created"],
        "archived": gen_res["archived_count"],
        "auto_sent": auto_sent,
    }


# ---------------------------------------------------------------------------
# Background Randomized-Jitter Bulk Send (for manual "Seçilenleri Gönder")
# ---------------------------------------------------------------------------

_bulk_lock = threading.Lock()
_bulk_state: dict[str, Any] = {
    "running": False,
    "cancel_requested": False,
    "total": 0,
    "processed": 0,
    "sent": 0,
    "failed": 0,
    "last_error": "",
    "last_sent_info": "",
    "waiting_seconds": 0,
}


def get_bulk_send_status() -> dict[str, Any]:
    with _bulk_lock:
        return dict(_bulk_state)


def cancel_bulk_send_job() -> dict[str, Any]:
    with _bulk_lock:
        if _bulk_state["running"]:
            _bulk_state["cancel_requested"] = True
        return dict(_bulk_state)


def start_bulk_send_job(db: Session, draft_ids: list[int]) -> dict[str, Any]:
    """
    Queues selected drafts for background sending with per-account random jitter
    (using min_jitter_seconds..max_jitter_seconds from settings) + 12-30s stagger between accounts.
    """
    with _bulk_lock:
        if _bulk_state["running"]:
            return {"started": False, "already_running": True, "state": dict(_bulk_state)}

    clean_ids = [int(x) for x in draft_ids if x]
    if not clean_ids:
        return {"started": False, "error": "Taslak seçilmedi.", "state": get_bulk_send_status()}

    settings = get_all_settings(db)
    min_j = max(5, int(settings.get("min_jitter_seconds", "180") or 180))
    max_j = max(min_j, int(settings.get("max_jitter_seconds", "420") or 420))
    domain_cooldown = _domain_cooldown_seconds(settings)

    with _bulk_lock:
        _bulk_state.update(
            {
                "running": True,
                "cancel_requested": False,
                "total": len(clean_ids),
                "processed": 0,
                "sent": 0,
                "failed": 0,
                "last_error": "",
                "last_sent_info": "Başlatılıyor...",
                "waiting_seconds": 0,
            }
        )

    def _runner():
        from ..database import SessionLocal

        per_account_next_allowed: dict[int, float] = {}
        remaining = list(clean_ids)
        first_send = True

        try:
            while remaining:
                with _bulk_lock:
                    if _bulk_state["cancel_requested"]:
                        _bulk_state["last_sent_info"] = "Kullanıcı tarafından durduruldu."
                        break

                bg_db = SessionLocal()
                try:
                    did = remaining[0]
                    draft = bg_db.query(DraftMessage).filter(DraftMessage.id == did).first()
                    if not draft or draft.status != "draft":
                        remaining.pop(0)
                        with _bulk_lock:
                            _bulk_state["processed"] += 1
                        continue

                    # Pick an account AND domain that is ready, or wait minimal time across accounts
                    now_ts = time.time()
                    now_utc = datetime.now(timezone.utc)
                    acc_id = draft.account_id or 0
                    next_ok = per_account_next_allowed.get(acc_id, 0.0)
                    dom_cooling = _is_domain_cooling_down(bg_db, draft.to_email, domain_cooldown, now_utc)

                    # If this draft's account or company domain is cooling down, look ahead for a ready draft
                    if (next_ok > now_ts or dom_cooling) and len(remaining) > 1:
                        found_idx = None
                        for idx, cand_id in enumerate(remaining):
                            cd = bg_db.query(DraftMessage).filter(DraftMessage.id == cand_id).first()
                            if (
                                cd
                                and per_account_next_allowed.get(cd.account_id or 0, 0.0) <= now_ts
                                and not _is_domain_cooling_down(bg_db, cd.to_email, domain_cooldown, now_utc)
                            ):
                                found_idx = idx
                                break
                        if found_idx is not None:
                            remaining[0], remaining[found_idx] = remaining[found_idx], remaining[0]
                            did = remaining[0]
                            draft = bg_db.query(DraftMessage).filter(DraftMessage.id == did).first()
                            acc_id = (draft.account_id if draft else 0) or 0
                            next_ok = per_account_next_allowed.get(acc_id, 0.0)
                            dom_cooling = _is_domain_cooling_down(bg_db, draft.to_email if draft else "", domain_cooldown, now_utc)

                    if dom_cooling:
                        remaining.pop(0)
                        with _bulk_lock:
                            _bulk_state["processed"] += 1
                            _bulk_state["failed"] += 1
                            _bulk_state["last_error"] = (
                                "Aynı şirket alan adına yakın zamanda e-posta gönderildiği için bekletildi; "
                                "taslak kuyrukta kaldı."
                            )
                        continue

                    # Stagger even between different accounts (12-28s) after the first email
                    wait_sec = 0
                    if next_ok > now_ts:
                        wait_sec = int(next_ok - now_ts) + 1
                    elif not first_send:
                        wait_sec = random.randint(12, 28)

                    if account_hold_seconds(acc_id):
                        remaining.pop(0)
                        with _bulk_lock:
                            _bulk_state["processed"] += 1
                            _bulk_state["failed"] += 1
                            _bulk_state["last_error"] = "Hesaba bağlanılamadığı için beklemede; taslak kuyrukta kaldı."
                        continue

                    if wait_sec > 0:
                        # Nothing read before the wait may be trusted after it: auto-send, the user or an
                        # incoming reply can change this draft meanwhile.
                        bg_db.close()
                        with _bulk_lock:
                            _bulk_state["waiting_seconds"] = wait_sec
                        for sec_left in range(wait_sec, 0, -1):
                            with _bulk_lock:
                                if _bulk_state["cancel_requested"]:
                                    break
                                _bulk_state["waiting_seconds"] = sec_left
                            time.sleep(1)
                        with _bulk_lock:
                            _bulk_state["waiting_seconds"] = 0
                            if _bulk_state["cancel_requested"]:
                                break

                    remaining.pop(0)
                    res = send_draft_now(bg_db, did)
                    first_send = False
                    if res.get("ok"):
                        # Schedule next allowed time for the actual sender account using configured jitter
                        actual_acc = bg_db.query(EmailAccount).filter(EmailAccount.email == res.get("account")).first()
                        actual_id = actual_acc.id if actual_acc else acc_id
                        per_account_next_allowed[actual_id] = time.time() + random.randint(min_j, max_j)
                        with _bulk_lock:
                            _bulk_state["processed"] += 1
                            _bulk_state["sent"] += 1
                            _bulk_state["last_sent_info"] = f"Son gönderim: {res.get('account')}"
                    else:
                        with _bulk_lock:
                            _bulk_state["processed"] += 1
                            _bulk_state["failed"] += 1
                            _bulk_state["last_error"] = str(res.get("error", ""))
                finally:
                    bg_db.close()
        finally:
            with _bulk_lock:
                _bulk_state["running"] = False
                _bulk_state["waiting_seconds"] = 0

    threading.Thread(target=_runner, daemon=True).start()
    return {"started": True, "already_running": False, "state": get_bulk_send_status()}
