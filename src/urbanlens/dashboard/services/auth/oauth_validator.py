"""OAuth2 token validation that ends with the owning account."""

from __future__ import annotations

from typing import Any

from oauth2_provider.models import get_device_grant_model
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauthlib.oauth2.rfc8628 import errors as rfc8628_errors

#: Grants that would mint a token without an account's own consent and second factor, or for no account at all.
REFUSED_GRANTS = frozenset({"password", "client_credentials"})

#: Authorized status string returned to oauthlib's RFC 8628 DeviceCodeGrant.
_DEVICE_CODE_AUTHORIZED = "authorized"


def _owner_is_active(request: Any) -> bool:
    user = getattr(request, "user", None)
    return user is not None and user.is_active


class ActiveOwnerOAuth2Validator(OAuth2Validator):
    """
    Refuses a deactivated account's access and refresh tokens, a token with no account, and :data:`REFUSED_GRANTS`.

    A deactivated account cannot sign in, but a token it issued earlier is a way into the same account, and
    django-oauth-toolkit only checks a token's expiry and scope. This covers every entry point that validates
    through ``OAUTH2_PROVIDER["OAUTH2_VALIDATOR_CLASS"]``: the external API, media authentication and the token
    endpoint. Sockets resolve tokens themselves (``websocket_auth``), introspection reads the token row
    (``controllers.oauth_introspect``), and the device grant checks the approving account in both
    ``oauth_device`` and ``validate_device_code``.
    """

    def validate_grant_type(self, client_id: str, grant_type: str, client: Any, request: Any, *args: Any, **kwargs: Any) -> bool:
        """
        Refuse :data:`REFUSED_GRANTS`.

        Args:
            client_id: The client's id.
            grant_type: The grant asked for.
            client: The client asking.
            request: The oauthlib request.
            *args: Passed through.
            **kwargs: Passed through.

        Returns:
            True when the client may use this grant.
        """
        return grant_type not in REFUSED_GRANTS and super().validate_grant_type(client_id, grant_type, client, request, *args, **kwargs)

    def validate_code(self, client_id: str, code: str, client: Any, request: Any, *args: Any, **kwargs: Any) -> bool:
        """
        Exchange an authorization code only while the account that granted it is active.

        Args:
            client_id: The client's id.
            code: The authorization code.
            client: The client presenting it.
            request: The oauthlib request, given the grant's user on success.
            *args: Passed through.
            **kwargs: Passed through.

        Returns:
            True when the code is valid for this client and its owner active.
        """
        return super().validate_code(client_id, code, client, request, *args, **kwargs) and _owner_is_active(request)

    def validate_bearer_token(self, token: str, scopes: list[str], request: Any) -> bool:
        """
        Accept a bearer token only while its owner is active.

        Args:
            token: The bearer token.
            scopes: The scopes the resource requires.
            request: The oauthlib request, given the token's user on success.

        Returns:
            True when the token is valid and its owner active.
        """
        return super().validate_bearer_token(token, scopes, request) and _owner_is_active(request)

    def validate_refresh_token(self, refresh_token: str, client: Any, request: Any, *args: Any, **kwargs: Any) -> bool:
        """
        Exchange a refresh token only while its owner is active.

        Args:
            refresh_token: The refresh token.
            client: The client presenting it.
            request: The oauthlib request, given the token's user on success.
            *args: Passed through.
            **kwargs: Passed through.

        Returns:
            True when the token is valid for this client and its owner active.
        """
        return super().validate_refresh_token(refresh_token, client, request, *args, **kwargs) and _owner_is_active(request)

    def validate_device_code(self, client_id: str, code: str, request: Any, *args: Any, **kwargs: Any) -> str | None:
        """
        Exchange a device code only for its client while the approving account is active.

        Args:
            client_id: The client's id.
            code: The device code presented at the token endpoint.
            request: The oauthlib request, populated with the grant's user and scopes when authorized.
            *args: Passed through.
            **kwargs: Passed through.

        Returns:
            An RFC 8628 polling status string, or None when the code is unknown, belongs to another client, or its owner is inactive.
        """
        parent = getattr(super(), "validate_device_code", None)
        if parent is not None:
            status: str | None = parent(client_id, code, request, *args, **kwargs)
            if status == _DEVICE_CODE_AUTHORIZED and not _owner_is_active(request):
                return None
            return status

        device = get_device_grant_model().objects.select_related("user").filter(device_code=code, client_id=client_id).first()
        if device is None:
            return None
        if device.is_expired():
            return rfc8628_errors.ExpiredTokenError.error
        if device.status == device.AUTHORIZATION_PENDING:
            return rfc8628_errors.AuthorizationPendingError.error
        if device.status == device.DENIED:
            return rfc8628_errors.AccessDenied.error
        if device.status != device.AUTHORIZED:
            return None

        request.user = device.user
        request.scopes = device.scope.split() if device.scope else []
        if not _owner_is_active(request):
            return None
        return _DEVICE_CODE_AUTHORIZED
