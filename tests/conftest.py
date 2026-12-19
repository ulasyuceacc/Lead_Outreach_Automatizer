"""Every test runs on a temporary database and key file; real mail transport is blocked."""

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from outreach_app import config

_TMP = Path(tempfile.mkdtemp(prefix="outreach_tests_"))
config.DB_PATH = _TMP / "test.db"  # must happen before outreach_app.database is imported
config.KEY_PATH = _TMP / ".fernet.key"

from fastapi.testclient import TestClient  # noqa: E402

from outreach_app import app as app_module  # noqa: E402
from outreach_app.crypto import encrypt_secret  # noqa: E402
from outreach_app.database import Base, SessionLocal, engine  # noqa: E402
from outreach_app.models import DraftMessage, EmailAccount, InboxMessage, Lead, OutreachCampaign  # noqa: E402
from outreach_app.services import scheduler_service  # noqa: E402
from outreach_app.services.settings_service import ensure_seed_data  # noqa: E402

assert Path(engine.url.database) == config.DB_PATH

BASE_URL = "http://127.0.0.1:8050"


def utcnow():
    return datetime.now(timezone.utc)


def aware(dt):
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    scheduler_service._account_hold_until.clear()
    app_module._oauth_states.clear()

    def blocked(*args, **kwargs):
        raise AssertionError("a test tried to send a real e-mail")

    monkeypatch.setattr(scheduler_service, "send_email_via_account", blocked)
    with SessionLocal() as s:
        ensure_seed_data(s)


@pytest.fixture
def db():
    with SessionLocal() as s:
        yield s


@pytest.fixture
def client():
    return TestClient(app_module.app, base_url=BASE_URL)  # no `with`: scheduler is not started


@pytest.fixture
def outbox(monkeypatch):
    """Fake transport: records recipients."""
    sent = []

    def fake_send(acc, db, *, to_email, subject, body_text, **kwargs):
        sent.append(to_email)
        n = len(sent)
        return {"gmail_message_id": f"g{n}", "gmail_thread_id": f"t-{to_email}", "message_id_header": f"<m{n}@test>"}

    monkeypatch.setattr(scheduler_service, "send_email_via_account", fake_send)
    return sent


class Factory:
    def __init__(self, db):
        self.db, self.n = db, 0

    def _add(self, obj):
        self.db.add(obj)
        self.db.commit()
        return obj

    def account(self, **kw):
        self.n += 1
        kw = {"email": f"sender{self.n}@test.local", "provider": "smtp_imap", "encrypted_password": encrypt_secret("pw"), **kw}
        return self._add(EmailAccount(**kw))

    def campaign(self, acc, day=0, days_ago=0, **kw):
        """A person whose last sent step is `day`; Day 1 went out `days_ago` days ago."""
        self.n += 1
        email = f"person{self.n}@client.test"
        lead = self._add(Lead(full_name=f"Person {self.n}", company_name=f"Firm {self.n}", email=email, is_enrolled=True))
        started = utcnow() - timedelta(days=days_ago)
        kw = {
            "lead_id": lead.id, "account_id": acc.id, "contact_name": lead.full_name, "company_name": lead.company_name,
            "contact_email": email, "current_step_day": day, "stage": "mail_gonderildi" if day else "yazildi",
            "day1_sent_at": started if day else None, "thread_subject": "Hello", **kw,
        }
        camp = self._add(OutreachCampaign(**kw))
        if day:
            self.draft(camp, 1, status="sent", sent_at=started)
        return camp

    def draft(self, camp, step=1, **kw):
        kw = {
            "campaign_id": camp.id, "account_id": camp.account_id, "step_day": step, "to_email": camp.contact_email,
            "subject": "Hello", "body": "Body", "status": "draft", "scheduled_for": utcnow() - timedelta(minutes=1), **kw,
        }
        return self._add(DraftMessage(**kw))

    def message(self, acc, camp=None, **kw):
        self.n += 1
        kw = {
            "account_id": acc.id, "external_id": f"x{self.n}", "campaign_id": camp.id if camp else None,
            "from_email": camp.contact_email if camp else "someone@client.test", **kw,
        }
        return self._add(InboxMessage(**kw))


@pytest.fixture
def make(db):
    return Factory(db)
