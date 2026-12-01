"""Bind Twilio's Media Stream handshake and start message to a voice webhook."""
import hashlib
import hmac
import json
import time
from xml.etree import ElementTree

from STT_server.adapters.twilio_api import validate_twilio_signature
from STT_server.security.credentials import _fernet_cache, _get_fernet


def _digest(timestamp, call_sid, account_sid, params):
    _get_fernet()
    key = _fernet_cache["key"].encode("ascii")
    message = json.dumps([timestamp, call_sid, account_sid, params], sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hmac.new(key, b"voice-media-stream-v1:" + message, hashlib.sha256).hexdigest()


def validate_webhook_scope(called_to: str, agent_id: str | None, tenant_id: str | None) -> bool:
    """A signed Twilio webhook may select only resources of the number owner."""
    from STT_server.db_phone_numbers import find_by_number
    from STT_server.db_agents import get_agent
    from STT_server.domain.tenant import tenant_store
    number = find_by_number(called_to)
    owner = number.get("user_id") if number else None
    if not owner:
        return False
    if agent_id and not get_agent(agent_id, owner) and get_agent(agent_id):
        return False
    if tenant_id:
        tenant = tenant_store.get(tenant_id)
        if tenant is None or getattr(tenant, "user_id", None) != owner:
            return False
    return True


def seal_stream_parameters(parameters: str, form: dict) -> str:
    """Attach a short-lived MAC to exactly the parameters issued by the webhook."""
    root = ElementTree.fromstring(f"<parameters>{parameters}</parameters>")
    pairs = [(node.get("name"), node.get("value")) for node in root]
    if any(not name or value is None for name, value in pairs) or len(dict(pairs)) != len(pairs):
        raise ValueError("Invalid stream parameters")
    params = dict(pairs)
    if "stream_to" in params or "stream_auth" in params:
        raise ValueError("Reserved stream parameter")
    call_sid = (form.get("CallSid") or "").strip()
    account_sid = (form.get("AccountSid") or "").strip()
    called_to = (form.get("To") or form.get("to") or "").strip()
    if not call_sid or not account_sid or not called_to:
        raise ValueError("Missing Twilio call identity")
    from STT_server.db_phone_numbers import find_by_number
    from STT_server.db_agents import get_agent
    from STT_server.domain.tenant import tenant_store
    number = find_by_number(called_to)
    owner = number.get("user_id") if number else None
    if not owner:
        raise ValueError("The called number has no owner")
    if params.get("agent_id") and not get_agent(params["agent_id"], owner):
        if get_agent(params["agent_id"]):
            raise ValueError("Agent does not belong to the called number owner")
        # A removed agent can no longer supply any configuration. Resume the
        # call without it instead of passing an unresolved identifier onward.
        params.pop("agent_id")
        for node in list(root):
            if node.get("name") == "agent_id":
                root.remove(node)
    if params.get("tenant_id"):
        tenant = tenant_store.get(params["tenant_id"])
        if tenant is None or getattr(tenant, "user_id", None) != owner:
            raise ValueError("Tenant does not belong to the called number owner")
    params["stream_to"] = called_to
    timestamp = str(int(time.time()))
    signature = _digest(timestamp, call_sid, account_sid, params)
    ElementTree.SubElement(root, "Parameter", name="stream_to", value=called_to)
    ElementTree.SubElement(root, "Parameter", name="stream_auth", value=f"{timestamp}.{signature}")
    return "".join(ElementTree.tostring(node, encoding="unicode", short_empty_elements=True) for node in root)


async def verify_stream_start(start: dict, signature: str, public_url: str, resolve_credential) -> bool:
    """Verify webhook-issued parameters and Twilio's signed WebSocket handshake."""
    params = start.get("customParameters")
    if not isinstance(params, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in params.items()):
        return False
    params = dict(params)
    authorization = params.pop("stream_auth", "")
    try:
        timestamp, mac = authorization.split(".", 1)
        age = time.time() - int(timestamp)
        if age < -60 or age > 900:
            return False
        call_sid, account_sid = start.get("callSid"), start.get("accountSid")
        if not call_sid or not account_sid or not params.get("stream_to"):
            return False
        if not hmac.compare_digest(_digest(timestamp, call_sid, account_sid, params), mac):
            return False
        token, resolved_sid, _, _ = await resolve_credential(params["stream_to"], account_sid)
        if not token or (resolved_sid and not hmac.compare_digest(resolved_sid, account_sid)):
            return False
        url = public_url.rstrip("/") + "/media-stream"
        websocket_url = url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        return bool(signature) and any(validate_twilio_signature(token, candidate, signature, {}) for candidate in (url, url + "/", websocket_url, websocket_url + "/"))
    except (ValueError, TypeError, KeyError):
        return False
