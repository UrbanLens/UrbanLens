"""
A deactivated account's credentials stop working everywhere at once.

Deactivation is how an account is suspended, and a session already ends with it. An OAuth token or an API key
is a way into the same account, so each entry point that takes one refuses it once its owner is inactive: the
external API, the token endpoint's refresh, code and device grants, token introspection, a socket's connect, and a socket
already open.
"""

from __future__ import annotations

import base64
from datetime import timedelta
import hashlib

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User
from django.http import Http404
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker
from oauth2_provider.models import (
    get_access_token_model,
    get_application_model,
    get_device_grant_model,
    get_grant_model,
    get_refresh_token_model,
)

from urbanlens.core.tests.testcase import TestCase, TransactionTestCase
from urbanlens.dashboard.consumers import UserNotificationConsumer, _credential_is_still_valid
from urbanlens.dashboard.controllers.media_auth import CredentialOrSessionMediaMixin
from urbanlens.dashboard.models.account.model import ApiKey, ApiKeyScope
from urbanlens.dashboard.services.auth.api_keys import generate_api_key
from urbanlens.dashboard.tests.hypothesis.websocket_helpers import WebsocketCommunicator
from urbanlens.dashboard.websocket_auth import ApiKeyAuthMiddleware

Application = get_application_model()
AccessToken = get_access_token_model()
RefreshToken = get_refresh_token_model()
Grant = get_grant_model()
DeviceGrant = get_device_grant_model()


def _oauth_token(user: User, suffix: str, *, scope: str = "profile:read") -> tuple[AccessToken, RefreshToken]:
    application = Application.objects.create(
        name=f"Mobile {suffix}",
        user=user,
        client_type=Application.CLIENT_PUBLIC,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris="urbanlens://oauth/callback",
    )
    access = AccessToken.objects.create(
        user=user,
        application=application,
        token=f"access-{suffix}",
        expires=timezone.now() + timedelta(hours=1),
        scope=scope,
    )
    refresh = RefreshToken.objects.create(
        user=user, application=application, token=f"refresh-{suffix}", access_token=access
    )
    return access, refresh


def _deactivate(user: User) -> None:
    User.objects.filter(pk=user.pk).update(is_active=False)


class OAuthOverHttpTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        baker.make(User)  # absorbs the bootstrap site-admin promotion
        self.user = baker.make(User)
        self.access, self.refresh = _oauth_token(self.user, "owner")

    def _whoami(self):
        return self.client.get(reverse("external_api:whoami"), HTTP_AUTHORIZATION=f"Bearer {self.access.token}")

    def test_the_validator_is_this_projects(self) -> None:
        self.assertEqual(
            settings.OAUTH2_PROVIDER.get("OAUTH2_VALIDATOR_CLASS"),
            "urbanlens.dashboard.services.auth.oauth_validator.ActiveOwnerOAuth2Validator",
        )

    def test_an_active_owners_token_is_served(self) -> None:
        self.assertEqual(self._whoami().status_code, 200)

    def test_a_deactivated_owners_token_is_refused(self) -> None:
        _deactivate(self.user)

        self.assertEqual(self._whoami().status_code, 401)

    def test_a_deactivated_owners_token_is_refused_on_a_dual_auth_view(self) -> None:
        """``DualAuthJsonView`` (the e2ee routes) has its own authenticator list, separate from ``ExternalApiView``."""
        AccessToken.objects.filter(pk=self.access.pk).update(scope="messages:read")
        url = reverse("e2ee.keys")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self.access.token}"}
        self.assertEqual(self.client.get(url, **headers).status_code, 200)

        _deactivate(self.user)

        self.assertEqual(self.client.get(url, **headers).status_code, 401)

    def test_a_deactivated_owners_token_is_not_served_media(self) -> None:
        """Media authentication answers a refused credential as it answers a missing file: a 404."""
        AccessToken.objects.filter(pk=self.access.pk).update(scope="media:read")
        request = RequestFactory().get("/media/probe/", HTTP_AUTHORIZATION=f"Bearer {self.access.token}")
        request.user = AnonymousUser()
        mixin = CredentialOrSessionMediaMixin()
        self.assertEqual(mixin.resolve_media_profile(request).user, self.user)

        _deactivate(self.user)

        self.assertIsNone(mixin.resolve_media_profile(request))
        with self.assertRaises(Http404):
            mixin.media_auth_failure_response(request)

    def test_a_deactivated_owners_refresh_token_is_not_exchanged(self) -> None:
        _deactivate(self.user)

        response = self.client.post(
            reverse("oauth2_provider:token"),
            {
                "grant_type": "refresh_token",
                "refresh_token": self.refresh.token,
                "client_id": self.refresh.application.client_id,
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_grant")

    def test_a_deactivated_owners_authorization_code_is_not_exchanged(self) -> None:
        verifier = "v" * 64
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        grant = Grant.objects.create(
            user=self.user,
            application=self.access.application,
            code="code-owner",
            expires=timezone.now() + timedelta(minutes=5),
            redirect_uri="urbanlens://oauth/callback",
            scope="profile:read",
            code_challenge=challenge,
            code_challenge_method="S256",
        )
        _deactivate(self.user)

        response = self.client.post(
            reverse("oauth2_provider:token"),
            {
                "grant_type": "authorization_code",
                "code": grant.code,
                "redirect_uri": grant.redirect_uri,
                "client_id": grant.application.client_id,
                "code_verifier": verifier,
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_grant")

    def _device_token(self):
        application = Application.objects.create(
            name="Television",
            user=self.user,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_DEVICE_CODE,
        )
        device = DeviceGrant.objects.create(
            user=self.user,
            device_code="device-owner",
            user_code="ABCD1234",
            scope="profile:read",
            expires=timezone.now() + timedelta(minutes=10),
            status=DeviceGrant.AUTHORIZED,
            client_id=application.client_id,
        )
        return self.client.post(
            reverse("oauth2_provider:token"),
            {
                "grant_type": Application.GRANT_DEVICE_CODE,
                "device_code": device.device_code,
                "client_id": application.client_id,
            },
        )

    def test_an_active_owners_approved_device_gets_a_token(self) -> None:
        response = self._device_token()

        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("access_token", response.json())

    def test_a_deactivated_owners_approved_device_gets_no_token(self) -> None:
        _deactivate(self.user)

        response = self._device_token()

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_grant")
        self.assertFalse(AccessToken.objects.filter(user=self.user).exclude(pk=self.access.pk).exists())

    def test_another_client_cannot_exchange_an_approved_device_code(self) -> None:
        owner_app = Application.objects.create(
            name="Television",
            user=self.user,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_DEVICE_CODE,
        )
        other_app = Application.objects.create(
            name="Other Television",
            user=self.user,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_DEVICE_CODE,
        )
        device = DeviceGrant.objects.create(
            user=self.user,
            device_code="device-other-client",
            user_code="EFGH5678",
            scope="profile:read",
            expires=timezone.now() + timedelta(minutes=10),
            status=DeviceGrant.AUTHORIZED,
            client_id=owner_app.client_id,
        )

        response = self.client.post(
            reverse("oauth2_provider:token"),
            {
                "grant_type": Application.GRANT_DEVICE_CODE,
                "device_code": device.device_code,
                "client_id": other_app.client_id,
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_grant")
        self.assertFalse(AccessToken.objects.filter(user=self.user).exclude(pk=self.access.pk).exists())

    def test_an_expired_approved_device_gets_no_token(self) -> None:
        application = Application.objects.create(
            name="Expired Television",
            user=self.user,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_DEVICE_CODE,
        )
        device = DeviceGrant.objects.create(
            user=self.user,
            device_code="device-expired",
            user_code="IJKL9012",
            scope="profile:read",
            expires=timezone.now() - timedelta(minutes=1),
            status=DeviceGrant.AUTHORIZED,
            client_id=application.client_id,
        )

        response = self.client.post(
            reverse("oauth2_provider:token"),
            {
                "grant_type": Application.GRANT_DEVICE_CODE,
                "device_code": device.device_code,
                "client_id": application.client_id,
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "expired_token")
        self.assertFalse(AccessToken.objects.filter(user=self.user).exclude(pk=self.access.pk).exists())

    def test_device_code_validator_refuses_a_deactivated_owner_directly(self) -> None:
        from types import SimpleNamespace

        from urbanlens.dashboard.services.auth.oauth_validator import ActiveOwnerOAuth2Validator

        application = Application.objects.create(
            name="Direct Validator Television",
            user=self.user,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_DEVICE_CODE,
        )
        device = DeviceGrant.objects.create(
            user=self.user,
            device_code="device-direct-inactive",
            user_code="MNOP3456",
            scope="profile:read",
            expires=timezone.now() + timedelta(minutes=10),
            status=DeviceGrant.AUTHORIZED,
            client_id=application.client_id,
        )
        _deactivate(self.user)

        status = ActiveOwnerOAuth2Validator().validate_device_code(
            application.client_id, device.device_code, SimpleNamespace()
        )
        self.assertIsNone(status)

    def _introspect(self) -> dict:
        secret = "resource-server-secret"
        server = Application.objects.create(
            name="Resource server",
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_CLIENT_CREDENTIALS,
            client_secret=secret,
        )
        credentials = base64.b64encode(f"{server.client_id}:{secret}".encode()).decode()
        response = self.client.post(
            reverse("oauth2_provider:introspect"),
            {"token": self.access.token},
            HTTP_AUTHORIZATION=f"Basic {credentials}",
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_introspection_reports_an_active_owners_token_active(self) -> None:
        self.assertTrue(self._introspect()["active"])

    def test_introspection_reports_a_deactivated_owners_token_inactive(self) -> None:
        _deactivate(self.user)

        self.assertEqual(self._introspect(), {"active": False})


def _run(coro):
    async def _wrap():
        return await coro

    return async_to_sync(_wrap)()


class SocketTests(TransactionTestCase):
    def setUp(self) -> None:
        baker.make(User)
        self.user = baker.make(User)
        self.access, _refresh = _oauth_token(self.user, "socket", scope="notifications:read")
        self.api_key, _raw = generate_api_key(self.user, "Mobile app")
        ApiKey.objects.filter(pk=self.api_key.pk).update(scopes=[ApiKeyScope.NOTIFICATIONS_READ.value])

    def test_a_deactivated_owners_oauth_token_cannot_open_a_socket(self) -> None:
        _deactivate(self.user)

        async def _test():
            comm = WebsocketCommunicator(
                ApiKeyAuthMiddleware(UserNotificationConsumer.as_asgi()), f"/ws/notifications/?key={self.access.token}"
            )
            comm.scope["user"] = AnonymousUser()
            connected, close_code = await comm.connect()
            self.assertFalse(connected)
            self.assertEqual(close_code, 4404)

        _run(_test())

    def test_an_open_socket_closes_when_its_credentials_owner_is_deactivated(self) -> None:
        self.assertTrue(_credential_is_still_valid(self.access))
        self.assertTrue(_credential_is_still_valid(self.api_key))
        _deactivate(self.user)

        self.assertFalse(_credential_is_still_valid(self.access))
        self.assertFalse(_credential_is_still_valid(self.api_key))
