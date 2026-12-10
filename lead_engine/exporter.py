"""Standardized Excel (.xlsx), CSV (UTF-8-SIG), and Cost Report Exporter."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


HEADER_FILL = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
TIER_A_FILL = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")
TIER_B_FILL = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")
DISQ_FILL = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")


def _style_and_save_workbook(wb: Workbook, path: Path) -> Path:
    for ws in wb.worksheets:
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for col_idx in range(1, ws.max_column + 1):
            max_len = 0
            col_letter = get_column_letter(col_idx)
            for row_idx in range(1, ws.max_row + 1):
                val = ws.cell(row=row_idx, column=col_idx).value
                if val is not None:
                    max_len = max(max_len, len(str(val)))
            ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 55)
    try:
        wb.save(path)
        return path
    except PermissionError:
        alt = path.with_name(f"{path.stem}_guncel{path.suffix}")
        wb.save(alt)
        print(f"      [UYARI] {path.name} Excel'de açık olduğu için {alt.name} olarak kaydedildi.")
        return alt


def export_companies(
    companies: list[dict[str, Any]],
    city_dir: Path,
    city_slug: str,
) -> dict[str, Path]:
    city_dir.mkdir(parents=True, exist_ok=True)
    csv_path = city_dir / f"{city_slug}_sirketler.csv"
    xlsx_path = city_dir / f"{city_slug}_sirketler.xlsx"

    columns = [
        ("ad", "Ad"),
        ("sektor", "Sektör"),
        ("sehir", "Şehir"),
        ("puan", "Puan"),
        ("segment", "Segment"),
        ("onemli_notlar", "Önemli Notlar"),
        ("puan_aciklamasi", "Puan / Elenme Açıklaması"),
        ("telefon", "Telefon"),
        ("epostalar", "E-postalar"),
        ("web", "Web Sitesi"),
        ("bulut_mail", "Bulut Mail (MX)"),
        ("google_puan", "Google Puan"),
        ("google_yorum", "Google Yorum"),
        ("adres", "Adres"),
        ("maps_url", "Google Maps Linki"),
    ]

    # Sort: non-disqualified highest score first, disqualified at bottom
    ordered = sorted(companies, key=lambda c: (not c.get("disqualified", False), c.get("puan", 0)), reverse=True)

    # CSV (UTF-8-SIG for Turkish Excel compatibility)
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([label for _, label in columns])
        for c in ordered:
            writer.writerow([c.get(key, "") for key, _ in columns])

    # Excel
    wb = Workbook()
    ws = wb.active
    ws.title = "Şirketler (Puanlı)"
    ws.append([label for _, label in columns])
    for col_idx in range(1, len(columns) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for row_idx, c in enumerate(ordered, start=2):
        ws.append([c.get(key, "") for key, _ in columns])
        if c.get("disqualified"):
            fill = DISQ_FILL
        elif c.get("puan", 0) >= 80:
            fill = TIER_A_FILL
        elif c.get("puan", 0) >= 60:
            fill = TIER_B_FILL
        else:
            fill = None
        if fill:
            for col_idx in range(1, len(columns) + 1):
                ws.cell(row=row_idx, column=col_idx).fill = fill

    # Second sheet: Score breakdown
    ws2 = wb.create_sheet("Puan Kırılımı")
    b_headers = [
        "Ad", "Sektör", "Toplam Puan", "ICP (22)", "OSB/Sanayi (18)",
        "Teknoloji/Esneklik (18)", "Ulaşılabilirlik (18)", "Karar Verici/Büyüme (16)",
        "Sektör GTM (8)", "Ceza", "Durum",
    ]
    ws2.append(b_headers)
    for col_idx in range(1, len(b_headers) + 1):
        cell = ws2.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT

    for c in ordered:
        pk = c.get("puan_kirilimi") or {}
        ws2.append([
            c.get("ad", ""),
            c.get("sektor", ""),
            c.get("puan", 0),
            pk.get("icp_22", 0),
            pk.get("osb_sanayi_18", 0),
            pk.get("teknoloji_esneklik_18", 0),
            pk.get("ulasilabilirlik_18", 0),
            pk.get("karar_verici_buyume_16", 0),
            pk.get("sektor_gtm_8", 0),
            pk.get("ceza", 0),
            c.get("disqualify_reason") or c.get("segment", ""),
        ])

    _style_and_save_workbook(wb, xlsx_path)
    return {"csv": csv_path, "xlsx": xlsx_path}


def export_decision_makers(
    dm_rows: list[dict[str, Any]],
    city_dir: Path,
    city_slug: str,
) -> dict[str, Path]:
    city_dir.mkdir(parents=True, exist_ok=True)
    csv_path = city_dir / f"{city_slug}_karar_vericiler_top35.csv"
    xlsx_path = city_dir / f"{city_slug}_karar_vericiler_top35.xlsx"

    columns = [
        ("sirket_adi", "Şirket Adı"),
        ("sektor", "Sektör"),
        ("sehir", "Şehir"),
        ("sirket_puani", "Şirket Puanı"),
        ("karar_verici_adi", "Karar Verici Adı"),
        ("rol", "Rol / Unvan"),
        ("eposta", "E-posta"),
        ("eposta_durumu", "E-posta Durumu"),
        ("telefon", "Telefon"),
        ("linkedin", "LinkedIn"),
        ("web", "Web Sitesi"),
        ("bulut_mail", "Bulut Mail"),
        ("onemli_notlar", "Önemli Notlar"),
    ]

    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([label for _, label in columns])
        for r in dm_rows:
            writer.writerow([r.get(key, "") for key, _ in columns])

    wb = Workbook()
    ws = wb.active
    ws.title = "Karar Vericiler (Top %35)"
    ws.append([label for _, label in columns])
    for col_idx in range(1, len(columns) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for row_idx, r in enumerate(dm_rows, start=2):
        ws.append([r.get(key, "") for key, _ in columns])
        if "Doğrudan" in str(r.get("eposta_durumu", "")):
            for col_idx in range(1, len(columns) + 1):
                ws.cell(row=row_idx, column=col_idx).fill = TIER_A_FILL

    _style_and_save_workbook(wb, xlsx_path)
    return {"csv": csv_path, "xlsx": xlsx_path}


def export_cost_report(report: dict[str, Any], city_dir: Path, city_slug: str) -> Path:
    path = city_dir / f"{city_slug}_maliyet_raporu.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
