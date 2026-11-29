"""
Ozon Composer JSON & HTML `data-state` widget parsers (`ozon_parser.widgets`).

Handles:
- `webStickyProducts-*`, `webPrice-*`, `webCharacteristics-*`, `webDetailDescription-*`, `webGallery-*`, `webBrand-*`
- Seller info modal `textBlock-*` & `cellList-*` (company, INN, orders, working time, rating, reviews)
- Search / category / seller catalog grids (`searchResultsV2-*`, `tileGrid*`)
- Product buyer reviews (`webListReviews-*`, `webReviewProductScore-*`, `webAspects-*`, HTML `data-state`)
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from ozon_parser.endpoints import (
    OZON_BASE_URL,
    clean_company_name,
    extract_inn,
    extract_seller_id,
    extract_sku,
    parse_price_number,
)
from ozon_parser.models import OzonProduct, OzonReviewItem, SellerInfo

_UNWANTED_SELLER_PHRASES = (
    "о магазине",
    "оригинальные товары",
    "premium магазин",
    "понятно",
    "заказов",
    "работает с ozon",
    "средняя оценка",
    "количество отзывов",
    "это крупный магазин",
)
_LEGAL_FORMS = ("ООО", "ИП", "АО", "ЗАО", "ПАО", "Ltd", "LLC", "Inc", "Co")
_WORK_SCHEDULE_KEYWORDS = ("график", "работает", "согласно", "ozon", "время")


def _safe_int(raw: Any, default: int = 0) -> int:
    """Safely extract integer from formatted strings (`'1 250'`, `'120 отз.'`), floats, or None."""
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw)
    cleaned = str(raw).replace("\u2009", "").replace("\xa0", "").replace(" ", "").strip()
    if not cleaned:
        return default
    m = re.search(r"-?\d+(?:[.,]\d+)?", cleaned)
    if not m:
        return default
    try:
        return int(float(m.group(0).replace(",", ".")))
    except (TypeError, ValueError):
        return default


def _safe_float(raw: Any, default: float = 0.0) -> float:
    """Safely extract float from formatted strings (`'4,9 '`), numbers, or None."""
    if raw is None or isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float)):
        return float(raw)
    cleaned = str(raw).replace("\u2009", "").replace("\xa0", "").replace(" ", "").replace(",", ".").strip()
    if not cleaned:
        return default
    m = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    if not m:
        return default
    try:
        return float(m.group(0))
    except (TypeError, ValueError):
        return default


def _coerce_text(raw: Any) -> str:
    """Extract clean readable text from string, dict atom, or list of blocks."""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, list):
        parts = [_coerce_text(x) for x in raw]
        return "\n".join(p for p in parts if p)
    if isinstance(raw, dict):
        for key in ("text", "content", "richAnnotation", "description", "title"):
            if key in raw and raw[key]:
                return _coerce_text(raw[key])
    return str(raw).strip()


def _decode_json_value(raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            loaded = json.loads(raw)
            return loaded if isinstance(loaded, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def extract_widget_states(payload: Any) -> Dict[str, Dict[str, Any]]:
    """
    Extract and decode Ozon `widgetStates` dictionary from composer JSON OR HTML `data-state` tags.
    """
    decoded: Dict[str, Dict[str, Any]] = {}
    if isinstance(payload, dict):
        raw_states = payload.get("widgetStates") or payload
        if isinstance(raw_states, dict):
            for key, val in raw_states.items():
                parsed = _decode_json_value(val)
                if parsed is not None:
                    decoded[str(key)] = parsed
        return decoded

    if isinstance(payload, str):
        stripped = payload.strip()
        if stripped.startswith("{"):
            parsed_root = _decode_json_value(stripped)
            if parsed_root is not None:
                return extract_widget_states(parsed_root)

        # HTML `<div id="state-webListReviews-..." data-state="...">` fallback
        pattern = re.compile(r'id=["\']state-([^"\']+)["\'][^>]*data-state=["\']([^"\']+)["\']', re.DOTALL)
        for match in pattern.finditer(payload):
            w_key = match.group(1)
            raw_json = html.unescape(match.group(2))
            parsed = _decode_json_value(raw_json)
            if parsed is not None:
                decoded[w_key] = parsed
    return decoded


def _find_widget(states: Dict[str, Dict[str, Any]], prefix: str) -> Optional[Dict[str, Any]]:
    for key, val in states.items():
        if key.startswith(prefix):
            return val
    return None


def _extract_seller_from_text_block(block: Dict[str, Any]) -> Tuple[str, str]:
    body = block.get("body")
    if not isinstance(body, list):
        return "", ""
    texts: List[str] = []
    for item in body:
        if isinstance(item, dict) and item.get("type") == "textAtom":
            txt = ((item.get("textAtom") or {}).get("text") or "").strip()
            if txt:
                texts.append(txt)
    if not texts:
        return "", ""

    company = clean_company_name(texts[0])
    inn = ""
    for t in texts:
        found = extract_inn(t)
        if found:
            inn = found
            break
    return company, inn


def _score_seller_text_block(company: str, inn: str, block: Dict[str, Any]) -> int:
    score = 0
    if company:
        score += 10
    if inn:
        score += 15
    lowered = company.lower()
    for phrase in _UNWANTED_SELLER_PHRASES:
        if phrase in lowered:
            score -= 20
    if company:
        if any(form in company for form in _LEGAL_FORMS):
            score += 5
        if any(q in company for q in ('"', "«", "»")):
            score += 3
        if 5 <= len(company.strip()) <= 100:
            score += 2
    body = block.get("body")
    if isinstance(body, list):
        atoms = [i for i in body if isinstance(i, dict) and i.get("type") == "textAtom"]
        if len(atoms) == 2:
            t1 = ((atoms[0].get("textAtom") or {}).get("text") or "").lower()
            t2 = ((atoms[1].get("textAtom") or {}).get("text") or "").lower()
            if any(k in t2 for k in _WORK_SCHEDULE_KEYWORDS):
                score += 8
            if t1 and not any(p in t1 for p in _UNWANTED_SELLER_PHRASES):
                score += 5
    return score


def parse_seller_modal(payload: Any, seller_id: int) -> SellerInfo:
    """Parse Ozon `/modal/shop-in-shop-info?seller_id=...` payload into `SellerInfo`."""
    states = extract_widget_states(payload)
    best_company, best_inn, best_score = "", "", -999
    fallback_candidates: List[Tuple[int, str, str]] = []

    for key, block in states.items():
        if not key.startswith("textBlock-"):
            continue
        company, inn = _extract_seller_from_text_block(block)
        if not (company or inn):
            continue
        score = _score_seller_text_block(company, inn, block)
        if score > best_score:
            best_company, best_inn, best_score = company, inn, score
        pos_m = re.search(r"textBlock-(\d+)", key)
        if pos_m and company:
            fallback_candidates.append((int(pos_m.group(1)), company, inn))

    if best_score <= 0 and fallback_candidates:
        fallback_candidates.sort(key=lambda x: x[0])
        for _, comp, inn in fallback_candidates:
            if not any(p in comp.lower() for p in ("о магазине", "оригинальные товары", "premium")):
                best_company, best_inn = comp, inn
                break

    orders_count = ""
    working_time = ""
    average_rating = ""
    reviews_count = ""

    for key, cell_block in states.items():
        if not key.startswith("cellList-"):
            continue
        cells = cell_block.get("cells")
        if not isinstance(cells, list):
            continue
        for cell in cells:
            ds_cell = cell.get("dsCell") if isinstance(cell, dict) else None
            if not isinstance(ds_cell, dict):
                continue
            title = (
                ((ds_cell.get("centerBlock") or {}).get("title") or {}).get("text") or ""
            ).lower()
            value = str(((ds_cell.get("rightBlock") or {}).get("badge") or {}).get("text") or "").strip()
            if "заказов" in title:
                orders_count = value
            elif "работает с ozon" in title:
                working_time = value
            elif "средняя оценка" in title:
                average_rating = value
            elif "количество отзывов" in title:
                reviews_count = value
        if any((orders_count, working_time, average_rating, reviews_count)):
            break

    return SellerInfo(
        seller_id=seller_id,
        name=best_company,
        company_name=best_company,
        inn=best_inn,
        orders_count=orders_count,
        working_time=working_time,
        average_rating=average_rating,
        reviews_count=reviews_count,
    )


def parse_product_composer(payload: Any, sku: int = 0) -> OzonProduct:
    """Parse Ozon `/product/...` Composer v2 JSON payload into `OzonProduct`."""
    states = extract_widget_states(payload)
    sticky = _find_widget(states, "webStickyProducts-") or {}
    price_widget = _find_widget(states, "webPrice-") or {}
    heading = _find_widget(states, "webProductHeading-") or {}
    chars = _find_widget(states, "webCharacteristics-") or {}
    desc_w = _find_widget(states, "webDetailDescription-") or {}
    gallery = _find_widget(states, "webGallery-") or {}
    score_w = _find_widget(states, "webReviewProductScore-") or {}
    brand_w = _find_widget(states, "webBrand-") or {}
    breadcrumbs_w = _find_widget(states, "webBreadCrumbs-") or {}

    resolved_sku = sku or _safe_int(sticky.get("id") or sticky.get("sku"), 0)
    name = str(sticky.get("name") or heading.get("title") or "").strip()
    cover = str(sticky.get("coverImageUrl") or gallery.get("coverImage") or "").strip()

    images: List[str] = []
    if cover:
        images.append(cover)
    for img_entry in (gallery.get("images") or []):
        if isinstance(img_entry, dict):
            src = img_entry.get("src") or img_entry.get("url") or img_entry.get("link") or ""
        else:
            src = img_entry
        if isinstance(src, str) and src.startswith("http") and src not in images:
            images.append(src)

    seller = sticky.get("seller") if isinstance(sticky.get("seller"), dict) else {}
    seller_name = clean_company_name(seller.get("name") or "")
    seller_inn = extract_inn(seller.get("inn") or "")
    seller_link = str(seller.get("link") or "").strip()
    seller_id = extract_seller_id(seller_link) or _safe_int(seller.get("id"), 0)

    if not seller_id and states:
        raw_dump = json.dumps(states, ensure_ascii=False)
        m = re.search(r"/seller/(?:[^/\"']*-)?(\d+)/?", raw_dump)
        if m:
            seller_id = int(m.group(1))

    card_price = parse_price_number(price_widget.get("cardPrice"))
    price = parse_price_number(price_widget.get("price"))
    original_price = parse_price_number(price_widget.get("originalPrice"))
    in_stock = bool(price_widget.get("isAvailable", True))

    specs: Dict[str, str] = {}
    for block_name in ("characteristics", "short", "long"):
        groups = chars.get(block_name)
        if not isinstance(groups, list):
            continue
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            batches: List[Any] = []
            if isinstance(grp.get("short"), list):
                batches.extend(grp["short"])
            if isinstance(grp.get("long"), list):
                batches.extend(grp["long"])
            if not batches and "values" in grp:
                batches.append(grp)
            for spec_item in batches:
                if not isinstance(spec_item, dict):
                    continue
                k = str(spec_item.get("name") or spec_item.get("key") or "").strip()
                vals = spec_item.get("values") or []
                v_parts = [
                    str(v.get("text") if isinstance(v, dict) else v).strip()
                    for v in vals
                    if v
                ]
                if k and v_parts and k not in specs:
                    specs[k] = ", ".join(v_parts)

    description = _coerce_text(
        desc_w.get("richAnnotation") or desc_w.get("description") or desc_w.get("annotation")
    )
    brand = str(brand_w.get("name") or specs.get("Бренд") or "").strip()

    category = ""
    bread_items = breadcrumbs_w.get("breadcrumbs") or breadcrumbs_w.get("items") or []
    if isinstance(bread_items, list) and bread_items:
        crumbs = [
            str(b.get("text") or b.get("name") or b.get("title") or "").strip()
            for b in bread_items
            if isinstance(b, dict)
        ]
        crumbs = [c for c in crumbs if c]
        if crumbs:
            category = " / ".join(crumbs)

    rating = _safe_float(score_w.get("totalScore") or score_w.get("score"), 0.0)
    reviews_count = _safe_int(score_w.get("reviewsCount") or score_w.get("count"), 0)

    return OzonProduct(
        id=resolved_sku,
        name=name,
        brand=brand,
        category=category,
        description=description,
        price=price,
        card_price=card_price if card_price > 0 else None,
        original_price=original_price,
        rating=rating,
        reviews_count=reviews_count,
        in_stock=in_stock,
        seller_id=seller_id,
        seller_name=seller_name,
        company_name=seller_name,
        company_inn=seller_inn,
        seller_link=f"{OZON_BASE_URL}/seller/{seller_id}/" if seller_id else "",
        image_url=cover,
        image_links=images,
        specs=specs,
    )


def _extract_grid_item(item: Dict[str, Any]) -> Optional[OzonProduct]:
    link = str(((item.get("action") or {}).get("link") or item.get("link") or "")).strip()
    raw_sku = item.get("skuId") or item.get("id")
    sku = _safe_int(raw_sku, 0)
    if sku <= 0 and link:
        try:
            sku = extract_sku(link)
        except Exception:
            sku = 0
    if sku <= 0:
        return None

    name = str(item.get("title") or item.get("name") or "").strip()
    explicit_name = False
    price = parse_price_number(item.get("price"))
    card_price = parse_price_number(item.get("cardPrice"))
    orig_price = parse_price_number(item.get("originalPrice"))
    rating = _safe_float(item.get("rating"), 0.0)
    reviews_count = _safe_int(item.get("reviewsCount"), 0)
    seller_id = _safe_int(item.get("sellerId"), 0)
    seller_name = str(item.get("sellerName") or "").strip()
    in_stock = bool(item.get("isAvailable", True))

    for state in item.get("mainState") or []:
        if not isinstance(state, dict):
            continue
        stype = state.get("type") or state.get("id") or ""
        atom = state.get("atom") if isinstance(state.get("atom"), dict) else state
        atom_type = atom.get("type") or stype

        if stype == "priceV2" or atom_type == "priceV2":
            p_obj = atom.get("priceV2") or atom.get("price") or atom
            if isinstance(p_obj, dict):
                price_list = p_obj.get("price") or []
                if isinstance(price_list, list):
                    vals = [parse_price_number(entry.get("text")) for entry in price_list if isinstance(entry, dict)]
                    vals = [v for v in vals if v > 0]
                    if vals and price <= 0:
                        price = vals[0]
                    if len(vals) > 1 and orig_price <= 0:
                        orig_price = max(vals)
                if not price:
                    price = parse_price_number(p_obj.get("current"))
                if not card_price:
                    card_price = parse_price_number(p_obj.get("cardPrice"))
                if not orig_price:
                    orig_price = parse_price_number(p_obj.get("original"))
        elif state.get("id") == "name" or state.get("testId") == "tile-name":
            txt = ((atom.get("textAtom") or {}).get("text") or atom.get("text") or "").strip()
            if txt:
                name = txt
                explicit_name = True
        elif atom_type == "textAtom" and not explicit_name:
            txt = ((atom.get("textAtom") or {}).get("text") or atom.get("text") or "").strip()
            if txt and len(txt) > len(name):
                name = txt
        elif atom_type == "labelList":
            for lbl in ((atom.get("labelList") or {}).get("items") or []):
                if not isinstance(lbl, dict):
                    continue
                title = str(lbl.get("title") or "").strip()
                if not title:
                    continue
                if re.match(r"^\d(?:[.,]\d)?$", title) and rating == 0.0:
                    rating = _safe_float(title, 0.0)
                m_rev = re.search(r"(\d[\d\s\xa0\u2009]*)\s+отзыв", title.lower())
                if m_rev and reviews_count == 0:
                    reviews_count = _safe_int(m_rev.group(1), 0)

    images: List[str] = []
    for t_img in ((item.get("tileImage") or {}).get("items") or []):
        if isinstance(t_img, dict):
            img_link = ((t_img.get("image") or {}).get("link") or t_img.get("link") or "").strip()
            if img_link and img_link not in images:
                images.append(img_link)
    for fallback_img in (item.get("image"), item.get("coverImage")):
        if isinstance(fallback_img, str) and fallback_img.strip() and fallback_img not in images:
            images.append(fallback_img.strip())

    full_url = f"{OZON_BASE_URL}{link.split('?')[0]}" if link.startswith("/") else (link or f"{OZON_BASE_URL}/product/{sku}/")

    return OzonProduct(
        id=sku,
        name=name,
        price=price,
        card_price=card_price if card_price > 0 else None,
        original_price=orig_price,
        rating=rating,
        reviews_count=reviews_count,
        in_stock=in_stock,
        seller_id=seller_id,
        seller_name=seller_name,
        company_name=seller_name,
        url=full_url,
        image_url=images[0] if images else "",
        image_links=images,
    )


def parse_catalog_composer(payload: Any) -> Tuple[List[OzonProduct], Optional[str]]:
    """
    Parse Ozon search, category, or seller catalog composer payload.
    Returns `(products, next_page_relative_url)`.
    """
    states = extract_widget_states(payload)
    products: List[OzonProduct] = []
    seen_skus: set = set()
    next_page: Optional[str] = None

    if isinstance(payload, dict) and isinstance(payload.get("nextPage"), str):
        next_page = payload["nextPage"]

    for key, w in states.items():
        if key.startswith(("searchResultsV2-", "tileGrid")):
            for raw_item in (w.get("items") or []):
                if isinstance(raw_item, dict):
                    prod = _extract_grid_item(raw_item)
                    if prod and prod.id not in seen_skus:
                        seen_skus.add(prod.id)
                        products.append(prod)
        elif key.startswith("paginator-") and not next_page:
            np_val = w.get("nextPage") or ((w.get("nextButton") or {}).get("link"))
            if isinstance(np_val, str) and np_val.strip():
                next_page = np_val.strip()

    return products, next_page


def _format_timestamp(ts: Any) -> str:
    if isinstance(ts, (int, float)) and ts > 1_000_000_000:
        try:
            return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
        except Exception:
            return str(ts)
    return str(ts or "").strip()


def _extract_ozon_review_variant(raw: Dict[str, Any], content: Dict[str, Any]) -> str:
    direct = str(
        raw.get("variantText") or content.get("variant") or raw.get("itemName") or ""
    ).strip()
    if direct:
        return direct
    ctx = content.get("context") or raw.get("context")
    if isinstance(ctx, list):
        parts: List[str] = []
        for entry in ctx:
            if isinstance(entry, dict) and entry.get("value"):
                k = str(entry.get("name") or "").strip()
                v = str(entry.get("value") or "").strip()
                parts.append(f"{k}: {v}" if k else v)
        return ", ".join(parts)
    return ""


def _extract_ozon_review_reply(raw: Dict[str, Any]) -> str:
    for key in ("reply", "sellerComment"):
        reply_obj = raw.get(key)
        if isinstance(reply_obj, dict):
            txt = str(reply_obj.get("text") or reply_obj.get("comment") or "").strip()
            if txt:
                return txt
    comments_obj = raw.get("comments")
    if isinstance(comments_obj, dict):
        for entry in (comments_obj.get("list") or []):
            if isinstance(entry, dict):
                txt = str(entry.get("text") or entry.get("comment") or "").strip()
                if txt:
                    return txt
    return ""


def parse_reviews_composer(
    payload: Any,
    sku: int = 0,
) -> Tuple[List[OzonReviewItem], float, int, Optional[str], List[str]]:
    """
    Parse Ozon product reviews from `webListReviews-*`, `webReviewProductScore-*`, `webAspects-*`.
    Returns `(reviews, avg_rating, total_count, next_page_relative_url, aspect_tags)`.
    """
    states = extract_widget_states(payload)
    review_widgets = [w for key, w in states.items() if key.startswith("webListReviews")]
    score_w = _find_widget(states, "webReviewProductScore-") or {}
    aspects_w = _find_widget(states, "webAspects-") or {}

    avg_rating = _safe_float(score_w.get("totalScore") or score_w.get("score"), 0.0)
    total_count = _safe_int(score_w.get("reviewsCount") or score_w.get("count"), 0)

    aspects_tags: List[str] = []
    for asp in (aspects_w.get("aspects") or aspects_w.get("items") or []):
        if isinstance(asp, dict):
            label = str(asp.get("name") or asp.get("title") or "").strip()
            if label and label not in aspects_tags:
                aspects_tags.append(label)

    items: List[OzonReviewItem] = []
    next_page: Optional[str] = None
    for reviews_w in review_widgets:
        for raw in (reviews_w.get("reviews") or []):
            if not isinstance(raw, dict):
                continue
            content = raw.get("content") if isinstance(raw.get("content"), dict) else raw
            score = _safe_int(content.get("score") or content.get("rating") or raw.get("rating"), 5)
            comment = str(content.get("comment") or content.get("text") or "").strip()
            pros = str(content.get("positive") or content.get("pros") or "").strip()
            cons = str(content.get("negative") or content.get("cons") or "").strip()

            if not any((comment, pros, cons)):
                continue

            photos: List[str] = []
            for ph in (content.get("photos") or []):
                if isinstance(ph, dict):
                    url = ph.get("url") or ph.get("src") or ph.get("link") or ""
                else:
                    url = ph
                if isinstance(url, str) and url.strip() and url.strip() not in photos:
                    photos.append(url.strip())

            usefulness = raw.get("usefulness") if isinstance(raw.get("usefulness"), dict) else {}
            author_obj = raw.get("author") or {}
            if isinstance(author_obj, dict):
                first = str(author_obj.get("firstName") or "").strip()
                last = str(author_obj.get("lastName") or "").strip()
                author_name = str(
                    author_obj.get("displayName")
                    or author_obj.get("name")
                    or (f"{first} {last}".strip() if (first or last) else "")
                ).strip()
            else:
                author_name = str(author_obj or "").strip()

            reply_text = _extract_ozon_review_reply(raw)
            item_sku = _safe_int(raw.get("itemId") or raw.get("skuId") or sku, sku)
            items.append(
                OzonReviewItem(
                    id=str(raw.get("id") or raw.get("uuid") or ""),
                    sku=item_sku,
                    author=author_name,
                    rating=min(5, max(1, score)),
                    comment=comment,
                    pros=pros,
                    cons=cons,
                    created_at=_format_timestamp(raw.get("createdAt") or raw.get("publishedAt")),
                    variant_text=_extract_ozon_review_variant(raw, content),
                    photos=photos,
                    useful_count=_safe_int(usefulness.get("useful") or raw.get("usefulCount"), 0),
                    unuseful_count=_safe_int(usefulness.get("unuseful") or raw.get("unusefulCount"), 0),
                    has_reply=bool(reply_text or raw.get("hasReply")),
                    reply_text=reply_text,
                )
            )

        paging = reviews_w.get("paging") if isinstance(reviews_w.get("paging"), dict) else {}
        if not next_page:
            np_raw = paging.get("nextPage") or ((paging.get("nextButton") or {}).get("link"))
            if isinstance(np_raw, str) and np_raw.strip():
                next_page = np_raw.strip()
        if total_count == 0 and paging.get("total") is not None:
            total_count = _safe_int(paging.get("total"), 0)

    return items, avg_rating, total_count, next_page, aspects_tags
