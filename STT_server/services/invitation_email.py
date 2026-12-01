"""Email formatting and transport for organization invitations.

Callers must persist a hash of the token and enforce its expiry and single use.
"""
from html import escape
import base64
from pathlib import Path
from string import Template
from urllib.parse import urlsplit

import httpx

_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"
_ROLE_LABELS = {"owner": "Owner", "manager": "Manager", "qa_lead": "QA Lead", "operator": "Operator"}


def is_internal_email(email: str) -> bool:
    """Match the complete domain, ignoring case and surrounding whitespace."""
    local, sep, domain = email.strip().rpartition("@")
    return bool(sep and local and "@" not in local and domain.lower() == "revolutionmedia.ai")


async def send_invitation_email(*, api_key: str, sender: str, recipient: str,
                                name: str, link: str, internal: bool,
                                invitation_id: str, role: str = "owner",
                                organization_name: str = "Revolution Media",
                                inviter_name: str = "Revolution Media") -> None:
    """Send via Resend; raise on configuration, network or delivery API errors."""
    if not api_key or not sender or not invitation_id:
        raise ValueError("Resend configuration is incomplete")
    parsed = urlsplit(link)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError("Invitation URL must use HTTPS")
    role_label = _ROLE_LABELS.get(role)
    if not role_label:
        raise ValueError("Invalid invitation role")
    context = ("You have been invited to join the Revolution Media team. Accept your invitation to get started."
               if internal else "You have been invited to activate your new company account. Accept your invitation to get started.")
    button = "Join the team" if internal else "Activate your account"
    values = {
        "preheader": "Your invitation is ready. Review your account details and get started.",
        "eyebrow": "Your team invitation" if internal else "Your company account",
        "headline": "Welcome to the team." if internal else "Your workspace awaits.",
        "name": name, "introduction": context, "inviter_name": inviter_name,
        "recipient": recipient, "organization_name": organization_name,
        "role_label": role_label, "button_label": button, "link": link,
    }
    template = Template((_TEMPLATE_DIR / "invitation.html").read_text(encoding="utf-8"))
    html = template.substitute({key: escape(value, quote=True) for key, value in values.items()})
    text_body = (f"Hi {name},\n\n{context}\n\nInvited by: {inviter_name}\n"
                 f"Email: {recipient}\nOrganization: {organization_name}\nRole: {role_label}\n\n"
                 f"{button}: {link}\n\nThis invitation expires in 24 hours and can be used once. "
                 "If you were not expecting it, you can ignore this email.")
    logo = base64.b64encode((_TEMPLATE_DIR / "invitation-logo.png").read_bytes()).decode("ascii")
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}",
                     "Idempotency-Key": f"invitation/{invitation_id}"},
            json={"from": sender, "to": [recipient],
                  "subject": "Your invitation to RevolutionMedia.AI", "html": html,
                  "text": text_body, "attachments": [{"filename": "revolution-logo.png",
                      "content": logo, "content_id": "revolution-logo"}]},
        )
        response.raise_for_status()
