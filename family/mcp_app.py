"""
ASGI entry point for the family MCP server:

    uvicorn family.mcp_app:application --host 127.0.0.1 --port 8001

Bound to localhost. nginx forwards only /connector/mcp to it (see deploy/nginx-connector.conf); the
in-app endpoint /mcp stays internal, where the Django agent endpoint is its only client. Every
request must carry a valid token.
"""
import json
import os

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "legacyverse.settings")
django.setup()

from asgiref.sync import sync_to_async  # noqa: E402
from django.contrib.auth import get_user_model  # noqa: E402
from rest_framework_simplejwt.exceptions import TokenError  # noqa: E402
from rest_framework_simplejwt.tokens import AccessToken  # noqa: E402

from connectors.oauth import user_for_access_token  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402

from .mcp_server import apply_mode, current_user, external_caller, mcp  # noqa: E402

CONNECTOR_PATH = "/connector/mcp"
_user_from_oauth_token = sync_to_async(user_for_access_token)


@sync_to_async
def _user_from_token(raw):
    try:
        token = AccessToken(raw)
        return get_user_model().objects.filter(id=token["user_id"], is_active=True).first()
    except (TokenError, KeyError):
        return None


def _unauthorized(www_authenticate=None):
    body = json.dumps({"error": "Unauthorized"}).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    if www_authenticate:
        headers.append((b"www-authenticate", www_authenticate.encode()))
    return [{"type": "http.response.start", "status": 401, "headers": headers}, {"type": "http.response.body", "body": body}]


class AuthMiddleware:
    """
    Pure ASGI so streaming responses and the lifespan pass through untouched.

    ``/mcp``            the in-app assistant: Django's own JWT; the X-Agent-Mode header picks preview/apply.
    ``/connector/mcp``  external AI apps: an OAuth access token; writes always apply, headers are ignored.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        auth = headers.get("authorization", "")
        raw = auth[7:] if auth.lower().startswith("bearer ") else ""
        path = scope["path"]

        if path == CONNECTOR_PATH or path.startswith(CONNECTOR_PATH + "/"):
            external = True
            user = await _user_from_oauth_token(raw) if raw else None
            scope = {**scope, "path": "/mcp" + path[len(CONNECTOR_PATH):], "raw_path": b"/mcp"}
            apply = True
            challenge = f'Bearer resource_metadata="{_origin(headers, scope)}/.well-known/oauth-protected-resource{CONNECTOR_PATH}"'
        else:
            external = False
            user = await _user_from_token(raw) if raw else None
            apply = headers.get("x-agent-mode", "preview") == "apply"
            challenge = None

        if user is None:
            for message in _unauthorized(challenge):
                await send(message)
            return
        tokens = (current_user.set(user), apply_mode.set(apply), external_caller.set(external))
        try:
            await self.app(scope, receive, send)
        finally:
            for var, tok in zip((current_user, apply_mode, external_caller), tokens):
                var.reset(tok)


def _origin(headers, scope):
    """Public origin for the WWW-Authenticate hint: the configured one, else what the proxy forwarded."""
    from django.conf import settings

    if settings.CONNECTOR_BASE_URL:
        return settings.CONNECTOR_BASE_URL.rstrip("/")
    proto = headers.get("x-forwarded-proto", "https")
    return f"{proto}://{headers.get('x-forwarded-host') or headers.get('host', 'localhost')}"


# stateless: every request is self-contained, so the agent can open a session per call and the
# server keeps no per-user state in memory.
# DNS-rebinding protection guards unauthenticated localhost servers; every request here needs a bearer
# token, and behind nginx the Host header is the public domain, which that check would reject.
application = AuthMiddleware(
    mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
)
