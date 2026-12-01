import httpx
import pytest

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
        internal=True, invitation_id="123")
    request = captured["request"]
    assert request.headers["idempotency-key"] == "invitation/123"
    assert b"&lt;script&gt;" in request.content
    assert b"Revolution Media team" in request.content


@pytest.mark.asyncio
async def test_rejects_insecure_invitation_link():
    with pytest.raises(ValueError):
        await send_invitation_email(api_key="key", sender="a@example.com", recipient="b@example.com",
            name="User", link="http://example.com/accept", internal=False, invitation_id="123")
