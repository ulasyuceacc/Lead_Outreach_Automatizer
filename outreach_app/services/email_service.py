"""Gmail OAuth2 API (Primary) + SMTP/IMAP (Fallback) transport, Unified Inbox sync, and Bounce/OOO classifier."""

from __future__ import annotations

import base64
import email as py_email
import imaplib
import json
import logging
import re
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid, parseaddr, parsedate_to_datetime
from typing import Any

from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..config import APP_BASE_URL, BRAND_DOMAIN, GMAIL_SCOPES, NOTIFY_EMAIL
from ..crypto import decrypt_secret, encrypt_secret
from ..models import AbTest, AppSetting, DraftMessage, EmailAccount, InboxMessage, Lead, OutreachCampaign, VerifiedEmailCache
from .settings_service import get_all_settings

logger = logging.getLogger(__name__)

NOTIFIER_HEADER = "X-Outreach-Notifier"
REPLY_NOTIFY_MAX_AGE_HOURS = 48


BOUNCE_SENDERS = (
    "mailer-daemon@", "postmaster@", "mail-daemon@", "bounce@", "return@", "nobody@"
)
# Only meaningful in the subject, and only together with an enhanced status code (5.x.x) in the body:
# a customer may well write "0212 550 12 34" or "teslim edilemedi" in a normal reply.
BOUNCE_SUBJECT_KEYWORDS = (
    "delivery status notification", "undeliverable", "undelivered", "delivery failure", "mail delivery",
    "address not found", "message not delivered", "returned mail", "failure notice",
    "teslim edilemedi", "iletilmedi",
)
PERMANENT_FAILURE_CODE_RE = re.compile(r"(?<![\d.])5\.\d{1,3}\.\d{1,3}(?![\d.]*\d)")
UNSUBSCRIBE_SUBJECT_RE = re.compile(
    r"^\s*(re:\s*)?(unsubscribe|abonelikten\s+çık|listeden\s+çıkar)\b", re.IGNORECASE
)


def is_unsubscribe_request(subject: str) -> bool:
    return bool(UNSUBSCRIBE_SUBJECT_RE.search(subject or ""))


AUTO_REPLY_KEYWORDS = (
    "out of office", "automatic reply", "auto-reply", "autoreply", "vacation",
    "otomatik yanıt", "otomatik cevap", "ofis dışındayım", "izinliyim", "yıllık izinde",
)


def classify_incoming_email(
    from_email: str,
    subject: str,
    body_text: str,
    headers: dict[str, str] | None = None,
) -> tuple[bool, bool]:
    """Returns (is_bounce, is_auto_reply)."""
    fe = (from_email or "").lower()
    sub = (subject or "").lower()
    body = (body_text or "").lower()
    hdrs = {k.lower(): (v or "").lower() for k, v in (headers or {}).items()}

    ctype = hdrs.get("content-type", "")
    # Read receipts are multipart/report too (report-type=disposition-notification)
    is_delivery_report = "multipart/report" in ctype and "disposition-notification" not in ctype
    is_bounce = (
        any(b in fe for b in BOUNCE_SENDERS)
        or is_delivery_report
        or (
            any(k in sub for k in BOUNCE_SUBJECT_KEYWORDS)
            and bool(PERMANENT_FAILURE_CODE_RE.search(body[:8000]))
        )
    )
    if is_bounce:
        return True, False

    auto_submitted = hdrs.get("auto-submitted", "")
    is_auto = (
        (auto_submitted and auto_submitted != "no")
        or "auto-replied" in auto_submitted
        or "bulk" in hdrs.get("precedence", "")
        or "auto_reply" in hdrs.get("precedence", "")
        or any(k in sub or k in body[:400] for k in AUTO_REPLY_KEYWORDS)
    )
    return False, is_auto


# ---------------------------------------------------------------------------
# Gmail OAuth2 Helpers
# ---------------------------------------------------------------------------

def build_google_oauth_flow(db: Session, state: str | None = None) -> Flow:
    settings = get_all_settings(db)
    client_id = settings.get("google_client_id", "").strip()
    client_secret = settings.get("google_client_secret", "").strip()
    if not client_id or not client_secret:
        raise ValueError(
            "Önce Ayarlar sekmesinden Google OAuth Client ID ve Client Secret bilgilerini kaydedin."
        )
    client_config = {
        "web": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [f"{APP_BASE_URL}/api/oauth/google/callback"],
        }
    }
    flow = Flow.from_client_config(
        client_config,
        scopes=GMAIL_SCOPES,
        redirect_uri=f"{APP_BASE_URL}/api/oauth/google/callback",
        state=state,
    )
    return flow


def _get_gmail_service(account: EmailAccount, db: Session):
    raw_json = decrypt_secret(account.encrypted_oauth_json)
    if not raw_json:
        raise ValueError(f"{account.email} için OAuth2 token bulunamadı; lütfen hesabı tekrar bağlayın.")
    info = json.loads(raw_json)
    creds = Credentials.from_authorized_user_info(info, scopes=GMAIL_SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(GoogleAuthRequest())
        account.encrypted_oauth_json = encrypt_secret(creds.to_json())
        db.commit()
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _decode_mime_header(val: str | None) -> str:
    if not val:
        return ""
    parts = decode_header(val)
    decoded = []
    for txt, enc in parts:
        if isinstance(txt, bytes):
            decoded.append(txt.decode(enc or "utf-8", errors="replace"))
        else:
            decoded.append(str(txt))
    return "".join(decoded).strip()


def _extract_gmail_body(payload: dict[str, Any]) -> str:
    if not payload:
        return ""
    mime_type = payload.get("mimeType", "")
    body_data = (payload.get("body") or {}).get("data")
    if mime_type == "text/plain" and body_data:
        return base64.urlsafe_b64decode(body_data).decode("utf-8", errors="replace")
    parts = payload.get("parts") or []
    plain_chunks = []
    html_chunks = []
    for p in parts:
        mt = p.get("mimeType", "")
        data = (p.get("body") or {}).get("data")
        if mt == "text/plain" and data:
            plain_chunks.append(base64.urlsafe_b64decode(data).decode("utf-8", errors="replace"))
        elif mt == "text/html" and data:
            html_chunks.append(base64.urlsafe_b64decode(data).decode("utf-8", errors="replace"))
        elif p.get("parts"):
            sub = _extract_gmail_body(p)
            if sub:
                plain_chunks.append(sub)
    if plain_chunks:
        return "\n".join(plain_chunks)
    if html_chunks:
        cleaned = re.sub(r"<[^>]+>", " ", "\n".join(html_chunks))
        return re.sub(r"\s+", " ", cleaned).strip()
    if body_data:
        return base64.urlsafe_b64decode(body_data).decode("utf-8", errors="replace")
    return ""


# ---------------------------------------------------------------------------
# Sending (Gmail OAuth2 API or SMTP Fallback)
# ---------------------------------------------------------------------------

class NotSentError(ValueError):
    """Failed before the message was handed to the mail server: certainly not delivered, safe to retry."""


class UncertainSendError(RuntimeError):
    """Connection broke while the message was being handed over: it may or may not have been delivered."""


def tls_context() -> ssl.SSLContext:
    """smtplib/imaplib do NOT verify certificates by default; this context does (CA + host name)."""
    return ssl.create_default_context()


def _describe_connection_error(exc: BaseException, host: str) -> str:
    if isinstance(exc, ssl.SSLCertVerificationError):
        return (
            f"{host} sunucusunun güvenlik sertifikası doğrulanamadı; şifre gönderilmedi. "
            f"Ağ bağlantınızı ve sunucu adını kontrol edin. ({exc.verify_message or exc})"
        )
    return f"{host} sunucusuna bağlanılamadı: {exc}"


def _smtp_send(account: EmailAccount, password: str, to_email: str, raw_message: str) -> None:
    host, port = account.smtp_host, int(account.smtp_port or 587)
    srv = None
    try:
        try:
            if port == 465:
                srv = smtplib.SMTP_SSL(host, port, timeout=20, context=tls_context())
            else:
                srv = smtplib.SMTP(host, port, timeout=20)
                srv.ehlo()
                srv.starttls(context=tls_context())
            srv.login(account.email, password)
        except smtplib.SMTPAuthenticationError as exc:
            if "gmail.com" in (host or "").lower():
                raise NotSentError(
                    "Google Workspace normal şifreyi SMTP'de kabul etmez. "
                    "Lütfen 2 Adımlı Doğrulamayı açıp 16 haneli Google Uygulama Şifresi (App Password) girin veya Gmail OAuth2 ile bağlanın."
                ) from exc
            raise NotSentError(f"SMTP girişi reddedildi: {exc}") from exc
        except (OSError, smtplib.SMTPException) as exc:
            raise NotSentError(_describe_connection_error(exc, host)) from exc

        try:
            srv.sendmail(account.email, [to_email], raw_message)
        except (
            smtplib.SMTPRecipientsRefused,
            smtplib.SMTPSenderRefused,
            smtplib.SMTPDataError,
        ):
            raise  # the server answered with a refusal: definitely not accepted
        except (OSError, smtplib.SMTPException) as exc:
            raise UncertainSendError(f"Gönderim sırasında bağlantı koptu: {exc}") from exc
    finally:
        # The mail is already accepted at this point: a failing QUIT must not look like a failed send
        if srv is not None:
            try:
                srv.quit()
            except Exception:  # noqa: BLE001
                srv.close()


def _gmail_api_send(account: EmailAccount, db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        service = _get_gmail_service(account, db)
    except Exception as exc:  # noqa: BLE001
        raise NotSentError(f"Gmail bağlantısı kurulamadı: {exc}") from exc
    try:
        return service.users().messages().send(userId="me", body=payload).execute()
    except HttpError as exc:
        if exc.resp.status in (401, 403, 429):
            raise NotSentError(f"Gmail gönderimi kabul etmedi: {exc}") from exc
        if exc.resp.status < 500:
            raise
        raise UncertainSendError(f"Gmail sunucu hatası: {exc}") from exc
    except Exception as exc:  # noqa: BLE001
        raise UncertainSendError(f"Gönderim sırasında bağlantı koptu: {exc}") from exc


def send_email_via_account(
    account: EmailAccount,
    db: Session,
    *,
    to_email: str,
    subject: str,
    body_text: str,
    thread_id: str = "",
    in_reply_to: str = "",
    internal_notification: bool = False,
) -> dict[str, str]:
    """
    Sends an email using either Gmail OAuth2 API (preserving threadId) or SMTP fallback.
    Returns {'gmail_message_id', 'gmail_thread_id', 'message_id_header'}.
    internal_notification: plain system mail (no signature/footer/List-Unsubscribe), tagged with
    NOTIFIER_HEADER so inbox/sent syncs never store it.
    """
    full_body = body_text.rstrip()
    if not internal_notification:
        if account.signature and account.signature.strip():
            full_body += f"\n\n--\n{account.signature.strip()}"

        settings = get_all_settings(db)
        footer = settings.get("opt_out_footer", "").strip()
        if footer and footer.lower() not in full_body.lower():
            full_body += f"\n\n{footer}"

    msg = MIMEText(full_body, "plain", "utf-8")
    msg["To"] = to_email
    msg["From"] = formataddr((account.display_name or account.email, account.email))
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg_id_hdr = make_msgid(domain=account.email.split("@")[-1] if "@" in account.email else BRAND_DOMAIN)
    msg["Message-ID"] = msg_id_hdr
    # RFC 2369 one-click-friendly opt-out: Gmail/Outlook show an "Unsubscribe" link that sends
    # an email with subject "unsubscribe" back to this sender; inbox sync then stops the sequence.
    if internal_notification:
        msg[NOTIFIER_HEADER] = "reply"
    else:
        msg["List-Unsubscribe"] = f"<mailto:{account.email}?subject=unsubscribe>"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to

    if account.provider == "gmail_oauth":
        raw_b64 = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
        payload: dict[str, Any] = {"raw": raw_b64}
        if thread_id:
            payload["threadId"] = thread_id
        sent = _gmail_api_send(account, db, payload)
        return {
            "gmail_message_id": sent.get("id", ""),
            "gmail_thread_id": sent.get("threadId", thread_id),
            "message_id_header": msg_id_hdr,
        }

    # Fallback: SMTP (App Password)
    password = decrypt_secret(account.encrypted_password)
    if not password:
        raise NotSentError(f"{account.email} için SMTP şifresi kayıtlı değil.")
    if "gmail.com" in (account.smtp_host or "").lower():
        password = password.replace(" ", "").strip()
    _smtp_send(account, password, to_email, msg.as_string())

    return {
        "gmail_message_id": msg_id_hdr,
        "gmail_thread_id": thread_id or msg_id_hdr,
        "message_id_header": msg_id_hdr,
    }


# ---------------------------------------------------------------------------
# Unified Inbox Sync & Automatic Reply / Bounce Detection
# ---------------------------------------------------------------------------

def _process_incoming_message(
    db: Session,
    account: EmailAccount,
    *,
    external_id: str,
    thread_id: str,
    message_id_header: str,
    from_email: str,
    from_name: str,
    to_email: str,
    subject: str,
    snippet: str,
    body_text: str,
    received_at: datetime,
    headers: dict[str, str],
) -> bool:
    """Stores message in InboxMessage and triggers reply/bounce state update on matching campaign."""
    # SQLite drops tzinfo: always store UTC so stored wall-times are comparable and render correctly
    received_at = (_aware(received_at) or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if any(k.lower() == NOTIFIER_HEADER.lower() for k in headers):
        return False  # our own reply-notifier mail (seen in Sent folder or a connected inbox)
    exists = (
        db.query(InboxMessage)
        .filter(InboxMessage.account_id == account.id, InboxMessage.external_id == external_id)
        .first()
    )
    if exists:
        return False
    if message_id_header:
        dup = (
            db.query(InboxMessage)
            .filter(InboxMessage.account_id == account.id, InboxMessage.message_id_header == message_id_header)
            .first()
        )
        if dup:
            return False

    is_outbound = from_email.lower().strip() == account.email.lower().strip()
    is_bounce, is_auto_reply = (False, False) if is_outbound else classify_incoming_email(
        from_email, subject, body_text, headers
    )

    # Match to an active/existing OutreachCampaign by thread_id first, then by contact_email
    matched_campaign = None
    if not is_outbound:
        if thread_id:
            matched_campaign = (
                db.query(OutreachCampaign)
                .filter(OutreachCampaign.gmail_thread_id == thread_id)
                .first()
            )
        if not matched_campaign and from_email:
            matched_campaign = (
                db.query(OutreachCampaign)
                .filter(OutreachCampaign.contact_email == from_email.lower().strip())
                .order_by(OutreachCampaign.id.desc())
                .first()
            )
        # If bounce, try finding recipient email inside bounce body
        if not matched_campaign and is_bounce:
            for em_hit in re.findall(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", body_text or ""):
                em_low = em_hit.lower()
                if em_low == account.email.lower():
                    continue
                mc = (
                    db.query(OutreachCampaign)
                    .filter(OutreachCampaign.contact_email.ilike(em_low))
                    .order_by(OutreachCampaign.id.desc())
                    .first()
                )
                if mc:
                    matched_campaign = mc
                    break
    else:
        # Our own mail (Sent folder / Gmail SENT): attach to the conversation it belongs to
        matched_campaign = _match_campaign_for_outbound(db, account, thread_id, to_email)

    is_unsubscribe = bool(matched_campaign and not is_outbound and not is_bounce and is_unsubscribe_request(subject))
    is_campaign_reply = bool(
        matched_campaign and not is_outbound and not is_bounce and not is_auto_reply and not is_unsubscribe
    )

    msg_row = InboxMessage(
        account_id=account.id,
        external_id=external_id,
        thread_id=thread_id,
        message_id_header=message_id_header,
        from_email=from_email.lower().strip(),
        from_name=from_name,
        to_email=to_email.lower().strip(),
        subject=subject,
        snippet=(snippet or body_text[:220]).strip(),
        body_text=body_text[:15000],
        received_at=received_at,
        is_read=is_outbound,
        is_outbound=is_outbound,
        campaign_id=matched_campaign.id if matched_campaign else None,
        is_campaign_reply=is_campaign_reply,
        is_bounce=is_bounce,
        is_auto_reply=is_auto_reply,
    )
    db.add(msg_row)

    # Trigger automatic campaign state updates!
    if matched_campaign and not is_outbound:
        if is_bounce:
            matched_campaign.sequence_status = "bounced"
            matched_campaign.stage = "bounce"
            matched_campaign.next_step_at = None
            matched_campaign.notes = (
                (matched_campaign.notes + "\n" if matched_campaign.notes else "")
                + f"[BOUNCE] E-posta teslim edilemedi ({received_at.strftime('%Y-%m-%d %H:%M')})"
            )
            # Cancel any pending/failed drafts for this bounced contact
            db.query(DraftMessage).filter(
                DraftMessage.campaign_id == matched_campaign.id, DraftMessage.status.in_(("draft", "failed"))
            ).update({"status": "cancelled", "error_message": "Bounce nedeniyle iptal edildi"}, synchronize_session=False)

            # Also mark the Lead & permanent VerifiedEmailCache as invalid so it's never mailed again!
            bounced_email = (matched_campaign.contact_email or "").lower().strip()
            if bounced_email:
                db.query(Lead).filter(Lead.email == bounced_email).update(
                    {
                        "mv_status": "invalid",
                        "mv_subresult": "Bounce (Teslim Edilemedi)",
                        "mv_verified_at": datetime.now(timezone.utc),
                    },
                    synchronize_session=False,
                )
                cached = db.query(VerifiedEmailCache).filter(VerifiedEmailCache.email == bounced_email).first()
                if cached:
                    cached.status = "invalid"
                    cached.subresult = "Bounce (Teslim Edilemedi)"
                    cached.verified_at = datetime.now(timezone.utc)
                else:
                    db.add(
                        VerifiedEmailCache(
                            email=bounced_email,
                            status="invalid",
                            subresult="Bounce (Teslim Edilemedi)",
                            provider="smtp_bounce",
                            verified_at=datetime.now(timezone.utc),
                        )
                    )
        elif is_unsubscribe:
            # Recipient clicked "Unsubscribe" (List-Unsubscribe mailto) -> stop sequence permanently
            matched_campaign.sequence_status = "unsubscribed"
            matched_campaign.stage = "arsivlendi"
            matched_campaign.next_step_at = None
            matched_campaign.notes = (
                (matched_campaign.notes + "\n" if matched_campaign.notes else "")
                + f"[ABONELİKTEN ÇIKTI] Alıcı listeden çıkmak istedi ({received_at.strftime('%Y-%m-%d %H:%M')})"
            )
            db.query(DraftMessage).filter(
                DraftMessage.campaign_id == matched_campaign.id, DraftMessage.status == "draft"
            ).update({"status": "cancelled", "error_message": "Alıcı abonelikten çıktığı için iptal edildi"})
        elif is_campaign_reply:
            # Real reply detected! Stop Day 3/7/12 follow-ups & move to 'cevap_geldi' (unless already past it)
            matched_campaign.sequence_status = "replied"
            if not matched_campaign.last_message_at or _aware(matched_campaign.last_message_at) < _aware(received_at):
                matched_campaign.last_message_at = received_at
            if matched_campaign.stage in ("yazildi", "mail_gonderildi", "arsivlendi", "cevap_verildi"):
                matched_campaign.stage = "cevap_geldi"
            matched_campaign.next_step_at = received_at  # Pin to top (overdue/needs immediate human reply!)
            db.query(DraftMessage).filter(
                DraftMessage.campaign_id == matched_campaign.id, DraftMessage.status == "draft"
            ).update({"status": "cancelled", "error_message": "Cevap geldiği için otomatik takip durduruldu"})

    if matched_campaign:
        db.flush()
        refresh_conversation_stage(db, matched_campaign)
    db.commit()

    if is_campaign_reply and matched_campaign:
        _notify_campaign_reply(db, account, msg_row, matched_campaign)
    return True


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _match_campaign_for_outbound(
    db: Session, account: EmailAccount, thread_id: str, to_email: str
) -> OutreachCampaign | None:
    """Finds the campaign an outbound mail belongs to: same thread first, then recipient address
    (preferring campaigns that use this sender account)."""
    if thread_id:
        c = db.query(OutreachCampaign).filter(OutreachCampaign.gmail_thread_id == thread_id).first()
        if c:
            return c
    to = (to_email or "").lower().strip()
    if not to or to == account.email.lower().strip():
        return None
    rows = (
        db.query(OutreachCampaign)
        .filter(OutreachCampaign.contact_email == to)
        .order_by(OutreachCampaign.id.desc())
        .all()
    )
    for c in rows:
        if c.account_id == account.id:
            return c
    return rows[0] if rows else None


def refresh_conversation_stage(db: Session, campaign: OutreachCampaign) -> None:
    """Keeps the reply-phase stage in sync with the conversation:
    last message from the contact -> 'cevap_geldi' (needs our answer, pinned as overdue);
    our answer is newer than their last reply -> 'cevap_verildi' (ball is in their court).
    Later stages (gorusme/deneme/odeme) are manual and never touched."""
    if campaign.sequence_status != "replied" or campaign.stage not in ("cevap_geldi", "cevap_verildi"):
        return
    base = db.query(InboxMessage).filter(InboxMessage.campaign_id == campaign.id)
    last_in = (
        base.filter(InboxMessage.is_campaign_reply == True)  # noqa: E712
        .order_by(InboxMessage.received_at.desc())
        .first()
    )
    if not last_in:
        return
    last_out = (
        base.filter(InboxMessage.is_outbound == True)  # noqa: E712
        .order_by(InboxMessage.received_at.desc())
        .first()
    )
    in_at = _aware(last_in.received_at)
    out_at = _aware(last_out.received_at) if last_out else None
    if out_at and in_at and out_at > in_at:
        if campaign.stage != "cevap_verildi":
            campaign.stage = "cevap_verildi"
            campaign.next_step_at = None  # answered: no longer overdue / red
        if not campaign.last_message_at or _aware(campaign.last_message_at) < out_at:
            campaign.last_message_at = out_at
    elif campaign.stage != "cevap_geldi":
        campaign.stage = "cevap_geldi"
        campaign.next_step_at = in_at  # their newer reply needs an answer again


def repair_orphan_links(db: Session) -> int:
    """Idempotent startup repair: clear references to deleted campaigns / A/B tests. SQLite reuses the highest
    freed id, so a leftover reference could otherwise attach old mails or results to a new record."""
    fixed = (
        db.query(InboxMessage)
        .filter(InboxMessage.campaign_id.isnot(None), InboxMessage.campaign_id.notin_(select(OutreachCampaign.id)))
        .update({"campaign_id": None}, synchronize_session=False)
    )
    for model in (DraftMessage, OutreachCampaign):
        fixed += (
            db.query(model)
            .filter(model.ab_test_id.isnot(None), model.ab_test_id.notin_(select(AbTest.id)))
            .update({"ab_test_id": None, "ab_variant": ""}, synchronize_session=False)
        )
    db.commit()
    return fixed


def backfill_conversations(db: Session) -> dict[str, int]:
    """Idempotent repair run at startup so every conversation is complete in the unified inbox:
    1) sequence mails sent before inbox logging existed are copied in from DraftMessage,
    2) outbound inbox rows without a campaign are attached to one,
    3) reply-phase stages are recomputed (cevap_geldi / cevap_verildi)."""
    added = linked = 0
    accounts = {a.id: a for a in db.query(EmailAccount).all()}
    for d in db.query(DraftMessage).filter(DraftMessage.status == "sent").all():
        acc = accounts.get(d.account_id)
        if not acc:
            continue
        key = (d.gmail_message_id or "").strip()
        existing = None
        if key:
            existing = (
                db.query(InboxMessage)
                .filter(
                    InboxMessage.account_id == acc.id,
                    (InboxMessage.external_id == key) | (InboxMessage.message_id_header == key),
                )
                .first()
            )
        else:
            existing = (
                db.query(InboxMessage)
                .filter(InboxMessage.account_id == acc.id, InboxMessage.external_id == f"draft-{d.id}")
                .first()
            )
        if existing:
            if existing.campaign_id is None:
                existing.campaign_id = d.campaign_id
                linked += 1
            continue
        db.add(
            InboxMessage(
                account_id=acc.id,
                external_id=key or f"draft-{d.id}",
                thread_id=d.gmail_thread_id or "",
                message_id_header=key if key.startswith("<") else "",
                from_email=acc.email.lower().strip(),
                from_name=acc.display_name or acc.email,
                to_email=(d.to_email or "").lower().strip(),
                subject=d.subject or "",
                snippet=(d.body or "")[:220],
                body_text=(d.body or "")[:15000],
                received_at=d.sent_at or d.updated_at or d.created_at,
                is_read=True,
                is_outbound=True,
                campaign_id=d.campaign_id,
            )
        )
        added += 1
    db.flush()

    for m in (
        db.query(InboxMessage)
        .filter(InboxMessage.is_outbound == True, InboxMessage.campaign_id.is_(None))  # noqa: E712
        .all()
    ):
        acc = accounts.get(m.account_id)
        if not acc:
            continue
        c = _match_campaign_for_outbound(db, acc, m.thread_id or "", m.to_email or "")
        if c:
            m.campaign_id = c.id
            linked += 1
    db.flush()

    for c in db.query(OutreachCampaign).filter(OutreachCampaign.sequence_status == "replied").all():
        refresh_conversation_stage(db, c)
    db.commit()
    return {"added": added, "linked": linked}


def _notify_campaign_reply(
    db: Session, account: EmailAccount, msg: InboxMessage, campaign: OutreachCampaign
) -> None:
    """Best-effort notifier email to the configured address when a campaign reply arrives.
    Never raises: a failed notification must not break inbox sync."""
    try:
        settings = get_all_settings(db)
        if settings.get("reply_notify_enabled", "true").lower() != "true":
            return
        to_addr = (settings.get("reply_notify_email") or NOTIFY_EMAIL or "").strip()
        if not to_addr or "@" not in to_addr:
            return
        received = msg.received_at
        if received and received.tzinfo is None:
            received = received.replace(tzinfo=timezone.utc)
        # Skip old replies pulled in by a first sync of a newly connected account (avoid a burst)
        if received and datetime.now(timezone.utc) - received > timedelta(hours=REPLY_NOTIFY_MAX_AGE_HOURS):
            return
        tr_time = (received or datetime.now(timezone.utc)).astimezone(timezone(timedelta(hours=3)))
        who = msg.from_name or msg.from_email
        company = campaign.company_name or ""
        subject = f"🔔 Kampanya yanıtı: {who}" + (f" ({company})" if company else "")
        excerpt = (msg.body_text or msg.snippet or "").strip()
        if len(excerpt) > 1500:
            excerpt = excerpt[:1500] + "…"
        body = (
            "Bir kampanyaya yanıt geldi. Takip sekansı otomatik olarak durduruldu.\n\n"
            f"Kimden : {who} <{msg.from_email}>\n"
            f"Şirket : {company or '—'}\n"
            f"Hesap  : {account.email}\n"
            f"Konu   : {msg.subject}\n"
            f"Zaman  : {tr_time.strftime('%d.%m.%Y %H:%M')} (TR)\n\n"
            "--- Mesaj ---\n"
            f"{excerpt}\n\n"
            f"Panelde yanıtla: {APP_BASE_URL}  (3. Gelen Kutusu → Kampanya Yanıtları)"
        )
        send_email_via_account(account, db, to_email=to_addr, subject=subject, body_text=body, internal_notification=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[reply-notifier] Bildirim gönderilemedi (%s): %s", account.email, exc)


def log_outbound_message(
    db: Session,
    account: EmailAccount,
    sent: dict[str, str],
    *,
    to_email: str,
    subject: str,
    body_text: str,
    thread_id: str = "",
    campaign_id: int | None = None,
) -> None:
    """Records a mail sent from the panel in the unified inbox (Giden) right away.
    Later Sent-folder syncs skip it via external_id / Message-ID dedup."""
    now = datetime.now(timezone.utc)
    ext_id = sent.get("gmail_message_id") or ""
    hdr_id = sent.get("message_id_header") or ""
    # A Sent-folder sync running at the same moment may already have stored this very mail
    known = [c for c, v in ((InboxMessage.external_id == ext_id, ext_id), (InboxMessage.message_id_header == hdr_id, hdr_id)) if v]
    existing = (
        db.query(InboxMessage).filter(InboxMessage.account_id == account.id, or_(*known)).first() if known else None
    )
    if existing:
        if campaign_id:
            existing.campaign_id = campaign_id
    else:
        db.add(_outbound_row(account, sent, now, to_email, subject, body_text, thread_id, campaign_id))
    if campaign_id:
        db.flush()
        campaign = db.query(OutreachCampaign).filter(OutreachCampaign.id == campaign_id).first()
        if campaign:
            refresh_conversation_stage(db, campaign)


def _outbound_row(
    account: EmailAccount,
    sent: dict[str, str],
    now: datetime,
    to_email: str,
    subject: str,
    body_text: str,
    thread_id: str,
    campaign_id: int | None,
) -> InboxMessage:
    return InboxMessage(
        account_id=account.id,
        external_id=sent.get("gmail_message_id") or f"out-{now.timestamp()}",
        thread_id=sent.get("gmail_thread_id") or thread_id or "",
        message_id_header=sent.get("message_id_header", ""),
        from_email=account.email.lower().strip(),
        from_name=account.display_name or account.email,
        to_email=(to_email or "").lower().strip(),
        subject=subject,
        snippet=body_text[:220],
        body_text=body_text[:15000],
        received_at=now,
        is_read=True,
        is_outbound=True,
        campaign_id=campaign_id,
    )


def _find_imap_sent_folder(imap: imaplib.IMAP4_SSL) -> str:
    """Locate the Sent folder via the RFC 6154 \\Sent flag (works for localized Gmail folder names)."""
    try:
        typ, folders = imap.list()
    except Exception:
        return ""
    if typ != "OK" or not folders:
        return ""
    for raw in folders:
        line = raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else str(raw)
        if "\\Sent" in line:
            m = re.search(r'"([^"]+)"\s*$', line) or re.search(r"(\S+)\s*$", line)
            if m:
                return m.group(1)
    return ""


def _sync_imap_sent_folder(
    imap: imaplib.IMAP4_SSL, folder: str, account: EmailAccount, db: Session, max_messages: int
) -> int:
    new_count = 0
    typ, _ = imap.select(f'"{folder}"', readonly=True)
    if typ != "OK":
        return 0
    typ, data = imap.uid("search", None, "ALL")
    if typ != "OK" or not data or not data[0]:
        return 0
    for uid_b in reversed(data[0].split()[-max_messages:]):
        ext_id = "sent-" + uid_b.decode("utf-8", errors="ignore")
        if (
            db.query(InboxMessage)
            .filter(InboxMessage.account_id == account.id, InboxMessage.external_id == ext_id)
            .first()
        ):
            continue
        t2, msg_data = imap.uid("fetch", uid_b, "(BODY.PEEK[])")
        if t2 != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
            continue
        raw_msg = py_email.message_from_bytes(msg_data[0][1])
        from_name, from_email = parseaddr(_decode_mime_header(raw_msg.get("From", "")))
        _, to_email = parseaddr(_decode_mime_header(raw_msg.get("To", "")))
        subject = _decode_mime_header(raw_msg.get("Subject", "(Konu yok)"))
        try:
            dt = parsedate_to_datetime(raw_msg.get("Date", ""))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except Exception:
            dt = datetime.now(timezone.utc)
        body_text = ""
        if raw_msg.is_multipart():
            for part in raw_msg.walk():
                if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition") or "").lower():
                    pb = part.get_payload(decode=True)
                    if pb:
                        body_text += pb.decode(part.get_content_charset() or "utf-8", errors="replace")
        else:
            pb = raw_msg.get_payload(decode=True)
            if pb:
                body_text = pb.decode(raw_msg.get_content_charset() or "utf-8", errors="replace")
        if _process_incoming_message(
            db,
            account,
            external_id=ext_id,
            thread_id="",
            message_id_header=raw_msg.get("Message-ID", "") or "",
            from_email=from_email or account.email,
            from_name=from_name or account.display_name or account.email,
            to_email=to_email or "",
            subject=subject,
            snippet=body_text[:220],
            body_text=body_text,
            received_at=dt,
            headers={k: str(v) for k, v in raw_msg.items()},
        ):
            new_count += 1
    return new_count


def _repair_imap_inbox_dates(imap: imaplib.IMAP4_SSL, account: EmailAccount, db: Session) -> None:
    """One-time fix per account: older rows kept the sender's local wall-time (e.g. 13:12 for
    '13:12 +0300') because SQLite drops tzinfo. Re-read only their Date headers and store UTC."""
    flag_key = f"imap_dates_utc_fixed_{account.id}"
    flag = db.query(AppSetting).filter(AppSetting.key == flag_key).first()
    if flag and flag.value == "1":
        return
    rows = {
        m.external_id: m
        for m in db.query(InboxMessage).filter(InboxMessage.account_id == account.id).all()
        if (m.external_id or "").isdigit()
    }
    uids = list(rows)
    try:
        for i in range(0, len(uids), 200):
            chunk = uids[i : i + 200]
            typ, data = imap.uid("fetch", ",".join(chunk), "(UID BODY.PEEK[HEADER.FIELDS (DATE)])")
            if typ != "OK" or not data:
                continue
            for part in data:
                if not isinstance(part, tuple):
                    continue
                m_uid = re.search(rb"UID (\d+)", part[0] or b"")
                row = rows.get(m_uid.group(1).decode()) if m_uid else None
                if not row:
                    continue
                hdr = py_email.message_from_bytes(part[1] or b"")
                try:
                    dt = parsedate_to_datetime(hdr.get("Date", ""))
                except Exception:  # noqa: BLE001
                    continue
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                row.received_at = dt.astimezone(timezone.utc)
        if flag:
            flag.value = "1"
        else:
            db.add(AppSetting(key=flag_key, value="1"))
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("[date-repair] %s: %s", account.email, exc)


def sync_account_inbox(account: EmailAccount, db: Session, max_messages: int = 35) -> dict[str, Any]:
    """Syncs recent inbox messages for one account (Gmail OAuth2 or IMAP fallback)."""
    new_count = 0
    try:
        if account.provider == "gmail_oauth":
            service = _get_gmail_service(account, db)
            items: list[dict[str, Any]] = []
            for label in ("INBOX", "SENT"):
                res = (
                    service.users()
                    .messages()
                    .list(userId="me", labelIds=[label], maxResults=max_messages)
                    .execute()
                )
                items.extend(res.get("messages") or [])
            for item in items:
                msg_id = item["id"]
                exists = (
                    db.query(InboxMessage)
                    .filter(InboxMessage.account_id == account.id, InboxMessage.external_id == msg_id)
                    .first()
                )
                if exists:
                    continue
                full = service.users().messages().get(userId="me", id=msg_id, format="full").execute()
                payload = full.get("payload") or {}
                hdrs = {h["name"]: h["value"] for h in (payload.get("headers") or [])}
                from_name, from_email = parseaddr(hdrs.get("From", ""))
                _, to_email = parseaddr(hdrs.get("To", account.email))
                subject = hdrs.get("Subject", "(Konu yok)")
                msg_id_hdr = hdrs.get("Message-ID") or hdrs.get("Message-Id") or ""
                try:
                    dt = parsedate_to_datetime(hdrs.get("Date", ""))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                except Exception:
                    dt = datetime.now(timezone.utc)
                body_text = _extract_gmail_body(payload)
                if _process_incoming_message(
                    db,
                    account,
                    external_id=msg_id,
                    thread_id=full.get("threadId", ""),
                    message_id_header=msg_id_hdr,
                    from_email=from_email,
                    from_name=from_name or from_email,
                    to_email=to_email or account.email,
                    subject=subject,
                    snippet=full.get("snippet", ""),
                    body_text=body_text,
                    received_at=dt,
                    headers=hdrs,
                ):
                    new_count += 1
        else:
            # IMAP fallback
            password = decrypt_secret(account.encrypted_password)
            if not password:
                raise ValueError("IMAP şifresi kayıtlı değil.")
            if "gmail.com" in (account.imap_host or "").lower():
                password = password.replace(" ", "").strip()
            with imaplib.IMAP4_SSL(account.imap_host, int(account.imap_port or 993), ssl_context=tls_context(), timeout=25) as imap:
                try:
                    imap.login(account.email, password)
                except imaplib.IMAP4.error as exc:
                    if "AUTHENTICATIONFAILED" in str(exc) and "gmail.com" in (account.imap_host or "").lower():
                        raise ValueError(
                            "Google Workspace normal hesap şifresini IMAP'te kabul etmez. "
                            "16 haneli Google Uygulama Şifresi (App Password) girin veya Gmail OAuth2 ile bağlanın."
                        ) from exc
                    raise
                imap.select("INBOX")
                _repair_imap_inbox_dates(imap, account, db)
                typ, data = imap.uid("search", None, "ALL")
                if typ == "OK" and data and data[0]:
                    uids = data[0].split()[-max_messages:]
                    for uid_b in reversed(uids):
                        uid = uid_b.decode("utf-8", errors="ignore")
                        exists = (
                            db.query(InboxMessage)
                            .filter(InboxMessage.account_id == account.id, InboxMessage.external_id == uid)
                            .first()
                        )
                        if exists:
                            continue
                        t2, msg_data = imap.uid("fetch", uid, "(RFC822)")
                        if t2 != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                            continue
                        raw_msg = py_email.message_from_bytes(msg_data[0][1])
                        from_name, from_email = parseaddr(_decode_mime_header(raw_msg.get("From", "")))
                        _, to_email = parseaddr(_decode_mime_header(raw_msg.get("To", account.email)))
                        subject = _decode_mime_header(raw_msg.get("Subject", "(Konu yok)"))
                        msg_id_hdr = raw_msg.get("Message-ID", "")
                        in_rep = raw_msg.get("In-Reply-To", "") or raw_msg.get("References", "").split()[-1:] or [""]
                        thread_id = in_rep[0] if isinstance(in_rep, list) else in_rep
                        try:
                            dt = parsedate_to_datetime(raw_msg.get("Date", ""))
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                        except Exception:
                            dt = datetime.now(timezone.utc)
                        body_text = ""
                        if raw_msg.is_multipart():
                            for part in raw_msg.walk():
                                if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition") or "").lower():
                                    payload_b = part.get_payload(decode=True)
                                    if payload_b:
                                        body_text += payload_b.decode(part.get_content_charset() or "utf-8", errors="replace")
                        else:
                            payload_b = raw_msg.get_payload(decode=True)
                            if payload_b:
                                body_text = payload_b.decode(raw_msg.get_content_charset() or "utf-8", errors="replace")
                        hdrs = {k: str(v) for k, v in raw_msg.items()}
                        if _process_incoming_message(
                            db,
                            account,
                            external_id=uid,
                            thread_id=thread_id,
                            message_id_header=msg_id_hdr,
                            from_email=from_email,
                            from_name=from_name or from_email,
                            to_email=to_email or account.email,
                            subject=subject,
                            snippet=body_text[:220],
                            body_text=body_text,
                            received_at=dt,
                            headers=hdrs,
                        ):
                            new_count += 1

                # Sent folder (outbound mails: sequence sends, panel replies, mails sent from Gmail web)
                sent_folder = _find_imap_sent_folder(imap)
                if sent_folder:
                    new_count += _sync_imap_sent_folder(imap, sent_folder, account, db, max_messages)

        account.last_sync_at = datetime.now(timezone.utc)
        account.status_message = f"Bağlı (Son senkron: +{new_count} yeni)"
        db.commit()
        return {"ok": True, "new_messages": new_count}
    except Exception as exc:
        error = _describe_connection_error(exc, account.imap_host) if isinstance(exc, ssl.SSLCertVerificationError) else str(exc)
        db.rollback()
        account.status_message = f"Senkron hatası: {error[:180]}"
        db.commit()
        return {"ok": False, "error": error, "new_messages": new_count}
