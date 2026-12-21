from datetime import timedelta

from conftest import aware, utcnow
from outreach_app import app as app_module
from outreach_app.models import EmailAccount, InboxMessage, Lead, OutreachCampaign
from outreach_app.services import scheduler_service as ss
from outreach_app.services.email_service import repair_orphan_links


def test_deleting_followup_draft_skips_only_that_step(client, db, make):
    camp = make.campaign(make.account(), day=1, days_ago=3)
    d = make.draft(camp, 3)
    r = client.delete(f"/api/drafts/{d.id}").json()
    assert (r["deleted"], r["skipped_steps"], r["campaigns_cleaned"]) == (1, 1, 0)
    db.expire_all()
    assert d.status == "skipped"
    assert (camp.sequence_status, camp.current_step_day) == ("active", 3)
    assert aware(camp.next_step_at) - aware(camp.day1_sent_at) == timedelta(days=7)
    assert ss.generate_due_followup_drafts_and_archive(db)["drafts_created"] == 0


def test_skipped_day12_still_archives(client, db, make):
    camp = make.campaign(make.account(), day=7, days_ago=12)
    client.delete(f"/api/drafts/{make.draft(camp, 12).id}")
    db.expire_all()
    assert camp.sequence_status == "active" and aware(camp.next_step_at) > utcnow()
    camp.next_step_at = utcnow() - timedelta(minutes=1)
    db.commit()
    assert ss.generate_due_followup_drafts_and_archive(db)["archived_count"] == 1


def test_deleting_day1_draft_returns_lead(client, db, make):
    camp = make.campaign(make.account())
    lead_id = camp.lead_id
    assert client.delete(f"/api/drafts/{make.draft(camp).id}").json()["campaigns_cleaned"] == 1
    db.expire_all()
    assert db.query(OutreachCampaign).count() == 0
    assert db.get(Lead, lead_id).is_enrolled is False


def test_removing_mailed_person_archives(client, db, make):
    camp = make.campaign(make.account(), day=1, days_ago=3)
    followup = make.draft(camp, 3)
    r = client.delete(f"/api/tracking/{camp.id}").json()
    assert (r["archived"], r["removed"]) == (1, 0)
    db.expire_all()
    assert (camp.stage, followup.status) == ("arsivlendi", "cancelled")
    assert db.get(Lead, camp.lead_id).is_enrolled is True
    assert ss.enroll_leads_into_campaigns(db, [camp.lead_id])["created_campaigns"] == 0


def test_draft_being_sent_is_left_alone(client, db, make):
    camp = make.campaign(make.account())
    d = make.draft(camp, status="sending")
    assert client.delete(f"/api/drafts/{d.id}").status_code == 409
    assert client.delete(f"/api/tracking/{camp.id}").status_code == 409
    assert client.delete(f"/api/accounts/{camp.account_id}").status_code == 409
    assert client.patch(f"/api/drafts/{d.id}", json={"body": "x"}).status_code == 409
    r = client.post("/api/drafts/delete-bulk", json={"draft_ids": [d.id], "clean_campaign": True}).json()
    assert (r["deleted"], r["busy"]) == (0, 1)
    db.expire_all()
    assert d.status == "sending"


def test_bulk_clean_mixes_removed_and_archived(client, db, make):
    acc = make.account()
    new, mailed = make.campaign(acc), make.campaign(acc, day=1, days_ago=3)
    ids = [make.draft(new).id, make.draft(mailed, 3).id]
    r = client.post("/api/drafts/delete-bulk", json={"draft_ids": ids, "clean_campaign": True}).json()
    assert (r["deleted"], r["campaigns_cleaned"], r["campaigns_archived"]) == (2, 1, 1)


def test_account_with_history_is_hidden_then_restored(client, db, make):
    acc, other = make.account(), make.account()
    mailed, new = make.campaign(acc, day=1, days_ago=2), make.campaign(acc)
    make.message(acc, mailed)
    day1, day3 = make.draft(new), make.draft(mailed, 3)
    impact = {"followups_stopped": 1, "day1_moved": 1, "messages_kept": 1}
    assert client.get(f"/api/accounts/{acc.id}/delete-impact").json() == impact
    assert client.delete(f"/api/accounts/{acc.id}").json() == {"ok": True, "history_kept": True, **impact}
    db.expire_all()
    assert acc.is_deleted and not acc.is_active and acc.encrypted_password == ""
    assert (mailed.sequence_status, day3.status, day1.account_id, day1.status) == ("paused", "cancelled", None, "draft")
    assert db.query(InboxMessage).count() == 1
    assert acc.email not in client.get("/api/accounts").text
    assert other.email in client.get("/api/accounts").text
    assert acc.email not in client.get("/api/reports/overview").text
    assert client.post(f"/api/accounts/{acc.id}/sync").status_code == 404

    app_module._restore_deleted_account(db, acc)
    db.commit()
    assert not acc.is_deleted and mailed.sequence_status == "active" and mailed.next_step_at


def test_stage_change_does_not_resume_on_deleted_account(client, db, make):
    camp = make.campaign(make.account(), day=1, days_ago=1, stage="arsivlendi", sequence_status="archived")
    client.delete(f"/api/accounts/{camp.account_id}")
    assert "silindiği" in client.patch(f"/api/tracking/{camp.id}", json={"stage": "mail_gonderildi"}).json()["notice"]
    db.expire_all()
    assert camp.sequence_status == "archived"


def test_unused_account_is_really_deleted(client, db, make):
    acc = make.account()
    assert client.delete(f"/api/accounts/{acc.id}").json()["history_kept"] is False
    assert db.query(EmailAccount).count() == 0


def test_stage_set_back_resumes_sequence(client, db, make):
    camp = make.campaign(make.account(), day=1, days_ago=1, stage="cevap_geldi", sequence_status="replied")
    assert client.patch(f"/api/tracking/{camp.id}", json={"stage": "mail_gonderildi"}).json()["notice"]
    db.expire_all()
    assert camp.sequence_status == "active" and camp.next_step_at


def test_stage_set_back_keeps_real_replies_and_unsubscribes_stopped(client, db, make):
    acc = make.account()
    replied = make.campaign(acc, day=1, days_ago=1, stage="cevap_geldi", sequence_status="replied")
    make.message(acc, replied, is_campaign_reply=True)
    unsub = make.campaign(acc, day=1, days_ago=1, stage="arsivlendi", sequence_status="unsubscribed")
    for camp in (replied, unsub):
        assert client.patch(f"/api/tracking/{camp.id}", json={"stage": "mail_gonderildi"}).json()["notice"]
    db.expire_all()
    assert (replied.sequence_status, unsub.sequence_status) == ("replied", "unsubscribed")


def test_orphan_links_are_cleared(db, make):
    acc = make.account()
    msg = make.message(acc)
    msg.campaign_id = 999
    camp = make.campaign(acc, ab_test_id=77, ab_variant="A")
    db.commit()
    assert repair_orphan_links(db) == 2
    db.expire_all()
    assert msg.campaign_id is None and camp.ab_test_id is None
    assert repair_orphan_links(db) == 0


def test_bounce_stops_sequence_and_hides_from_default_tracking(client, db, make):
    from datetime import datetime, timezone
    from outreach_app.services.email_service import _process_incoming_message

    acc = make.account()
    camp = make.campaign(acc, day=1, days_ago=3, contact_email="Bounced.User@example.com")
    d_draft = make.draft(camp, step_day=3, status="draft")
    d_failed = make.draft(camp, step_day=7, status="failed")

    stored = _process_incoming_message(
        db,
        acc,
        external_id="bounce-1",
        thread_id="unrelated-thread",
        message_id_header="<bounce-1@googlemail.com>",
        from_email="mailer-daemon@googlemail.com",
        from_name="Mail Delivery Subsystem",
        to_email=acc.email,
        subject="Delivery Status Notification (Failure)",
        snippet="Message blocked",
        body_text="Your message to bounced.user@example.com has been blocked.\n550 Message rejected due to user rules.",
        received_at=datetime.now(timezone.utc),
        headers={},
    )
    db.commit()
    assert stored is True
    db.expire_all()
    assert camp.sequence_status == "bounced"
    assert camp.stage == "bounce"
    assert camp.next_step_at is None
    assert d_draft.status == "cancelled"
    assert d_failed.status == "cancelled"
    assert [r["id"] for r in client.get("/api/tracking").json()] == []
    assert [r["id"] for r in client.get("/api/tracking?stages=bounce").json()] == [camp.id]
    assert [r["id"] for r in client.get("/api/tracking?include_archived=true").json()] == [camp.id]
