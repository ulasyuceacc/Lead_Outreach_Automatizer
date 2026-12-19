import pytest

from outreach_app.models import AbTest, DraftMessage


@pytest.fixture
def ab(db):
    def create(**kw):
        kw = {"name": "T", "sector_key": "all", "target_total_sends": 10, "subject_a": "A1", "body_a": "bA",
              "subject_b": "B1", "body_b": "bB", **kw}
        t = AbTest(**kw)
        db.add(t)
        db.commit()
        return t

    return create


def queue(make, n, **kw):
    acc = make.account()
    return [make.draft(make.campaign(acc), **kw) for _ in range(n)]


def test_sector_change_syncs_matching_drafts(client, db, make, ab):
    t = ab(sector_key="insaat")
    drafts = queue(make, 6)
    r = client.patch(f"/api/ab-tests/{t.id}", json={"sector_key": "all", "sync_queued_drafts": True}).json()
    assert r["synced_drafts"] == 6
    db.expire_all()
    assert {d.ab_variant for d in drafts} <= {"A", "B"} and all(d.ab_test_id == t.id for d in drafts)


def test_sync_stops_at_target(client, db, make, ab):
    t = ab(target_total_sends=2)
    queue(make, 6)
    assert client.patch(f"/api/ab-tests/{t.id}", json={"sync_queued_drafts": True}).json()["synced_drafts"] == 2
    assert db.query(DraftMessage).filter_by(ab_test_id=t.id).count() == 2


def test_edited_and_personalized_drafts_are_protected(client, db, make, ab):
    t = ab()
    edited, personalized, plain = queue(make, 3, ab_test_id=t.id, ab_variant="A")
    client.patch(f"/api/drafts/{edited.id}", json={"subject": edited.subject, "body": "mine"})
    client.patch(f"/api/drafts/{plain.id}", json={"subject": plain.subject, "body": plain.body + "\r\n"})  # no real change
    personalized.ai_personalized = True
    db.commit()
    r = client.patch(f"/api/ab-tests/{t.id}", json={"subject_a": "A2", "sync_queued_drafts": True}).json()
    assert (r["synced_drafts"], r["protected_drafts"]) == (1, 2)
    db.expire_all()
    assert (edited.body, personalized.subject, plain.subject) == ("mine", "Hello", "A2")


def test_dry_run_changes_nothing(client, db, make, ab):
    t = ab()
    drafts = queue(make, 3)
    r = client.patch(f"/api/ab-tests/{t.id}", json={"name": "N", "sync_queued_drafts": True, "dry_run": True}).json()
    assert r == {"dry_run": True, "synced_drafts": 3, "protected_drafts": 0}
    db.expire_all()
    assert t.name == "T" and all(d.subject == "Hello" and d.ab_test_id is None for d in drafts)


def test_text_is_locked_after_first_send(client, db, make, ab):
    t = ab()
    queue(make, 1, ab_test_id=t.id, ab_variant="A", status="sent")
    assert client.patch(f"/api/ab-tests/{t.id}", json={"subject_a": "A2"}).status_code == 409
    r = client.patch(f"/api/ab-tests/{t.id}", json={"name": "N", "subject_a": "A1"})
    assert r.status_code == 200 and r.json()["text_locked"] is True


def test_raising_target_continues_finished_test(client, db, make, ab):
    other = ab(name="other")
    t = ab(status="completed", target_total_sends=2)
    queue(make, 2, ab_test_id=t.id, ab_variant="A", status="sent")
    client.patch(f"/api/ab-tests/{t.id}", json={"target_total_sends": 2})
    db.expire_all()
    assert t.status == "completed"
    client.patch(f"/api/ab-tests/{t.id}", json={"target_total_sends": 5})
    db.expire_all()
    assert (t.status, t.completed_at, other.status) == ("active", None, "paused")


def test_delete_clears_references_and_bad_status_is_rejected(client, db, make, ab):
    t = ab()
    d = queue(make, 1, ab_test_id=t.id, ab_variant="A")[0]
    assert client.patch(f"/api/ab-tests/{t.id}", json={"status": "bogus"}).status_code == 400
    assert client.delete(f"/api/ab-tests/{t.id}").status_code == 200
    db.expire_all()
    assert d.ab_test_id is None and not d.ab_variant
