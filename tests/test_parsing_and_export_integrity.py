"""
Comprehensive round-trip tests for Ozon Composer parsing (products, catalog grid,
multi-widget reviews), null-safety, async parity, and Excel/CSV/CLI/MCP export integrity.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import openpyxl

from ozon_parser import cli
from ozon_parser.client import AsyncOzonClient, OzonClient
from ozon_parser.export import _excel_safe, rank_results_to_excel, reviews_to_excel, to_csv, to_excel
from ozon_parser.mcp_server import OzonMCPServer
from ozon_parser.models import OzonProduct, OzonReviewItem, SellerInfo
from ozon_parser.rank import RankResult
from ozon_parser.widgets import parse_catalog_composer, parse_product_composer, parse_reviews_composer


def _product_composer_payload() -> Dict[str, Any]:
    return {
        "widgetStates": {
            "webStickyProducts-1": json.dumps(
                {
                    "id": "555666",
                    "name": "Клавиатура\x0b Pro =CMD()",
                    "coverImageUrl": "https://ir.ozone.ru/s3/multimedia-1/cover.jpg",
                    "seller": {
                        "name": 'ООО "ТехноМир"',
                        "inn": "7701112233",
                        "link": "https://www.ozon.ru/seller/tehnomir-998877/",
                    },
                }
            ),
            "webPrice-2": json.dumps(
                {
                    "cardPrice": "4 290 ₽",
                    "price": "4 990 ₽",
                    "originalPrice": "6 990 ₽",
                    "isAvailable": True,
                }
            ),
            "webCharacteristics-3": json.dumps(
                {
                    "characteristics": [
                        {
                            "short": [{"name": "Бренд", "values": [{"text": "KeyPro"}]}],
                            "long": [{"name": "Переключатели", "values": [{"text": "Red Linear"}]}],
                        }
                    ]
                }
            ),
            "webDetailDescription-4": json.dumps(
                {"richAnnotation": "Описание\x00 с грязным\x1f символом " + ("Z" * 33000)}
            ),
            "webGallery-5": json.dumps(
                {
                    "images": [
                        {"url": "https://ir.ozone.ru/s3/multimedia-1/p2.jpg"},
                        {"link": "https://ir.ozone.ru/s3/multimedia-1/p3.jpg"},
                    ]
                }
            ),
            "webBreadCrumbs-6": json.dumps(
                {"breadcrumbs": [{"text": "Электроника"}, {"text": "Клавиатуры"}]}
            ),
            "webReviewProductScore-7": json.dumps({"totalScore": "4,9", "reviewsCount": "1 250 отзывов"}),
        }
    }


def _reviews_composer_payload() -> Dict[str, Any]:
    return {
        "widgetStates": {
            "webStickyProducts-1": json.dumps({"id": 555666, "name": "Клавиатура Pro"}),
            "webListReviews-pinned": json.dumps(
                {
                    "reviews": [
                        {
                            "id": "rev-1",
                            "itemId": "555666",
                            "createdAt": 1700000000,
                            "author": {"displayName": "Анна К."},
                            "content": {
                                "score": "5",
                                "positive": "+Тихая\x0b",
                                "negative": None,
                                "comment": "Супер!",
                                "photos": [{"src": "https://ir.ozone.ru/p1.jpg"}],
                                "context": [{"name": "Цвет", "value": "Чёрный"}],
                            },
                            "usefulness": {"useful": "12", "unuseful": "1"},
                            "comments": {"list": [{"text": "Благодарим за отзыв!"}]},
                        }
                    ]
                }
            ),
            "webListReviews-main": json.dumps(
                {
                    "reviews": [
                        {
                            "id": "rev-2",
                            "itemId": 555666,
                            "author": {"firstName": "Дмитрий", "lastName": "С."},
                            "content": {
                                "score": 4.0,
                                "positive": "Подсветка",
                                "negative": "-Шумноват пробел",
                                "comment": "Хорошая модель",
                            },
                            "usefulness": {"useful": 3, "unuseful": 0},
                        }
                    ],
                    "paging": {"total": "1 250"},
                }
            ),
            "webReviewProductScore-2": json.dumps({"totalScore": "4,8", "reviewsCount": "1 250 отзывов"}),
            "webAspects-3": json.dumps({"aspects": [{"name": "Клавиши"}, {"name": "Подсветка"}]}),
        }
    }


class _RichOzonTransport:
    def get_json(self, url: str, params: Optional[Dict[str, Any]] = None, headers: Any = None) -> Any:
        if "reviews" in url:
            return _reviews_composer_payload()
        return _product_composer_payload()

    def ping(self) -> Dict[str, Any]:
        return {"ok": True, "status_code": 200, "latency_ms": 4.0, "tls": "mock"}

    def close(self) -> None:
        pass


class _RichAsyncOzonTransport:
    def __init__(self) -> None:
        self._sync = _RichOzonTransport()

    async def get_json(self, url: str, params: Optional[Dict[str, Any]] = None, headers: Any = None) -> Any:
        return self._sync.get_json(url, params=params, headers=headers)

    async def ping(self) -> Dict[str, Any]:
        return self._sync.ping()

    async def close(self) -> None:
        pass


def test_ozon_null_safety_and_widget_completeness() -> None:
    p_null = OzonProduct.model_validate(
        {"sku": 123, "name": None, "rating": None, "reviews_count": "1 420", "price": "4 990"}
    )
    assert p_null.name == ""
    assert p_null.rating == 0.0
    assert p_null.reviews_count == 1420

    r_null = OzonReviewItem.model_validate({"itemId": None, "rating": None, "photos": None})
    assert r_null.sku == 0
    assert r_null.rating == 5
    assert r_null.photos == []

    prod = parse_product_composer(_product_composer_payload(), sku=555666)
    assert prod.category == "Электроника / Клавиатуры"
    assert prod.specs["Бренд"] == "KeyPro"
    assert prod.specs["Переключатели"] == "Red Linear"
    assert prod.reviews_count == 1250
    assert prod.rating == 4.9
    assert len(prod.image_links) == 3

    # Grid item respects id="name" over generic badge textAtom and parses formatted review count
    grid_payload = {
        "widgetStates": {
            "searchResultsV2-1": json.dumps(
                {
                    "items": [
                        {
                            "skuId": "777",
                            "isAvailable": False,
                            "mainState": [
                                {"type": "textAtom", "textAtom": {"text": "Очень длинный промо баннер распродажи на весь экран"}},
                                {"id": "name", "type": "textAtom", "textAtom": {"text": "Короткое точное название"}},
                                {"type": "labelList", "labelList": {"items": [{"title": "4,7"}, {"title": "1 420 отзывов"}]}},
                            ],
                        }
                    ]
                }
            )
        }
    }
    grid_items, _ = parse_catalog_composer(grid_payload)
    assert len(grid_items) == 1
    assert grid_items[0].name == "Короткое точное название"
    assert grid_items[0].in_stock is False
    assert grid_items[0].reviews_count == 1420

    # Multiple webListReviews widgets, comments.list reply, author fallbacks, variant context
    revs, avg, total, _, tags = parse_reviews_composer(_reviews_composer_payload(), sku=555666)
    assert len(revs) == 2
    assert avg == 4.8
    assert total == 1250
    assert tags == ["Клавиши", "Подсветка"]
    assert revs[0].author == "Анна К."
    assert revs[0].variant_text == "Цвет: Чёрный"
    assert revs[0].reply_text == "Благодарим за отзыв!"
    assert revs[0].photos == ["https://ir.ozone.ru/p1.jpg"]
    assert revs[1].author == "Дмитрий С."
    assert revs[1].rating == 4


def test_ozon_async_reviews_parity() -> None:
    async def _run() -> None:
        async with AsyncOzonClient(transport=_RichAsyncOzonTransport()) as ac:
            summary = await ac.analyze_reviews(555666, ai_mode="offline")
            assert summary.product_name == "Клавиатура Pro"
            assert summary.total_analyzed == 2
            assert summary.photos_count == 1
            assert summary.replies_count == 1

    asyncio.run(_run())


def test_ozon_excel_csv_cli_and_mcp_roundtrip(tmp_path: Path, monkeypatch) -> None:
    assert _excel_safe("\t=1+1") == "'\t=1+1"
    assert "\x0b" not in _excel_safe("bad\x00val\x0b")
    assert len(_excel_safe("Z" * 35000)) == 32767

    prod = parse_product_composer(_product_composer_payload(), sku=555666)
    prod.old_price = 5990.0
    prod.seller_info = SellerInfo(seller_id=998877, orders_count="25K+", working_time="4 года")

    xlsx_path = to_excel([prod], tmp_path / "ozon_full.xlsx")
    wb = openpyxl.load_workbook(xlsx_path)
    ws = wb.active
    assert ws.cell(row=2, column=1).value == 555666
    assert "\x0b" not in ws.cell(row=2, column=2).value
    assert "Red Linear" in ws.cell(row=2, column=17).value
    assert ws.cell(row=2, column=18).value == prod.card_discount_pct
    assert ws.cell(row=2, column=19).value == 5990.0
    assert ws.cell(row=2, column=20).value == "Да"
    assert ws.cell(row=2, column=21).value == "Электроника / Клавиатуры"
    assert ws.cell(row=2, column=22).value == "25K+"
    assert ws.cell(row=2, column=23).value == "4 года"
    assert len(ws.cell(row=2, column=24).value) == 32767
    assert "p3.jpg" in ws.cell(row=2, column=25).value
    assert ws.cell(row=2, column=26).value == prod.collected_at

    csv_text = to_csv([prod], tmp_path / "ozon_full.csv").read_text(encoding="utf-8-sig")
    assert "Электроника / Клавиатуры" in csv_text
    assert "Red Linear" in csv_text

    rank_xlsx = rank_results_to_excel(
        [RankResult(sku=555666, query="=q", position=1, page=1, page_position=1, title="Клавиатура\x0b", price=4990.0)],
        tmp_path / "rank.xlsx",
    )
    assert "\x0b" not in openpyxl.load_workbook(rank_xlsx).active.cell(row=2, column=8).value

    with OzonClient(transport=_RichOzonTransport()) as client:
        summary = client.analyze_reviews(555666, ai_mode="offline")

    rev_xlsx = reviews_to_excel(summary, tmp_path / "ozon_reviews.xlsx")
    rbook = openpyxl.load_workbook(rev_xlsx)
    rws = rbook["Ozon Reviews"]
    assert rws.cell(row=2, column=3).value == "Анна К."
    assert rws.cell(row=2, column=4).value == "Цвет: Чёрный"
    assert rws.cell(row=2, column=5).value == "'+Тихая"
    assert rws.cell(row=2, column=11).value == "Благодарим за отзыв!"
    assert rws.cell(row=2, column=12).value == 1
    assert rws.cell(row=2, column=13).value == "https://ir.ozone.ru/p1.jpg"
    assert rws.cell(row=2, column=14).value == "rev-1"
    ais = rbook["AI Summary"]
    ai_map = {ais.cell(row=r, column=1).value: ais.cell(row=r, column=2).value for r in range(1, ais.max_row + 1)}
    assert ai_map["Фото в отзывах"] == 1
    assert ai_map["Ответов продавца"] == 1
    assert ai_map["Аспекты (теги)"] == "Клавиши, Подсветка"

    # CLI & MCP reviews excel export
    cli_xlsx = tmp_path / "cli_ozon_rev.xlsx"
    monkeypatch.setattr(cli, "_build_client", lambda args: OzonClient(transport=_RichOzonTransport()))
    monkeypatch.setattr(sys, "argv", ["ozon-parser", "reviews", "555666", "--mode", "offline", "-o", str(cli_xlsx)])
    assert cli.main() == 0
    assert "Ozon Reviews" in openpyxl.load_workbook(cli_xlsx).sheetnames

    mcp_xlsx = tmp_path / "mcp_ozon_rev.xlsx"
    srv = OzonMCPServer(client=OzonClient(transport=_RichOzonTransport()))
    resp = srv.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 77,
            "method": "tools/call",
            "params": {
                "name": "ozon_smart_reviews",
                "arguments": {"target": "555666", "ai_mode": "offline", "excel_path": str(mcp_xlsx)},
            },
        }
    )
    assert resp["result"]["structuredContent"]["replies_count"] == 1
    assert openpyxl.load_workbook(mcp_xlsx)["Ozon Reviews"].cell(row=2, column=11).value == "Благодарим за отзыв!"
