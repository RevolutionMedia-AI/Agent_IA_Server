"""Transactional acceptance of an invitation stored in PostgreSQL.

The caller must exchange the token with POST, not a GET link: mail security
scanners commonly follow links automatically.
"""
import hashlib
import secrets
import uuid

from STT_server.db import get_conn
from STT_server.routes.auth import hash_password
from STT_server.services.invitation_email import is_internal_email


class InvalidInvitation(ValueError):
    pass


def accept_invitation(token: str, password: str | None = None) -> dict:
    """Consume one unexpired token and create its user and membership atomically."""
    if not isinstance(token, str) or not 20 <= len(token) <= 256:
        raise InvalidInvitation("Invalid or expired invitation")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    user_id = f"user-{uuid.uuid4().hex}"
    session_token = secrets.token_urlsafe(32)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE organization_invitations SET accepted_at = NOW() "
                "WHERE token_hash = %s AND accepted_at IS NULL AND expires_at > NOW() "
                "RETURNING email, name, company_name, organization_id, role",
                (token_hash,),
            )
            invitation = cur.fetchone()
            if not invitation:
                raise InvalidInvitation("Invalid or expired invitation")
            email = invitation["email"].strip().lower()
            internal = is_internal_email(email)
            org_id = invitation["organization_id"]
            if internal != bool(org_id) or (not internal and invitation["role"] != "owner"):
                raise InvalidInvitation("Invalid invitation configuration")
            # Serialize acceptances of different invitations for the same email.
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (email,))
            cur.execute("SELECT id FROM users WHERE lower(email) = %s", (email,))
            if cur.fetchone():
                raise InvalidInvitation("Email is already registered")
            # Only perform the expensive password hash after the token and
            # invitation have been validated; random tokens cannot trigger it.
            password_hash = hash_password(password if password is not None else secrets.token_urlsafe(48))
            cur.execute(
                "INSERT INTO users (id, name, email, password, role) VALUES (%s, %s, %s, %s, 'user')",
                (user_id, invitation["name"], email, password_hash),
            )
            if not org_id:
                org_id = f"org-{uuid.uuid4().hex}"
                cur.execute("INSERT INTO organizations (id, name, resource_owner_user_id) VALUES (%s, %s, %s)",
                            (org_id, invitation["company_name"], user_id))
            cur.execute(
                "INSERT INTO organization_memberships (organization_id, user_id, role) VALUES (%s, %s, %s)",
                (org_id, user_id, invitation["role"]),
            )
            cur.execute(
                "INSERT INTO auth_sessions (token, user_id, email, expires_at) "
                "VALUES (%s, %s, %s, NOW() + INTERVAL '7 days')",
                (session_token, user_id, email),
            )
    return {"access_token": session_token, "token_type": "bearer",
            "user": {"id": user_id, "name": invitation["name"], "email": email},
            "organization_id": org_id}
