"""Organization team and invitation endpoints."""
import hashlib
import os
import re
import secrets
import uuid
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from STT_server.db import get_conn, is_postgres
from STT_server.routes.api import _ADMIN_USER_IDS, require_auth
from STT_server.services.organization_access import OrganizationAccessError, resolve_organization_access
from STT_server.services.invitation_acceptance import InvalidInvitation, accept_invitation
from STT_server.services.invitation_email import is_internal_email, send_invitation_email

team_router = APIRouter(prefix="/team", tags=["Team"])
accept_router = APIRouter(prefix="/auth/invitations", tags=["Invitations"])
ROLES = {"owner", "manager", "qa_lead", "operator"}
EMAIL = re.compile(r"^[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+$")


class InviteRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(min_length=3, max_length=254)
    company_name: str = Field(default="", max_length=200)
    role: str = "operator"


class AcceptRequest(BaseModel):
    token: str = Field(min_length=20, max_length=256)
    password: str = Field(min_length=12, max_length=256)


def _can_invite(auth: dict, access) -> bool:
    """Use configured admins or, when unset, the provisioned bootstrap admin."""
    if access.role != "owner" or not is_internal_email(auth.get("email", "")):
        return False
    if auth["user_id"] in _ADMIN_USER_IDS:
        return True
    # Registration never chooses this fixed id. Require the stored admin role
    # as well; an explicitly configured (even empty) allowlist remains final.
    if "ADMIN_USER_IDS" in os.environ or auth["user_id"] != "user-admin-001":
        return False
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT role, email FROM users WHERE id = %s", (auth["user_id"],))
            user = cur.fetchone()
    return bool(user and user["role"] == "admin" and is_internal_email(user["email"]))


@team_router.get("")
def list_team(auth: dict = Depends(require_auth)):
    if not is_postgres():
        raise HTTPException(503, "Team management requires PostgreSQL")
    try:
        access = resolve_organization_access(auth["user_id"])
    except OrganizationAccessError as exc:
        raise HTTPException(403, str(exc)) from exc
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT u.name, u.email, m.role FROM organization_memberships m JOIN users u ON u.id = m.user_id WHERE m.organization_id = %s ORDER BY m.created_at, u.id", (access.organization_id,))
            members = [dict(row) for row in cur.fetchall()]
    return {"members": members, "can_invite": _can_invite(auth, access)}


@team_router.post("/invitations", status_code=201)
async def invite(body: InviteRequest, auth: dict = Depends(require_auth)):
    if not is_postgres():
        raise HTTPException(503, "Invitations require PostgreSQL")
    try:
        access = resolve_organization_access(auth["user_id"])
    except OrganizationAccessError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not _can_invite(auth, access):
        raise HTTPException(403, "This account is not authorized to invite users")
    name, email = body.name.strip(), body.email.strip().lower()
    company = body.company_name.strip()
    internal = is_internal_email(email)
    if not name or not EMAIL.fullmatch(email):
        raise HTTPException(422, "Enter a valid name and email address")
    if internal and body.role not in ROLES:
        raise HTTPException(422, "Invalid role")
    if not internal and not company:
        raise HTTPException(422, "Company name is required")

    origin = os.environ.get("FRONTEND_ORIGIN", "").strip().rstrip("/")
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or not parsed.hostname or parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise HTTPException(503, "FRONTEND_ORIGIN must be an HTTPS origin")
    key, sender = os.environ.get("RESEND_API_KEY", ""), os.environ.get("RESEND_FROM", "")
    if not key or not sender:
        raise HTTPException(503, "Email service is not configured")

    invite_id, token = uuid.uuid4().hex, secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT u.name AS inviter_name, o.name AS organization_name FROM users u JOIN organizations o ON o.id = %s WHERE u.id = %s", (access.organization_id, auth["user_id"]))
            invitation_context = cur.fetchone()
            if not invitation_context:
                raise HTTPException(403, "Inviting account or organization was not found")
            cur.execute("SELECT 1 FROM users WHERE lower(email) = %s", (email,))
            if cur.fetchone():
                raise HTTPException(409, "Email is already registered")
            cur.execute("INSERT INTO organization_invitations (id, token_hash, email, name, company_name, organization_id, role, invited_by, expires_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW() + INTERVAL '24 hours')", (invite_id, token_hash, email, name, None if internal else company, access.organization_id if internal else None, body.role if internal else "owner", auth["user_id"]))
    try:
        await send_invitation_email(api_key=key, sender=sender, recipient=email, name=name,
            link=f"{origin}/accept-invitation#token={token}", internal=internal, invitation_id=invite_id,
            role=body.role if internal else "owner", organization_name=invitation_context["organization_name"] if internal else company,
            inviter_name=invitation_context["inviter_name"])
    except (httpx.HTTPError, ValueError, OSError):
        # If delivery is uncertain, invalidate the link rather than return a
        # failure while leaving an undisclosed usable credential behind.
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM organization_invitations WHERE id = %s AND accepted_at IS NULL", (invite_id,))
        raise HTTPException(502, "Invitation email could not be sent")
    return {"message": "Invitation sent"}


@accept_router.post("/accept")
def accept(body: AcceptRequest):
    if not is_postgres():
        raise HTTPException(503, "Invitations require PostgreSQL")
    try:
        return accept_invitation(body.token, body.password)
    except InvalidInvitation as exc:
        raise HTTPException(400, str(exc)) from exc
