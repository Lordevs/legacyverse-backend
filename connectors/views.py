from urllib.parse import urlencode

from django.conf import settings
from django.http import HttpResponse, HttpResponseRedirect
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import api_view, authentication_classes, parser_classes, permission_classes, throttle_classes
from rest_framework.parsers import FormParser, JSONParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle

from . import oauth
from .models import Connection

MCP_PATH = "/connector/mcp"


class OAuthThrottle(AnonRateThrottle):
    scope = "oauth"


def base_url(request):
    """The public origin of this backend (what AI apps see), without a trailing slash."""
    return (settings.CONNECTOR_BASE_URL or request.build_absolute_uri("/")).rstrip("/")


def _error(exc):
    return Response(exc.body(), status=exc.status, headers={"Cache-Control": "no-store"})


# ── Discovery ─────────────────────────────────────────────────────────────────

@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def protected_resource_metadata(request, suffix=""):
    """RFC 9728: tells an AI app which server signs users in for the MCP endpoint."""
    base = base_url(request)
    return Response({
        "resource": base + MCP_PATH,
        "authorization_servers": [base],
        "scopes_supported": [oauth.SCOPE],
        "bearer_methods_supported": ["header"],
    })


@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def authorization_server_metadata(request):
    """RFC 8414."""
    base = base_url(request)
    return Response({
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [oauth.SCOPE],
    })


@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([OAuthThrottle])
@parser_classes([JSONParser])
def register(request):
    """RFC 7591 dynamic client registration (public clients only)."""
    data = request.data if isinstance(request.data, dict) else {}
    try:
        if data.get("token_endpoint_auth_method", "none") != "none":
            raise oauth.OAuthError("invalid_client_metadata", "Only public clients (token_endpoint_auth_method=none) are supported.")
        client = oauth.register_client(data.get("client_name"), data.get("redirect_uris"))
    except oauth.OAuthError as exc:
        return _error(exc)
    return Response(
        {
            "client_id": client.client_id,
            "client_name": client.name,
            "redirect_uris": client.redirect_uris,
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
        status=201,
    )


# ── Authorization ─────────────────────────────────────────────────────────────

AUTHORIZE_PARAMS = ("client_id", "redirect_uri", "code_challenge", "code_challenge_method", "state")


@api_view(["GET"])
@authentication_classes([])
@permission_classes([AllowAny])
def authorize(request):
    """The URL AI apps send the user to. Validates, then hands over to the consent page in the web app."""
    q = request.query_params
    try:
        oauth.get_client(q.get("client_id"), q.get("redirect_uri"))
        if q.get("response_type") != "code":
            raise oauth.OAuthError("unsupported_response_type", "Only response_type=code is supported.")
        if q.get("code_challenge_method") != "S256" or not q.get("code_challenge"):
            raise oauth.OAuthError("invalid_request", "PKCE with code_challenge_method=S256 is required.")
    except oauth.OAuthError as exc:
        # The client or redirect URI can't be trusted, so show the error here instead of redirecting.
        return HttpResponse(f"Can't connect this app: {exc.description or exc.error}", status=400, content_type="text/plain")
    params = {k: q.get(k, "") for k in AUTHORIZE_PARAMS}
    return HttpResponseRedirect(f"{settings.FRONTEND_URL.rstrip('/')}/connect/authorize?{urlencode(params)}")


@api_view(["GET"])
def client_info(request):
    """For the consent page: who is asking?"""
    try:
        client = oauth.get_client(request.query_params.get("client_id"), request.query_params.get("redirect_uri"))
    except oauth.OAuthError as exc:
        return _error(exc)
    return Response({"name": client.name})


class DecisionSerializer(serializers.Serializer):
    client_id = serializers.CharField()
    redirect_uri = serializers.CharField()
    code_challenge = serializers.CharField()
    code_challenge_method = serializers.CharField()
    state = serializers.CharField(required=False, allow_blank=True, default="")
    approve = serializers.BooleanField()


@api_view(["POST"])
def authorize_decision(request):
    """The signed-in user approved or denied the app. Returns where to send them back to."""
    ser = DecisionSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    d = ser.validated_data
    try:
        client = oauth.get_client(d["client_id"], d["redirect_uri"])
        if d["approve"]:
            result = {"code": oauth.issue_code(client, request.user, d["redirect_uri"], d["code_challenge"], d["code_challenge_method"])}
        else:
            result = {"error": "access_denied"}
    except oauth.OAuthError as exc:
        return _error(exc)
    if d["state"]:
        result["state"] = d["state"]
    sep = "&" if "?" in d["redirect_uri"] else "?"
    return Response({"redirect_to": d["redirect_uri"] + sep + urlencode(result)})


# ── Tokens ────────────────────────────────────────────────────────────────────

@api_view(["POST"])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([OAuthThrottle])
@parser_classes([FormParser, JSONParser])
def token(request):
    d = request.data
    try:
        grant = d.get("grant_type")
        if grant == "authorization_code":
            body = oauth.exchange_code(d.get("client_id"), d.get("code"), d.get("redirect_uri"), d.get("code_verifier"))
        elif grant == "refresh_token":
            body = oauth.refresh(d.get("client_id"), d.get("refresh_token"))
        else:
            raise oauth.OAuthError("unsupported_grant_type")
    except oauth.OAuthError as exc:
        return _error(exc)
    return Response(body, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


# ── The user's connected apps ─────────────────────────────────────────────────

@api_view(["GET"])
def connections(request):
    rows = Connection.objects.filter(user=request.user, revoked_at__isnull=True, refresh_expires_at__gt=timezone.now()).select_related("client")
    return Response({
        "mcp_url": base_url(request) + MCP_PATH,
        "connections": [
            {"id": c.id, "name": c.client.name, "connected_at": c.created_at, "last_used_at": c.last_used_at}
            for c in rows
        ],
    })


@api_view(["DELETE"])
def revoke_connection(request, pk):
    updated = Connection.objects.filter(pk=pk, user=request.user, revoked_at__isnull=True).update(revoked_at=timezone.now())
    return Response(status=204 if updated else 404)
