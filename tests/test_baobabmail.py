"""Unit tests for the native Baobab Mail REST API provider."""

import json
from types import SimpleNamespace

import httpx
import pytest

from sellbird.integrations.baobabmail import BaobabMailProvider, BaobabMailReadError
from sellbird.integrations.mail_provider import NATIVE_PROVIDERS, get_mail_provider


def _make_config(email="nyasha@baobabstack.co.zw", name="Nyasha Ushewokunze"):
    return SimpleNamespace(
        persona=SimpleNamespace(email=email, name=name, company="Baobab Stack"),
        channels=SimpleNamespace(
            email=SimpleNamespace(provider="baobabmail", signature=SimpleNamespace(logo=""))
        ),
    )


def _make_env(api_key="bm_test_key", api_url="https://baobabmail.dev"):
    return SimpleNamespace(baobab_mail_api_key=api_key, baobab_mail_api_url=api_url)


def test_registered_in_native_providers():
    assert "baobabmail" in NATIVE_PROVIDERS
    provider = get_mail_provider(_make_config(), _make_env())
    assert isinstance(provider, BaobabMailProvider)
    assert provider.name == "baobabmail"
    assert provider.carries_headers is True


def test_is_configured():
    assert BaobabMailProvider(_make_config(), _make_env(api_key="bm_123")).is_configured() is True
    assert BaobabMailProvider(_make_config(), _make_env(api_key="")).is_configured() is False


@pytest.mark.asyncio
async def test_send_email_success_and_headers(monkeypatch):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode())
        return httpx.Response(200, json={"success": True, "id": "em_1"})

    real_client = httpx.AsyncClient

    def mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("sellbird.integrations.baobabmail.httpx.AsyncClient", mock_client)

    provider = BaobabMailProvider(_make_config(), _make_env())
    result = await provider.send_email(
        to_email="lead@example.com",
        subject="Quick question",
        body="Hi there!",
        in_reply_to="<orig@example.com>",
        headers=[("List-Unsubscribe", "<mailto:stop@baobabstack.co.zw>")],
    )
    assert result.ok is True
    assert result.message_id.endswith("@baobabstack.co.zw>")
    assert result.thread_ref == result.message_id
    assert captured["url"] == "https://baobabmail.dev/api/emails"
    assert captured["auth"] == "Bearer bm_test_key"
    assert captured["body"]["to"] == ["lead@example.com"]
    assert captured["body"]["from"] == "Nyasha Ushewokunze <nyasha@baobabstack.co.zw>"
    assert captured["body"]["headers"]["In-Reply-To"] == "<orig@example.com>"
    assert captured["body"]["headers"]["References"] == "<orig@example.com>"
    assert captured["body"]["headers"]["List-Unsubscribe"] == "<mailto:stop@baobabstack.co.zw>"


@pytest.mark.asyncio
async def test_send_email_error_marks_uncertain_on_5xx(monkeypatch):
    def handler_400(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "Domain not verified"})

    def handler_502(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="Bad Gateway")

    real_client = httpx.AsyncClient
    provider = BaobabMailProvider(_make_config(), _make_env())

    monkeypatch.setattr(
        "sellbird.integrations.baobabmail.httpx.AsyncClient",
        lambda *a, **kw: real_client(*a, transport=httpx.MockTransport(handler_400), **kw),
    )
    res400 = await provider.send_email("lead@example.com", "Hi", "Body")
    assert res400.ok is False
    assert res400.uncertain is False
    assert "Domain not verified" in res400.error

    monkeypatch.setattr(
        "sellbird.integrations.baobabmail.httpx.AsyncClient",
        lambda *a, **kw: real_client(*a, transport=httpx.MockTransport(handler_502), **kw),
    )
    res502 = await provider.send_email("lead@example.com", "Hi", "Body")
    assert res502.ok is False
    assert res502.uncertain is True


@pytest.mark.asyncio
async def test_get_replies_filters_domain_and_detects_bounce(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/inboxes/messages":
            return httpx.Response(200, json={
                "success": True,
                "data": {
                    "messages": [
                        {"id": "m_other", "direction": "inbound", "domain_name": "other.dev"},
                        {"id": "m_out", "direction": "outbound", "domain_name": "baobabstack.co.zw"},
                        {"id": "m_reply", "direction": "inbound", "domain_name": "baobabstack.co.zw"},
                        {"id": "m_bounce", "direction": "inbound", "domain_name": "baobabstack.co.zw"},
                    ]
                },
            })
        if request.url.path == "/api/inboxes/messages/m_reply":
            return httpx.Response(200, json={
                "success": True,
                "data": {
                    "message": {
                        "id": "m_reply",
                        "from_email": "Jane Doe <jane@client.com>",
                        "subject": "Re: Quick question",
                        "text_content": "",
                        "html_content": "<p>Sounds <b>great</b>!</p>",
                        "message_id": "<r1@client.com>",
                        "in_reply_to": "<s1@baobabstack.co.zw>",
                        "thread_id": "thr_1",
                        "received_at": "2026-12-30T10:00:00Z",
                    }
                },
            })
        if request.url.path == "/api/inboxes/messages/m_bounce":
            return httpx.Response(200, json={
                "success": True,
                "data": {
                    "message": {
                        "id": "m_bounce",
                        "from_email": "MAILER-DAEMON@mx.example.com",
                        "subject": "Delivery Status Notification (Failure)",
                        "text_content": "User unknown",
                        "received_at": "2026-12-30T10:01:00Z",
                    }
                },
            })
        return httpx.Response(404)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        "sellbird.integrations.baobabmail.httpx.AsyncClient",
        lambda *a, **kw: real_client(*a, transport=httpx.MockTransport(handler), **kw),
    )

    provider = BaobabMailProvider(_make_config(), _make_env())
    replies = await provider.get_replies(limit=10)
    assert len(replies) == 2
    assert replies[0].provider_id == "m_reply"
    assert replies[0].from_email == "jane@client.com"
    assert "Sounds great" in replies[0].body
    assert replies[0].is_bounce is False
    assert replies[0].in_reply_to == "<s1@baobabstack.co.zw>"
    assert replies[1].provider_id == "m_bounce"
    assert replies[1].is_bounce is True


@pytest.mark.asyncio
async def test_get_replies_raises_on_auth_failure(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": "Sending-only key"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        "sellbird.integrations.baobabmail.httpx.AsyncClient",
        lambda *a, **kw: real_client(*a, transport=httpx.MockTransport(handler), **kw),
    )

    provider = BaobabMailProvider(_make_config(), _make_env())
    with pytest.raises(BaobabMailReadError, match="Full Access"):
        await provider.get_replies()


@pytest.mark.asyncio
async def test_test_connection_200_and_403(monkeypatch):
    real_client = httpx.AsyncClient
    provider = BaobabMailProvider(_make_config(), _make_env())

    monkeypatch.setattr(
        "sellbird.integrations.baobabmail.httpx.AsyncClient",
        lambda *a, **kw: real_client(
            *a,
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200,
                    json={"data": {"inboxes": [{"address": "*@baobabstack.co.zw", "domain_name": "baobabstack.co.zw"}]}},
                )
            ),
            **kw,
        ),
    )
    ok, msg = await provider.test_connection()
    assert ok is True
    assert "baobabstack.co.zw" in msg

    monkeypatch.setattr(
        "sellbird.integrations.baobabmail.httpx.AsyncClient",
        lambda *a, **kw: real_client(
            *a,
            transport=httpx.MockTransport(lambda r: httpx.Response(403, json={"error": "Forbidden"})),
            **kw,
        ),
    )
    ok, msg = await provider.test_connection()
    assert ok is False
    assert "Full Access" in msg
