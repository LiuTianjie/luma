"""Comprehensive RBAC, scoped API tokens, multi-user Passkey/SSO, and key-separation tests."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import secrets
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from starlette.websockets import WebSocketDisconnect

from luma.cli.main import main as cli_main
from luma.control import addon_auth, dashboard_auth, database, observe_sharing, rbac, server
from luma.control.state import mutate_state
from tests.test_dashboard_auth import (
    COOKIE,
    HAVE_WEBAUTHN,
    ORIGIN,
    DashboardAuthBase,
    SoftAuthenticator,
    b64url,
)


def _service_manifest(name: str, *, region: str = "global") -> str:
    return (
        f"name: {name}\n"
        f"image: nginx:alpine\n"
        f"region: {region}\n"
        f"exposure: none\n"
        f"port: 80\n"
    )


def _compose_body(name: str) -> dict:
    return {
        "sourceName": "luma.compose.yml",
        "manifest": (
            f"name: {name}\n"
            "region: global\n"
            "services:\n"
            "  web:\n"
            "    exposure: none\n"
            "    port: 80\n"
        ),
        "composeContent": "services:\n  web:\n    image: nginx:alpine\n",
    }


class RbacTestBase(DashboardAuthBase):
    def setUp(self):
        super().setUp()
        addon_auth.invalidate_verify_cache()

    def tearDown(self):
        addon_auth.invalidate_verify_cache()
        super().tearDown()

    def create_user(
        self,
        username: str,
        role: str,
        *,
        app_scopes: list[str] | None = None,
        display_name: str = "",
        email: str = "",
        headers: dict | None = None,
    ) -> dict:
        body: dict = {"username": username, "role": role}
        if app_scopes is not None:
            body["appScopes"] = app_scopes
        if display_name:
            body["displayName"] = display_name
        if email:
            body["email"] = email
        res = self.client.post("/v1/rbac/users", headers=headers or self.bearer(), json=body)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()["user"]

    def create_token(
        self,
        name: str,
        *,
        user_id: str = "",
        role: str = "",
        kind: str = "user",
        app_scopes: list[str] | None = None,
        permissions: list[str] | None = None,
        expires_in_days: float | None = None,
        headers: dict | None = None,
    ) -> tuple[str, dict]:
        body: dict = {"name": name, "kind": kind}
        if user_id:
            body["userId"] = user_id
        if role:
            body["role"] = role
        if app_scopes is not None:
            body["appScopes"] = app_scopes
        if permissions is not None:
            body["permissions"] = permissions
        if expires_in_days is not None:
            body["expiresInDays"] = expires_in_days
        res = self.client.post("/v1/rbac/tokens", headers=headers or self.bearer(), json=body)
        self.assertEqual(res.status_code, 200, res.text)
        payload = res.json()
        return payload["token"], payload["record"]

    def enroll_user_passkey(self, user_id: str, authenticator: SoftAuthenticator, name: str = "Device") -> tuple[str, dict]:
        invite = self.client.post(f"/v1/rbac/users/{user_id}/invite", headers=self.bearer(), json={"name": name})
        self.assertEqual(invite.status_code, 200, invite.text)
        enrollment = invite.json()["enrollment"]
        self.assertEqual(enrollment["userId"], user_id)
        self.assertTrue(enrollment["url"].endswith(f"#code={enrollment['token']}"))
        self.client.cookies.clear()
        opts = self.client.post(
            "/v1/auth/passkey/register/options",
            json={"enrollmentCode": enrollment["token"]},
        )
        self.assertEqual(opts.status_code, 200, opts.text)
        pub = opts.json()["publicKey"]
        verify = self.client.post(
            "/v1/auth/passkey/register/verify",
            headers={"Origin": ORIGIN},
            json={
                "challengeId": opts.json()["challengeId"],
                "credential": authenticator.create(pub),
            },
        )
        self.assertEqual(verify.status_code, 200, verify.text)
        return verify.cookies[COOKIE], verify.json()


class LegacyCompatibilityTests(RbacTestBase):
    def test_root_deploy_token_resolves_to_owner_principal(self):
        health = self.client.get("/v1/health").json()
        self.assertIn("rbac-v1", health["capabilities"])

        me = self.client.get("/v1/rbac/me", headers=self.bearer())
        self.assertEqual(me.status_code, 200, me.text)
        principal = me.json()["principal"]
        self.assertEqual(principal["id"], rbac.OWNER_USER_ID)
        self.assertEqual(principal["username"], "owner")
        self.assertEqual(principal["role"], "owner")
        self.assertEqual(principal["appScopes"], ["*"])
        self.assertEqual(principal["permissions"], ["*"])
        self.assertEqual(principal["authKind"], "root-token")
        self.assertEqual(principal["tokenId"], "")

        # Existing endpoints continue working identically with root deployToken.
        self.assertEqual(self.client.get("/v1/secrets", headers=self.bearer()).status_code, 200)
        self.assertEqual(self.client.post("/v1/auth/login/verify", headers=self.bearer(), json={}).status_code, 200)

    @unittest.skipUnless(HAVE_WEBAUTHN, "webauthn extra is not installed")
    def test_legacy_tables_auto_migrate_and_preserve_owner_user_handle(self):
        # 1. Seed a legacy passkey & fixed user_handle, then strip RBAC tables and user_id columns
        #    to faithfully recreate a pre-RBAC Control SQLite database.
        legacy_handle_bytes = b"\x42" * 32
        legacy_handle_b64 = b64url(legacy_handle_bytes)
        legacy_auth = SoftAuthenticator()

        # First obtain a real public_key by registering once, then rebuild the DB with legacy schema.
        pk_info = self.register(legacy_auth, name="Legacy Key")
        with database.transaction(immediate=False) as conn:
            pk_row = dict(conn.execute("SELECT * FROM dashboard_passkeys WHERE id=?", (pk_info["id"],)).fetchone())

        legacy_session_id = secrets.token_urlsafe(32)
        legacy_session_hash = hashlib.sha256(legacy_session_id.encode()).hexdigest()
        now = dashboard_auth._clock()

        with database.transaction(owner="test.simulate_legacy_schema") as conn:
            for tbl in (
                "rbac_api_tokens",
                "rbac_users",
                "dashboard_sessions",
                "dashboard_passkeys",
                "dashboard_auth_challenges",
                "dashboard_enrollments",
                "dashboard_auth_settings",
            ):
                conn.execute(f"DROP TABLE IF EXISTS {tbl}")
            # Create EXACT pre-RBAC tables (no user_id columns).
            conn.execute(
                "CREATE TABLE dashboard_sessions(id_hash TEXT PRIMARY KEY,public_id TEXT NOT NULL UNIQUE,"
                "method TEXT NOT NULL,passkey_id TEXT NOT NULL DEFAULT '',created_at REAL NOT NULL,"
                "last_seen_at REAL NOT NULL,expires_at REAL NOT NULL,user_agent TEXT NOT NULL DEFAULT '')"
            )
            conn.execute(
                "CREATE TABLE dashboard_passkeys(id TEXT PRIMARY KEY,name TEXT NOT NULL,public_key TEXT NOT NULL,"
                "sign_count INTEGER NOT NULL,transports TEXT NOT NULL,aaguid TEXT NOT NULL DEFAULT '',"
                "backed_up INTEGER NOT NULL DEFAULT 0,created_at REAL NOT NULL,last_used_at REAL)"
            )
            conn.execute(
                "CREATE TABLE dashboard_auth_challenges(id TEXT PRIMARY KEY,purpose TEXT NOT NULL,"
                "challenge TEXT NOT NULL,enrollment_hash TEXT NOT NULL DEFAULT '',created_at REAL NOT NULL,expires_at REAL NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE dashboard_enrollments(id_hash TEXT PRIMARY KEY,name TEXT NOT NULL DEFAULT '',"
                "created_at REAL NOT NULL,expires_at REAL NOT NULL)"
            )
            conn.execute("CREATE TABLE dashboard_auth_settings(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            conn.execute("INSERT INTO dashboard_auth_settings(key,value) VALUES('user_handle',?)", (legacy_handle_b64,))
            conn.execute(
                "INSERT INTO dashboard_passkeys(id,name,public_key,sign_count,transports,aaguid,backed_up,created_at,last_used_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    pk_row["id"],
                    pk_row["name"],
                    pk_row["public_key"],
                    pk_row["sign_count"],
                    pk_row["transports"],
                    pk_row["aaguid"],
                    pk_row["backed_up"],
                    pk_row["created_at"],
                    pk_row["last_used_at"],
                ),
            )
            conn.execute(
                "INSERT INTO dashboard_sessions(id_hash,public_id,method,passkey_id,created_at,last_seen_at,expires_at,user_agent) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (legacy_session_hash, "legacysess000001", "passkey", pk_row["id"], now, now, now + 3600, "LegacyUA"),
            )

        # 2. First read auto-migrates additively and legacy session works with zero re-enrollment!
        self.with_session(legacy_session_id)
        sess = self.client.get("/v1/auth/session")
        self.assertEqual(sess.status_code, 200, sess.text)
        self.assertEqual(sess.json()["principal"]["id"], rbac.OWNER_USER_ID)
        self.assertEqual(sess.json()["principal"]["role"], "owner")
        self.assertEqual(sess.json()["session"]["userId"], rbac.OWNER_USER_ID)
        self.assertEqual(self.client.get("/v1/secrets").status_code, 200)

        # 3. Existing legacy Passkey validates seamlessly on fresh sign-in!
        signed_in, _ = self.sign_in(legacy_auth)
        self.assertEqual(signed_in.status_code, 200, signed_in.text)
        self.assertEqual(signed_in.json()["principal"]["id"], rbac.OWNER_USER_ID)

        # 4. usr_owner keeps exact legacy WebAuthn user_handle bytes!
        owner_opts = self.client.post("/v1/auth/passkey/register/options", headers=self.bearer(), json={})
        self.assertEqual(owner_opts.status_code, 200, owner_opts.text)
        self.assertEqual(owner_opts.json()["publicKey"]["user"]["id"], legacy_handle_b64)

        # 5. Newly created users get distinct per-user WebAuthn user handles!
        alice = self.create_user("alice", "deployer", app_scopes=["bidai-*"])
        alice_invite = self.client.post(f"/v1/rbac/users/{alice['id']}/invite", headers=self.bearer(), json={}).json()
        self.client.cookies.clear()
        alice_opts = self.client.post(
            "/v1/auth/passkey/register/options",
            json={"enrollmentCode": alice_invite["enrollment"]["token"]},
        )
        self.assertEqual(alice_opts.status_code, 200, alice_opts.text)
        alice_handle = alice_opts.json()["publicKey"]["user"]["id"]
        self.assertNotEqual(alice_handle, legacy_handle_b64)
        self.assertEqual(len(base64.urlsafe_b64decode(alice_handle + "=" * (-len(alice_handle) % 4))), 32)


@unittest.skipUnless(HAVE_WEBAUTHN, "webauthn extra is not installed")
class MultiUserPasskeyTests(RbacTestBase):
    def test_multi_user_invite_enroll_signin_and_self_auth_scoping(self):
        owner_key = SoftAuthenticator()
        owner_pk = self.register(owner_key, name="Owner Key")
        owner_session = self.sign_in(owner_key)[0].cookies[COOKIE]

        alice = self.create_user("alice", "deployer", app_scopes=["bidai-*"], display_name="Alice")
        alice_key = SoftAuthenticator()
        alice_session, enroll_res = self.enroll_user_passkey(alice["id"], alice_key, name="Alice Laptop")
        self.assertEqual(enroll_res["principal"]["id"], alice["id"])
        self.assertEqual(enroll_res["principal"]["username"], "alice")
        self.assertEqual(enroll_res["principal"]["role"], "deployer")
        self.assertEqual(enroll_res["principal"]["appScopes"], ["bidai-*"])

        # Alice signs in with her passkey; session & /v1/rbac/me reflect Alice.
        signed_in, _ = self.sign_in(alice_key)
        self.assertEqual(signed_in.status_code, 200, signed_in.text)
        self.assertEqual(signed_in.json()["principal"]["username"], "alice")
        alice_session = signed_in.cookies[COOKIE]

        self.with_session(alice_session)
        me = self.client.get("/v1/rbac/me").json()["principal"]
        self.assertEqual(me["id"], alice["id"])
        self.assertEqual(me["authKind"], "session")

        # Alice only sees her own passkeys and sessions, never owner's.
        pks = self.client.get("/v1/auth/passkeys").json()["passkeys"]
        self.assertEqual(len(pks), 1)
        self.assertEqual(pks[0]["userId"], alice["id"])
        sessions = self.client.get("/v1/auth/sessions").json()["sessions"]
        self.assertTrue(all(s["userId"] == alice["id"] for s in sessions))

        # Alice cannot remove owner's passkey or toggle global requirePasskey.
        rem = self.client.post("/v1/auth/passkeys/remove", headers={"Origin": ORIGIN}, json={"id": owner_pk["id"]})
        self.assertEqual(rem.status_code, 403)
        self.assertEqual(rem.json()["errorInfo"]["code"], "forbidden")

        # Alice's browser session CAN create a self-only enrollment link (SecurityPage compatibility),
        # but CANNOT create one for another user or via a non-privileged API token.
        self_enroll = self.client.post("/v1/auth/enrollments", headers={"Origin": ORIGIN}, json={"name": "Alice Phone"})
        self.assertEqual(self_enroll.status_code, 200, self_enroll.text)
        self.assertIn("#code=", self_enroll.json()["url"])
        other_enroll = self.client.post(
            "/v1/auth/enrollments",
            headers={"Origin": ORIGIN},
            json={"name": "Hijack", "userId": rbac.OWNER_USER_ID},
        )
        self.assertEqual(other_enroll.status_code, 403)

        alice_api_tok, _ = self.create_token("alice-api-enroll-test", user_id=alice["id"], role="deployer")
        api_enroll = self.client.post("/v1/auth/enrollments", headers=self.bearer(alice_api_tok), json={})
        self.assertEqual(api_enroll.status_code, 403)

        # Find owner session ID and verify Alice cannot revoke it individually.
        self.with_session(owner_session)
        owner_sess_id = next(
            s["id"] for s in self.client.get("/v1/auth/sessions").json()["sessions"]
            if s["userId"] == rbac.OWNER_USER_ID
        )
        self.with_session(alice_session)
        rev_owner = self.client.post("/v1/auth/sessions/revoke", headers={"Origin": ORIGIN}, json={"id": owner_sess_id})
        self.assertEqual(rev_owner.status_code, 403)

        pol = self.client.post("/v1/auth/settings", headers={"Origin": ORIGIN}, json={"requirePasskey": True})
        self.assertEqual(pol.status_code, 403)

        # Alice's "Sign out all" (all=True) cleanly revokes ONLY Alice's own sessions, leaving owner intact!
        rev_self_all = self.client.post("/v1/auth/sessions/revoke", headers={"Origin": ORIGIN}, json={"all": True})
        self.assertEqual(rev_self_all.status_code, 200, rev_self_all.text)
        self.assertGreaterEqual(rev_self_all.json()["revoked"], 1)
        self.with_session(alice_session)
        self.assertEqual(self.client.get("/v1/auth/session").status_code, 401)
        self.with_session(owner_session)
        self.assertEqual(self.client.get("/v1/auth/session").status_code, 200)


class RolePermissionMatrixTests(RbacTestBase):
    def setUp(self):
        super().setUp()
        self.admin = self.create_user("alice-admin", "admin")
        self.deployer = self.create_user("bob-deployer", "deployer")
        self.viewer = self.create_user("carol-viewer", "viewer")
        self.owner_tok = self.token
        self.admin_tok, _ = self.create_token("admin-tok", user_id=self.admin["id"], role="admin")
        self.deployer_tok, _ = self.create_token("deployer-tok", user_id=self.deployer["id"], role="deployer")
        self.viewer_tok, _ = self.create_token("viewer-tok", user_id=self.viewer["id"], role="viewer")

    def test_four_roles_matrix_across_routers_and_legacy_routes(self):
        # Owner-only security routes: owner passes (400/200), admin/deployer/viewer get 403.
        for tok in (self.admin_tok, self.deployer_tok, self.viewer_tok):
            r1 = self.client.post("/v1/auth/settings", headers=self.bearer(tok), json={"requirePasskey": False})
            self.assertEqual(r1.status_code, 403, (tok[:12], r1.text))
            self.assertEqual(r1.json()["errorInfo"]["code"], "forbidden")
            r2 = self.client.post("/v1/security/nomad/tasks", headers=self.bearer(tok), json={})
            self.assertEqual(r2.status_code, 403, (tok[:12], r2.text))
        self.assertEqual(
            self.client.post("/v1/auth/settings", headers=self.bearer(self.owner_tok), json={"requirePasskey": False}).status_code,
            200,
        )

        # Fail-closed on unknown write endpoint.
        self.assertEqual(rbac.required_permission("POST", "/v1/unknown/future-mutation"), "cluster:security:write")
        for tok in (self.admin_tok, self.deployer_tok, self.viewer_tok):
            res = self.client.post("/v1/unknown/future-mutation", headers=self.bearer(tok), json={})
            self.assertEqual(res.status_code, 403)
            self.assertEqual(res.json()["errorInfo"]["code"], "forbidden")

        # Addon register/unregister are owner-only (cluster:security:write); other addon writes stay cluster:addons:write.
        self.assertEqual(rbac.required_permissions("POST", "/v1/addons/register"), ("cluster:security:write",))
        self.assertEqual(rbac.required_permissions("POST", "/v1/addons/custom-x/unregister"), ("cluster:security:write",))
        for addon_op in (
            "/v1/addons/eye/recommend-placement",
            "/v1/addons/eye/configure",
            "/v1/addons/eye/apply",
            "/v1/addons/eye/uninstall",
            "/v1/addons/dashboard/rollback",
        ):
            self.assertEqual(rbac.required_permissions("POST", addon_op), ("cluster:addons:write",))

        custom_spec = {
            "apiVersion": "luma.addon/v1",
            "id": "rbac-addon",
            "name": "RBAC Addon",
            "stack": "rbac-addon",
            "primaryService": "app",
            "render": {
                "mode": "declarative",
                "services": {"app": {"image": "nginx:alpine", "sidecar": {"exposure": "none"}}},
            },
        }
        for tok in (self.admin_tok, self.deployer_tok, self.viewer_tok):
            r_reg = self.client.post("/v1/addons/register", headers=self.bearer(tok), json={"spec": custom_spec})
            self.assertEqual(r_reg.status_code, 403, (tok[:12], r_reg.text))
            self.assertEqual(r_reg.json()["errorInfo"]["code"], "forbidden")
        self.assertEqual(
            self.client.post("/v1/addons/register", headers=self.bearer(self.owner_tok), json={"spec": custom_spec}).status_code,
            200,
        )
        for tok in (self.admin_tok, self.deployer_tok, self.viewer_tok):
            r_unreg = self.client.post("/v1/addons/rbac-addon/unregister", headers=self.bearer(tok), json={})
            self.assertEqual(r_unreg.status_code, 403, (tok[:12], r_unreg.text))
        # Admin retains cluster:addons:write for placement/configure.
        self.assertEqual(
            self.client.post("/v1/addons/eye/recommend-placement", headers=self.bearer(self.admin_tok), json={}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/v1/addons/rbac-addon/unregister", headers=self.bearer(self.owner_tok), json={}).status_code,
            200,
        )

        # Cluster settings / nodes / addons / observe:write / RBAC:
        # admin succeeds, deployer & viewer get 403.
        self.assertEqual(self.client.get("/v1/rbac/users", headers=self.bearer(self.admin_tok)).status_code, 200)
        for tok in (self.deployer_tok, self.viewer_tok):
            self.assertEqual(self.client.get("/v1/rbac/users", headers=self.bearer(tok)).status_code, 403)
            self.assertEqual(
                self.client.post("/v1/rbac/users", headers=self.bearer(tok), json={"username": "x1", "role": "viewer"}).status_code,
                403,
            )
            self.assertEqual(self.client.post("/v1/regions", headers=self.bearer(tok), json={"name": "eu"}).status_code, 403)
            self.assertEqual(self.client.post("/v1/registries", headers=self.bearer(tok), json={"host": "ghcr.io", "username": "u", "password": "p"}).status_code, 403)
            self.assertEqual(self.client.post("/v1/addons/builder/configure", headers=self.bearer(tok), json={}).status_code, 403)
            self.assertEqual(self.client.post("/v1/dashboard/observe/settings", headers=self.bearer(tok), json={}).status_code, 403)
            self.assertEqual(self.client.post("/v1/dashboard/updates/manager", headers=self.bearer(tok), json={}).status_code, 403)
            self.assertEqual(self.client.delete("/v1/alerting/rules/nonexistent", headers=self.bearer(tok)).status_code, 403)

        # Admin can set global secrets; deployer & viewer cannot set global secrets!
        self.assertEqual(
            self.client.post("/v1/secrets", headers=self.bearer(self.admin_tok), json={"name": "GLOBAL_KEY", "value": "val"}).status_code,
            200,
        )
        for tok in (self.deployer_tok, self.viewer_tok):
            res = self.client.post("/v1/secrets", headers=self.bearer(tok), json={"name": "GLOBAL_KEY", "value": "hack"})
            self.assertEqual(res.status_code, 403)
            res_rm = self.client.post("/v1/secrets/remove", headers=self.bearer(tok), json={"name": "GLOBAL_KEY"})
            self.assertEqual(res_rm.status_code, 403)

        # Deployer can set/remove scoped secrets and list them; viewer cannot even read /v1/secrets!
        self.assertEqual(
            self.client.post("/v1/secrets", headers=self.bearer(self.deployer_tok), json={"name": "DB_PASS", "value": "s3cr3t", "scope": "bidai-api"}).status_code,
            200,
        )
        dep_list = self.client.get("/v1/secrets", headers=self.bearer(self.deployer_tok))
        self.assertEqual(dep_list.status_code, 200)
        self.assertIn("bidai-api/DB_PASS", dep_list.json()["secrets"])
        self.assertNotIn("GLOBAL_KEY", dep_list.json()["secrets"])
        self.assertEqual(self.client.get("/v1/secrets", headers=self.bearer(self.viewer_tok)).status_code, 403)

        # Viewer is blocked from app deploy & operate mutations, allowed on reads.
        for path, body in (
            ("/v1/deployments", {"manifest": _service_manifest("app1")}),
            ("/v1/deployments/preview", {"manifest": _service_manifest("app1")}),
            ("/v1/compose-deployments", _compose_body("app1")),
            ("/v1/applications/restart", {"stack": "app1"}),
            ("/v1/services/remove", {"name": "app1"}),
            ("/v1/services/rollback", {"name": "app1"}),
            ("/v1/workflows", {"name": "app1", "recipe": {"kind": "deploy"}}),
            ("/v1/builder/builds", {"repoUrl": "https://github.com/acme/app"}),
        ):
            res = self.client.post(path, headers=self.bearer(self.viewer_tok), json=body)
            self.assertEqual(res.status_code, 403, (path, res.text))
            self.assertEqual(res.json()["errorInfo"]["code"], "forbidden")

        for path in ("/v1/workflows", "/v1/regions", "/v1/addons", "/v1/auth/settings", "/v1/history", "/v1/control-resources"):
            res = self.client.get(path, headers=self.bearer(self.viewer_tok))
            self.assertEqual(res.status_code, 200, (path, res.text))
        # /v1/control-resources must hide secrets from viewer.
        self.assertEqual(self.client.get("/v1/control-resources", headers=self.bearer(self.viewer_tok)).json()["secrets"], [])

    def test_admin_cannot_escalate_or_touch_owner_accounts_or_tokens(self):
        # Admin has rbac:read (aligned with rbac-ui), NOT rbac:write.
        self.assertEqual(self.client.get("/v1/rbac/users", headers=self.bearer(self.admin_tok)).status_code, 200)
        self.assertNotIn("rbac:write", rbac.ROLE_PERMISSIONS["admin"])
        self.assertIn("rbac:read", rbac.ROLE_PERMISSIONS["admin"])

        # Admin cannot create any user (owner or viewer).
        for role in ("owner", "viewer"):
            res = self.client.post(
                "/v1/rbac/users",
                headers=self.bearer(self.admin_tok),
                json={"username": f"evil-{role}", "role": role},
            )
            self.assertEqual(res.status_code, 403)

        # Admin cannot promote, modify, invite, or disable accounts.
        res2 = self.client.post(
            f"/v1/rbac/users/{self.deployer['id']}",
            headers=self.bearer(self.admin_tok),
            json={"role": "owner"},
        )
        self.assertEqual(res2.status_code, 403)
        self.assertEqual(
            self.client.post(f"/v1/rbac/users/{rbac.OWNER_USER_ID}", headers=self.bearer(self.admin_tok), json={"displayName": "Hacked"}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(f"/v1/rbac/users/{rbac.OWNER_USER_ID}/invite", headers=self.bearer(self.admin_tok), json={}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(f"/v1/rbac/users/{rbac.OWNER_USER_ID}/disable", headers=self.bearer(self.admin_tok), json={}).status_code,
            403,
        )

        # Admin cannot mint or revoke owner tokens.
        self.assertEqual(
            self.client.post("/v1/rbac/tokens", headers=self.bearer(self.admin_tok), json={"name": "escalate", "role": "owner"}).status_code,
            403,
        )
        _owner_api_tok, owner_rec = self.create_token("owner-api", user_id=rbac.OWNER_USER_ID, role="owner")
        self.assertEqual(
            self.client.post(f"/v1/rbac/tokens/{owner_rec['id']}/revoke", headers=self.bearer(self.admin_tok), json={}).status_code,
            403,
        )

        # Defense-in-depth: even a synthetic non-owner principal holding rbac:write cannot mint a token for an owner user.
        non_owner_rbac_writer = rbac.Principal(
            id=self.admin["id"],
            username=self.admin["username"],
            display_name="Admin Writer",
            role="admin",
            app_scopes=("*",),
            permissions=tuple(sorted(rbac.ROLE_PERMISSIONS["admin"] | {"rbac:write"})),
            auth_kind="api-token",
        )
        with self.assertRaises(rbac.ForbiddenError):
            rbac.create_api_token(
                non_owner_rbac_writer,
                {"name": "for-owner", "userId": rbac.OWNER_USER_ID, "role": "viewer"},
            )

    def test_dashboard_redacts_join_token_for_non_node_writers(self):
        with patch.object(server, "load_config") as mock_cfg, \
             patch.object(server, "nomad_status_summary", return_value={"available": True, "nodes": []}), \
             patch.object(server, "nomad_services_summary", return_value=[]):
            mock_cfg.return_value.dns = {"provider": "cloudflare", "zone": "example.com"}
            mock_cfg.return_value.defaults = {"engine": "nomad"}
            mock_cfg.return_value.default_dns_target.return_value = "1.2.3.4"
            mock_cfg.return_value.routes_root = Path(self._tmp.name) / "routes"

            owner_dash = self.client.get("/v1/dashboard?scope=nodes", headers=self.bearer(self.owner_tok)).json()
            admin_dash = self.client.get("/v1/dashboard?scope=nodes", headers=self.bearer(self.admin_tok)).json()
            dep_dash = self.client.get("/v1/dashboard?scope=nodes", headers=self.bearer(self.deployer_tok)).json()
            view_dash = self.client.get("/v1/dashboard?scope=nodes", headers=self.bearer(self.viewer_tok)).json()

        self.assertTrue(owner_dash["nodeJoin"]["token"])
        self.assertEqual(admin_dash["nodeJoin"]["token"], owner_dash["nodeJoin"]["token"])
        self.assertEqual(dep_dash["nodeJoin"]["token"], "")
        self.assertEqual(view_dash["nodeJoin"]["token"], "")

    def test_websocket_terminal_enforces_node_shell_and_app_shell_permissions(self):
        # Admin has node:shell -> reaches node lookup ("node is not registered").
        with self.client.websocket_connect("/v1/terminal/browser?node=missing") as ws:
            ws.send_json({"type": "auth", "token": self.admin_tok})
            self.assertEqual(ws.receive_json(), {"type": "error", "message": "node is not registered: missing"})

        # Deployer lacks node:shell -> forbidden!
        with self.client.websocket_connect("/v1/terminal/browser?node=missing") as ws:
            ws.send_json({"type": "auth", "token": self.deployer_tok})
            msg = ws.receive_json()
            self.assertEqual(msg["type"], "error")
            self.assertIn("node:shell", msg["message"])
            with self.assertRaises(WebSocketDisconnect) as closed:
                ws.receive_json()
            self.assertEqual(closed.exception.code, 1008)

        # Viewer lacks both node:shell and app:shell -> forbidden!
        for qs, expected_perm in (("node=missing", "node:shell"), ("service=bidai-api", "app:shell")):
            with self.client.websocket_connect(f"/v1/terminal/browser?{qs}") as ws:
                ws.send_json({"type": "auth", "token": self.viewer_tok})
                msg = ws.receive_json()
                self.assertEqual(msg["type"], "error")
                self.assertIn(expected_perm, msg["message"])


class AppScopeIsolationTests(RbacTestBase):
    def setUp(self):
        super().setUp()
        self.deployer = self.create_user("bidai-dev", "deployer", app_scopes=["bidai-*"])
        self.viewer = self.create_user("bidai-view", "viewer", app_scopes=["bidai-*"])
        self.dep_tok, _ = self.create_token("bidai-dev-tok", user_id=self.deployer["id"], role="deployer")
        self.view_tok, _ = self.create_token("bidai-view-tok", user_id=self.viewer["id"], role="viewer")

        def seed(state: dict) -> None:
            state["secrets"] = {"CLOUDFLARE_API_TOKEN": "cf-global"}
            state["scopedSecrets"] = {
                "bidai-api": {"DB_URL": "postgres://bidai"},
                "tifenxia-api": {"DB_URL": "postgres://tifenxia"},
            }
            state["deployments"] = {
                "services": {
                    "bidai-api": {
                        "kind": "service",
                        "name": "bidai-api",
                        "slug": "bidai-api",
                        "manifest": _service_manifest("bidai-api"),
                        "updatedAt": 100,
                    },
                    "tifenxia-api": {
                        "kind": "service",
                        "name": "tifenxia-api",
                        "slug": "tifenxia-api",
                        "manifest": _service_manifest("tifenxia-api"),
                        "updatedAt": 100,
                    },
                },
                "compose": {},
            }
            state["deploymentWorkflows"] = {
                "bidai-api": {"name": "bidai-api", "slug": "bidai-api", "recipe": {"kind": "deploy"}, "revision": 1},
                "tifenxia-api": {"name": "tifenxia-api", "slug": "tifenxia-api", "recipe": {"kind": "deploy"}, "revision": 1},
            }

        mutate_state(seed)

    def test_app_scopes_glob_isolation_across_endpoints(self):
        # Secrets list & mutations strictly scoped to bidai-*.
        secrets_res = self.client.get("/v1/secrets", headers=self.bearer(self.dep_tok))
        self.assertEqual(secrets_res.status_code, 200)
        self.assertEqual(secrets_res.json()["secrets"], ["bidai-api/DB_URL"])

        self.assertEqual(
            self.client.post("/v1/secrets", headers=self.bearer(self.dep_tok), json={"name": "API_KEY", "value": "ok", "scope": "bidai-web"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/v1/secrets", headers=self.bearer(self.dep_tok), json={"name": "API_KEY", "value": "no", "scope": "tifenxia-api"}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post("/v1/secrets/remove", headers=self.bearer(self.dep_tok), json={"name": "DB_URL", "scope": "tifenxia-api"}).status_code,
            403,
        )

        # Deployment config read.
        self.assertEqual(self.client.get("/v1/deployments/bidai-api/config", headers=self.bearer(self.dep_tok)).status_code, 200)
        self.assertEqual(self.client.get("/v1/deployments/tifenxia-api/config", headers=self.bearer(self.dep_tok)).status_code, 403)
        self.assertEqual(self.client.get("/v1/deployments/bidai-api/config", headers=self.bearer(self.view_tok)).status_code, 200)
        self.assertEqual(self.client.get("/v1/deployments/tifenxia-api/config", headers=self.bearer(self.view_tok)).status_code, 403)

        # Workflows list filtered; out-of-scope get/record forbidden.
        wf_list = self.client.get("/v1/workflows", headers=self.bearer(self.dep_tok)).json()["workflows"]
        self.assertEqual([w["name"] for w in wf_list], ["bidai-api"])
        self.assertEqual(self.client.get("/v1/workflows/bidai-api", headers=self.bearer(self.dep_tok)).status_code, 200)
        self.assertEqual(self.client.get("/v1/workflows/tifenxia-api", headers=self.bearer(self.dep_tok)).status_code, 403)
        self.assertEqual(
            self.client.post("/v1/workflows", headers=self.bearer(self.dep_tok), json={"name": "tifenxia-api", "recipe": {"kind": "deploy", "engine": "nomad", "method": "deploy"}}).status_code,
            403,
        )

        # Deploy, compose preview, restart, rollback, remove, history, update on out-of-scope app -> 403!
        for path, body in (
            ("/v1/deployments", {"manifest": _service_manifest("tifenxia-api")}),
            ("/v1/deployments/preview", {"manifest": _service_manifest("tifenxia-api")}),
            ("/v1/compose-deployments/preview", _compose_body("tifenxia-stack")),
            ("/v1/applications/restart", {"stack": "tifenxia-api"}),
            ("/v1/services/rollback", {"name": "tifenxia-api"}),
            ("/v1/services/remove", {"name": "tifenxia-api"}),
            ("/v1/services/history", {"name": "tifenxia-api"}),
            ("/v1/applications/update", {"name": "tifenxia-api"}),
            ("/v1/dashboard/pull-diagnostics", {"service": "tifenxia-api"}),
            ("/v1/dashboard/metrics/history/batch", {"targets": [{"kind": "service", "name": "tifenxia-api"}]}),
        ):
            res = self.client.post(path, headers=self.bearer(self.dep_tok), json=body)
            self.assertEqual(res.status_code, 403, (path, res.text))
            self.assertEqual(res.json()["errorInfo"]["code"], "forbidden")

        # Logs, runtime-events, metrics, observe, dashboard application scope, eye app on out-of-scope app -> 403!
        for path in (
            "/v1/dashboard?scope=application&app=tifenxia-api",
            "/v1/dashboard/logs?service=tifenxia-api",
            "/v1/dashboard/runtime-events?service=tifenxia-api",
            "/v1/logs/query?app=tifenxia-api",
            "/v1/dashboard/metrics/history?kind=service&name=tifenxia-api",
            "/v1/dashboard/observe/status?app=tifenxia-api",
            "/v1/dashboard/observe/alerts?app=tifenxia-api",
            "/v1/dashboard/observe/tasks/overview?app=tifenxia-api",
            "/v1/dashboard/addons/eye/app?app=tifenxia-api",
        ):
            res = self.client.get(path, headers=self.bearer(self.view_tok))
            self.assertEqual(res.status_code, 403, (path, res.text))
            self.assertEqual(res.json()["errorInfo"]["code"], "forbidden")

        # Streaming deployment endpoint must also enforce app_scopes inside worker thread!
        stream_res = self.client.post(
            "/v1/deployments/stream",
            headers=self.bearer(self.dep_tok),
            json={"manifest": _service_manifest("tifenxia-api")},
        )
        self.assertEqual(stream_res.status_code, 200)
        events = [json.loads(line) for line in stream_res.text.splitlines() if line.strip()]
        self.assertTrue(any(ev.get("status") == "fail" and "forbidden" in str(ev.get("message", "")) for ev in events), events)

        # Independent builder submit must enforce app_scopes without allowing ignored body fields to bypass!
        with patch.dict(os.environ, {"LUMA_BUILD_URL": "https://build.example.com"}):
            for bad_builder_body in (
                {"repoUrl": "https://github.com/acme/tifenxia-api", "manifest": _service_manifest("tifenxia-api")},
                {"repoUrl": "https://github.com/acme/prod-payments.git", "manifest": _service_manifest("prod-payments"), "name": "bidai-fake"},
                {"repoUrl": "https://github.com/acme/prod-payments.git", "app": "bidai-fake"},
                {"repoUrl": "https://github.com/acme/bidai-api.git", "manifest": "image: nginx:alpine\nregion: global\n"},
            ):
                builder_res = self.client.post(
                    "/v1/builder/builds",
                    headers=self.bearer(self.dep_tok),
                    json=bad_builder_body,
                )
                self.assertEqual(builder_res.status_code, 403, (bad_builder_body, builder_res.text))
                self.assertEqual(builder_res.json()["errorInfo"]["code"], "forbidden")

            # Builder detail must enforce app_scopes on returned build metadata.
            from luma.cli.builder import BuilderClient

            with patch.object(BuilderClient, "request", return_value={"build": {"id": "b1", "repoUrl": "https://github.com/acme/tifenxia-api.git"}}):
                detail_denied = self.client.get("/v1/builder/builds/b1", headers=self.bearer(self.view_tok))
                self.assertEqual(detail_denied.status_code, 403, detail_denied.text)
            with patch.object(BuilderClient, "request", return_value={"build": {"id": "b2", "repoUrl": "https://github.com/acme/bidai-api.git"}}):
                detail_ok = self.client.get("/v1/builder/builds/b2", headers=self.bearer(self.view_tok))
                self.assertEqual(detail_ok.status_code, 200, detail_ok.text)

        # Build runs history list ("runs") and detail ("run") + local build prepare/complete/fail app_scopes!
        def seed_builds(state: dict) -> None:
            state["buildConfig"] = {"registryHost": "acr.example.com", "registryNamespace": "myorg"}
            state["nodes"] = {
                "n1": {
                    "name": "n1",
                    "region": "global",
                    "agent": {"status": "ready", "os": "linux", "arch": "amd64", "capabilities": ["docker-image"]},
                }
            }
            runs = state.setdefault("buildRuns", {})
            runs["build-bidai-1"] = {
                "id": "build-bidai-1",
                "mode": "local",
                "status": "running",
                "source": "https://github.com/acme/bidai-api.git",
                "projectKey": "myorg/acme-bidai-api",
                "request": {"repoUrl": "https://github.com/acme/bidai-api.git", "registryHost": "acr.example.com"},
                "createdAt": 200,
                "updatedAt": 200,
                "expiresAt": 9_999_999_999,
            }
            runs["build-tifenxia-1"] = {
                "id": "build-tifenxia-1",
                "mode": "local",
                "status": "running",
                "source": "https://github.com/acme/tifenxia-api.git",
                "projectKey": "myorg/acme-tifenxia-api",
                "request": {"repoUrl": "https://github.com/acme/tifenxia-api.git", "registryHost": "acr.example.com"},
                "createdAt": 201,
                "updatedAt": 201,
                "expiresAt": 9_999_999_999,
            }

        mutate_state(seed_builds)
        builds_list = self.client.get("/v1/builds", headers=self.bearer(self.view_tok))
        self.assertEqual(builds_list.status_code, 200, builds_list.text)
        self.assertEqual([r["id"] for r in builds_list.json()["runs"]], ["build-bidai-1"])
        self.assertEqual(self.client.get("/v1/builds/build-bidai-1", headers=self.bearer(self.view_tok)).status_code, 200)
        self.assertEqual(self.client.get("/v1/builds/build-tifenxia-1", headers=self.bearer(self.view_tok)).status_code, 403)

        # Local build prepare/complete/fail enforce app_scopes BEFORE mutating SQLite (even with registryNamespace).
        prep_denied = self.client.post(
            "/v1/builds/local/prepare",
            headers=self.bearer(self.dep_tok),
            json={"repoUrl": "https://github.com/acme/tifenxia-api.git"},
        )
        self.assertEqual(prep_denied.status_code, 403, prep_denied.text)
        prep_ok = self.client.post(
            "/v1/builds/local/prepare",
            headers=self.bearer(self.dep_tok),
            json={
                "repoUrl": "https://github.com/acme/bidai-web.git",
                "registryHost": "acr.example.com",
                "registryNamespace": "myorg",
                "targetRegions": ["global"],
            },
        )
        self.assertEqual(prep_ok.status_code, 200, prep_ok.text)
        self.assertEqual(prep_ok.json()["run"]["projectKey"], "myorg/acme-bidai-web")

        comp_denied = self.client.post(
            "/v1/builds/local/build-tifenxia-1/complete",
            headers=self.bearer(self.dep_tok),
            json={"buildResult": {"image": "acr.example.com/myorg/acme-tifenxia-api:local-tifenxia-1"}},
        )
        self.assertEqual(comp_denied.status_code, 403, comp_denied.text)
        fail_denied = self.client.post(
            "/v1/builds/local/build-tifenxia-1/fail",
            headers=self.bearer(self.dep_tok),
            json={"message": "sabotage"},
        )
        self.assertEqual(fail_denied.status_code, 403, fail_denied.text)
        # Ensure build-tifenxia-1 status was NOT mutated by the forbidden complete/fail attempts!
        tifenxia_run = self.client.get("/v1/builds/build-tifenxia-1", headers=self.bearer()).json()["run"]
        self.assertEqual(tifenxia_run["status"], "running")

        # Second-stage canonical job/slug checks must reject even if requested service alias matches bidai-*.
        with patch.object(server, "_nomad_log_target_from_state", return_value=("tifenxia-core", "web")), \
             patch.object(server, "load_config") as mock_cfg:
            mock_cfg.return_value.defaults = {"engine": "nomad"}
            self.assertEqual(
                self.client.get("/v1/dashboard/logs?service=bidai-alias", headers=self.bearer(self.view_tok)).status_code,
                403,
            )
            self.assertEqual(
                self.client.get("/v1/dashboard/runtime-events?service=bidai-alias", headers=self.bearer(self.view_tok)).status_code,
                403,
            )
        with patch.object(server, "_nomad_pull_diagnostic_target", return_value={"job": "tifenxia-core", "task": "web", "allocId": "a1", "node": "n1", "image": "x"}), \
             patch.object(server, "load_config") as mock_cfg:
            mock_cfg.return_value.defaults = {"engine": "nomad"}
            self.assertEqual(
                self.client.post("/v1/dashboard/pull-diagnostics", headers=self.bearer(self.dep_tok), json={"service": "bidai-alias"}).status_code,
                403,
            )
        with patch.object(server, "_service_deployment_record", return_value={"kind": "service", "name": "tifenxia-core", "slug": "tifenxia-core"}):
            self.assertEqual(
                self.client.get("/v1/deployments/bidai-alias/config", headers=self.bearer(self.view_tok)).status_code,
                403,
            )
        with patch.object(server, "_resolve_application_terminal_target", return_value={"node": "n1", "job": "tifenxia-core", "service": "bidai-alias", "task": "web", "allocId": "a1"}):
            with self.client.websocket_connect("/v1/terminal/browser?service=bidai-alias") as ws:
                ws.send_json({"type": "auth", "token": self.dep_tok})
                msg = ws.receive_json()
                self.assertEqual(msg["type"], "error")
                self.assertIn("forbidden", msg["message"])

        # WebSocket container shell on out-of-scope service -> 1008 forbidden!
        with self.client.websocket_connect("/v1/terminal/browser?service=tifenxia-api") as ws:
            ws.send_json({"type": "auth", "token": self.dep_tok})
            msg = ws.receive_json()
            self.assertEqual(msg["type"], "error")
            self.assertIn("forbidden", msg["message"])

        # /v1/status filters out-of-scope services cleanly!
        fake_services = [
            {"name": "bidai-api", "stack": "bidai-api", "jobId": "bidai-api"},
            {"name": "bidai-web", "stack": "bidai-web", "jobId": "bidai-web"},
            {"name": "tifenxia-api", "stack": "tifenxia-api", "jobId": "tifenxia-api"},
        ]
        with patch.object(server, "load_config") as mock_cfg, \
             patch.object(server, "nomad_status_summary", return_value={"available": True, "nodes": []}), \
             patch.object(server, "nomad_services_summary", return_value=fake_services):
            mock_cfg.return_value.dns = {"provider": "cloudflare", "zone": "example.com"}
            mock_cfg.return_value.defaults = {"engine": "nomad"}
            mock_cfg.return_value.default_dns_target.return_value = "1.2.3.4"
            status_res = self.client.get("/v1/status", headers=self.bearer(self.view_tok))
            self.assertEqual(status_res.status_code, 200, status_res.text)
            self.assertEqual([s["name"] for s in status_res.json()["services"]], ["bidai-api", "bidai-web"])


class ApiTokenTests(RbacTestBase):
    def test_token_format_hash_only_expiry_and_revocation(self):
        start = 1_800_000_000.0
        alice = self.create_user("alice", "deployer", app_scopes=["bidai-*"])
        with patch.object(rbac, "_clock", return_value=start):
            plaintext, record = self.create_token(
                "ci-deploy",
                user_id=alice["id"],
                role="deployer",
                expires_in_days=2,
            )
        self.assertTrue(plaintext.startswith("ltk_"))
        self.assertEqual(len(plaintext.split("_", 2)), 3)
        self.assertTrue(plaintext.startswith(record["tokenPrefix"] + "_"))
        self.assertEqual(record["status"], "active")
        self.assertEqual(record["expiresAt"], int(start + 2 * 86400))

        # Plaintext is NEVER stored in SQLite; only SHA-256 hash is stored.
        with database.transaction(immediate=False) as conn:
            row = conn.execute("SELECT token_hash, token_prefix FROM rbac_api_tokens WHERE id=?", (record["id"],)).fetchone()
        self.assertEqual(row["token_hash"], hashlib.sha256(plaintext.encode()).hexdigest())
        self.assertNotIn(plaintext, row["token_prefix"])

        # Valid before expiry; rejected after expiry.
        with patch.object(rbac, "_clock", return_value=start + 3600):
            self.assertEqual(self.client.get("/v1/rbac/me", headers=self.bearer(plaintext)).status_code, 200)
        with patch.object(rbac, "_clock", return_value=start + 2 * 86400 + 1):
            self.assertEqual(self.client.get("/v1/rbac/me", headers=self.bearer(plaintext)).status_code, 401)

        # Revocation takes effect immediately.
        with patch.object(rbac, "_clock", return_value=start + 3600):
            rev = self.client.post(f"/v1/rbac/tokens/{record['id']}/revoke", headers=self.bearer())
            self.assertEqual(rev.status_code, 200, rev.text)
            self.assertEqual(rev.json(), {"revoked": True, "id": record["id"]})
            self.assertEqual(self.client.get("/v1/rbac/me", headers=self.bearer(plaintext)).status_code, 401)

    def test_api_token_cannot_exchange_for_browser_session(self):
        alice = self.create_user("alice", "deployer", app_scopes=["bidai-*"])
        tok, _ = self.create_token("ci", user_id=alice["id"], role="deployer")
        res = self.client.post("/v1/auth/session", headers=self.bearer(tok))
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["errorInfo"]["code"], "forbidden")
        self.assertNotIn(COOKIE, res.cookies)

    def test_self_token_management_prevents_privilege_escalation(self):
        viewer = self.create_user("carol", "viewer", app_scopes=["bidai-*"])
        other = self.create_user("dave", "deployer", app_scopes=["*"])
        viewer_tok, viewer_rec = self.create_token("carol-main", user_id=viewer["id"], role="viewer")
        _other_tok, other_rec = self.create_token("dave-main", user_id=other["id"], role="deployer")

        # Carol sees ONLY her own tokens.
        listed = self.client.get("/v1/rbac/tokens", headers=self.bearer(viewer_tok))
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual([t["id"] for t in listed.json()["tokens"]], [viewer_rec["id"]])

        # Carol can mint a narrower self token (viewer, bidai-api).
        ok_self = self.client.post(
            "/v1/rbac/tokens",
            headers=self.bearer(viewer_tok),
            json={"name": "carol-narrow", "role": "viewer", "appScopes": ["bidai-api"]},
        )
        self.assertEqual(ok_self.status_code, 200, ok_self.text)
        narrow_id = ok_self.json()["record"]["id"]

        # Carol CANNOT escalate role, permissions, appScopes, kind, or target user!
        for bad_body in (
            {"name": "esc-role", "role": "deployer"},
            {"name": "esc-owner", "role": "owner"},
            {"name": "esc-perm", "role": "viewer", "permissions": ["app:deploy"]},
            {"name": "esc-scope-star", "role": "viewer", "appScopes": ["*"]},
            {"name": "esc-scope-glob", "role": "viewer", "appScopes": ["b*"]},
            {"name": "esc-scope-other", "role": "viewer", "appScopes": ["tifenxia-*"]},
            {"name": "esc-service", "role": "viewer", "kind": "service"},
            {"name": "esc-user", "role": "viewer", "userId": other["id"]},
        ):
            res = self.client.post("/v1/rbac/tokens", headers=self.bearer(viewer_tok), json=bad_body)
            self.assertEqual(res.status_code, 403, (bad_body, res.text))
            self.assertEqual(res.json()["errorInfo"]["code"], "forbidden")

        # Carol cannot revoke Dave's token, but can revoke her own.
        self.assertEqual(
            self.client.post(f"/v1/rbac/tokens/{other_rec['id']}/revoke", headers=self.bearer(viewer_tok)).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(f"/v1/rbac/tokens/{narrow_id}/revoke", headers=self.bearer(viewer_tok)).status_code,
            200,
        )

    def test_user_demotion_and_scope_narrowing_immediately_restrict_existing_tokens(self):
        alice = self.create_user("alice", "deployer", app_scopes=["*"])
        tok, _ = self.create_token("alice-ci", user_id=alice["id"], role="deployer", app_scopes=["*"])
        self.assertEqual(
            self.client.post("/v1/secrets", headers=self.bearer(tok), json={"name": "K", "value": "v", "scope": "tifenxia-api"}).status_code,
            200,
        )

        # Narrow Alice's appScopes to bidai-* -> existing token immediately blocked on tifenxia-api!
        self.assertEqual(
            self.client.post(f"/v1/rbac/users/{alice['id']}", headers=self.bearer(), json={"appScopes": ["bidai-*"]}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/v1/secrets", headers=self.bearer(tok), json={"name": "K", "value": "v2", "scope": "tifenxia-api"}).status_code,
            403,
        )

        # Demote Alice to viewer -> existing token immediately blocked on bidai-* secret writes too!
        self.assertEqual(
            self.client.post(f"/v1/rbac/users/{alice['id']}", headers=self.bearer(), json={"role": "viewer"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/v1/secrets", headers=self.bearer(tok), json={"name": "K", "value": "v3", "scope": "bidai-api"}).status_code,
            403,
        )

    def test_create_service_token_helper_mints_least_privilege_addon_token(self):
        created = rbac.create_service_token(
            name="luma-build-deployer",
            role="deployer",
            app_scopes=["bidai-*"],
            permissions=["app:read", "app:deploy"],
        )
        tok = created["token"]
        self.assertEqual(created["record"]["kind"], "service")
        self.assertEqual(created["record"]["permissions"], ["app:deploy", "app:read"])
        me = self.client.get("/v1/rbac/me", headers=self.bearer(tok)).json()["principal"]
        self.assertEqual(me["permissions"], ["app:deploy", "app:read"])
        self.assertEqual(me["appScopes"], ["bidai-*"])
        # Cannot touch secrets, observe, or cluster settings.
        self.assertEqual(self.client.get("/v1/secrets", headers=self.bearer(tok)).status_code, 403)
        self.assertEqual(self.client.get("/v1/auth/forward", headers=self.bearer(tok)).status_code, 403)
        self.assertEqual(self.client.post("/v1/regions", headers=self.bearer(tok), json={"name": "eu"}).status_code, 403)


class DisableCascadeAndAddonSsoTests(RbacTestBase):
    def test_builtin_owner_cannot_be_disabled_or_demoted(self):
        self.assertEqual(
            self.client.post(f"/v1/rbac/users/{rbac.OWNER_USER_ID}/disable", headers=self.bearer()).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(f"/v1/rbac/users/{rbac.OWNER_USER_ID}", headers=self.bearer(), json={"role": "admin"}).status_code,
            400,
        )

    @unittest.skipUnless(HAVE_WEBAUTHN, "webauthn extra is not installed")
    def test_disable_user_cascades_sessions_addon_sso_cache_and_tokens(self):
        self.enterContext(patch.dict(os.environ, {"LUMA_BUILD_URL": "https://build.example.com"}))
        alice = self.create_user("alice", "deployer", app_scopes=["bidai-*"])
        alice_key = SoftAuthenticator()
        alice_session, _ = self.enroll_user_passkey(alice["id"], alice_key, name="Alice Key")
        alice_tok, _ = self.create_token("alice-tok", user_id=alice["id"], role="deployer")

        # Mint an addon SSO session for Alice on Builder.
        verifier = secrets.token_urlsafe(32)
        challenge = b64url(hashlib.sha256(verifier.encode()).digest())
        self.with_session(alice_session)
        authz = self.client.post(
            "/v1/auth/addon/builder/authorize",
            headers={"Origin": ORIGIN},
            json={"challenge": challenge},
        )
        self.assertEqual(authz.status_code, 200, authz.text)
        code = authz.json()["redirectUrl"].split("code=", 1)[1]
        exchanged = self.client.post("/v1/auth/addon/builder/exchange", json={"code": code, "verifier": verifier})
        self.assertEqual(exchanged.status_code, 200, exchanged.text)
        addon_tok = exchanged.json()["token"]

        # Verify returns Alice's RBAC user info AND populates the 15s in-process cache.
        verified = self.client.post("/v1/auth/addon/builder/verify", headers={"Authorization": f"Bearer {addon_tok}"})
        self.assertEqual(verified.status_code, 200, verified.text)
        user_info = verified.json()["user"]
        self.assertEqual(user_info["id"], alice["id"])
        self.assertEqual(user_info["username"], "alice")
        self.assertEqual(user_info["role"], "deployer")
        self.assertEqual(user_info["appScopes"], ["bidai-*"])
        self.assertIn("app:deploy", user_info["permissions"])

        # Second call inside 15s TTL is served from cache without touching SQLite!
        with patch.object(dashboard_auth, "_read", side_effect=AssertionError("verify cache should avoid SQLite hit")):
            cached = self.client.post("/v1/auth/addon/builder/verify", headers={"Authorization": f"Bearer {addon_tok}"})
        self.assertEqual(cached.status_code, 200)
        self.assertEqual(cached.json()["user"]["username"], "alice")

        # Disable Alice -> immediately revokes browser session, addon SSO (even cached!), API token, and passkey sign-in!
        disabled = self.client.post(f"/v1/rbac/users/{alice['id']}/disable", headers=self.bearer())
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertEqual(disabled.json()["user"]["status"], "disabled")

        self.with_session(alice_session)
        self.assertEqual(self.client.get("/v1/auth/session").status_code, 401)
        self.assertEqual(
            self.client.post("/v1/auth/addon/builder/verify", headers={"Authorization": f"Bearer {addon_tok}"}).status_code,
            401,
        )
        self.assertEqual(self.client.get("/v1/rbac/me", headers=self.bearer(alice_tok)).status_code, 401)

        # Passkey sign-in rejected while disabled.
        self.client.cookies.clear()
        self.assertEqual(self.client.post("/v1/auth/passkey/authenticate/options", json={}).status_code, 404)

        # Re-enable Alice: previously revoked sessions stay dead, fresh passkey login & API token work again.
        enabled = self.client.post(f"/v1/rbac/users/{alice['id']}/enable", headers=self.bearer())
        self.assertEqual(enabled.status_code, 200)
        self.assertEqual(enabled.json()["user"]["status"], "active")
        self.with_session(alice_session)
        self.assertEqual(self.client.get("/v1/auth/session").status_code, 401)
        self.assertEqual(
            self.client.post("/v1/auth/addon/builder/verify", headers={"Authorization": f"Bearer {addon_tok}"}).status_code,
            401,
        )
        relogin, _ = self.sign_in(alice_key)
        self.assertEqual(relogin.status_code, 200, relogin.text)


class ForwardAuthRbacTests(RbacTestBase):
    def test_forward_auth_requires_observe_read_and_emits_role_headers(self):
        # Owner root token -> 200 + identity headers.
        owner_res = self.client.get("/v1/auth/forward", headers=self.bearer())
        self.assertEqual(owner_res.status_code, 200)
        self.assertEqual(owner_res.headers.get("x-webauth-user"), "owner")
        self.assertEqual(owner_res.headers.get("x-luma-role"), "owner")
        self.assertEqual(owner_res.headers.get("x-luma-user-id"), rbac.OWNER_USER_ID)

        # Viewer API token has observe:read -> 200 + viewer role header.
        viewer = self.create_user("grafana-viewer", "viewer")
        viewer_tok, _ = self.create_token("gv", user_id=viewer["id"], role="viewer")
        view_res = self.client.get("/v1/auth/forward", headers=self.bearer(viewer_tok))
        self.assertEqual(view_res.status_code, 200)
        self.assertEqual(view_res.headers.get("x-webauth-user"), "grafana-viewer")
        self.assertEqual(view_res.headers.get("x-luma-role"), "viewer")

        # Narrow token WITHOUT observe:read -> 403!
        narrow_tok, _ = self.create_token("no-obs", user_id=viewer["id"], role="viewer", permissions=["cluster:read"])
        denied = self.client.get("/v1/auth/forward", headers=self.bearer(narrow_tok))
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn("x-webauth-user", denied.headers)


class ObserveSharingKeySeparationTests(RbacTestBase):
    def test_guest_sharing_hmac_is_decoupled_from_deploy_token(self):
        pw = "super-secret-share-pass"
        mutate_state(
            lambda s: s.update(
                {
                    "observeSettings": {
                        "grafanaPublicSharingEnabled": True,
                        observe_sharing.PASSWORD_HASH_KEY: observe_sharing.hash_password(pw),
                    }
                }
            )
        )

        sign_in = self.client.post(
            "/v1/auth/grafana-public/session",
            headers={"Origin": ORIGIN, "Content-Type": "application/json"},
            json={"password": pw},
        )
        self.assertEqual(sign_in.status_code, 200, sign_in.text)
        guest_cookie = sign_in.cookies[observe_sharing.SESSION_COOKIE]
        share_path = "/grafana/api/public/dashboards/" + ("a" * 32)
        self.client.cookies.clear()
        ok_before = self.client.get(
            "/v1/auth/grafana-public/forward",
            headers={
                "X-Forwarded-Uri": share_path,
                "X-Forwarded-Method": "GET",
                "Cookie": f"{observe_sharing.SESSION_COOKIE}={guest_cookie}",
            },
        )
        self.assertEqual(ok_before.status_code, 200)

        # Rotate deployToken: guest sharing session MUST remain valid because HMAC key does NOT use deployToken!
        mutate_state(lambda s: s.__setitem__("deployToken", "completely-rotated-deploy-token-value"))
        ok_after = self.client.get(
            "/v1/auth/grafana-public/forward",
            headers={
                "X-Forwarded-Uri": share_path,
                "X-Forwarded-Method": "GET",
                "Cookie": f"{observe_sharing.SESSION_COOKIE}={guest_cookie}",
            },
        )
        self.assertEqual(ok_after.status_code, 200)

        # When encrypted storage key is present, _hmac_key derives deterministically via HKDF from storage digest key.
        from luma import secret_storage

        with patch.object(secret_storage, "_derived_keys", return_value=("key1", b"\x11" * 32, b"\x22" * 32)):
            k1 = observe_sharing._hmac_key({}, create=False)
            k2 = observe_sharing._hmac_key({"deployToken": "unrelated"}, create=False)
        self.assertEqual(k1, k2)
        self.assertEqual(len(k1), 32)
        self.assertNotEqual(k1, b"\x22" * 32)


class SecurityAuditRbacTests(RbacTestBase):
    def test_security_audit_records_real_user_and_token_identity(self):
        audit_file = Path(self._tmp.name) / "audit.jsonl"
        alice = self.create_user("alice-aud", "deployer", app_scopes=["bidai-*"])
        alice_tok, alice_rec = self.create_token("aud-tok", user_id=alice["id"], role="deployer")

        with patch.dict(os.environ, {"LUMA_SECURITY_AUDIT_FILE": str(audit_file)}):
            res = self.client.post(
                "/v1/secrets",
                headers=self.bearer(alice_tok),
                json={"name": "AUD_SECRET", "value": "val", "scope": "bidai-api"},
            )
            self.assertEqual(res.status_code, 200, res.text)

        events = [json.loads(line) for line in audit_file.read_text().splitlines() if line.strip()]
        ends = [e for e in events if e.get("event") == "request.end" and e.get("path") == "/v1/secrets"]
        self.assertTrue(ends)
        last = ends[-1]
        self.assertEqual(last["userId"], alice["id"])
        self.assertEqual(last["username"], "alice-aud")
        self.assertEqual(last["role"], "deployer")
        self.assertEqual(last["tokenId"], alice_rec["id"])


class RbacCliTests(RbacTestBase):
    def test_cli_user_and_token_commands_end_to_end(self):
        # Wire ControlClient.request directly to our ASGI TestClient.
        client_ref = self.client

        def fake_request(self_client, method, path, body=None, *, timeout=30, headers=None):
            req_headers = {"Authorization": f"Bearer {self_client.token}", "Origin": ORIGIN, **(headers or {})}
            res = client_ref.request(method, path, headers=req_headers, json=body if body is not None else None)
            if res.status_code >= 400:
                raise AssertionError(f"unexpected status {res.status_code}: {res.text}")
            return res.json()

        conn_flags = ["--control-url", ORIGIN, "--token", self.token]

        def run_cli(*args: str) -> str:
            buf = io.StringIO()
            with patch("luma.cli.common.ControlClient.request", fake_request), \
                 patch("luma.cli.main.auto_sync"), \
                 redirect_stdout(buf):
                code = cli_main(["--no-env", *args, *conn_flags])
            self.assertEqual(code, 0, buf.getvalue())
            return buf.getvalue()

        with tempfile.TemporaryDirectory() as cfg_home:
            with patch.dict(os.environ, {"LUMA_CONFIG_HOME": cfg_home}):
                created_json = json.loads(run_cli("user", "create", "cli-alice", "--role", "deployer", "--scopes", "bidai-*", "--format", "json"))
                uid = created_json["result"]["user"]["id"]
                self.assertEqual(created_json["result"]["user"]["role"], "deployer")

                listed_txt = run_cli("user", "list")
                self.assertIn("cli-alice", listed_txt)

                role_out = run_cli("user", "set-role", "cli-alice", "viewer")
                self.assertIn("viewer", role_out)

                scope_out = run_cli("user", "set-scopes", "cli-alice", "bidai-api,bidai-web")
                self.assertIn("bidai-api,bidai-web", scope_out)

                inv_json = json.loads(run_cli("user", "invite", "cli-alice", "--name", "CLI Key", "--format", "json"))
                self.assertEqual(inv_json["result"]["enrollment"]["userId"], uid)

                tok_json = json.loads(run_cli("token", "create", "cli-tok", "--user", "cli-alice", "--role", "viewer", "--expires-days", "7", "--format", "json"))
                tid = tok_json["result"]["record"]["id"]
                self.assertTrue(tok_json["result"]["token"].startswith("ltk_"))

                tok_list = run_cli("token", "list")
                self.assertIn("cli-tok", tok_list)

                rev_out = run_cli("token", "revoke", tid)
                self.assertIn(tid, rev_out)

                dis_out = run_cli("user", "disable", "cli-alice")
                self.assertIn("disabled", dis_out)

                en_out = run_cli("user", "enable", "cli-alice")
                self.assertIn("enabled", en_out)


if __name__ == "__main__":
    unittest.main()
