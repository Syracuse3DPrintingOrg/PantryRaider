"""The OpenAI provider can talk to any OpenAI-compatible endpoint.

OPENAI_BASE_URL (the openai_base_url setting) points the provider at a proxy
such as LiteLLM or a local server; empty keeps OpenAI itself. The health check
tries the single-model lookup first and falls back to the model list, because
some proxies refuse GET /models/{id} for an ordinary key but list the models
that key may use.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "service"))

from app.config import settings  # noqa: E402
from app.providers import openai as oa  # noqa: E402


def _mock(monkeypatch, handler):
    seen = []
    real_client = httpx.AsyncClient

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return handler(request)

    def client(*a, **kw):
        kw["transport"] = httpx.MockTransport(record)
        return real_client(*a, **kw)

    monkeypatch.setattr(oa.httpx, "AsyncClient", client)
    return seen


def _build(monkeypatch, base_url):
    from app.dependencies import _build_provider
    monkeypatch.setattr(settings, "openai_api_key", "sk-test")
    monkeypatch.setattr(settings, "openai_base_url", base_url)
    return _build_provider("openai", "my-model")


def test_empty_base_url_means_openai(monkeypatch):
    assert _build(monkeypatch, "").base_url == "https://api.openai.com/v1"


def test_base_url_is_used_without_a_trailing_slash(monkeypatch):
    p = _build(monkeypatch, "http://litellm:4000/v1/")
    assert p.base_url == "http://litellm:4000/v1"
    seen = _mock(monkeypatch, lambda r: httpx.Response(
        200, json={"choices": [{"message": {"content": '{"ok": true}'}}]}))
    asyncio.run(p._generate("hi"))
    assert seen == ["http://litellm:4000/v1/chat/completions"]


def test_health_check_uses_the_single_model_lookup_when_it_works(monkeypatch):
    p = _build(monkeypatch, "http://proxy/v1")
    seen = _mock(monkeypatch, lambda r: httpx.Response(200, json={"id": "my-model"}))
    assert asyncio.run(p.health_check()) is True
    assert seen == ["http://proxy/v1/models/my-model"]


def test_health_check_falls_back_to_the_model_list(monkeypatch):
    p = _build(monkeypatch, "http://proxy/v1")

    def handler(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "other"}, {"id": "my-model"}]})
        return httpx.Response(401, json={"error": "admin only"})

    _mock(monkeypatch, handler)
    assert asyncio.run(p.health_check()) is True


def test_health_check_fails_when_the_model_is_not_listed(monkeypatch):
    p = _build(monkeypatch, "http://proxy/v1")

    def handler(request):
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "other"}]})
        return httpx.Response(404, json={})

    _mock(monkeypatch, handler)
    assert asyncio.run(p.health_check()) is False
