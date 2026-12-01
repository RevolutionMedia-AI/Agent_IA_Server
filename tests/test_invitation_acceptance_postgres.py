"""Integration checks; set INVITATION_TEST_DATABASE_URL to a disposable database."""
import hashlib
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest

from STT_server.services import invitation_acceptance as acceptance


@pytest.fixture
def invitation_db(monkeypatch):
    dsn = os.getenv("INVITATION_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("INVITATION_TEST_DATABASE_URL is not configured")
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from psycopg2 import sql

    schema = "invite_test_" + uuid.uuid4().hex
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(sql.SQL("CREATE SCHEMA {} ").format(sql.Identifier(schema)))

    @contextmanager
    def connection():
        conn = psycopg2.connect(dsn, cursor_factory=RealDictCursor)
        try:
            with conn.cursor() as cur:
                cur.execute(sql.SQL("SET search_path TO {} ").format(sql.Identifier(schema)))
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    monkeypatch.setattr(acceptance, "get_conn", connection)
    monkeypatch.setattr(acceptance, "hash_password", lambda _: "test-only-hash")
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE users (id text primary key, name text not null, email text unique not null, password text not null, role text not null)")
            cur.execute("CREATE TABLE auth_sessions (token text primary key, user_id text references users(id), email text, expires_at timestamptz)")
            migration = Path(__file__).resolve().parents[1] / "db/migrations/034_organizations_invitations.sql"
            cur.execute(migration.read_text(encoding="utf-8"))
            migration = Path(__file__).resolve().parents[1] / "db/migrations/035_organization_legacy_owners.sql"
            cur.execute(migration.read_text(encoding="utf-8"))
            cur.execute("INSERT INTO users VALUES ('inviter', 'Admin', 'admin@revolutionmedia.ai', 'x', 'admin')")
    yield connection
    with admin.cursor() as cur:
        cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
    admin.close()


def add_invite(connection, token, email, company):
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO organization_invitations (id, token_hash, email, name, company_name, role, invited_by, expires_at) VALUES (%s, %s, %s, 'Invited', %s, 'owner', 'inviter', NOW() + INTERVAL '1 day')", (uuid.uuid4().hex, hashlib.sha256(token.encode()).hexdigest(), email, company))


def test_concurrent_acceptance_consumes_token_once(invitation_db):
    token = "a" * 40
    add_invite(invitation_db, token, "one@example.com", "One")

    def accept():
        try:
            return acceptance.accept_invitation(token)
        except acceptance.InvalidInvitation:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: accept(), range(2)))
    assert sum(result is not None for result in results) == 1
    with invitation_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) AS n FROM organization_memberships")
            assert cur.fetchone()["n"] == 1


def test_external_invitations_create_separate_organizations(invitation_db):
    add_invite(invitation_db, "b" * 40, "one@example.com", "One")
    add_invite(invitation_db, "c" * 40, "two@example.com", "Two")
    first = acceptance.accept_invitation("b" * 40)
    second = acceptance.accept_invitation("c" * 40)
    assert first["organization_id"] != second["organization_id"]
    with invitation_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM organization_memberships WHERE organization_id = %s", (first["organization_id"],))
            assert [row["user_id"] for row in cur.fetchall()] == [first["user"]["id"]]


def test_legacy_accounts_remain_separate_after_reapplying_migration(invitation_db):
    migration = Path(__file__).resolve().parents[1] / "db/migrations/035_organization_legacy_owners.sql"
    with invitation_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO users VALUES ('another', 'Another', 'other@revolutionmedia.ai', 'x', 'user')")
            cur.execute(migration.read_text(encoding="utf-8"))
            cur.execute(migration.read_text(encoding="utf-8"))
            cur.execute("SELECT organization_id, user_id FROM organization_memberships ORDER BY user_id")
            rows = cur.fetchall()
            assert len(rows) == 2
            assert rows[0]["organization_id"] != rows[1]["organization_id"]


def test_bootstrap_owner_can_invite_only_when_allowlist_is_unset(invitation_db, monkeypatch):
    from STT_server.routes import invitations
    from STT_server.services.organization_access import OrganizationAccess

    monkeypatch.setattr(invitations, "get_conn", invitation_db)
    monkeypatch.setattr(invitations, "_ADMIN_USER_IDS", frozenset())
    monkeypatch.delenv("ADMIN_USER_IDS", raising=False)
    with invitation_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO users VALUES ('user-admin-001', 'Admin', 'bootstrap@revolutionmedia.ai', 'x', 'admin')")
    auth = {"user_id": "user-admin-001", "email": "bootstrap@revolutionmedia.ai"}
    owner = OrganizationAccess("user-admin-001", "org", "user-admin-001", "owner")
    assert invitations._can_invite(auth, owner)
    assert not invitations._can_invite(auth, OrganizationAccess("user-admin-001", "org", "user-admin-001", "operator"))
    monkeypatch.setenv("ADMIN_USER_IDS", "")
    assert not invitations._can_invite(auth, owner)
    monkeypatch.delenv("ADMIN_USER_IDS")
    with invitation_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET role = 'user' WHERE id = 'user-admin-001'")
    assert not invitations._can_invite(auth, owner)


@pytest.mark.asyncio
async def test_invitation_endpoints_and_organization_scope(invitation_db, monkeypatch):
    from urllib.parse import parse_qs, urlsplit
    import httpx
    from fastapi import Depends, FastAPI
    from STT_server import db_users
    from STT_server.routes import api, invitations

    monkeypatch.setattr(api, "is_postgres", lambda: True)
    monkeypatch.setattr(invitations, "is_postgres", lambda: True)
    monkeypatch.setattr(api, "_ADMIN_USER_IDS", frozenset({"inviter"}))
    monkeypatch.setattr(invitations, "_ADMIN_USER_IDS", frozenset({"inviter"}))
    monkeypatch.setenv("FRONTEND_ORIGIN", "https://frontend.example")
    monkeypatch.setenv("RESEND_API_KEY", "test")
    monkeypatch.setenv("RESEND_FROM", "Invites <invites@example.com>")
    sent = []

    async def fake_send(**kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(invitations, "send_invitation_email", fake_send)

    def sessions():
        with invitation_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT token, user_id, email, expires_at FROM auth_sessions")
                return {r["token"]: {"user_id": r["user_id"], "email": r["email"], "expires_at": r["expires_at"].isoformat()} for r in cur.fetchall()}

    monkeypatch.setattr(db_users, "load_sessions", sessions)
    monkeypatch.setattr("STT_server.services.organization_access.get_conn", invitation_db)
    monkeypatch.setattr(invitations, "get_conn", invitation_db)
    with invitation_db() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO organizations (id, name, resource_owner_user_id) VALUES ('internal', 'Revolution', 'inviter')")
            cur.execute("INSERT INTO organization_memberships (organization_id, user_id, role) VALUES ('internal', 'inviter', 'owner')")
            cur.execute("INSERT INTO auth_sessions VALUES ('admin-token', 'inviter', 'admin@revolutionmedia.ai', NOW() + INTERVAL '1 day')")

    app = FastAPI()
    app.include_router(invitations.team_router)
    app.include_router(invitations.accept_router)

    @app.get('/agents')
    def scoped(auth: dict = Depends(api.require_auth)):
        return {"resource_owner": auth["user_id"], "principal": auth.get("principal_user_id")}

    @app.post('/agents')
    def write_scoped(auth: dict = Depends(api.require_auth)):
        return {"resource_owner": auth["user_id"]}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        headers = {"Authorization": "Bearer admin-token"}
        response = await client.post('/team/invitations', headers=headers, json={"name": "Member", "email": "member@RevolutionMedia.ai", "role": "operator"})
        assert response.status_code == 201, response.text
        assert sent[-1]["role"] == "operator" and sent[-1]["organization_name"] == "Revolution"
        assert sent[-1]["inviter_name"] == "Admin"
        token = parse_qs(urlsplit(sent[-1]['link']).fragment)['token'][0]
        response = await client.post('/auth/invitations/accept', json={"token": token, "password": "long-password-123"})
        assert response.status_code == 200, response.text
        member_session = response.json()['access_token']
        assert (await client.post('/auth/invitations/accept', json={"token": token, "password": "long-password-123"})).status_code == 400
        response = await client.get('/agents', headers={"Authorization": f"Bearer {member_session}"})
        assert response.json()['resource_owner'] == 'inviter'
        response = await client.post('/agents', headers={"Authorization": f"Bearer {member_session}"})
        assert response.status_code == 403
        response = await client.post('/team/invitations', headers=headers, json={"name": "Customer", "email": "client@example.com", "company_name": "Client"})
        assert response.status_code == 201, response.text
        assert sent[-1]["role"] == "owner" and sent[-1]["organization_name"] == "Client"
        token = parse_qs(urlsplit(sent[-1]['link']).fragment)['token'][0]
        response = await client.post('/auth/invitations/accept', json={"token": token, "password": "long-password-123"})
        client_user = response.json()['user']['id']
        client_session = response.json()['access_token']
        response = await client.get('/agents', headers={"Authorization": f"Bearer {client_session}"})
        assert response.json()['resource_owner'] == client_user
