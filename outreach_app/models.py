"""SQLAlchemy ORM models for Cold Email Outreach, Unified Inbox & CRM Tracking."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from .database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class AppSetting(Base):
    __tablename__ = "app_settings"

    key = Column(String(100), primary_key=True)
    value = Column(Text, nullable=False, default="")
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class EmailAccount(Base):
    """Connected sender mailbox: Gmail OAuth2 API (primary) or SMTP/IMAP (fallback)."""

    __tablename__ = "email_accounts"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    display_name = Column(String(255), default="")
    provider = Column(String(40), nullable=False, default="gmail_oauth")  # gmail_oauth | smtp_imap
    is_active = Column(Boolean, default=True, nullable=False)
    # Removed by the user: credentials wiped and hidden, but mail history keeps pointing here
    is_deleted = Column(Boolean, default=False, nullable=False)
    daily_limit = Column(Integer, default=20, nullable=False)
    sent_today = Column(Integer, default=0, nullable=False)
    sent_today_date = Column(String(10), default="")  # YYYY-MM-DD (TR date)
    signature = Column(Text, default="")

    # Encrypted credentials (JSON for Gmail OAuth2 tokens, or password for SMTP/IMAP)
    encrypted_oauth_json = Column(Text, default="")
    smtp_host = Column(String(255), default="smtp.gmail.com")
    smtp_port = Column(Integer, default=587)
    imap_host = Column(String(255), default="imap.gmail.com")
    imap_port = Column(Integer, default=993)
    encrypted_password = Column(Text, default="")

    last_sync_at = Column(DateTime(timezone=True), nullable=True)
    last_send_at = Column(DateTime(timezone=True), nullable=True)
    status_message = Column(String(500), default="Bağlı")
    created_at = Column(DateTime(timezone=True), default=utcnow)

    campaigns = relationship("OutreachCampaign", back_populates="account")
    drafts = relationship("DraftMessage", back_populates="account")
    inbox_messages = relationship("InboxMessage", back_populates="account")


class Lead(Base):
    """Imported company & decision-maker directory (searchable, importable from CSV/XLSX)."""

    __tablename__ = "leads"

    id = Column(Integer, primary_key=True, index=True)
    full_name = Column(String(255), nullable=False, default="")
    company_name = Column(String(255), nullable=False, default="", index=True)
    role = Column(String(255), default="")
    email = Column(String(255), nullable=False, default="", index=True)
    email_type = Column(String(80), default="Doğrudan Kişisel")  # Doğrudan Kişisel | Genel Kurumsal
    phone = Column(String(100), default="")
    linkedin_url = Column(String(500), default="")
    website = Column(String(500), default="")
    sector = Column(String(255), default="", index=True)
    city = Column(String(120), default="", index=True)
    score = Column(Integer, default=0, index=True)
    cloud_mail = Column(String(80), default="")
    notes = Column(Text, default="")
    source_file = Column(String(255), default="")
    is_enrolled = Column(Boolean, default=False, index=True)
    is_archived = Column(Boolean, default=False, nullable=False, index=True)

    # MillionVerifier single-verification fields
    mv_status = Column(String(40), default="unverified", nullable=False, index=True)  # unverified | ok | catch_all | invalid | disposable | unknown
    mv_subresult = Column(String(120), default="")
    mv_verified_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), default=utcnow)

    campaigns = relationship("OutreachCampaign", back_populates="lead")


class VerifiedEmailCache(Base):
    """Permanent email verification ledger so no email is EVER paid/verified twice via MillionVerifier."""

    __tablename__ = "verified_email_cache"

    email = Column(String(255), primary_key=True)
    status = Column(String(40), nullable=False, default="unknown")  # ok | catch_all | invalid | disposable | unknown
    subresult = Column(String(120), default="")
    provider = Column(String(40), default="millionverifier")
    verified_at = Column(DateTime(timezone=True), default=utcnow)


class AbTest(Base):
    """Day 1 Cold Email A/B Test (balanced 50/50 randomization up to target_total_sends)."""

    __tablename__ = "ab_tests"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    sector_key = Column(String(120), default="all", nullable=False)  # 'all' or specific sector_key
    target_total_sends = Column(Integer, default=100, nullable=False)
    status = Column(String(30), default="active", nullable=False, index=True)  # active | paused | completed

    subject_a = Column(String(500), nullable=False)
    body_a = Column(Text, nullable=False)
    subject_b = Column(String(500), nullable=False)
    body_b = Column(Text, nullable=False)

    created_at = Column(DateTime(timezone=True), default=utcnow)
    completed_at = Column(DateTime(timezone=True), nullable=True)


class SectorTemplate(Base):
    """Sector-specific email templates for Day 1, Day 3, Day 7, Day 12."""

    __tablename__ = "sector_templates"
    __table_args__ = (UniqueConstraint("sector_key", "step_day", name="uq_sector_step_day"),)

    id = Column(Integer, primary_key=True, index=True)
    sector_key = Column(String(120), nullable=False, index=True)  # e.g. 'genel', 'insaat', 'mep_ges', 'sanayi', 'makine_servis'
    sector_label = Column(String(200), nullable=False)
    step_day = Column(Integer, nullable=False)  # 1, 3, 7, 12
    subject = Column(String(500), nullable=False)
    body = Column(Text, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class OutreachCampaign(Base):
    """
    6-Column Tracking Panel (Takip Paneli) record per contact:
    Ad, İşletme, Kanal, Son Mesaj Tarihi, Aşama, Sonraki Adım Tarihi
    Stages: yazildi | mail_gonderildi | cevap_geldi | cevap_verildi | gorusme | deneme | odeme | arsivlendi
    """

    __tablename__ = "outreach_campaigns"

    id = Column(Integer, primary_key=True, index=True)
    lead_id = Column(Integer, ForeignKey("leads.id"), nullable=True, index=True)
    account_id = Column(Integer, ForeignKey("email_accounts.id"), nullable=True, index=True)

    # Core 6 Tracking Panel fields
    contact_name = Column(String(255), nullable=False)
    company_name = Column(String(255), nullable=False, index=True)
    contact_email = Column(String(255), default="", index=True)
    contact_phone = Column(String(100), default="")
    contact_role = Column(String(255), default="")
    sector_key = Column(String(120), default="genel")
    channel = Column(String(50), default="Email", nullable=False)  # Email | WhatsApp | Telefon | LinkedIn
    last_message_at = Column(DateTime(timezone=True), nullable=True)
    stage = Column(String(40), default="yazildi", nullable=False, index=True)  # yazildi | mail_gonderildi | cevap_geldi | cevap_verildi | gorusme | deneme | odeme | arsivlendi
    next_step_at = Column(DateTime(timezone=True), nullable=True, index=True)

    # Sequence state (Day 1 -> Day 3 -> Day 7 -> Day 12 -> Archive at Day 15)
    sequence_status = Column(String(40), default="active", nullable=False, index=True)  # active | replied | paused | bounced | archived | completed
    current_step_day = Column(Integer, default=0, nullable=False)  # 0 (not sent yet), 1, 3, 7, 12
    day1_sent_at = Column(DateTime(timezone=True), nullable=True)
    day12_sent_at = Column(DateTime(timezone=True), nullable=True)

    # Gmail Threading (Sticky sender + same thread for Day 1/3/7/12!)
    gmail_thread_id = Column(String(255), default="", index=True)
    last_message_id_header = Column(String(500), default="")
    thread_subject = Column(String(500), default="")

    # Optional A/B Test tracking (Day 1)
    ab_test_id = Column(Integer, nullable=True, index=True)
    ab_variant = Column(String(4), default="", index=True)  # "" | "A" | "B"

    notes = Column(Text, default="")
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    lead = relationship("Lead", back_populates="campaigns")
    account = relationship("EmailAccount", back_populates="campaigns")
    drafts = relationship("DraftMessage", back_populates="campaign", cascade="all, delete-orphan")


class DraftMessage(Base):
    """App-side Draft & Approval Queue (and sent log)."""

    __tablename__ = "draft_messages"

    id = Column(Integer, primary_key=True, index=True)
    campaign_id = Column(Integer, ForeignKey("outreach_campaigns.id"), nullable=False, index=True)
    account_id = Column(Integer, ForeignKey("email_accounts.id"), nullable=True, index=True)
    step_day = Column(Integer, nullable=False, default=1)  # 1, 3, 7, 12, or 0 for manual reply
    to_email = Column(String(255), nullable=False)
    subject = Column(String(500), nullable=False)
    body = Column(Text, nullable=False)
    status = Column(String(30), default="draft", nullable=False, index=True)  # draft | sending | sent | failed | cancelled | skipped
    scheduled_for = Column(DateTime(timezone=True), default=utcnow, index=True)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    gmail_message_id = Column(String(255), default="")
    gmail_thread_id = Column(String(255), default="")
    error_message = Column(Text, default="")
    ai_personalized = Column(Boolean, default=False)
    is_edited = Column(Boolean, default=False, nullable=False)  # text changed by hand: A/B sync must not overwrite it
    ab_test_id = Column(Integer, nullable=True, index=True)
    ab_variant = Column(String(4), default="")
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    campaign = relationship("OutreachCampaign", back_populates="drafts")
    account = relationship("EmailAccount", back_populates="drafts")


class InboxMessage(Base):
    """Unified Inbox message cache across all connected email accounts."""

    __tablename__ = "inbox_messages"
    __table_args__ = (UniqueConstraint("account_id", "external_id", name="uq_account_external_msg"),)

    id = Column(Integer, primary_key=True, index=True)
    account_id = Column(Integer, ForeignKey("email_accounts.id"), nullable=False, index=True)
    external_id = Column(String(255), nullable=False)  # Gmail message id or IMAP UID
    thread_id = Column(String(255), default="", index=True)
    message_id_header = Column(String(500), default="")
    from_email = Column(String(255), default="", index=True)
    from_name = Column(String(255), default="")
    to_email = Column(String(255), default="")
    subject = Column(String(500), default="")
    snippet = Column(Text, default="")
    body_text = Column(Text, default="")
    received_at = Column(DateTime(timezone=True), default=utcnow, index=True)
    is_read = Column(Boolean, default=False)
    is_outbound = Column(Boolean, default=False)

    # Classification for Unified Inbox tabs & Reply Detection
    campaign_id = Column(Integer, ForeignKey("outreach_campaigns.id"), nullable=True, index=True)
    is_campaign_reply = Column(Boolean, default=False, index=True)
    is_bounce = Column(Boolean, default=False, index=True)
    is_auto_reply = Column(Boolean, default=False, index=True)
    is_discarded = Column(Boolean, default=False, nullable=False, index=True)
    is_starred = Column(Boolean, default=False, nullable=False, index=True)

    created_at = Column(DateTime(timezone=True), default=utcnow)

    account = relationship("EmailAccount", back_populates="inbox_messages")
