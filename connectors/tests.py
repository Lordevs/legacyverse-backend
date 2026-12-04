import base64
import hashlib
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

from asgiref.sync import async_to_sync
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from family.tests import make_user

from . import oauth
from .models import Connection

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 50
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


def form(api, url, data):
    """OAuth clients post application/x-www-form-urlencoded."""
    return api.post(url, urlencode(data), content_type="application/x-www-form-urlencoded")


def register(api, redirect=REDIRECT, **extra):
    return api.post("/oauth/register", {"client_name": "Claude", "redirect_uris": [redirect], **extra}, format="json")


class OAuthFlowTests(TestCase):
    def setUp(self):
        self.user = make_user("ali@example.com", "Ali Khan")
        self.anon = APIClient()
        self.me = APIClient()
        self.me.force_authenticate(self.user)
        self.client_id = register(self.anon).data["client_id"]

    def approve(self, approve=True, **over):
        body = {"client_id": self.client_id, "redirect_uri": REDIRECT, "code_challenge": CHALLENGE,
                "code_challenge_method": "S256", "state": "xyz", "approve": approve, **over}
        return self.me.post("/api/connectors/authorize/", body, format="json")

    def get_code(self):
        res = self.approve()
        self.assertEqual(res.status_code, 200, res.data)
        query = parse_qs(urlsplit(res.data["redirect_to"]).query)
        self.assertEqual(query["state"], ["xyz"])
        return query["code"][0]

    def token(self, **over):
        body = {"grant_type": "authorization_code", "client_id": self.client_id, "redirect_uri": REDIRECT,
                "code_verifier": VERIFIER, **over}
        return form(self.anon, "/oauth/token", body)

    # discovery

    @override_settings(CONNECTOR_BASE_URL="https://api.example.com")
    def test_metadata(self):
        meta = self.anon.get("/.well-known/oauth-authorization-server").data
        self.assertEqual(meta["registration_endpoint"], "https://api.example.com/oauth/register")
        self.assertEqual(meta["code_challenge_methods_supported"], ["S256"])
        for url in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/connector/mcp"):
            res = self.anon.get(url).data
            self.assertEqual(res["resource"], "https://api.example.com/connector/mcp")
            self.assertEqual(res["authorization_servers"], ["https://api.example.com"])

    # registration

    def test_registration_rules(self):
        self.assertEqual(register(self.anon, "http://evil.example.com/cb").status_code, 400)
        self.assertEqual(register(self.anon, "javascript:alert(1)").status_code, 400)
        self.assertEqual(register(self.anon, "http://localhost:6274/cb").status_code, 201)
        self.assertEqual(register(self.anon, token_endpoint_auth_method="client_secret_basic").status_code, 400)

    # authorize

    def test_authorize_entry_redirects_to_consent_page(self):
        q = f"?response_type=code&client_id={self.client_id}&redirect_uri={REDIRECT}&code_challenge={CHALLENGE}&code_challenge_method=S256&state=s"
        res = self.anon.get("/oauth/authorize" + q)
        self.assertEqual(res.status_code, 302)
        self.assertIn("/connect/authorize?", res["Location"])
        self.assertIn("state=s", res["Location"])

    def test_authorize_entry_never_redirects_to_unregistered_uri(self):
        q = f"?response_type=code&client_id={self.client_id}&redirect_uri=https://evil.example.com&code_challenge={CHALLENGE}&code_challenge_method=S256"
        self.assertEqual(self.anon.get("/oauth/authorize" + q).status_code, 400)
        self.assertEqual(self.anon.get(f"/oauth/authorize?client_id=nope&redirect_uri={REDIRECT}").status_code, 400)

    def test_pkce_is_required(self):
        res = self.approve(code_challenge_method="plain")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(self.anon.get(f"/oauth/authorize?response_type=code&client_id={self.client_id}&redirect_uri={REDIRECT}").status_code, 400)

    def test_decision_needs_login_and_a_registered_uri(self):
        body = {"client_id": self.client_id, "redirect_uri": REDIRECT, "code_challenge": CHALLENGE, "code_challenge_method": "S256", "approve": True}
        self.assertEqual(self.anon.post("/api/connectors/authorize/", body, format="json").status_code, 401)
        self.assertEqual(self.approve(redirect_uri="https://evil.example.com").status_code, 400)

    def test_deny_returns_access_denied(self):
        res = self.approve(approve=False)
        query = parse_qs(urlsplit(res.data["redirect_to"]).query)
        self.assertEqual(query["error"], ["access_denied"])
        self.assertNotIn("code", query)

    # tokens

    def test_full_flow_and_token_resolves_to_user(self):
        res = self.token(code=self.get_code())
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["token_type"], "Bearer")
        self.assertEqual(oauth.user_for_access_token(res.data["access_token"]), self.user)
        self.assertIsNone(oauth.user_for_access_token("nope"))

    def test_code_is_single_use_and_bound_to_verifier_and_uri(self):
        code = self.get_code()
        self.assertEqual(self.token(code=code, code_verifier="w" * 50).data["error"], "invalid_grant")
        self.assertEqual(self.token(code=code, redirect_uri="https://claude.ai/other").data["error"], "invalid_grant")
        self.assertEqual(self.token(code=code).status_code, 200)
        self.assertEqual(self.token(code=code).data["error"], "invalid_grant")  # replay

    def test_code_expires(self):
        code = self.get_code()
        from .models import AuthorizationCode
        AuthorizationCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.token(code=code).data["error"], "invalid_grant")

    def test_refresh_rotates_and_old_token_dies(self):
        first = self.token(code=self.get_code()).data
        res = form(self.anon, "/oauth/token", {"grant_type": "refresh_token", "client_id": self.client_id, "refresh_token": first["refresh_token"]})
        self.assertEqual(res.status_code, 200, res.data)
        self.assertIsNone(oauth.user_for_access_token(first["access_token"]))
        self.assertEqual(oauth.user_for_access_token(res.data["access_token"]), self.user)
        again = form(self.anon, "/oauth/token", {"grant_type": "refresh_token", "client_id": self.client_id, "refresh_token": first["refresh_token"]})
        self.assertEqual(again.data["error"], "invalid_grant")

    def test_expired_access_token(self):
        data = self.token(code=self.get_code()).data
        Connection.objects.update(access_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertIsNone(oauth.user_for_access_token(data["access_token"]))

    def test_unknown_grant_type(self):
        self.assertEqual(form(self.anon, "/oauth/token", {"grant_type": "password"}).data["error"], "unsupported_grant_type")

    def test_connector_token_is_useless_against_the_rest_api(self):
        data = self.token(code=self.get_code()).data
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Bearer {data['access_token']}")
        self.assertEqual(api.get("/api/family/tree/").status_code, 401)

    # user-facing management

    def test_list_and_revoke(self):
        data = self.token(code=self.get_code()).data
        listing = self.me.get("/api/connectors/connections/").data
        self.assertTrue(listing["mcp_url"].endswith("/connector/mcp"))
        self.assertEqual([c["name"] for c in listing["connections"]], ["Claude"])
        cid = listing["connections"][0]["id"]

        other = APIClient(); other.force_authenticate(make_user("eve@example.com", "Eve"))
        self.assertEqual(other.delete(f"/api/connectors/connections/{cid}/").status_code, 404)

        self.assertEqual(self.me.delete(f"/api/connectors/connections/{cid}/").status_code, 204)
        self.assertIsNone(oauth.user_for_access_token(data["access_token"]))
        self.assertEqual(self.me.get("/api/connectors/connections/").data["connections"], [])


class McpEntryPointTests(TestCase):
    """The ASGI entry point: which token works on which path, and what the tool call is allowed to do."""

    def setUp(self):
        self.user = make_user("ali@example.com", "Ali Khan")
        client = oauth.register_client("Claude", [REDIRECT])
        code = oauth.issue_code(client, self.user, REDIRECT, CHALLENGE, "S256")
        self.oauth_token = oauth.exchange_code(client.client_id, code, REDIRECT, VERIFIER)["access_token"]
        from rest_framework_simplejwt.tokens import AccessToken
        self.jwt = str(AccessToken.for_user(self.user))

    def call(self, path, token=None, extra=()):
        from family import mcp_app, mcp_server

        seen, sent = {}, []

        async def inner(scope, receive, send):
            seen.update(path=scope["path"], user=mcp_server.current_user.get(), apply=mcp_server.apply_mode.get(),
                        external=mcp_server.external_caller.get(), tools=[t.name for t in await mcp_server.mcp.list_tools()])
            await send({"type": "http.response.start", "status": 200, "headers": []})

        async def send(message):
            sent.append(message)

        headers = [(b"host", b"api.example.com"), *extra]
        if token:
            headers.append((b"authorization", f"Bearer {token}".encode()))
        scope = {"type": "http", "path": path, "raw_path": path.encode(), "headers": headers}
        async_to_sync(mcp_app.AuthMiddleware(inner))(scope, None, send)
        return sent[0]["status"], dict(sent[0]["headers"]), seen

    @override_settings(CONNECTOR_BASE_URL="https://api.example.com")
    def test_connector_path_requires_an_oauth_token(self):
        status, headers, _ = self.call("/connector/mcp")
        self.assertEqual(status, 401)
        self.assertIn(b"/.well-known/oauth-protected-resource/connector/mcp", headers[b"www-authenticate"])
        self.assertEqual(self.call("/connector/mcp", self.jwt)[0], 401)  # the app's own JWT is not accepted here

    def test_connector_calls_apply_directly_without_remove_person(self):
        # even if the caller claims preview mode, a connector's writes are real and the mode is ignored
        status, _, seen = self.call("/connector/mcp", self.oauth_token, extra=[(b"x-agent-mode", b"preview")])
        self.assertEqual(status, 200)
        self.assertEqual((seen["path"], seen["user"], seen["apply"], seen["external"]), ("/mcp", self.user, True, True))
        self.assertNotIn("remove_person", seen["tools"])
        self.assertIn("add_relative", seen["tools"])

    def test_internal_path_unchanged(self):
        self.assertEqual(self.call("/mcp", self.oauth_token)[0], 401)  # connector tokens don't open the internal door
        status, _, seen = self.call("/mcp", self.jwt)
        self.assertEqual((status, seen["apply"], seen["external"]), (200, False, False))
        self.assertIn("remove_person", seen["tools"])
        self.assertTrue(self.call("/mcp", self.jwt, extra=[(b"x-agent-mode", b"apply")])[2]["apply"])

    def test_external_caller_cannot_call_remove_person_directly(self):
        from mcp.server.mcpserver.exceptions import ToolError

        from family import mcp_server

        tok = mcp_server.external_caller.set(True)
        try:
            with self.assertRaises(ToolError):
                async_to_sync(mcp_server.mcp.call_tool)("remove_person", {"person_id": "x"})
        finally:
            mcp_server.external_caller.reset(tok)
