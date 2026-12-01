import httpx
import pytest
import base64
import json

from STT_server.services.invitation_email import is_internal_email, send_invitation_email


@pytest.mark.parametrize("email,expected", [
    ("person@RevolutionMedia.AI", True),
    (" person@revolutionmedia.ai ", True),
    ("person@revolutionmedia.ai.example.com", False),
    ("person@other.com", False),
    ("@revolutionmedia.ai", False),
    ("a@b@revolutionmedia.ai", False),
])
def test_domain_is_exact(email, expected):
    assert is_internal_email(email) is expected


@pytest.mark.asyncio
async def test_resend_payload_escapes_name_and_uses_idempotency(monkeypatch):
    captured = {}

    async def handler(request):
        captured["request"] = request
        return httpx.Response(200, json={"id": "sent"})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(handler)))
    await send_invitation_email(api_key="key", sender="Sender <a@example.com>",
        recipient="b@example.com", name="<script>", link="https://example.com/accept?token=abc",
        internal=True, invitation_id="123", role="qa_lead", organization_name='R & D',
        inviter_name='Admin <Leader>')
    request = captured["request"]
    assert request.headers["idempotency-key"] == "invitation/123"
    assert b"&lt;script&gt;" in request.content
    assert b"Revolution Media team" in request.content
    payload = json.loads(request.content)
    assert "QA Lead" in payload["html"] and "QA Lead" in payload["text"]
    assert "R &amp; D" in payload["html"]
    assert "Admin &lt;Leader&gt;" in payload["html"]
    assert 'cid:revolution-logo' in payload["html"]
    attachment = payload["attachments"][0]
    assert attachment["content_id"] == "revolution-logo"
    assert base64.b64decode(attachment["content"]).startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_external_invitation_includes_company_and_owner(monkeypatch):
    captured = {}
    async def handler(request):
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"id": "sent"})
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(handler)))
    await send_invitation_email(api_key="key", sender="a@example.com", recipient="b@example.com",
        name="Sam", link="https://example.com/accept#token=abc", internal=False, invitation_id="456",
        role="owner", organization_name="Blue & Co", inviter_name="Alex")
    assert "Blue &amp; Co" in captured["html"]
    assert "Owner" in captured["html"] and "Activate your account" in captured["html"]
    assert "Blue & Co" in captured["text"] and "Alex" in captured["text"]


@pytest.mark.asyncio
async def test_rejects_insecure_invitation_link():
    with pytest.raises(ValueError):
        await send_invitation_email(api_key="key", sender="a@example.com", recipient="b@example.com",
            name="User", link="http://example.com/accept", internal=False, invitation_id="123")
