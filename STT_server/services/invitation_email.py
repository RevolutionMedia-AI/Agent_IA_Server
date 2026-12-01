"""Email formatting and transport for organization invitations.

Callers must persist a hash of the token and enforce its expiry and single use.
"""
from html import escape
from urllib.parse import urlsplit

import httpx


def is_internal_email(email: str) -> bool:
    """Match the complete domain, ignoring case and surrounding whitespace."""
    local, sep, domain = email.strip().rpartition("@")
    return bool(sep and local and "@" not in local and domain.lower() == "revolutionmedia.ai")


async def send_invitation_email(*, api_key: str, sender: str, recipient: str,
                                name: str, link: str, internal: bool,
                                invitation_id: str) -> None:
    """Send via Resend; raise on configuration, network or delivery API errors."""
    if not api_key or not sender or not invitation_id:
        raise ValueError("Resend configuration is incomplete")
    parsed = urlsplit(link)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError("Invitation URL must use HTTPS")
    context = ("You have been invited to join the Revolution Media team."
               if internal else "You have been invited to activate your new company account.")
    html = (f"<p>Hello {escape(name)},</p><p>{context}</p>"
            f'<p><a href="{escape(link, quote=True)}">Accept invitation</a></p>'
            "<p>This link expires and can only be used once.</p>")
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}",
                     "Idempotency-Key": f"invitation/{invitation_id}"},
            json={"from": sender, "to": [recipient],
                  "subject": "Your VoiceMedia.ai invitation", "html": html},
        )
        response.raise_for_status()
