"""
Just enough OAuth 2.1 for AI apps to act on a user's family tree: authorization code + PKCE (S256)
for public clients, dynamic client registration, rotating refresh tokens.

Tokens are opaque random strings kept only as SHA-256 hashes, deliberately not the JWTs the API
issues: a connector token must never work against the REST API, and must be revocable.
"""
import base64
import hashlib
import hmac
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from django.db import transaction
from django.utils import timezone

from .models import AuthorizationCode, Connection, OAuthClient

SCOPE = "family"
CODE_TTL = timedelta(minutes=10)
ACCESS_TTL = timedelta(hours=1)
REFRESH_TTL = timedelta(days=30)
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class OAuthError(Exception):
    def __init__(self, error, description="", status=400):
        super().__init__(description or error)
        self.error, self.description, self.status = error, description, status

    def body(self):
        return {"error": self.error, **({"error_description": self.description} if self.description else {})}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def secret():
    return secrets.token_urlsafe(32)


def valid_redirect_uri(uri):
    """https, or http on the user's own machine (desktop apps and CLIs). No fragments."""
    if not isinstance(uri, str) or len(uri) > 2000:
        return False
    try:
        parts = urlsplit(uri)
        host = parts.hostname
    except ValueError:
        return False
    if parts.fragment or not host:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and host in LOCAL_HOSTS)


def register_client(name, redirect_uris):
    if not isinstance(redirect_uris, list) or not 1 <= len(redirect_uris) <= 5 or not all(map(valid_redirect_uri, redirect_uris)):
        raise OAuthError("invalid_redirect_uri", "Provide 1-5 https (or localhost) redirect URIs.")
    name = (name if isinstance(name, str) else "").strip()[:120] or "AI app"
    return OAuthClient.objects.create(client_id=secret()[:32], name=name, redirect_uris=redirect_uris)


def get_client(client_id, redirect_uri):
    client = OAuthClient.objects.filter(client_id=client_id or "").first()
    if client is None:
        raise OAuthError("invalid_client", "Unknown app.")
    if redirect_uri not in client.redirect_uris:
        raise OAuthError("invalid_request", "redirect_uri does not match the registration.")
    return client


def issue_code(client, user, redirect_uri, code_challenge, method):
    if method != "S256" or not (43 <= len(code_challenge or "") <= 128):
        raise OAuthError("invalid_request", "PKCE with code_challenge_method=S256 is required.")
    code = secret()
    AuthorizationCode.objects.create(
        code_hash=digest(code), client=client, user=user, redirect_uri=redirect_uri,
        code_challenge=code_challenge, expires_at=timezone.now() + CODE_TTL,
    )
    return code


def _pkce_matches(verifier, challenge):
    if not (43 <= len(verifier or "") <= 128):
        return False
    computed = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return hmac.compare_digest(computed, challenge)


def _mint(connection):
    access, refresh, now = secret(), secret(), timezone.now()
    connection.access_hash, connection.refresh_hash = digest(access), digest(refresh)
    connection.access_expires_at, connection.refresh_expires_at = now + ACCESS_TTL, now + REFRESH_TTL
    connection.save()
    return {
        "access_token": access, "token_type": "Bearer", "expires_in": int(ACCESS_TTL.total_seconds()),
        "refresh_token": refresh, "scope": SCOPE,
    }


@transaction.atomic
def exchange_code(client_id, code, redirect_uri, code_verifier):
    row = (
        AuthorizationCode.objects.select_for_update()
        .select_related("client", "user")
        .filter(code_hash=digest(code or ""), client__client_id=client_id or "")
        .first()
    )
    if row is None or row.used_at is not None or row.expires_at < timezone.now() or row.redirect_uri != redirect_uri:
        raise OAuthError("invalid_grant", "The authorization code is invalid or expired.")
    if not _pkce_matches(code_verifier, row.code_challenge) or not row.user.is_active:
        raise OAuthError("invalid_grant", "The authorization code is invalid or expired.")
    row.used_at = timezone.now()
    row.save(update_fields=["used_at"])
    return _mint(Connection(client=row.client, user=row.user))


@transaction.atomic
def refresh(client_id, refresh_token):
    conn = (
        Connection.objects.select_for_update()
        .select_related("user")
        .filter(refresh_hash=digest(refresh_token or ""), client__client_id=client_id or "", revoked_at__isnull=True)
        .first()
    )
    if conn is None or conn.refresh_expires_at < timezone.now() or not conn.user.is_active:
        raise OAuthError("invalid_grant", "The refresh token is invalid or expired.")
    return _mint(conn)  # rotates both tokens; the old refresh token stops working


def user_for_access_token(raw):
    """The user an access token belongs to, or None. Sync: call through sync_to_async."""
    conn = (
        Connection.objects.select_related("user")
        .filter(access_hash=digest(raw or ""), revoked_at__isnull=True, access_expires_at__gt=timezone.now())
        .first()
    )
    if conn is None or not conn.user.is_active:
        return None
    now = timezone.now()
    if conn.last_used_at is None or now - conn.last_used_at > timedelta(minutes=5):
        Connection.objects.filter(pk=conn.pk).update(last_used_at=now)
    return conn.user
