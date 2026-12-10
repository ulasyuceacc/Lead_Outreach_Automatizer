"""Standardized CLI runner for B2B Lead Engine.

Usage:
    python -m lead_engine.run --city "Karabük"
    python -m lead_engine.run --city "Bartın" --city "Zonguldak"
    python -m lead_engine.run --region "bati_karadeniz"
    python -m lead_engine.run --city "Karabük" --from-cache
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .apify_collector import ApifyCollector, slugify_city
from .apollo_importer import process_apollo_csv
from .decision_maker import build_decision_maker_list, select_top_percent
from .enricher import enrich_companies_batch
from .exporter import export_companies, export_cost_report, export_decision_makers
from .scorer import score_company
from .setup_wizard import run_setup_wizard
from .state_manager import OUTPUT_ROOT, StateManager, normalize_domain, normalize_phone


CONFIG_PATH = Path(__file__).resolve().parent / "config.json"


def _deduplicate_raw_items(
    raw_items: list[dict[str, Any]],
    state: StateManager,
    skip_seen_global: bool = True,
) -> tuple[list[dict[str, Any]], int, int]:
    """Deduplicate within batch AND against global seen_contacts registry."""
    unique: list[dict[str, Any]] = []
    batch_places: set[str] = set()
    batch_domains: set[str] = set()
    batch_phones: set[str] = set()
    batch_titles: set[str] = set()

    skipped_batch = 0
    skipped_global = 0

    for item in raw_items:
        pid = (item.get("placeId") or "").strip()
        dom = normalize_domain(item.get("website"))
        ph = normalize_phone(item.get("phone") or item.get("phoneUnformatted"))
        title_key = (item.get("title") or "").strip().lower()

        # Global dedup (Skip Previously Found Contacts across cities/runs)
        if skip_seen_global and state.is_company_seen(place_id=pid, website=item.get("website"), phone=ph):
            skipped_global += 1
            continue

        # Within-batch dedup
        if (pid and pid in batch_places) or (dom and dom in batch_domains) or (ph and len(ph) >= 10 and ph in batch_phones) or (title_key and title_key in batch_titles):
            skipped_batch += 1
            continue

        if pid:
            batch_places.add(pid)
        if dom:
            batch_domains.add(dom)
        if ph and len(ph) >= 10:
            batch_phones.add(ph)
        if title_key:
            batch_titles.add(title_key)

        unique.append(item)

    return unique, skipped_batch, skipped_global


def run_for_city(
    city: str,
    config: dict[str, Any],
    state: StateManager,
    collector: ApifyCollector,
    *,
    from_cache: bool = False,
    skip_dm: bool = False,
    max_places: int | None = None,
    top_percent_override: float | None = None,
    min_score_override: float | None = None,
    recover_maps_run: str | None = None,
    include_city_seen: bool = False,
) -> dict[str, Any]:
    city_slug = slugify_city(city)
    city_dir = OUTPUT_ROOT / city_slug
    city_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n{'=' * 70}")
    print(f"[LEAD ENGINE] Şehir Başlatılıyor: {city}")
    print(f"{'=' * 70}")

    # --- STAGE 1: Apify Google Maps Discovery ---
    print(f"[1/4] Apify Google Maps taraması çalışıyor ({city})...")
    raw_items, cost_stage1 = collector.collect_google_maps_companies(
        city,
        from_cache=from_cache,
        max_places_per_query=max_places,
        recover_run_id=recover_maps_run,
    )
    print(
        f"      Ham kayıt: {len(raw_items)} | Maliyet: ${cost_stage1['usage_total_usd']:.4f}"
    )

    unique_raw, skipped_batch, skipped_global = _deduplicate_raw_items(
        raw_items, state, skip_seen_global=(not from_cache and not include_city_seen)
    )
    print(
        f"      Tekil şirket: {len(unique_raw)} "
        f"(Aynı tarama tekrarı atlandı: {skipped_batch}, Önceki kayıtlardan atlandı: {skipped_global})"
    )

    # --- STAGE 2: Local Website + DNS/MX Enrichment (Zero Apify cost) ---
    print(f"[2/4] Yerel Web + DNS/MX zenginleştirme çalışıyor ({len(unique_raw)} şirket, $0.00 maliyet)...")
    enr_map = enrich_companies_batch(unique_raw, config, max_workers=12)

    scored: list[dict[str, Any]] = []
    for idx, raw in enumerate(unique_raw):
        sc = score_company(raw, enr_map.get(idx, {}), city, config)
        scored.append(sc)
        if not from_cache:
            state.mark_company_seen(
                place_id=sc["place_id"],
                website=sc["web"],
                phone=sc["telefon"],
            )

    comp_files = export_companies(scored, city_dir, city_slug)
    eligible = [c for c in scored if not c["disqualified"] and c["puan"] > 0]
    disq_count = len(scored) - len(eligible)
    print(f"      Puanlanan geçerli şirket: {len(eligible)} | Elenen: {disq_count}")
    print(f"      Kaydedildi: {comp_files['xlsx']}")

    # --- STAGE 3: Top % + Min Score Decision-Maker & Emailable Contact Extraction ---
    top_ratio = (
        float(top_percent_override)
        if top_percent_override is not None
        else float(config.get("top_percent_for_dm", 0.35))
    )
    min_score = (
        float(min_score_override)
        if min_score_override is not None
        else float(config.get("min_score_for_dm", 55))
    )
    top_companies = select_top_percent(scored, top_ratio=top_ratio, min_score=min_score)
    dm_rows: list[dict[str, Any]] = []
    dm_files: dict[str, Path] = {}
    skipped_dup_emails = 0
    cost_stage2: dict[str, Any] = {"usage_total_usd": 0.0, "items_count": 0}

    if not skip_dm and top_companies:
        print(
            f"[3/4] En yüksek puanlı %{int(top_ratio * 100)} & min {min_score:g} puan "
            f"({len(top_companies)} şirket) için karar verici & e-posta taraması çalışıyor..."
        )
        raw_dm_search, cost_stage2 = collector.search_decision_makers_linkedin(
            city, top_companies, from_cache=from_cache
        )
        dm_rows, skipped_dup_emails = build_decision_maker_list(
            top_companies, raw_dm_search, state, skip_seen_global=not from_cache
        )
        dm_files = export_decision_makers(dm_rows, city_dir, city_slug)
        print(
            f"      Karar verici satırı: {len(dm_rows)} (Tekrar e-posta atlandı: {skipped_dup_emails}) | "
            f"Maliyet: ${cost_stage2['usage_total_usd']:.4f}"
        )
        print(f"      Kaydedildi: {dm_files['xlsx']}")
    else:
        print("[3/4] Karar verici taraması atlandı.")

    if not from_cache:
        state.flush_seen()

    # --- STAGE 4: Cost & Summary Report ---
    total_city_usd = round(
        float(cost_stage1.get("usage_total_usd", 0.0)) + float(cost_stage2.get("usage_total_usd", 0.0)),
        6,
    )
    cost_per_eligible = round(total_city_usd / len(eligible), 6) if eligible else 0.0
    cost_per_dm = round(total_city_usd / len(dm_rows), 6) if dm_rows else 0.0

    report = {
        "city": city,
        "exclude_datasets_enabled": bool(config["apify"].get("exclude_datasets_enabled", True)),
        "counts": {
            "raw_maps_items": len(raw_items),
            "unique_companies": len(unique_raw),
            "skipped_duplicate_in_batch": skipped_batch,
            "skipped_previously_seen_global": skipped_global,
            "eligible_companies": len(eligible),
            "disqualified_companies": disq_count,
            "top_percent_threshold": top_ratio,
            "min_score_threshold": min_score,
            "top_selected_companies": len(top_companies),
            "decision_maker_rows": len(dm_rows),
            "skipped_duplicate_emails": skipped_dup_emails,
        },
        "costs_usd": {
            "stage1_google_maps_usd": round(float(cost_stage1.get("usage_total_usd", 0.0)), 6),
            "stage2_local_web_dns_usd": 0.0,
            "stage3_dm_linkedin_xray_usd": round(float(cost_stage2.get("usage_total_usd", 0.0)), 6),
            "total_city_usd": total_city_usd,
            "cost_per_eligible_company_usd": cost_per_eligible,
            "cost_per_decision_maker_usd": cost_per_dm,
            "cumulative_all_runs_usd": state.get_total_usd_all_time(),
        },
        "files": {
            "companies_xlsx": str(comp_files["xlsx"]),
            "companies_csv": str(comp_files["csv"]),
            "decision_makers_xlsx": str(dm_files.get("xlsx", "")),
            "decision_makers_csv": str(dm_files.get("csv", "")),
        },
    }
    report_path = export_cost_report(report, city_dir, city_slug)

    print(f"[4/4] MALİYET ÖZETİ ({city}):")
    print(f"      - Aşama 1 (Apify Google Maps)      : ${report['costs_usd']['stage1_google_maps_usd']:.4f}")
    print(f"      - Aşama 2 (Yerel Web + DNS/MX)     : $0.0000")
    print(f"      - Aşama 3 (Apify Top %35 X-Ray)    : ${report['costs_usd']['stage3_dm_linkedin_xray_usd']:.4f}")
    print(f"      - TOPLAM ŞEHİR MALİYETİ            : ${total_city_usd:.4f}")
    print(f"      - Geçerli Şirket Başına Maliyet    : ${cost_per_eligible:.4f}")
    print(f"      - Maliyet Raporu                   : {report_path}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Standart B2B Lead Keşif & Puanlama Motoru")
    parser.add_argument("--city", action="append", help="Hedef şehir (birden fazla verilebilir)")
    parser.add_argument("--region", choices=["bati_karadeniz", "ankara_cevresi", "marmara"], help="Ön tanımlı bölge")
    parser.add_argument("--from-cache", action="store_true", help="Apify'a gitmeden önbellekten yeniden puanla ($0)")
    parser.add_argument("--skip-dm", action="store_true", help="Sadece şirket puanlama yap, karar verici arama")
    parser.add_argument("--max-places", type=int, default=None, help="Sorgu başına maksimum Google Maps kaydı")
    parser.add_argument("--top-percent", type=float, default=None, help="Karar verici için üst yüzde eşiği (ör. 0.35 veya 0.25)")
    parser.add_argument("--min-score", type=float, default=None, help="Karar verici için minimum puan eşiği (ör. 55 veya 65)")
    parser.add_argument("--recover-maps-run", type=str, default=None, help="Önceki Apify Maps run ID'sini çek")
    parser.add_argument("--expand", action="store_true", help="Mevcut şehir cache'i ile birleştirerek genişlet")
    parser.add_argument("--from-apollo-csv", type=str, default=None, help="Apollo/LeadMash CSV dosyasını $0 maliyetle zenginleştir ve 100 puanla")
    parser.add_argument("--batch-name", type=str, default=None, help="Apollo CSV çıktı klasör adı (ör. marmara_ankara)")
    parser.add_argument("--setup", action="store_true", help="İlk kurulum sihirbazını çalıştır (config.json ve .env)")
    args = parser.parse_args()

    if args.setup or not CONFIG_PATH.exists():
        run_setup_wizard(interactive=True)
        if args.setup and not (args.city or args.region or args.from_apollo_csv):
            return 0

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    state = StateManager()

    if args.from_apollo_csv:
        process_apollo_csv(
            Path(args.from_apollo_csv),
            config,
            state,
            batch_name=args.batch_name,
            top_percent=args.top_percent or float(config.get("top_percent_for_dm", 0.35)),
        )
        return 0

    cities: list[str] = []
    if args.region:
        cities.extend(config["regions"][args.region])
    if args.city:
        cities.extend(args.city)
    if not cities:
        print("Hata: En az bir --city, --region veya --from-apollo-csv belirtmelisiniz.", file=sys.stderr)
        return 1

    collector = ApifyCollector(config, state)

    all_reports = []
    for city in cities:
        rep = run_for_city(
            city,
            config,
            state,
            collector,
            from_cache=args.from_cache,
            skip_dm=args.skip_dm,
            max_places=args.max_places,
            recover_maps_run=args.recover_maps_run,
            include_city_seen=args.expand,
            top_percent_override=args.top_percent,
            min_score_override=args.min_score,
        )
        all_reports.append(rep)

    print("\n[TAMAMLANDI] Tüm şehirler işlendi.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
