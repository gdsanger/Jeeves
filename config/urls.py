from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from oauth2_provider import views as oauth2_views

# OAuth 2.1 for the Jeeves MCP server (ADR 0033): only authorize, token, revoke and dynamic
# client registration (RFC 7591). The management views of django-oauth-toolkit stay off.
oauth_urlpatterns = (
    [
        path("authorize/", oauth2_views.AuthorizationView.as_view(), name="authorize"),
        path("token/", oauth2_views.TokenView.as_view(), name="token"),
        path("revoke_token/", oauth2_views.RevokeTokenView.as_view(), name="revoke-token"),
        path(
            "register/", oauth2_views.DynamicClientRegistrationView.as_view(), name="dcr-register"
        ),
        path(
            "register/<str:client_id>/",
            oauth2_views.DynamicClientRegistrationManagementView.as_view(),
            name="dcr-register-management",
        ),
    ],
    "oauth2_provider",
)

urlpatterns = [
    path("admin/", admin.site.urls),
    path("anmelden/", auth_views.LoginView.as_view(), name="login"),
    path("abmelden/", auth_views.LogoutView.as_view(), name="logout"),
    path("oauth/", include(oauth_urlpatterns)),
    # RFC 8414: authorization server metadata at the root of the domain.
    path(
        ".well-known/oauth-authorization-server",
        oauth2_views.OAuthServerMetadataView.as_view(),
        name="oauth-server-metadata",
    ),
    path("", include("jeeves.web.urls")),
]
