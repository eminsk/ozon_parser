"""Comprehensive regression tests for ProxyPool, TLS rotation, session discard, SQLite closing, Async parity, Bot, CLI, MCP, and GUI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
from unittest.mock import MagicMock, patch

import pytest

from ozon_parser import (
    AsyncOzonClient,
    OzonAntiBotError,
    OzonClient,
    OzonConfig,
    OzonPriceTracker,
    OzonProduct,
    OzonRankTracker,
    OzonRateLimitError,
    OzonTelegramBot,
    OzonValidationError,
    ProxyPool,
    has_masked_proxy_password,
    normalize_proxy_url,
    parse_proxy_list,
)
from ozon_parser.cli import main as cli_main
from ozon_parser.gui.app import OzonGUIConfig, classify_proxy_error, resolve_gui_proxy_context
from ozon_parser.http import AsyncOzonTransport, HttpResponse, SyncOzonTransport
from ozon_parser.mcp_server import OzonMCPServer
from ozon_parser.proxy_pool import DEFAULT_IMPERSONATE_POOL


class TestProxyNormalizationAndPool:
    def test_six_formats_normalized(self) -> None:
        assert normalize_proxy_url("http://u1:p1@203.0.113.10:8080") == "http://u1:p1@203.0.113.10:8080"
        assert normalize_proxy_url("u1:p1@203.0.113.10:8080") == "http://u1:p1@203.0.113.10:8080"
        assert normalize_proxy_url("203.0.113.10:8080@u1:p1") == "http://u1:p1@203.0.113.10:8080"
        assert normalize_proxy_url("203.0.113.10:8080:u1:p1") == "http://u1:p1@203.0.113.10:8080"
        assert normalize_proxy_url("u1:p1:203.0.113.10:8080") == "http://u1:p1@203.0.113.10:8080"
        assert normalize_proxy_url("203.0.113.10:8080") == "http://203.0.113.10:8080"
        assert normalize_proxy_url("socks5://u:p@[::1]:1080") == "socks5://u:p@[::1]:1080"

    def test_parse_proxy_list_multiline_and_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            pfile = Path(tmpdir) / "proxies.txt"
            pfile.write_text(
                "# comment line\n"
                "203.0.113.10:8001:user1:pass1\n"
                "user2:pass2@203.0.113.11:8002|https://changeip.example/1\n"
                "203.0.113.10:8001:user1:pass1\n",
                encoding="utf-8",
            )
            parsed = parse_proxy_list(pfile)
            assert len(parsed) == 2
            assert parsed[0] == "http://user1:pass1@203.0.113.10:8001"
            assert parsed[1] == "http://user2:pass2@203.0.113.11:8002|https://changeip.example/1"

    def test_masked_password_detected_and_rejected(self) -> None:
        assert has_masked_proxy_password("http://user:***@203.0.113.10:8080") is True
        assert has_masked_proxy_password("BYF9AB:VUM4UFYzS**J2@mproxy.site:23915") is True
        assert has_masked_proxy_password("203.0.113.10:8080:user:***") is True
        assert has_masked_proxy_password("http://user:realpass@203.0.113.10:8080") is False

        with pytest.raises(OzonValidationError):
            SyncOzonTransport(proxy="http://user:***@203.0.113.10:8080")
        with pytest.raises(OzonValidationError):
            AsyncOzonTransport(proxies=["http://user:***@203.0.113.10:8080"])

    def test_pool_lru_cooldown_and_failover(self) -> None:
        pool = ProxyPool(
            ["203.0.113.1:8000", "203.0.113.2:8000"],
            min_interval=0.0,
            cooldown_seconds=30.0,
            jitter_range=(0.0, 0.0),
        )
        assert pool.healthy_count() == 2
        s1 = pool.acquire_sync()
        s2 = pool.acquire_sync()
        assert s1 is not None and s2 is not None
        assert {s1.url, s2.url} == {"http://203.0.113.1:8000", "http://203.0.113.2:8000"}

        pool.mark_blocked(s1, reason="HTTP 403")
        assert pool.healthy_count() == 1
        s_next = pool.acquire_sync()
        assert s_next is not None and s_next.url == s2.url

        pool.mark_blocked(s2, reason="HTTP 429")
        assert pool.healthy_count() == 0
        # When exclude already contains both blocked slots, acquire returns None cleanly
        assert pool.acquire_sync(exclude={s1.url, s2.url}) is None
        stats = pool.stats()
        assert len(stats) == 2
        assert all(row["total_blocks"] == 1 for row in stats)


class TestTransportResilience:
    def test_direct_ip_caps_retries_and_rotates_tls_after_session_discard(self) -> None:
        assert any(p.startswith("safari") for p in DEFAULT_IMPERSONATE_POOL)
        assert DEFAULT_IMPERSONATE_POOL[0].startswith("safari")
        assert "chrome136" in DEFAULT_IMPERSONATE_POOL

        tr = SyncOzonTransport(max_retries=5, direct_min_interval=0.0, impersonate="auto")
        profiles_seen = []

        def fake_raw(url, params=None, headers=None, proxy=None, impersonate=None):
            profiles_seen.append(impersonate)
            return HttpResponse(status_code=429, text="rate limit", content=b"rate limit", headers={})

        with patch.object(tr, "_raw_get", side_effect=fake_raw), patch("ozon_parser.http.time.sleep"):
            with pytest.raises(OzonRateLimitError):
                tr.get_json("https://www.ozon.ru/api/composer-api.bx/page/json/v2?url=/")

        # Direct IP bounded to 2 total attempts (1 initial + 1 after session discard & TLS rotation)
        assert len(profiles_seen) == 2
        assert profiles_seen[0] != profiles_seen[1]
        tr.close()

    def test_status_439_classified_as_antibot(self) -> None:
        tr = SyncOzonTransport(max_retries=1, direct_min_interval=0.0)
        with patch.object(
            tr,
            "_raw_get",
            return_value=HttpResponse(status_code=439, text="waf", content=b"waf", headers={}),
        ):
            with pytest.raises(OzonAntiBotError) as exc_info:
                tr.get_json("https://www.ozon.ru/api/test")
            assert exc_info.value.status_code == 439
        tr.close()

    def test_rotate_proxy_discards_session_and_rotates_tls(self) -> None:
        tr = SyncOzonTransport(
            proxy="203.0.113.10:8080:u:p",
            proxy_change_url="https://changeip.mobileproxy.space/?proxy_key=abc&format=json",
            impersonate="auto",
        )
        old_session = tr._cffi_session or tr._httpx_client or tr._requests_session
        initial_profile = tr.impersonate

        mock_resp = MagicMock(status_code=200)
        with patch("ozon_parser.http.httpx.Client") as mock_cli, patch("ozon_parser.http.time.sleep"):
            mock_cli.return_value.__enter__.return_value.get.return_value = mock_resp
            assert tr.rotate_proxy() is True

        assert tr.ip_rotations == 1
        assert tr.impersonate != initial_profile
        new_session = tr._cffi_session or tr._httpx_client or tr._requests_session
        assert new_session is not old_session
        tr.close()

    def test_pool_failover_sync_and_async(self) -> None:
        proxies = ["203.0.113.1:8000", "203.0.113.2:8000"]
        tr = SyncOzonTransport(proxies=proxies, proxy_min_interval=0.0)

        def fake_raw(url, params=None, headers=None, proxy=None, impersonate=None):
            if proxy == "http://203.0.113.1:8000":
                return HttpResponse(status_code=403, text="blocked", content=b"blocked", headers={})
            return HttpResponse(status_code=200, text='{"ok": true}', content=b'{"ok": true}', headers={})

        with patch.object(tr, "_raw_get", side_effect=fake_raw):
            data = tr.get_json("https://www.ozon.ru/api/test")
        assert data == {"ok": True}
        assert tr.proxy_pool is not None
        assert tr.proxy_pool.healthy_count() == 1
        tr.close()

        async def run_async() -> None:
            atr = AsyncOzonTransport(proxies=proxies, proxy_min_interval=0.0)

            async def fake_async_raw(url, params=None, headers=None, proxy=None, impersonate=None):
                if proxy == "http://203.0.113.1:8000":
                    return HttpResponse(status_code=403, text="blocked", content=b"blocked", headers={})
                return HttpResponse(status_code=200, text='{"async_ok": true}', content=b'{"async_ok": true}', headers={})

            with patch.object(atr, "_raw_get", side_effect=fake_async_raw):
                res = await atr.get_json("https://www.ozon.ru/api/test")
            assert res == {"async_ok": True}
            await atr.close()

        asyncio.run(run_async())


class TestSQLiteAndAsyncParity:
    def test_windows_sqlite_tempdir_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "tracker.db"
            pt = OzonPriceTracker(db_path)
            pt.track_products([OzonProduct(id=12345, name="Test", price=1000.0, card_price=900.0)])
            drops = pt.get_price_drops()
            assert drops == []

            fake_client = MagicMock()
            fake_client.fetch_search_page.return_value = ([OzonProduct(id=12345, name="Test", price=1000.0)], None)
            rt = OzonRankTracker(fake_client, db_path=db_path)
            res = rt.check_rank(12345, "тест")
            assert res.position == 1
            assert len(rt.get_history(12345, "тест")) == 1
        # TemporaryDirectory exited without WinError 32!

    def test_config_from_toml_and_client_from_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            toml_path = Path(tmpdir) / "ozon.toml"
            toml_path.write_text(
                '[ozon]\n'
                'proxies = ["203.0.113.1:8000", "203.0.113.2:8000"]\n'
                'proxy_min_interval = 2.5\n'
                'impersonate = "chrome131"\n',
                encoding="utf-8",
            )
            cfg = OzonConfig.from_file(toml_path)
            assert len(cfg.proxies) == 2
            client = OzonClient.from_config(cfg, tracker_db=None)
            assert client.transport.has_proxy_pool is True
            assert client.transport.impersonate == "chrome131"
            client.close()

            aclient = AsyncOzonClient.from_config(cfg, tracker_db=None)
            assert aclient.transport.has_proxy_pool is True
            asyncio.run(aclient.close())

    def test_async_client_search_category_seller_and_tracking(self) -> None:
        payload = {
            "widgetStates": {
                "searchResultsV2-1": json.dumps(
                    {
                        "items": [
                            {
                                "skuId": "777001",
                                "mainState": [
                                    {"type": "textAtom", "textAtom": {"text": "Async Mouse"}},
                                    {
                                        "type": "priceV2",
                                        "priceV2": {"price": [{"text": "1 200 ₽"}], "originalPrice": [{"text": "2 000 ₽"}]},
                                    },
                                ],
                            }
                        ]
                    }
                )
            }
        }

        class _FakeAsyncTransport:
            async def get_json(self, url, params=None, headers=None):
                return payload

            async def ping(self):
                return {"ok": True, "status_code": 200, "blocked": False}

            async def close(self):
                return None

        async def run() -> None:
            with tempfile.TemporaryDirectory() as tmpdir:
                db = Path(tmpdir) / "async_prices.db"
                client = AsyncOzonClient(transport=_FakeAsyncTransport(), tracker_db=db)
                assert (await client.ping())["ok"] is True
                found = await client.search("mouse", max_pages=1, limit=10)
                assert len(found) == 1
                assert found[0].id == 777001
                cat = await client.get_category("/category/mice", max_pages=1)
                assert len(cat) == 1
                sc = await client.get_seller_catalog(999, max_pages=1)
                assert len(sc) == 1
                assert len(client.tracker.get_history(777001)) >= 1
                await client.close()

        asyncio.run(run())


class TestBotCLIMCPGUIHelpers:
    def test_bot_proxies_and_tg_proxy_commands(self) -> None:
        bot = OzonTelegramBot(bot_token="123:ABC", proxy="203.0.113.10:8000:user:secretpass")
        sent = []

        class _FakeNotifier:
            def send_message(self, text, **kwargs):
                sent.append(text)
                return True

        with patch.object(bot, "_new_notifier", side_effect=lambda *a, **kw: _FakeNotifier()):
            bot.handle_update(
                {"message": {"chat": {"id": 1}, "text": "/proxies 203.0.113.1:8001:u1:p1\n203.0.113.2:8002:u2:p2"}}
            )
            assert len(bot.proxies) == 2
            assert "p1" not in sent[-1]
            bot.handle_update({"message": {"chat": {"id": 1}, "text": "/tg_proxy socks5://127.0.0.1:1080"}})
            assert bot.tg_proxy == "socks5://127.0.0.1:1080"
            bot.handle_update({"message": {"chat": {"id": 1}, "text": "/proxy off"}})
            assert bot.proxy is None
            bot.handle_update({"message": {"chat": {"id": 1}, "text": "/proxies off"}})
            assert bot.proxies == []
            bot.handle_update({"message": {"chat": {"id": 1}, "text": "/tg_proxy off"}})
            assert bot.tg_proxy is None

    def test_mcp_and_cli_env_wiring(self) -> None:
        with patch.dict(
            "os.environ",
            {"OZON_PROXIES": "203.0.113.1:8001,203.0.113.2:8002", "OZON_TG_PROXY": "socks5://127.0.0.1:1080"},
        ):
            srv = OzonMCPServer()
            assert srv.tg_proxy == "socks5://127.0.0.1:1080"
            assert srv.client.transport.has_proxy_pool is True
            srv.client.close()

        assert cli_main(["card-discount", "2000", "1600"]) == 0
        with pytest.raises(SystemExit) as se:
            cli_main(["search", "--help"])
        assert se.value.code == 0

    def test_gui_proxy_context_and_diagnostics(self) -> None:
        ctx = resolve_gui_proxy_context("203.0.113.10:8080:u:p", "203.0.113.11:8081:u2:p2", "my_mob_key")
        assert ctx["mode"] == "pool"
        assert ctx["proxy"] == "http://u:p@203.0.113.10:8080"
        assert len(ctx["proxies"]) == 1
        assert "proxy_key=my_mob_key" in ctx["proxy_change_url"]

        with pytest.raises(ValueError):
            resolve_gui_proxy_context("http://u:***@203.0.113.10:8080", "", "")

        msg, color = classify_proxy_error(status_code=439, blocked=True)
        assert "439" in msg and color == "#f59e0b"

        cfg = OzonGUIConfig()
        assert cfg.proxies_text == ""

        from ozon_parser.gui.app import _split_rank_pair_line

        assert _split_rank_pair_line("5132192646 Настенный светильник") == ("5132192646", "Настенный светильник")
        assert _split_rank_pair_line("5132192646 Настенный светильник - белый") == (
            "5132192646",
            "Настенный светильник - белый",
        )
        assert _split_rank_pair_line("https://www.ozon.ru/product/5132192646/ Настенный светильник") == (
            "https://www.ozon.ru/product/5132192646/",
            "Настенный светильник",
        )


class TestAvitoSDKParityAndSessionBundles:
    def test_native_headers_avoid_ua_and_accept_language_override_for_safari(self) -> None:
        with patch("ozon_parser.http.CURL_CFFI_AVAILABLE", True):
            tr = SyncOzonTransport(impersonate="safari184_ios", direct_min_interval=0.0)
            hdrs = tr.build_headers()
            assert "Accept-Language" not in hdrs
            assert "User-Agent" not in hdrs
            assert "x-o3-app-name" not in hdrs
            tr.close()

    def test_cookies_bundle_roundtrip_and_fingerprint_sync(self, tmp_path: Path) -> None:
        from ozon_parser import (
            MobileProxySpace,
            infer_impersonate_from_ua,
            load_own_cookies_bundle,
            save_own_cookies_bundle,
        )

        bundle_path = tmp_path / "storage" / "own_cookies.json"
        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/136.0.0.0 Safari/537.36"
        save_own_cookies_bundle(bundle_path, cookies="abt_data=xyz; __cf_bm=abc", user_agent=ua)

        cookies, loaded_ua, fp = load_own_cookies_bundle(bundle_path)
        assert cookies == {"abt_data": "xyz", "__cf_bm": "abc"}
        assert loaded_ua == ua
        assert fp and fp.get("impersonate") == "chrome136"
        assert infer_impersonate_from_ua(ua) == "chrome136"

        tr = SyncOzonTransport(direct_min_interval=0.0)
        tr.apply_fingerprint(fp, user_agent=loaded_ua, cookies=cookies)
        assert tr.impersonate == "chrome136"
        assert tr.cookies_dict["abt_data"] == "xyz"
        hdrs = tr.build_headers()
        assert hdrs["User-Agent"] == ua
        assert 'v="136"' in hdrs["sec-ch-ua"]
        assert "https://changeip.mobileproxy.space/" in MobileProxySpace.build_change_url("key777")
        tr.close()

    def test_curl_77_recovery_and_auth_proxy_tunnel_cleanup(self) -> None:
        from ozon_parser.browser import _browser_proxy_context

        tr = SyncOzonTransport(direct_min_interval=0.0)
        calls = 0

        class FakeSession:
            cookies = {}

            def get(self, url, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise RuntimeError("curl: (77) error setting certificate verify locations")
                return MagicMock(status_code=200, text='{"ok": true}', content=b'{"ok": true}', headers={"content-type": "application/json"})

            def close(self):
                pass

        with patch.object(tr, "_get_or_create_client", return_value=("cffi", FakeSession())):
            res = tr._raw_get("https://www.ozon.ru/api/test")
        assert res.status_code == 200
        assert tr.verify is False
        tr.close()

        with _browser_proxy_context("203.0.113.10:8080:user1:pass1") as local_proxy:
            assert local_proxy is not None
            assert local_proxy.startswith("http://127.0.0.1:")

    def test_ozon_domain_redirect_resolution_and_ping_honesty(self) -> None:
        from ozon_parser.endpoints import extract_ozon_redirect_base, rewrite_ozon_url
        from ozon_parser.http import AsyncOzonTransport, HttpResponse

        redir_payload = {
            "redirect": "https://www.ozon.ru/ozonid/domain_redirect?domain=ozon.by&redirect_uri=%2Fsearch%2F"
        }
        assert extract_ozon_redirect_base(redir_payload) == "https://ozon.by"
        assert rewrite_ozon_url("https://www.ozon.ru/api/composer-api.bx/page/json/v2?url=/", "https://ozon.by") == (
            "https://ozon.by/api/composer-api.bx/page/json/v2?url=/"
        )

        tr = SyncOzonTransport(
            direct_min_interval=0.0,
            user_agent="Mozilla/5.0 Chrome/136.0.0.0 Safari/537.36",
            fingerprint={"impersonate": "chrome136"},
        )
        seen_urls = []

        def fake_raw(url, params=None, headers=None, proxy=None, impersonate=None):
            seen_urls.append((url, tr.build_headers(headers, impersonate=impersonate, url=url)))
            if "www.ozon.ru" in url:
                body = '{"redirect": "https://www.ozon.ru/ozonid/domain_redirect?domain=ozon.by&redirect_uri=%2F"}'
                return HttpResponse(200, body, body.encode(), {"content-type": "application/json"})
            body = '{"widgetStates": {"webStickyProducts-1": "{}"}}'
            return HttpResponse(200, body, body.encode(), {"content-type": "application/json"})

        with patch.object(tr, "_raw_get", side_effect=fake_raw):
            res = tr.get_json("https://www.ozon.ru/api/composer-api.bx/page/json/v2?url=/product/123/")
        assert "widgetStates" in res
        assert tr.storefront_base_url == "https://ozon.by"
        assert seen_urls[-1][0].startswith("https://ozon.by/")
        assert seen_urls[-1][1]["Referer"] == "https://ozon.by/"

        # If redirected ozon.by returns 403 challenge, ping must report ok=False rather than 200 redirect stub
        tr2 = SyncOzonTransport(direct_min_interval=0.0)
        with patch.object(
            tr2,
            "_raw_get",
            side_effect=[
                HttpResponse(
                    200,
                    '{"redirect": "https://www.ozon.ru/ozonid/domain_redirect?domain=ozon.by&redirect_uri=%2F"}',
                    b"{}",
                    {"content-type": "application/json"},
                ),
                HttpResponse(
                    403,
                    '{"challengeURL": "https://ozon.by/challenge.html"}',
                    b"{}",
                    {"content-type": "application/json", "ozon-antibot": "1"},
                ),
            ],
        ):
            p_res = tr2.ping()
        assert p_res["ok"] is False
        assert p_res["blocked"] is True
        assert p_res["storefront"] == "https://ozon.by"
        tr.close()
        tr2.close()

        async def run_async() -> None:
            atr = AsyncOzonTransport(direct_min_interval=0.0)

            async def fake_async_raw(url, params=None, headers=None, proxy=None, impersonate=None):
                if "www.ozon.ru" in url:
                    body = '{"redirect": "https://www.ozon.ru/ozonid/domain_redirect?domain=ozon.by&redirect_uri=%2F"}'
                    return HttpResponse(200, body, body.encode(), {"content-type": "application/json"})
                body = '{"widgetStates": {"searchResultsV2-1": "{}"}}'
                return HttpResponse(200, body, body.encode(), {"content-type": "application/json"})

            with patch.object(atr, "_raw_get", side_effect=fake_async_raw):
                ares = await atr.get_json("https://www.ozon.ru/api/composer-api.bx/page/json/v2?url=/search/")
            assert "widgetStates" in ares
            assert atr.storefront_base_url == "https://ozon.by"
            await atr.close()

        asyncio.run(run_async())
