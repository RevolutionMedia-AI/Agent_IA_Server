import base64
import hashlib
import hmac
from xml.etree import ElementTree

import pytest

from STT_server.services.media_stream_security import seal_stream_parameters, verify_stream_start


@pytest.mark.asyncio
async def test_stream_requires_signed_webhook_context_and_twilio_handshake(monkeypatch):
    from STT_server import db_agents, db_phone_numbers

    monkeypatch.setattr(db_phone_numbers, "find_by_number", lambda number: {"user_id": "owner"})
    monkeypatch.setattr(db_agents, "get_agent", lambda agent_id, owner: {"id": agent_id} if owner == "owner" else None)
    form = {"CallSid": "CA123", "AccountSid": "AC123", "To": "+15551234567"}
    xml = seal_stream_parameters('<Parameter name="agent_id" value="agent-1" />', form)
    params = {node.get("name"): node.get("value") for node in ElementTree.fromstring(f"<parameters>{xml}</parameters>")}
    start = {"callSid": form["CallSid"], "accountSid": form["AccountSid"], "customParameters": params}
    url, token = "https://example.test/media-stream", "twilio-token"
    signature = base64.b64encode(hmac.new(token.encode(), url.encode(), hashlib.sha1).digest()).decode()
    async def resolver(phone, account):
        return token, form["AccountSid"], "test", "number"
    assert await verify_stream_start(start, signature, "https://example.test", resolver)
    assert not await verify_stream_start(start, "invalid", "https://example.test", resolver)
    assert not await verify_stream_start({**start, "callSid": "CA-other"}, signature, "https://example.test", resolver)
    assert not await verify_stream_start({**start, "customParameters": {**params, "agent_id": "agent-other"}}, signature, "https://example.test", resolver)


def test_stream_rejects_agent_from_another_owner(monkeypatch):
    from STT_server import db_agents, db_phone_numbers

    monkeypatch.setattr(db_phone_numbers, "find_by_number", lambda number: {"user_id": "owner"})
    monkeypatch.setattr(db_agents, "get_agent", lambda agent_id, owner=None: None if owner else {"id": agent_id, "user_id": "other"})
    with pytest.raises(ValueError):
        seal_stream_parameters('<Parameter name="agent_id" value="foreign" />', {"CallSid": "CA123", "AccountSid": "AC123", "To": "+15551234567"})
