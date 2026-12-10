"""Persistent state management: excludeDatasets registry, global deduplication & USD cost ledger."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


OUTPUT_ROOT = Path(__file__).resolve().parent / "outputs"
DATASET_HISTORY_PATH = OUTPUT_ROOT / "apify_dataset_history.json"
SEEN_CONTACTS_PATH = OUTPUT_ROOT / "seen_contacts.json"
COST_LEDGER_PATH = OUTPUT_ROOT / "cost_ledger.json"


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def normalize_domain(url: str | None) -> str:
    if not url:
        return ""
    u = url.strip().lower()
    if not u.startswith(("http://", "https://")):
        u = "https://" + u
    try:
        host = urlparse(u).netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        return host.split(":")[0].strip()
    except Exception:
        return ""


def normalize_phone(phone: str | None) -> str:
    if not phone:
        return ""
    digits = re.sub(r"\D", "", phone)
    if digits.startswith("90") and len(digits) == 12:
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    return digits


def normalize_email(email: str | None) -> str:
    if not email:
        return ""
    return email.strip().lower()


class StateManager:
    """Manages Apify excludeDatasets history, cross-run contact deduplication, and cost ledger."""

    def __init__(self) -> None:
        OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
        self.dataset_history: list[dict[str, Any]] = _load_json(DATASET_HISTORY_PATH, [])
        self.seen: dict[str, list[str]] = _load_json(
            SEEN_CONTACTS_PATH,
            {"place_ids": [], "domains": [], "emails": [], "phones": []},
        )
        self.cost_ledger: list[dict[str, Any]] = _load_json(COST_LEDGER_PATH, [])

        self._place_set = set(self.seen.get("place_ids", []))
        self._domain_set = set(self.seen.get("domains", []))
        self._email_set = set(self.seen.get("emails", []))
        self._phone_set = set(self.seen.get("phones", []))

    def get_exclude_dataset_ids(self, actor_id: str | None = None) -> list[str]:
        """Return previous Apify dataset IDs for excludeDatasets (Skip Previously Found Contacts)."""
        ids: list[str] = []
        for entry in self.dataset_history:
            ds_id = entry.get("dataset_id")
            if not ds_id:
                continue
            if actor_id and entry.get("actor_id") != actor_id:
                continue
            if ds_id not in ids:
                ids.append(ds_id)
        return ids

    def record_dataset_and_cost(
        self,
        *,
        city: str,
        stage: str,
        actor_id: str,
        run_id: str,
        dataset_id: str,
        usage_total_usd: float,
        items_count: int,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ts = datetime.now(timezone.utc).isoformat()
        if dataset_id:
            self.dataset_history.append(
                {
                    "dataset_id": dataset_id,
                    "actor_id": actor_id,
                    "run_id": run_id,
                    "city": city,
                    "stage": stage,
                    "timestamp": ts,
                }
            )
            _save_json(DATASET_HISTORY_PATH, self.dataset_history)

        cost_entry = {
            "timestamp": ts,
            "city": city,
            "stage": stage,
            "actor_id": actor_id,
            "run_id": run_id,
            "dataset_id": dataset_id,
            "usage_total_usd": round(float(usage_total_usd or 0.0), 6),
            "items_count": int(items_count or 0),
        }
        if extra:
            cost_entry.update(extra)
        self.cost_ledger.append(cost_entry)
        _save_json(COST_LEDGER_PATH, self.cost_ledger)
        return cost_entry

    def is_email_seen(self, email: str) -> bool:
        e = normalize_email(email)
        return bool(e and e in self._email_set)

    def mark_email_seen(self, email: str) -> None:
        e = normalize_email(email)
        if e:
            self._email_set.add(e)

    def is_company_seen(
        self,
        *,
        place_id: str | None = None,
        website: str | None = None,
        phone: str | None = None,
    ) -> bool:
        if place_id and place_id in self._place_set:
            return True
        dom = normalize_domain(website)
        if dom and dom in self._domain_set:
            return True
        ph = normalize_phone(phone)
        if ph and len(ph) >= 10 and ph in self._phone_set:
            return True
        return False

    def mark_company_seen(
        self,
        *,
        place_id: str | None = None,
        website: str | None = None,
        phone: str | None = None,
        emails: list[str] | None = None,
    ) -> None:
        if place_id:
            self._place_set.add(place_id)
        dom = normalize_domain(website)
        if dom:
            self._domain_set.add(dom)
        ph = normalize_phone(phone)
        if ph and len(ph) >= 10:
            self._phone_set.add(ph)
        for em in emails or []:
            e = normalize_email(em)
            if e:
                self._email_set.add(e)

    def flush_seen(self) -> None:
        self.seen = {
            "place_ids": sorted(self._place_set),
            "domains": sorted(self._domain_set),
            "emails": sorted(self._email_set),
            "phones": sorted(self._phone_set),
        }
        _save_json(SEEN_CONTACTS_PATH, self.seen)

    def get_city_costs(self, city: str) -> list[dict[str, Any]]:
        return [c for c in self.cost_ledger if c.get("city", "").lower() == city.lower()]

    def get_total_usd_all_time(self) -> float:
        return round(sum(float(c.get("usage_total_usd", 0.0)) for c in self.cost_ledger), 6)
