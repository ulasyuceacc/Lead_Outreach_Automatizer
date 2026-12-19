import threading
import time
from datetime import timedelta

import pytest

from conftest import aware, utcnow
from outreach_app.database import SessionLocal
from outreach_app.models import DraftMessage, InboxMessage, OutreachCampaign
from outreach_app.services import scheduler_service as ss
from outreach_app.services.email_service import NotSentError, UncertainSendError


def raising(exc):
    def send(*args, **kwargs):
        raise exc

    return send


def test_parallel_senders_send_once(db, make, monkeypatch):
    draft_id = make.draft(make.campaign(make.account())).id
    sent, results = [], []
    barrier = threading.Barrier(4)

    def slow_send(acc, db, *, to_email, **kwargs):
        sent.append(to_email)
        time.sleep(0.3)
        return {"gmail_message_id": "g", "gmail_thread_id": "t", "message_id_header": "<m@test>"}

    monkeypatch.setattr(ss, "send_email_via_account", slow_send)

    def worker():
        with SessionLocal() as s:
            barrier.wait()
            results.append(ss.send_draft_now(s, draft_id)["ok"])

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(sent) == 1
    assert sorted(results) == [False, False, False, True]
    db.expire_all()
    assert db.get(DraftMessage, draft_id).status == "sent"


def test_successful_send_updates_tracking(db, make, outbox):
    acc = make.account()
    camp = make.campaign(acc)
    d = make.draft(camp)
    assert ss.send_draft_now(db, d.id)["ok"]
    db.expire_all()
    assert (camp.stage, camp.current_step_day, acc.sent_today) == ("mail_gonderildi", 1, 1)
    assert aware(camp.next_step_at) - aware(camp.day1_sent_at) == timedelta(days=3)
    assert db.query(InboxMessage).filter_by(is_outbound=True, campaign_id=camp.id).count() == 1


def test_connection_failure_keeps_draft_queued_and_holds_account(db, make, monkeypatch):
    acc = make.account()
    d = make.draft(make.campaign(acc))
    monkeypatch.setattr(ss, "send_email_via_account", raising(NotSentError("offline")))
    assert not ss.send_draft_now(db, d.id)["ok"]
    db.expire_all()
    assert d.status == "draft"
    assert ss.account_hold_seconds(acc.id) > 0


@pytest.mark.parametrize("exc,uncertain", [(UncertainSendError("broken"), True), (RuntimeError("refused"), False)])
def test_failed_send_waits_for_manual_retry(client, db, make, monkeypatch, exc, uncertain):
    d = make.draft(make.campaign(make.account()))
    monkeypatch.setattr(ss, "send_email_via_account", raising(exc))
    ss.send_draft_now(db, d.id)
    rows = client.get("/api/drafts?status=failed").json()
    rows = rows if isinstance(rows, list) else rows["drafts"]
    assert [(r["id"], r["uncertain"]) for r in rows] == [(d.id, uncertain)]
    assert client.post(f"/api/drafts/{d.id}/retry").status_code == 200
    assert client.post(f"/api/drafts/{d.id}/retry").status_code == 409


def test_bookkeeping_error_after_send_never_looks_unsent(db, make, outbox, monkeypatch):
    d = make.draft(make.campaign(make.account()))
    monkeypatch.setattr(ss, "log_outbound_message", raising(RuntimeError("db")))
    monkeypatch.setattr(ss.time, "sleep", lambda s: None)
    assert ss.send_draft_now(db, d.id)["ok"]
    db.expire_all()
    assert d.status == "sent" and len(outbox) == 1


def test_interrupted_send_is_flagged_not_resent(db, make):
    d = make.draft(make.campaign(make.account()), status="sending")
    assert ss.recover_interrupted_sends(db) == 1
    db.expire_all()
    assert d.status == "failed" and d.error_message.startswith(ss.UNCERTAIN_PREFIX)
    assert ss.recover_interrupted_sends(db) == 0


def test_reply_stops_queued_followup(db, make, outbox):
    camp = make.campaign(make.account(), day=1, days_ago=3)
    d = make.draft(camp, 3)
    with SessionLocal() as other:  # a reply arrives in another session after `db` loaded the row
        other.get(OutreachCampaign, camp.id).sequence_status = "replied"
        other.commit()
    assert not ss.send_draft_now(db, d.id)["ok"]
    db.expire_all()
    assert outbox == [] and d.status == "cancelled"


def test_failed_followup_is_not_regenerated(db, make):
    camp = make.campaign(make.account(), day=1, days_ago=4)
    make.draft(camp, 3, status="failed")
    assert ss.generate_due_followup_drafts_and_archive(db)["drafts_created"] == 0


def test_late_day3_pushes_day7_back(db, make):
    camp = make.campaign(make.account(), day=3, days_ago=7)
    make.draft(camp, 3, status="sent", sent_at=utcnow() - timedelta(hours=1))
    assert ss.generate_due_followup_drafts_and_archive(db)["drafts_created"] == 0
    assert aware(camp.next_step_at) > utcnow() + timedelta(days=2)


def test_normal_calendar_is_unchanged(db, make):
    camp = make.campaign(make.account(), day=3, days_ago=7)
    make.draft(camp, 3, status="sent", sent_at=utcnow() - timedelta(days=4))
    assert ss.generate_due_followup_drafts_and_archive(db)["drafts_created"] == 1
