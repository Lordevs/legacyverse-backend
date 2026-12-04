"""Mounted at the site root: AI apps expect /.well-known/* and /oauth/* there."""
from django.urls import path, re_path

from . import views

urlpatterns = [
    path(".well-known/oauth-authorization-server", views.authorization_server_metadata),
    re_path(r"^\.well-known/oauth-protected-resource(?P<suffix>/.*)?$", views.protected_resource_metadata),
    path("oauth/register", views.register),
    path("oauth/authorize", views.authorize),
    path("oauth/token", views.token),
    path("api/connectors/client/", views.client_info),
    path("api/connectors/authorize/", views.authorize_decision),
    path("api/connectors/connections/", views.connections),
    path("api/connectors/connections/<int:pk>/", views.revoke_connection),
]
