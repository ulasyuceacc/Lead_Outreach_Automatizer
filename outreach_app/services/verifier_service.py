"""MillionVerifier v3 API integration with 8-thread parallel background job & permanent once-only cache."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any

import requests
from sqlalchemy.orm import Session

from ..database import SessionLocal
from ..models import Lead, VerifiedEmailCache
from .settings_service import get_setting


MV_VERIFY_URL = "https://api.millionverifier.com/api/v3/"
MV_CREDITS_URL = "https://api.millionverifier.com/api/v3/credits"

_job_lock = threading.Lock()
_job_state: dict[str, Any] = {
    "running": False,
    "total_selected": 0,
    "processed": 0,
    "checked_via_api": 0,
    "served_from_cache": 0,
    "skipped_already_verified": 0,
    "errors": 0,
    "status_counts": {},
    "last_email": "",
    "error_message": "",
}


def get_mv_job_status() -> dict[str, Any]:
    with _job_lock:
        return dict(_job_state)


def get_mv_credits(db: Session) -> dict[str, Any]:
    api_key = get_setting(db, "millionverifier_api_key", "").strip()
    if not api_key:
        raise ValueError("Önce Ayarlar sekmesinden MillionVerifier API Key bilgisini kaydedin.")
    resp = requests.get(MV_CREDITS_URL, params={"api": api_key}, timeout=15)
    resp.raise_for_status()
    return resp.json()


def _normalize_mv_result(raw_result: str) -> str:
    r = (raw_result or "").strip().lower()
    if r == "ok":
        return "ok"
    if r in ("catch_all", "catchall"):
        return "catch_all"
    if r == "disposable":
        return "disposable"
    if r == "invalid":
        return "invalid"
    return "unknown"


def _call_mv_api_single(api_key: str, lead_id: int, email: str) -> tuple[int, str, str | None, str, str]:
    """Worker thread: calls MillionVerifier API only (no SQLite writes from worker threads)."""
    try:
        resp = requests.get(
            MV_VERIFY_URL,
            params={"api": api_key, "email": email, "timeout": 10},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("error"):
            return lead_id, email, None, "", str(data.get("error"))
        status = _normalize_mv_result(data.get("result", "unknown"))
        sub = str(data.get("subresult") or data.get("quality") or "")[:120]
        return lead_id, email, status, sub, ""
    except Exception as exc:
        return lead_id, email, None, "", str(exc)[:180]


def verify_leads_with_millionverifier(
    db: Session,
    *,
    lead_ids: list[int] | None = None,
    max_api_calls: int = 100,
) -> dict[str, Any]:
    """Synchronous verification helper (used by tests & CLI)."""
    api_key = get_setting(db, "millionverifier_api_key", "").strip()
    if not api_key:
        raise ValueError("Önce Hesaplar & Ayarlar sekmesinden MillionVerifier API Key bilgisini kaydedin.")

    q = db.query(Lead)
    if lead_ids:
        q = q.filter(Lead.id.in_(lead_ids))
    else:
        q = q.filter(Lead.mv_status.in_(("unverified", "unknown")))
    leads = q.order_by(Lead.score.desc(), Lead.id.asc()).all()

    already_verified = 0
    served_from_cache = 0
    to_call: list[tuple[int, str]] = []
    seen_batch_emails: set[str] = set()
    status_counts: dict[str, int] = {}

    for lead in leads:
        email = (lead.email or "").strip().lower()
        if not email or "@" not in email:
            continue
        if lead.mv_status and lead.mv_status not in ("unverified", "unknown"):
            already_verified += 1
            continue
        cached = db.query(VerifiedEmailCache).filter(VerifiedEmailCache.email == email).first()
        if cached and cached.status != "unknown":
            lead.mv_status = cached.status
            lead.mv_subresult = cached.subresult
            lead.mv_verified_at = cached.verified_at
            served_from_cache += 1
            status_counts[cached.status] = status_counts.get(cached.status, 0) + 1
            continue
        if email not in seen_batch_emails and len(to_call) < max_api_calls:
            seen_batch_emails.add(email)
            to_call.append((lead.id, email))
    db.commit()

    checked_via_api = 0
    errors = 0
    if to_call:
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(_call_mv_api_single, api_key, lid, em) for lid, em in to_call]
            for fut in as_completed(futs):
                lid, em, status, sub, err = fut.result()
                if status:
                    now = datetime.now(timezone.utc)
                    existing_cache = db.query(VerifiedEmailCache).filter(VerifiedEmailCache.email == em).first()
                    if existing_cache:
                        existing_cache.status = status
                        existing_cache.subresult = sub
                        existing_cache.verified_at = now
                    else:
                        db.add(VerifiedEmailCache(email=em, status=status, subresult=sub, provider="millionverifier", verified_at=now))
                    db.query(Lead).filter(Lead.email == em).update(
                        {"mv_status": status, "mv_subresult": sub, "mv_verified_at": now},
                        synchronize_session=False,
                    )
                    db.commit()
                    checked_via_api += 1
                    status_counts[status] = status_counts.get(status, 0) + 1
                else:
                    errors += 1

    return {
        "checked_via_api": checked_via_api,
        "served_from_cache": served_from_cache,
        "skipped_already_verified": already_verified,
        "errors": errors,
        "status_counts": status_counts,
    }


def start_mv_verification_job(
    db: Session,
    *,
    lead_ids: list[int] | None = None,
    max_api_calls: int = 250,
) -> dict[str, Any]:
    """Starts an 8-thread parallel MV verification background job with live progress tracking."""
    api_key = get_setting(db, "millionverifier_api_key", "").strip()
    if not api_key:
        raise ValueError("Önce Hesaplar & Ayarlar sekmesinden MillionVerifier API Key bilgisini kaydedin.")

    with _job_lock:
        if _job_state["running"]:
            return {"started": False, "already_running": True, "state": dict(_job_state)}

    q = db.query(Lead)
    if lead_ids:
        q = q.filter(Lead.id.in_(lead_ids))
    else:
        q = q.filter(Lead.mv_status.in_(("unverified", "unknown")))
    leads = q.order_by(Lead.score.desc(), Lead.id.asc()).all()

    already_verified = 0
    served_from_cache = 0
    to_call: list[tuple[int, str]] = []
    seen_batch_emails: set[str] = set()
    status_counts: dict[str, int] = {}

    for lead in leads:
        email = (lead.email or "").strip().lower()
        if not email or "@" not in email:
            continue
        if lead.mv_status and lead.mv_status not in ("unverified", "unknown"):
            already_verified += 1
            continue
        cached = db.query(VerifiedEmailCache).filter(VerifiedEmailCache.email == email).first()
        if cached and cached.status != "unknown":
            lead.mv_status = cached.status
            lead.mv_subresult = cached.subresult
            lead.mv_verified_at = cached.verified_at
            served_from_cache += 1
            status_counts[cached.status] = status_counts.get(cached.status, 0) + 1
            continue
        if email not in seen_batch_emails and len(to_call) < max_api_calls:
            seen_batch_emails.add(email)
            to_call.append((lead.id, email))
    db.commit()

    total_sel = already_verified + served_from_cache + len(to_call)
    with _job_lock:
        _job_state.update(
            {
                "running": bool(to_call),
                "total_selected": total_sel,
                "processed": already_verified + served_from_cache,
                "checked_via_api": 0,
                "served_from_cache": served_from_cache,
                "skipped_already_verified": already_verified,
                "errors": 0,
                "status_counts": dict(status_counts),
                "last_email": "",
                "error_message": "",
            }
        )

    if not to_call:
        return {"started": True, "finished_immediately": True, "state": get_mv_job_status()}

    def _runner():
        bg_db = SessionLocal()
        try:
            with ThreadPoolExecutor(max_workers=8) as ex:
                futs = [ex.submit(_call_mv_api_single, api_key, lid, em) for lid, em in to_call]
                for fut in as_completed(futs):
                    lid, em, status, sub, err = fut.result()
                    if status:
                        now = datetime.now(timezone.utc)
                        existing_cache = bg_db.query(VerifiedEmailCache).filter(VerifiedEmailCache.email == em).first()
                        if existing_cache:
                            existing_cache.status = status
                            existing_cache.subresult = sub
                            existing_cache.verified_at = now
                        else:
                            bg_db.add(
                                VerifiedEmailCache(
                                    email=em, status=status, subresult=sub, provider="millionverifier", verified_at=now
                                )
                            )
                        bg_db.query(Lead).filter(Lead.email == em).update(
                            {"mv_status": status, "mv_subresult": sub, "mv_verified_at": now},
                            synchronize_session=False,
                        )
                        bg_db.commit()
                        with _job_lock:
                            _job_state["processed"] += 1
                            _job_state["checked_via_api"] += 1
                            _job_state["last_email"] = em
                            _job_state["status_counts"][status] = _job_state["status_counts"].get(status, 0) + 1
                    else:
                        with _job_lock:
                            _job_state["processed"] += 1
                            _job_state["errors"] += 1
                            _job_state["last_email"] = em
                            _job_state["error_message"] = err
        finally:
            bg_db.close()
            with _job_lock:
                _job_state["running"] = False

    threading.Thread(target=_runner, daemon=True).start()
    return {"started": True, "finished_immediately": False, "state": get_mv_job_status()}
