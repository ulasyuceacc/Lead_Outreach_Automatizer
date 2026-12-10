"""Standardized Apify Actor Runner with excludeDatasets (Skip Previously Found Contacts) & Cost Tracking."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from apify_client import ApifyClient

from .state_manager import OUTPUT_ROOT, StateManager


def load_apify_token() -> str:
    token = os.environ.get("APIFY_API_TOKEN", "").strip()
    if token:
        return token
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("APIFY_API_TOKEN="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    return val
    raise RuntimeError("APIFY_API_TOKEN bulunamadı (.env veya ortam değişkenlerine ekleyin).")


def slugify_city(city: str) -> str:
    tr_map = str.maketrans("çğıöşüÇĞİÖŞÜ ", "cgiosucgiosu_")
    s = city.strip().translate(tr_map).lower()
    return re.sub(r"[^a-z0-9_]+", "", s)


def _get_attr(obj: Any, *names: str, default: Any = None) -> Any:
    """Safely read attribute from either Pydantic v2 Run model or plain dict."""
    if obj is None:
        return default
    for name in names:
        if isinstance(obj, dict) and name in obj:
            val = obj[name]
            if val is not None:
                return val
        elif hasattr(obj, name):
            val = getattr(obj, name)
            if val is not None:
                return val
    return default


class ApifyCollector:
    def __init__(self, config: dict[str, Any], state: StateManager) -> None:
        self.config = config
        self.state = state
        self.token = load_apify_token()
        self.client = ApifyClient(self.token)

    def fetch_existing_run(
        self,
        *,
        run_id: str,
        actor_id: str,
        city: str,
        stage: str,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        full_run = self.client.run(run_id).get()
        dataset_id = _get_attr(full_run, "default_dataset_id", "defaultDatasetId", default="")
        usage_usd = float(_get_attr(full_run, "usage_total_usd", "usageTotalUsd", default=0.0) or 0.0)
        status = str(_get_attr(full_run, "status", default=""))

        items: list[dict[str, Any]] = []
        if dataset_id:
            items = list(self.client.dataset(dataset_id).iterate_items())

        cost_entry = self.state.record_dataset_and_cost(
            city=city,
            stage=stage,
            actor_id=actor_id,
            run_id=run_id,
            dataset_id=dataset_id,
            usage_total_usd=usage_usd,
            items_count=len(items),
            extra={"status": status, "recovered": True},
        )
        return items, cost_entry

    def _run_actor_and_fetch(
        self,
        *,
        actor_id: str,
        run_input: dict[str, Any],
        city: str,
        stage: str,
        memory_mbytes: int | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        call_kwargs: dict[str, Any] = {"run_input": run_input}
        if memory_mbytes:
            call_kwargs["memory_mbytes"] = memory_mbytes

        run_info = self.client.actor(actor_id).call(**call_kwargs)
        run_id = _get_attr(run_info, "id", default="")
        dataset_id = _get_attr(run_info, "default_dataset_id", "defaultDatasetId", default="")

        # Fetch authoritative usageTotalUsd from run details
        full_run = self.client.run(run_id).get() if run_id else run_info
        usage_usd = float(_get_attr(full_run, "usage_total_usd", "usageTotalUsd", default=0.0) or 0.0)
        status = str(_get_attr(full_run, "status", default=""))

        items: list[dict[str, Any]] = []
        if dataset_id:
            items = list(self.client.dataset(dataset_id).iterate_items())

        cost_entry = self.state.record_dataset_and_cost(
            city=city,
            stage=stage,
            actor_id=actor_id,
            run_id=run_id,
            dataset_id=dataset_id,
            usage_total_usd=usage_usd,
            items_count=len(items),
            extra={
                "status": status,
                "exclude_datasets_used": run_input.get("excludeDatasets", []),
            },
        )
        return items, cost_entry

    def collect_google_maps_companies(
        self,
        city: str,
        *,
        from_cache: bool = False,
        max_places_per_query: int | None = None,
        recover_run_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        city_dir = OUTPUT_ROOT / slugify_city(city)
        city_dir.mkdir(parents=True, exist_ok=True)
        cache_path = city_dir / "raw_maps.json"

        if from_cache and cache_path.exists():
            items = json.loads(cache_path.read_text(encoding="utf-8"))
            return items, {
                "city": city,
                "stage": "stage1_maps_cache",
                "actor_id": "cache",
                "usage_total_usd": 0.0,
                "items_count": len(items),
            }

        actor_id = self.config["apify"]["maps_actor"]
        max_per_q = max_places_per_query or int(self.config["apify"].get("max_places_per_query", 25))

        # Build query list tagged with sector mapping
        search_strings: list[str] = []
        query_to_sector: dict[str, dict[str, Any]] = {}
        for sec in self.config["sectors"]:
            for q in sec["queries"]:
                search_strings.append(q)
                query_to_sector[q.lower()] = {
                    "sector_id": sec["id"],
                    "sector_name": sec["name"],
                    "gtm_priority_points": sec["gtm_priority_points"],
                }

        if recover_run_id:
            raw_items, cost_entry = self.fetch_existing_run(
                run_id=recover_run_id,
                actor_id=actor_id,
                city=city,
                stage="stage1_google_maps",
            )
        else:
            run_input: dict[str, Any] = {
                "searchStringsArray": search_strings,
                "locationQuery": f"{city}, Turkey",
                "maxCrawledPlacesPerSearch": max_per_q,
                "language": self.config["apify"].get("language", "tr"),
                "countryCode": self.config["apify"].get("country_code", "tr"),
                "skipClosedPlaces": True,
                "scrapeContacts": False,
                "scrapeDirectories": False,
                "includeWebResults": False,
                "maxImages": 0,
                "maxReviews": 0,
            }

            # excludeDatasets (Skip Previously Found Contacts — ON)
            if self.config["apify"].get("exclude_datasets_enabled", True):
                prev_ds = self.state.get_exclude_dataset_ids(actor_id=actor_id)
                if prev_ds:
                    run_input["excludeDatasets"] = prev_ds

            raw_items, cost_entry = self._run_actor_and_fetch(
                actor_id=actor_id,
                run_input=run_input,
                city=city,
                stage="stage1_google_maps",
            )

        # Tag each item with matched sector metadata based on searchString
        for item in raw_items:
            ss = (item.get("searchString") or "").strip().lower()
            meta = query_to_sector.get(ss)
            if not meta:
                for k, v in query_to_sector.items():
                    if k in ss or ss in k:
                        meta = v
                        break
            if meta:
                item["_sector_id"] = meta["sector_id"]
                item["_sector_name"] = meta["sector_name"]
                item["_gtm_priority_points"] = meta["gtm_priority_points"]
            else:
                item["_sector_id"] = self.config["sectors"][0]["id"]
                item["_sector_name"] = self.config["sectors"][0]["name"]
                item["_gtm_priority_points"] = self.config["sectors"][0]["gtm_priority_points"]

        if cache_path.exists() and not from_cache and not recover_run_id:
            try:
                old_items = json.loads(cache_path.read_text(encoding="utf-8"))
                seen_pids = {it.get("placeId") for it in raw_items if it.get("placeId")}
                for old in old_items:
                    pid = old.get("placeId")
                    if pid and pid not in seen_pids:
                        raw_items.append(old)
                        seen_pids.add(pid)
            except Exception:
                pass

        cache_path.write_text(json.dumps(raw_items, ensure_ascii=False, indent=2), encoding="utf-8")
        return raw_items, cost_entry

    def search_decision_makers_linkedin(
        self,
        city: str,
        companies: list[dict[str, Any]],
        *,
        from_cache: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Run Apify Google Search Scraper (LinkedIn X-Ray) for Top 35% companies."""
        city_dir = OUTPUT_ROOT / slugify_city(city)
        city_dir.mkdir(parents=True, exist_ok=True)
        cache_path = city_dir / "raw_dm_search.json"

        if from_cache and cache_path.exists():
            items = json.loads(cache_path.read_text(encoding="utf-8"))
            return items, {
                "city": city,
                "stage": "stage2_dm_search_cache",
                "actor_id": "cache",
                "usage_total_usd": 0.0,
                "items_count": len(items),
            }

        if not companies:
            return [], {
                "city": city,
                "stage": "stage2_dm_search_empty",
                "actor_id": "none",
                "usage_total_usd": 0.0,
                "items_count": 0,
            }

        actor_id = self.config["apify"]["search_actor"]
        role_clause = (
            '("Kurucu" OR "Ortak" OR "Genel Müdür" OR "Genel Müdür Yardımcısı" '
            'OR "IT Müdürü" OR "Satın Alma" OR "Teknik Müdür" OR "Yönetim Kurulu")'
        )

        queries: list[str] = []
        for comp in companies:
            clean_name = re.sub(
                r"\b(ltd\.?|şti\.?|a\.ş\.?|san\.?|tic\.?|inş\.?|müh\.?|taah\.?|limited|anonim|şirketi)\b",
                "",
                comp["ad"],
                flags=re.IGNORECASE,
            )
            clean_name = re.sub(r"[^a-zA-Z0-9çğıöşüÇĞİÖŞÜ\s&-]", " ", clean_name)
            clean_name = re.sub(r"\s+", " ", clean_name).strip()
            short_name = " ".join(clean_name.split()[:4]) if clean_name else comp["ad"]
            queries.append(f'site:linkedin.com/in {role_clause} "{short_name}"')

        run_input: dict[str, Any] = {
            "queries": "\n".join(queries),
            "maxPagesPerQuery": 1,
            "resultsPerPage": 8,
            "languageCode": "tr",
            "countryCode": "tr",
            "mobileResults": False,
        }

        if self.config["apify"].get("exclude_datasets_enabled", True):
            prev_ds = self.state.get_exclude_dataset_ids(actor_id=actor_id)
            if prev_ds:
                run_input["excludeDatasets"] = prev_ds

        raw_items, cost_entry = self._run_actor_and_fetch(
            actor_id=actor_id,
            run_input=run_input,
            city=city,
            stage="stage2_dm_linkedin_xray",
        )

        cache_path.write_text(json.dumps(raw_items, ensure_ascii=False, indent=2), encoding="utf-8")
        return raw_items, cost_entry
