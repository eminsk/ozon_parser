"""Tests for Unified Free (g4f/Ollama) + Paid (OpenAI/DeepSeek/OpenRouter/ProxyAPI/Groq) AI & Review Summaries."""

from __future__ import annotations

import json
import types

import pytest

from ozon_parser import ai
from ozon_parser.client import OzonClient
from ozon_parser.reviews import SmartOzonReviewAnalyzer


class _FakeReviewTransport:
    def get_json(self, url, params=None, headers=None):
        if "page=2" in url:
            return {"widgetStates": {"webListReviews-1": json.dumps({"reviews": []})}}
        return {
            "widgetStates": {
                "webStickyProducts-1": json.dumps({"id": 999, "name": "Наушники TWS"}),
                "webReviewProductScore-1": json.dumps({"totalScore": 4.7, "reviewsCount": 50}),
                "webListReviews-1": json.dumps(
                    {
                        "reviews": [
                            {
                                "id": "r1",
                                "itemId": 999,
                                "content": {"score": 5, "positive": "Чистый звук", "negative": "Скользкий кейс", "comment": "Отлично"},
                            },
                            {
                                "id": "r2",
                                "itemId": 999,
                                "content": {"score": 5, "positive": "Чистый звук", "negative": "", "comment": "Супер"},
                            },
                        ]
                    }
                ),
            }
        }

    def close(self):
        pass


def test_list_ai_providers_builtin_and_ollama_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    providers = ai.list_ai_providers(tier="local", include_g4f=False)
    slugs = [p.id for p in providers]
    assert "ollama" in slugs
    assert "lmstudio" in slugs
    _, _, url, _, _ = ai._resolve_openai_params(provider="ollama")
    assert url == "http://127.0.0.1:11434/v1"


def test_find_provider_and_g4f_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_g4f_prov = type(
        "OpenAI",
        (),
        {
            "working": True,
            "needs_auth": False,
            "supports_stream": True,
            "default_model": "gpt-free",
            "url": "https://example.free",
            "models": ["gpt-free"],
        },
    )

    fake_providers_mod = types.SimpleNamespace(__providers__=[fake_g4f_prov], OpenAI=fake_g4f_prov)
    fake_client_mod = types.SimpleNamespace(Client=lambda provider=None: None)
    monkeypatch.setattr(ai, "_load_g4f_modules", lambda: (fake_providers_mod, fake_client_mod))

    assert ai.find_ai_provider("g4f:OpenAI").backend == "g4f"
    assert ai.find_ai_provider("openai").backend == "openai_compat"


def test_free_g4f_fallback_and_nag_filtering(monkeypatch: pytest.MonkeyPatch) -> None:
    bad_nag = type(
        "Airforce",
        (),
        {"working": True, "needs_auth": False, "default_model": "m1"},
    )
    good_prov = type(
        "Yqcloud",
        (),
        {"working": True, "needs_auth": False, "default_model": "gpt-4"},
    )

    def _make_client(provider=None):
        class _C:
            class chat:
                class completions:
                    @staticmethod
                    def create(**kwargs):
                        txt = (
                            "Please sign up and repeat your request"
                            if provider is bad_nag
                            else "Работает"
                        )
                        msg = types.SimpleNamespace(content=txt)
                        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)])
        return _C()

    fake_providers = types.SimpleNamespace(__providers__=[bad_nag, good_prov], Airforce=bad_nag, Yqcloud=good_prov)
    monkeypatch.setattr(ai, "_load_g4f_modules", lambda: (fake_providers, _make_client))
    monkeypatch.setattr(ai, "FREE_G4F_CANDIDATES", ("Airforce", "Yqcloud"))

    res = ai.generate_completion("Привет", mode="free")
    assert res.ok is True
    assert res.provider == "Yqcloud"
    assert res.content == "Работает"


def test_error_diagnostics_and_paid_call(monkeypatch: pytest.MonkeyPatch) -> None:
    r401 = ai.test_ai_provider("openai", mode="paid", api_key="", timeout=2.0)
    assert r401.success is False
    assert "API key" in (r401.hint or "")

    captured = {}

    def _fake_post(prompt, *, base_url, api_key, model, temperature=0.2, timeout=25.0):
        captured.update({"base_url": base_url, "api_key": api_key, "model": model})
        return '{"plus": ["Звук"], "minus": ["Кейс"]}'

    monkeypatch.setattr(ai, "_post_openai_chat", _fake_post)
    client = OzonClient(transport=_FakeReviewTransport())
    summary = client.analyze_reviews(
        999,
        ai_mode="paid",
        ai_provider="deepseek",
        ai_key="sk-test-123",
    )
    assert captured["base_url"] == "https://api.deepseek.com/v1"
    assert summary.top_pros == ["Звук"]
    assert summary.top_cons == ["Кейс"]
    assert "deepseek" in summary.summary_mode

    # Offline fallback
    offline = SmartOzonReviewAnalyzer(client).fetch_reviews(999)
    assert offline.summary_mode == "offline"
    assert any("Чистый звук" in p for p in offline.top_pros)
    assert offline.rating_distribution[5] == 2


def test_official_anthropic_mistral_xai_custom_and_model_integrity(monkeypatch: pytest.MonkeyPatch) -> None:
    for slug, cfg in ai.AI_PROVIDER_PRESETS.items():
        all_models = [cfg["default_model"], *cfg.get("models", [])]
        assert all(isinstance(m, str) and m.strip() for m in all_models), f"Invalid model in {slug}: {all_models}"
        assert cfg["base_url"].startswith(("http://", "https://"))

    class _ListErrResp:
        status_code = 404
        text = "not found"

        @staticmethod
        def json():
            return [{"error": {"code": 404, "message": "Model not found on Google API"}}]

    assert ai._extract_http_error_detail(_ListErrResp()) == "Model not found on Google API"
    assert "503" in (ai._diagnose_ai_error("RuntimeError", "HTTP 503: UNAVAILABLE") or "")

    assert ai.AI_PROVIDER_PRESETS["anthropic"]["backend"] == "anthropic"
    assert ai.find_ai_provider("claude").id == "anthropic"
    assert ai.find_ai_provider("grok").id == "xai"
    assert ai.find_ai_provider("mistral").base_url == "https://api.mistral.ai/v1"

    captured = []

    def _fake_http(endpoint: str, *, headers, payload, timeout: float):
        captured.append({"endpoint": endpoint, "headers": headers, "payload": payload})
        if endpoint.endswith("/messages"):
            return {"content": [{"type": "text", "text": "Работает Claude"}]}
        return {"choices": [{"message": {"content": "Работает Official"}}]}

    monkeypatch.setattr(ai, "_post_json_http", _fake_http)

    ant_res = ai.generate_completion(
        "Ping",
        mode="paid",
        provider="anthropic",
        api_key="sk-ant-test-99",
    )
    assert ant_res.ok is True
    assert ant_res.backend == "anthropic"
    assert ant_res.content == "Работает Claude"
    assert captured[-1]["endpoint"] == "https://api.anthropic.com/v1/messages"
    assert captured[-1]["headers"]["x-api-key"] == "sk-ant-test-99"
    assert captured[-1]["headers"]["anthropic-version"] == "2023-06-01"

    custom_res = ai.generate_completion(
        "Ping",
        provider="custom",
        api_key="sk-custom-77",
        base_url="https://api.example.org/v1",
        model="custom-gpt",
    )
    assert custom_res.ok is True
    assert custom_res.backend == "openai_compat"
    assert captured[-1]["endpoint"] == "https://api.example.org/v1/chat/completions"
    assert captured[-1]["headers"]["Authorization"] == "Bearer sk-custom-77"
    assert captured[-1]["payload"]["model"] == "custom-gpt"

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza-google-fallback")
    gem_res = ai.test_ai_provider("gemini", mode="paid", timeout=3.0)
    assert gem_res.success is True
    assert captured[-1]["headers"]["Authorization"] == "Bearer AIza-google-fallback"


def test_g4f_pool_test_non_chat_exclusions_and_mcp_forwarding(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    cake_prov = type(
        "Pollinations",
        (),
        {"working": True, "needs_auth": False, "default_model": "openai"},
    )
    image_prov = type(
        "PollinationsImage",
        (),
        {"working": True, "needs_auth": False, "default_model": "flux"},
    )
    good_prov = type(
        "Yqcloud",
        (),
        {"working": True, "needs_auth": False, "default_model": "gpt-4"},
    )

    def _make_client(provider=None):
        class _C:
            class chat:
                class completions:
                    @staticmethod
                    def create(**kwargs):
                        if provider is cake_prov:
                            raise RuntimeError("HTTP 402: No cake credits. Bake proof-of-work cakes.")
                        if provider is image_prov:
                            raise AssertionError("Non-chat image provider should not be queried")
                        return types.SimpleNamespace(
                            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="OK"))]
                        )

        return _C()

    fake_ns = types.SimpleNamespace(
        __providers__=[cake_prov, image_prov, good_prov],
        Pollinations=cake_prov,
        PollinationsImage=image_prov,
        Yqcloud=good_prov,
    )
    monkeypatch.setattr(ai, "_load_g4f_modules", lambda: (fake_ns, _make_client))
    monkeypatch.setattr(ai, "FREE_G4F_CANDIDATES", ("Pollinations", "Yqcloud"))

    order = ai._g4f_fallback_order()
    assert "PollinationsImage" not in order
    assert order == ["Pollinations", "Yqcloud"]

    pool_test = ai.test_ai_provider("g4f", mode="free", timeout=3.0)
    assert pool_test.success is True
    assert pool_test.provider == "Yqcloud"
    assert pool_test.model == "gpt-4"

    scanned = ai.quick_scan_ai_providers(timeout=2.0)
    assert all(r.provider != "PollinationsImage" for r in scanned)
    assert scanned[0].success is True and scanned[0].provider == "Yqcloud"
    cake_fail = [r for r in scanned if r.provider == "Pollinations"][0]
    assert cake_fail.success is False
    assert "cake" in (cake_fail.hint or "").lower()

    # Verify MCP & CLI pass through api_key, base_url & Anthropic official API cleanly
    from ozon_parser.cli import main as cli_main
    from ozon_parser.mcp_server import OzonMCPServer

    monkeypatch.setattr(ai, "_load_g4f_modules", lambda: None)
    assert ai.get_g4f_version() is None
    monkeypatch.setattr(
        ai,
        "_post_json_http",
        lambda endpoint, *, headers, payload, timeout: {"content": [{"type": "text", "text": "MCP OK"}]},
    )
    srv = OzonMCPServer(tracker_db=str(tmp_path / "ai_mcp.db"))
    mcp_res = srv.handle_request({
        "jsonrpc": "2.0",
        "id": 77,
        "method": "tools/call",
        "params": {
            "name": "ozon_ai_providers",
            "arguments": {
                "action": "test",
                "mode": "paid",
                "provider": "anthropic",
                "api_key": "sk-ant-mcp",
            },
        },
    })
    assert mcp_res["result"]["structuredContent"]["success"] is True
    assert mcp_res["result"]["structuredContent"]["backend"] == "anthropic"

    assert cli_main(["ai", "--test", "--mode", "paid", "-p", "anthropic", "--key", "sk-ant-cli", "--json"]) == 0
