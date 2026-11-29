"""
Multi-format exporters for Ozon SDK Pro (`ozon_parser.export`):
Styled Excel (`.xlsx`), UTF-8 BOM CSV, JSON, JSONL, Reviews Excel, Rank Excel, and Pandas DataFrame.
"""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, Union

from ozon_parser.models import OzonProduct, OzonReviewSummary

if TYPE_CHECKING:
    from ozon_parser.rank import RankResult

_EXCEL_ILLEGAL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]")
_EXCEL_MAX_CELL_CHARS = 32767
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _strip_illegal_xml(value: str) -> str:
    """Remove XML 1.0 control chars forbidden by OpenPyXL/Excel and enforce 32,767-char cap."""
    cleaned = _EXCEL_ILLEGAL_CHARS_RE.sub("", value)
    if len(cleaned) > _EXCEL_MAX_CELL_CHARS:
        cleaned = cleaned[: _EXCEL_MAX_CELL_CHARS - 3] + "..."
    return cleaned


def _excel_safe(value: Any) -> Any:
    """Sanitize Excel/CSV cell values (strip illegal XML chars & neutralize formula injection)."""
    if not isinstance(value, str):
        return value
    cleaned = _strip_illegal_xml(value)
    stripped = cleaned.lstrip()
    if cleaned.startswith(_FORMULA_PREFIXES) or stripped.startswith(("=", "+", "-", "@")):
        return "'" + cleaned
    return cleaned


def _safe_url(url: Any) -> str:
    """Clean control characters from hyperlink URLs and verify http(s) scheme."""
    if not isinstance(url, str):
        return ""
    cleaned = _EXCEL_ILLEGAL_CHARS_RE.sub("", url).strip()
    if cleaned.startswith(("http://", "https://")):
        return cleaned
    return ""


def to_json(products: List[OzonProduct], filepath: Union[str, Path], indent: int = 2) -> Path:
    """Export Ozon products to formatted UTF-8 JSON file."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([p.to_dict() for p in products], ensure_ascii=False, indent=indent), encoding="utf-8")
    return path


def to_jsonl(products: List[OzonProduct], filepath: Union[str, Path]) -> Path:
    """Export Ozon products to newline-delimited JSON Lines (`.jsonl`)."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for p in products:
            f.write(p.to_json() + "\n")
    return path


def to_csv(products: List[OzonProduct], filepath: Union[str, Path], delimiter: str = ";") -> Path:
    """Export Ozon products to UTF-8 BOM CSV for clean Excel import."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)

    fieldnames = [
        "sku",
        "name",
        "brand",
        "price",
        "card_price",
        "card_discount_pct",
        "original_price",
        "discount_pct",
        "old_price",
        "price_drop",
        "rating",
        "reviews_count",
        "in_stock",
        "category",
        "seller_id",
        "seller_name",
        "company_name",
        "company_inn",
        "seller_orders_count",
        "seller_working_time",
        "url",
        "image_url",
        "image_links",
        "description",
        "specs",
        "collected_at",
    ]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, delimiter=delimiter)
        writer.writeheader()
        for p in products:
            seller_orders = p.seller_info.orders_count if p.seller_info else ""
            seller_time = p.seller_info.working_time if p.seller_info else ""
            writer.writerow(
                {
                    "sku": p.id,
                    "name": _excel_safe(p.name),
                    "brand": _excel_safe(p.brand),
                    "price": p.price,
                    "card_price": p.card_price if p.card_price is not None else "",
                    "card_discount_pct": p.card_discount_pct if p.card_discount_pct is not None else "",
                    "original_price": p.original_price,
                    "discount_pct": p.discount,
                    "old_price": p.old_price if p.old_price is not None else "",
                    "price_drop": p.price_drop if p.price_drop is not None else "",
                    "rating": p.rating,
                    "reviews_count": p.reviews_count,
                    "in_stock": "Да" if p.in_stock else "Нет",
                    "category": _excel_safe(p.category),
                    "seller_id": p.seller_id,
                    "seller_name": _excel_safe(p.seller_name),
                    "company_name": _excel_safe(p.company_name),
                    "company_inn": _excel_safe(p.company_inn),
                    "seller_orders_count": _excel_safe(seller_orders),
                    "seller_working_time": _excel_safe(seller_time),
                    "url": _safe_url(p.url) or _excel_safe(p.url),
                    "image_url": _safe_url(p.image_url) or _excel_safe(p.image_url),
                    "image_links": _excel_safe(";".join(p.image_links)),
                    "description": _excel_safe(p.description),
                    "specs": _excel_safe("; ".join(f"{k}: {v}" for k, v in p.specs.items())),
                    "collected_at": _excel_safe(p.collected_at),
                }
            )
    return path


def to_excel(
    products: List[OzonProduct],
    filepath: Union[str, Path],
    sheet_name: str = "Ozon Catalog",
) -> Path:
    """Export Ozon products to styled `.xlsx` with Ozon Blue headers, clickable links, Ozon Card & seller INN."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)

    try:
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:  # pragma: no cover
        return to_csv(products, path.with_suffix(".csv"))

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = _strip_illegal_xml(sheet_name)[:31] or "Ozon Catalog"

    headers = [
        "Артикул (SKU)",
        "Название",
        "Бренд",
        "Цена (₽)",
        "Ozon Карта (₽)",
        "До скидки (₽)",
        "Скидка (%)",
        "Снижение цены (₽)",
        "Рейтинг",
        "Отзывы",
        "Продавец",
        "Компания",
        "ИНН",
        "ID продавца",
        "Ссылка Ozon",
        "Фото",
        "Характеристики",
        "Скидка Ozon Карты (%)",
        "Старая цена (₽)",
        "Наличие",
        "Категория",
        "Заказы продавца",
        "Стаж на Ozon",
        "Описание",
        "Все фото",
        "Дата сбора",
    ]
    header_fill = PatternFill(start_color="005BFF", end_color="005BFF", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    drop_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    link_font = Font(color="2563EB", underline="single")
    wrap_align = Alignment(vertical="top", wrap_text=True)

    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"

    for row_idx, p in enumerate(products, start=2):
        drop_val = p.price_drop if p.price_drop is not None else 0
        specs_str = "\n".join(f"{k}: {v}" for k, v in p.specs.items())
        clean_links = [_safe_url(u) or _strip_illegal_xml(str(u)) for u in p.image_links if u]
        safe_url = _safe_url(p.url)
        safe_img = _safe_url(p.image_url) or (clean_links[0] if clean_links and clean_links[0].startswith(("http://", "https://")) else "")
        seller_orders = p.seller_info.orders_count if p.seller_info else ""
        seller_time = p.seller_info.working_time if p.seller_info else ""

        ws.append(
            [
                p.id,
                _excel_safe(p.name),
                _excel_safe(p.brand),
                p.price,
                p.card_price if p.card_price is not None else "",
                p.original_price,
                p.discount,
                drop_val if drop_val > 0 else "",
                p.rating,
                p.reviews_count,
                _excel_safe(p.seller_name),
                _excel_safe(p.company_name),
                _excel_safe(p.company_inn),
                p.seller_id or "",
                safe_url or _excel_safe(p.url),
                safe_img or _excel_safe(p.image_url),
                _excel_safe(specs_str),
                p.card_discount_pct if p.card_discount_pct is not None else "",
                p.old_price if p.old_price is not None else "",
                "Да" if p.in_stock else "Нет",
                _excel_safe(p.category),
                _excel_safe(seller_orders),
                _excel_safe(seller_time),
                _excel_safe(p.description),
                _excel_safe("\n".join(clean_links)),
                _excel_safe(p.collected_at),
            ]
        )
        if safe_url:
            c = ws.cell(row=row_idx, column=15)
            c.hyperlink = safe_url
            c.font = link_font
        if safe_img:
            c = ws.cell(row=row_idx, column=16)
            c.hyperlink = safe_img
            c.font = link_font
        if drop_val > 0:
            ws.cell(row=row_idx, column=4).fill = drop_fill
            ws.cell(row=row_idx, column=8).fill = drop_fill
        for wrap_col in (17, 24, 25):
            ws.cell(row=row_idx, column=wrap_col).alignment = wrap_align

    widths = {
        1: 15, 2: 42, 3: 16, 4: 13, 5: 15, 6: 13, 7: 11, 8: 16,
        9: 10, 10: 10, 11: 24, 12: 26, 13: 15, 14: 13, 15: 38, 16: 38, 17: 38,
        18: 18, 19: 15, 20: 10, 21: 28, 22: 16, 23: 16, 24: 48, 25: 38, 26: 24,
    }
    for col_idx, w in widths.items():
        ws.column_dimensions[get_column_letter(col_idx)].width = w

    if products:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(products) + 1}"

    wb.save(path)
    return path


def reviews_to_excel(summary: OzonReviewSummary, filepath: Union[str, Path]) -> Path:
    """Export Ozon review summary (AI pros/cons + all review fields) to `.xlsx`."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Ozon Reviews"

    headers = [
        "SKU",
        "Оценка",
        "Автор",
        "Вариант",
        "Плюсы",
        "Минусы",
        "Комментарий",
        "Дата",
        "Полезно",
        "Фото",
        "Ответ продавца",
        "Неполезно",
        "Ссылки на фото",
        "ID отзыва",
    ]
    header_fill = PatternFill(start_color="005BFF", end_color="005BFF", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(row=1, column=col_idx)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"

    for r in summary.reviews:
        clean_photos = [_safe_url(u) or _strip_illegal_xml(str(u)) for u in r.photos if u]
        reply_cell = r.reply_text if r.reply_text else ("Да" if r.has_reply else "")
        ws.append(
            [
                r.sku or summary.sku,
                r.rating,
                _excel_safe(r.author),
                _excel_safe(r.variant_text),
                _excel_safe(r.pros),
                _excel_safe(r.cons),
                _excel_safe(r.comment),
                _excel_safe(r.created_at),
                r.useful_count,
                len(r.photos),
                _excel_safe(reply_cell),
                r.unuseful_count,
                _excel_safe("\n".join(clean_photos)),
                _excel_safe(r.id),
            ]
        )

    ws2 = wb.create_sheet("AI Summary")
    aspects_str = ", ".join(summary.aspects_tags) if summary.aspects_tags else "—"
    rdist = summary.rating_distribution or {}
    rdist_str = ", ".join(f"{k}★: {rdist.get(k, 0)}" for k in (5, 4, 3, 2, 1))
    ws2.append(["Параметр", "Значение"])
    ws2.append(["SKU", summary.sku])
    ws2.append(["Товар", _excel_safe(summary.product_name)])
    ws2.append(["Средний рейтинг", summary.avg_rating])
    ws2.append(["Проанализировано / Всего", f"{summary.total_analyzed} / {summary.total_available}"])
    ws2.append(["Фото в отзывах", summary.photos_count])
    ws2.append(["Ответов продавца", summary.replies_count])
    ws2.append(["Аспекты (теги)", _excel_safe(aspects_str)])
    ws2.append(["Распределение оценок", _excel_safe(rdist_str)])
    ws2.append(["Режим AI", _excel_safe(summary.summary_mode)])
    ws2.append([])
    ws2.append(["Главные плюсы", "Главные минусы"])
    max_rows = max(len(summary.top_pros), len(summary.top_cons))
    for i in range(max_rows):
        ws2.append(
            [
                _excel_safe(summary.top_pros[i]) if i < len(summary.top_pros) else "",
                _excel_safe(summary.top_cons[i]) if i < len(summary.top_cons) else "",
            ]
        )

    wide_cols = {5: 26, 6: 26, 7: 36, 11: 30, 13: 34}
    for col_idx in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = wide_cols.get(col_idx, 14)
    if summary.reviews:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(summary.reviews) + 1}"
    ws2.column_dimensions["A"].width = 45
    ws2.column_dimensions["B"].width = 45

    wb.save(path)
    return path


def rank_results_to_excel(results: List["RankResult"], filepath: Union[str, Path]) -> Path:
    """Export Ozon search rank checks to styled `.xlsx`."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Ozon Rank Tracker"

    headers = [
        "SKU",
        "Запрос",
        "Позиция",
        "Страница",
        "Место на стр.",
        "Прошлая поз.",
        "Динамика",
        "Название",
        "Цена (₽)",
        "Ozon Карта (₽)",
        "Дата",
    ]
    header_fill = PatternFill(start_color="005BFF", end_color="005BFF", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(row=1, column=col_idx)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"

    for r in results:
        ws.append(
            [
                r.sku,
                _excel_safe(r.query),
                r.position if r.position is not None else "Не найден",
                r.page if r.page is not None else "",
                r.page_position if r.page_position is not None else "",
                r.previous_position if r.previous_position is not None else "",
                r.rank_delta if r.rank_delta is not None else "",
                _excel_safe(r.title),
                r.price,
                r.card_price if r.card_price is not None else "",
                _excel_safe(r.checked_at),
            ]
        )

    for col_idx in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = 32 if col_idx in (2, 8) else 14
    if results:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(results) + 1}"

    wb.save(path)
    return path


def to_dataframe(products: List[OzonProduct]) -> Any:
    """Convert `OzonProduct` list into a `pandas.DataFrame` (`uv add "ozon-sdk-pro[dataframe]"`)."""
    try:
        import pandas as pd
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError('pandas is required for to_dataframe(). Run: uv add "ozon-sdk-pro[dataframe]"') from exc
    return pd.DataFrame([p.to_dict() for p in products])
