"""Resolve an individual member and the legacy owner of organization data.

Request authorization uses these helpers to enforce permissions while keeping
principal_id separate from resource_owner_id.
"""
from dataclasses import dataclass

from STT_server.db import get_conn
import hashlib


class OrganizationAccessError(Exception):
    """The caller has no unambiguous organization with an isolated owner."""


class OrganizationPermissionError(Exception):
    """The organization role does not allow the requested operation."""


@dataclass(frozen=True)
class OrganizationAccess:
    principal_id: str
    organization_id: str
    resource_owner_id: str
    role: str


# Permissions are checked against explicit operations, not HTTP verbs: some
# GET endpoints start OAuth and some POST endpoints only preview data.
ROLE_PERMISSIONS = {
    "owner": frozenset({"agents:read", "agents:write", "calls:read", "calls:write",
                        "integrations:read", "integrations:write", "team:invite"}),
    "manager": frozenset({"agents:read", "agents:write", "calls:read", "calls:write",
                          "integrations:read", "integrations:write"}),
    "qa_lead": frozenset({"agents:read", "calls:read", "integrations:read"}),
    "operator": frozenset({"agents:read", "calls:read"}),
}


def require_permission(access: OrganizationAccess, permission: str) -> None:
    """Reject unknown roles and operations rather than granting implicit access."""
    if permission not in ROLE_PERMISSIONS.get(access.role, frozenset()):
        raise OrganizationPermissionError("Insufficient organization permissions")


def resource_permission(path: str, method: str) -> str | None:
    """Identify organization resources; account settings retain individual scope.

    OAuth callbacks and provider webhooks authenticate independently and do
    not use the user-session dependency. OAuth initiation is a write even
    though it uses GET.
    """
    path = path.rstrip("/") or "/"
    method = method.upper()
    # Production exposes the API router at root; the development proxy may
    # present an /api prefix. Normalize both forms for the same policy.
    if any(path == p or path.startswith(p + "/") for p in (
        "/agents", "/tools", "/campaigns", "/integrations", "/settings",
        "/dashboard", "/usage", "/numbers", "/phone-numbers", "/twilio-credentials",
        "/providers", "/tts",
    )):
        path = "/api" + path
    if path.startswith("/api/agents/") and "/integrations/" in path:
        resource = "integrations"
    elif path == "/api/agents" or path.startswith("/api/agents/") or path == "/api/tools" or path.startswith("/api/tools/") or path == "/api/campaigns" or path.startswith("/api/providers/") or path.startswith("/api/tts/"):
        resource = "agents"
    elif path == "/api/integrations" or path.startswith("/api/integrations/") or path == "/api/settings/api-keys" or path.startswith("/api/settings/api-keys/"):
        resource = "integrations"
    elif path in {"/api/dashboard/stats", "/api/usage", "/sessions", "/tenants", "/api/numbers", "/api/phone-numbers", "/api/twilio-credentials"} or any(path.startswith(prefix) for prefix in ("/sessions/", "/tenants/", "/api/phone-numbers/", "/api/twilio-credentials/")):
        resource = "calls"
    else:
        return None
    operation = "read" if method in {"GET", "HEAD"} and not path.endswith("/oauth/start") else "write"
    # Revealing an API key is an administrative operation.
    if path.startswith("/api/settings/api-keys/") and path.endswith("/value"):
        operation = "write"
    return f"{resource}:{operation}"


def resolve_organization_access(principal_id: str) -> OrganizationAccess:
    """Fail closed for missing, ambiguous, shared, or orphaned ownership."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT m.organization_id, m.role, o.resource_owner_user_id, "
                "(SELECT count(*) FROM organizations other "
                " WHERE other.resource_owner_user_id = o.resource_owner_user_id) AS owner_organizations, "
                "EXISTS (SELECT 1 FROM organization_memberships owner_membership "
                " WHERE owner_membership.organization_id = o.id "
                " AND owner_membership.user_id = o.resource_owner_user_id) AS owner_is_member "
                "FROM organization_memberships m JOIN organizations o ON o.id = m.organization_id "
                "WHERE m.user_id = %s",
                (principal_id,),
            )
            rows = cur.fetchall()
    if len(rows) != 1:
        raise OrganizationAccessError("User must belong to exactly one organization")
    row = rows[0]
    if not row["resource_owner_user_id"] or row["owner_organizations"] != 1 or not row["owner_is_member"]:
        raise OrganizationAccessError("Organization data ownership is not uniquely configured")
    if row["role"] not in {"owner", "manager", "qa_lead", "operator"}:
        raise OrganizationAccessError("Unknown organization role")
    return OrganizationAccess(principal_id, row["organization_id"], row["resource_owner_user_id"], row["role"])


def create_personal_account(user: dict) -> None:
    """Create a user and its organization together, serializing email claims."""
    user_id, name, email = user["id"], user["name"], user["email"].strip().lower()
    organization_id = "legacy-" + hashlib.md5(user_id.encode(), usedforsecurity=False).hexdigest()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (email,))
            cur.execute("SELECT 1 FROM users WHERE lower(email) = %s", (email,))
            if cur.fetchone():
                raise ValueError("Email is already registered")
            cur.execute("INSERT INTO users (id, name, email, password, role) VALUES (%s, %s, %s, %s, 'user')",
                        (user_id, name, email, user["password"]))
            cur.execute("INSERT INTO organizations (id, name, resource_owner_user_id) VALUES (%s, %s, %s)",
                        (organization_id, name.strip() or user_id, user_id))
            cur.execute("INSERT INTO organization_memberships (organization_id, user_id, role) VALUES (%s, %s, 'owner')",
                        (organization_id, user_id))
