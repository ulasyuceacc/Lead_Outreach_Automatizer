"""Sequence scheduler: Day 1/3/7/12 draft generation, sticky sender, auto-archive, manual/auto send."""

from __future__ import annotations

import random
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ..models import AbTest, DraftMessage, EmailAccount, Lead, OutreachCampaign, SectorTemplate
from .email_service import log_outbound_message, send_email_via_account, sync_account_inbox
from .name_gender import resolve_hitap
from .settings_service import (
    get_all_settings,
    is_within_business_hours,
    map_sector_to_key,
    render_template_text,
    tr_today_str,
)


STEP_SEQUENCE = [1, 3, 7, 12]


def _next_step_day(current_day: int) -> int | None:
    if current_day <= 0:
        return 1
    for d in STEP_SEQUENCE:
        if d > current_day:
            return d
    return None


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
        db.commit()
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
        # Both buckets drafted; keep balanced fallback until sent_total reaches target
        variant = "A" if assigned_a <= assigned_b else "B"
    elif rem_a == 0:
        variant = "B"
    elif rem_b == 0:
        variant = "A"
    else:
        variant = random.choices(["A", "B"], weights=[rem_a, rem_b], k=1)[0]

    return test, variant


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
        # Case A: Day 12 already sent -> check auto-archive after +3 days
        if camp.current_step_day >= 12 and camp.day12_sent_at:
            d12 = camp.day12_sent_at
            if d12.tzinfo is None:
                d12 = d12.replace(tzinfo=timezone.utc)
            if now >= d12 + timedelta(days=archive_wait_days):
                camp.stage = "arsivlendi"
                camp.sequence_status = "archived"
                camp.next_step_at = None
                camp.notes = (
                    (camp.notes + "\n" if camp.notes else "")
                    + f"[OTO-ARŞİV] 12. gün takibinden {archive_wait_days} gün sonra yanıt gelmedi."
                )
                archived_count += 1
            continue

        # Case B: Check if next follow-up (Day 3, 7, 12) is due
        next_day = _next_step_day(camp.current_step_day)
        if not next_day or next_day == 1:
            continue
        if not camp.day1_sent_at:
            continue

        d1 = camp.day1_sent_at
        if d1.tzinfo is None:
            d1 = d1.replace(tzinfo=timezone.utc)

        # Day 3 = Day1 + 2 days (or +3 days from Day 1 send); user specified "3., 7. ve 12. gün":
        # Day 1 is sent on day 0 -> Day 3 (+3 days), Day 7 (+7 days), Day 12 (+12 days) from Day 1
        due_at = d1 + timedelta(days=next_day)
        if now < due_at:
            continue

        # Avoid duplicate pending draft for same step
        existing_draft = (
            db.query(DraftMessage)
            .filter(
                DraftMessage.campaign_id == camp.id,
                DraftMessage.step_day == next_day,
                DraftMessage.status.in_(("draft", "sending", "sent")),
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


def send_draft_now(db: Session, draft_id: int, *, bypass_limit: bool = False) -> dict[str, Any]:
    """Sends a single draft via its assigned sender account (sticky thread) and updates campaign state."""
    reset_daily_counters_if_needed(db)
    draft = db.query(DraftMessage).filter(DraftMessage.id == draft_id).first()
    if not draft:
        return {"ok": False, "error": "Taslak bulunamadı."}
    if draft.status == "sent":
        return {"ok": False, "error": "Bu taslak zaten gönderilmiş."}

    campaign = db.query(OutreachCampaign).filter(OutreachCampaign.id == draft.campaign_id).first()
    if not campaign:
        return {"ok": False, "error": "İlgili takip kaydı bulunamadı."}
    if draft.step_day > 0 and (
        campaign.stage in ("arsivlendi", "bounce") or campaign.sequence_status in ("archived", "bounced", "replied", "unsubscribed")
    ):
        draft.status = "cancelled"
        draft.error_message = f"Kayıt '{campaign.stage}' durumunda olduğu için gönderilmedi."
        db.commit()
        return {"ok": False, "error": f"Bu kayıt '{campaign.stage}' durumunda; takip e-postası gönderilmez."}

    # Ensure account assigned (sticky sender!)
    acc = None
    if draft.account_id:
        acc = db.query(EmailAccount).filter(EmailAccount.id == draft.account_id).first()
    elif campaign.account_id:
        acc = db.query(EmailAccount).filter(EmailAccount.id == campaign.account_id).first()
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

    try:
        draft.status = "sending"
        db.commit()

        result = send_email_via_account(
            acc,
            db,
            to_email=draft.to_email,
            subject=draft.subject,
            body_text=draft.body,
            thread_id=campaign.gmail_thread_id or "",
            in_reply_to=campaign.last_message_id_header or "",
        )

        now = datetime.now(timezone.utc)
        draft.status = "sent"
        draft.sent_at = now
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
            campaign.current_step_day = 1
            campaign.next_step_at = now + timedelta(days=3)
        elif draft.step_day == 3:
            campaign.current_step_day = 3
            d1 = campaign.day1_sent_at or now
            if d1.tzinfo is None:
                d1 = d1.replace(tzinfo=timezone.utc)
            campaign.next_step_at = d1 + timedelta(days=7)
        elif draft.step_day == 7:
            campaign.current_step_day = 7
            d1 = campaign.day1_sent_at or now
            if d1.tzinfo is None:
                d1 = d1.replace(tzinfo=timezone.utc)
            campaign.next_step_at = d1 + timedelta(days=12)
        elif draft.step_day == 12:
            campaign.current_step_day = 12
            campaign.day12_sent_at = now
            wait_days = int(get_all_settings(db).get("archive_after_day12_days", "3") or 3)
            campaign.next_step_at = now + timedelta(days=wait_days)

        # Auto-complete A/B test once target_total_sends Day-1 emails have been sent
        if draft.step_day == 1 and draft.ab_test_id:
            ab = db.query(AbTest).filter(AbTest.id == draft.ab_test_id, AbTest.status == "active").first()
            if ab:
                sent_cnt = (
                    db.query(DraftMessage)
                    .filter(
                        DraftMessage.ab_test_id == ab.id,
                        DraftMessage.step_day == 1,
                        DraftMessage.status == "sent",
                    )
                    .count()
                )
                if sent_cnt >= ab.target_total_sends:
                    ab.status = "completed"
                    ab.completed_at = now

        db.commit()
        return {"ok": True, "draft_id": draft.id, "account": acc.email, "thread_id": campaign.gmail_thread_id}
    except Exception as exc:
        draft.status = "failed"
        draft.error_message = str(exc)[:500]
        db.commit()
        return {"ok": False, "error": str(exc)}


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

    accounts = db.query(EmailAccount).filter(EmailAccount.is_active == True).all()  # noqa: E712
    sent_today = 0
    followup_sendable = 0
    day1_capacity = 0
    per_account = []
    next_send_candidates: list[datetime] = []
    for acc in accounts:
        sent_today += acc.sent_today
        total_left = max(0, acc.daily_limit - acc.sent_today)
        day1_left = max(0, new_limit - count_day1_sent_today(db, acc.id))
        due_followups = db.query(DraftMessage).filter(
            DraftMessage.status == "draft",
            DraftMessage.account_id == acc.id,
            DraftMessage.step_day > 1,
            DraftMessage.scheduled_for <= now,
        ).count()
        f_send = min(total_left, due_followups)
        d1_cap = min(total_left - f_send, day1_left)
        followup_sendable += f_send
        day1_capacity += d1_cap
        per_account.append({"email": acc.email, "sent_today": acc.sent_today, "day1_left": d1_cap, "followups_due": f_send})
        if f_send + d1_cap > 0:
            last = acc.last_send_at
            if last and last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            next_send_candidates.append(max(now, last + timedelta(seconds=min_j)) if last else now)

    # Day-1 drafts form a shared pool: any account with Day-1 capacity can send them
    due_day1_total = db.query(DraftMessage).filter(
        DraftMessage.status == "draft",
        DraftMessage.step_day == 1,
        DraftMessage.scheduled_for <= now,
    ).count()
    remaining_today = followup_sendable + min(day1_capacity, due_day1_total)

    pending_total = db.query(DraftMessage).filter(DraftMessage.status == "draft").count()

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

        for acc in db.query(EmailAccount).filter(EmailAccount.is_active == True).all():  # noqa: E712
            if acc.sent_today >= acc.daily_limit:
                continue
            last_send = acc.last_send_at
            if last_send and last_send.tzinfo is None:
                last_send = last_send.replace(tzinfo=timezone.utc)
            if last_send and (now - last_send).total_seconds() < required_gap:
                continue

            # Prioritize follow-ups (Day 3/7/12) first, then Day 1 new addresses up to daily_new_leads_limit
            new_limit = int(settings.get("daily_new_leads_limit", "3") or 3)
            day1_sent = count_day1_sent_today(db, acc.id)

            next_draft = (
                db.query(DraftMessage)
                .filter(
                    DraftMessage.status == "draft",
                    DraftMessage.account_id == acc.id,
                    DraftMessage.step_day > 1,
                    DraftMessage.scheduled_for <= now,
                )
                .order_by(DraftMessage.scheduled_for.asc(), DraftMessage.id.asc())
                .first()
            )
            if not next_draft and day1_sent < new_limit:
                next_draft = (
                    db.query(DraftMessage)
                    .filter(
                        DraftMessage.status == "draft",
                        DraftMessage.account_id == acc.id,
                        DraftMessage.step_day == 1,
                        DraftMessage.scheduled_for <= now,
                    )
                    .order_by(DraftMessage.scheduled_for.asc(), DraftMessage.id.asc())
                    .first()
                )
            if not next_draft and day1_sent < new_limit:
                # Borrow an unsent Day-1 draft (no thread yet) from another account's queue
                next_draft = (
                    db.query(DraftMessage)
                    .join(OutreachCampaign, OutreachCampaign.id == DraftMessage.campaign_id)
                    .filter(
                        DraftMessage.status == "draft",
                        DraftMessage.step_day == 1,
                        DraftMessage.scheduled_for <= now,
                        or_(OutreachCampaign.gmail_thread_id.is_(None), OutreachCampaign.gmail_thread_id == ""),
                    )
                    .order_by(DraftMessage.scheduled_for.asc(), DraftMessage.id.asc())
                    .first()
                )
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

                    # Pick an account that is ready or wait minimal time across accounts
                    now_ts = time.time()
                    acc_id = draft.account_id or 0
                    next_ok = per_account_next_allowed.get(acc_id, 0.0)

                    # If this draft's account is cooling down, check if we can either wait or pick an earlier draft
                    if next_ok > now_ts and len(remaining) > 1:
                        # Look ahead for a draft whose account is already ready
                        found_idx = None
                        for idx, cand_id in enumerate(remaining):
                            cd = bg_db.query(DraftMessage).filter(DraftMessage.id == cand_id).first()
                            if cd and per_account_next_allowed.get(cd.account_id or 0, 0.0) <= now_ts:
                                found_idx = idx
                                break
                        if found_idx is not None:
                            remaining[0], remaining[found_idx] = remaining[found_idx], remaining[0]
                            did = remaining[0]
                            draft = bg_db.query(DraftMessage).filter(DraftMessage.id == did).first()
                            acc_id = (draft.account_id if draft else 0) or 0
                            next_ok = per_account_next_allowed.get(acc_id, 0.0)

                    # Stagger even between different accounts (12-28s) after the first email
                    wait_sec = 0
                    if next_ok > now_ts:
                        wait_sec = int(next_ok - now_ts) + 1
                    elif not first_send:
                        wait_sec = random.randint(12, 28)

                    if wait_sec > 0:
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
