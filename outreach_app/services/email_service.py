"""Gmail OAuth2 API (Primary) + SMTP/IMAP (Fallback) transport, Unified Inbox sync, and Bounce/OOO classifier."""

from __future__ import annotations

import base64
import email as py_email
import imaplib
import json
import logging
import re
import smtplib
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid, parseaddr, parsedate_to_datetime
from typing import Any

from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from sqlalchemy.orm import Session

from ..config import APP_BASE_URL, BRAND_DOMAIN, GMAIL_SCOPES, NOTIFY_EMAIL
from ..crypto import decrypt_secret, encrypt_secret
from ..models import DraftMessage, EmailAccount, InboxMessage, Lead, OutreachCampaign, VerifiedEmailCache
from .settings_service import get_all_settings

logger = logging.getLogger(__name__)

NOTIFIER_HEADER = "X-Outreach-Notifier"
REPLY_NOTIFY_MAX_AGE_HOURS = 48


BOUNCE_SENDERS = (
    "mailer-daemon@", "postmaster@", "mail-daemon@", "bounce@", "return@", "nobody@"
)
BOUNCE_KEYWORDS = (
    "delivery status notification", "undeliverable", "mail delivery subsystem",
    "address not found", "message not delivered", "550 ", "user unknown",
    "mailbox unavailable", "teslim edilemedi", "iletilmedi",
)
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
    body = (body_text or "").lower()[:1200]
    hdrs = {k.lower(): (v or "").lower() for k, v in (headers or {}).items()}

    is_bounce = (
        any(b in fe for b in BOUNCE_SENDERS)
        or any(k in sub or k in body for k in BOUNCE_KEYWORDS)
        or "multipart/report" in hdrs.get("content-type", "")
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
        service = _get_gmail_service(account, db)
        raw_b64 = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
        payload: dict[str, Any] = {"raw": raw_b64}
        if thread_id:
            payload["threadId"] = thread_id
        sent = service.users().messages().send(userId="me", body=payload).execute()
        return {
            "gmail_message_id": sent.get("id", ""),
            "gmail_thread_id": sent.get("threadId", thread_id),
            "message_id_header": msg_id_hdr,
        }

    # Fallback: SMTP (App Password)
    password = decrypt_secret(account.encrypted_password)
    if not password:
        raise ValueError(f"{account.email} için SMTP şifresi kayıtlı değil.")
    if "gmail.com" in (account.smtp_host or "").lower():
        password = password.replace(" ", "").strip()
    try:
        if int(account.smtp_port or 587) == 465:
            with smtplib.SMTP_SSL(account.smtp_host, int(account.smtp_port), timeout=20) as srv:
                srv.login(account.email, password)
                srv.sendmail(account.email, [to_email], msg.as_string())
        else:
            with smtplib.SMTP(account.smtp_host, int(account.smtp_port or 587), timeout=20) as srv:
                srv.ehlo()
                srv.starttls()
                srv.login(account.email, password)
                srv.sendmail(account.email, [to_email], msg.as_string())
    except smtplib.SMTPAuthenticationError as exc:
        if "gmail.com" in (account.smtp_host or "").lower():
            raise ValueError(
                "Google Workspace normal şifreyi SMTP'de kabul etmez. "
                "Lütfen 2 Adımlı Doğrulamayı açıp 16 haneli Google Uygulama Şifresi (App Password) girin veya Gmail OAuth2 ile bağlanın."
            ) from exc
        raise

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
                mc = db.query(OutreachCampaign).filter(OutreachCampaign.contact_email == em_low).first()
                if mc:
                    matched_campaign = mc
                    break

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
            # Cancel any pending drafts for this bounced contact
            db.query(DraftMessage).filter(
                DraftMessage.campaign_id == matched_campaign.id, DraftMessage.status == "draft"
            ).update({"status": "cancelled", "error_message": "Bounce nedeniyle iptal edildi"})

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
            matched_campaign.last_message_at = received_at
            if matched_campaign.stage in ("yazildi", "mail_gonderildi", "arsivlendi"):
                matched_campaign.stage = "cevap_geldi"
            matched_campaign.next_step_at = received_at  # Pin to top (overdue/needs immediate human reply!)
            db.query(DraftMessage).filter(
                DraftMessage.campaign_id == matched_campaign.id, DraftMessage.status == "draft"
            ).update({"status": "cancelled", "error_message": "Cevap geldiği için otomatik takip durduruldu"})

    db.commit()

    if is_campaign_reply and matched_campaign:
        _notify_campaign_reply(db, account, msg_row, matched_campaign)
    return True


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
    db.add(
        InboxMessage(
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
            with imaplib.IMAP4_SSL(account.imap_host, int(account.imap_port or 993)) as imap:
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
        account.status_message = f"Senkron hatası: {str(exc)[:180]}"
        db.commit()
        return {"ok": False, "error": str(exc), "new_messages": new_count}
