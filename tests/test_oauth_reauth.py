import os
import tempfile
import unittest
from http import HTTPStatus
from unittest import mock
from unittest.mock import MagicMock

from oauth2_client.credentials_manager import OAuthError, ServiceInformation

from psa_car_controller.common.utils import RateLimitException
from psa_car_controller.psa.connected_car_api.rest import ApiException
from psa_car_controller.psa.oauth import OpenIdCredentialManager, Oauth2PSACCApiConfig, OauthAPIClient, \
    LOGIN_EXPIRED_MSG
from psa_car_controller.psacc.application.psa_client import PSAClient
from psa_car_controller.psacc.model.car import Car, Cars

from tests.test_refresh_remote_token import get_remote_client

INVALID_GRANT = OAuthError(HTTPStatus.BAD_REQUEST, "invalid_grant", "grant is invalid")


def get_manager() -> OpenIdCredentialManager:
    service_information = ServiceInformation("https://auth.example", "https://token.example",
                                             "client_id", "client_secret", ["openid"], True)
    manager = OpenIdCredentialManager(service_information)
    manager.refresh_token = "refresh_token"
    return manager


def get_psa_client() -> PSAClient:
    with mock.patch("psa_car_controller.psacc.application.psa_client.Cars.load_cars", return_value=Cars()):
        client = PSAClient("refresh_token", "client_id", "client_secret", None, "customer_id",
                           "clientsB2CPeugeot", "FR")
    client.vehicles_list = Cars([Car("VIN", "vehicle_id", "Peugeot")])
    return client


class TestRefreshTokenReauth(unittest.TestCase):
    # refresh_token_now is rate limited process-wide (6 calls / 30 min): keep real calls few

    def test_invalid_grant_flags_login_expired_and_stops_retrying(self):
        # GIVEN a server that rejects the refresh token
        manager = get_manager()
        manager._refresh_token = MagicMock(side_effect=INVALID_GRANT)

        # WHEN the token is refreshed
        with self.assertLogs("psa_car_controller.psa.oauth", level="ERROR") as logs:
            self.assertFalse(manager.refresh_token_now())

        # THEN the manager knows a new login is needed, with a readable message
        self.assertTrue(manager.needs_reauth)
        self.assertIn(LOGIN_EXPIRED_MSG, logs.output[0])

        # AND later refreshes don't hit the server nor the rate limit
        for _ in range(10):
            self.assertFalse(manager.refresh_token_now())
        manager._refresh_token.assert_called_once()

    def test_other_oauth_errors_do_not_flag_login_expired(self):
        manager = get_manager()
        manager._refresh_token = MagicMock(
            side_effect=OAuthError(HTTPStatus.UNAUTHORIZED, "invalid_client", None))
        self.assertFalse(manager.refresh_token_now())
        self.assertFalse(manager.needs_reauth)

    def test_successful_refresh_clears_flag_and_calls_callbacks(self):
        manager = get_manager()
        manager.needs_reauth = True
        manager._refresh_token = MagicMock()
        callback = MagicMock()
        manager.refresh_callbacks.append(callback)

        manager.clear_reauth()  # what a new login does
        self.assertTrue(manager.refresh_token_now())

        self.assertFalse(manager.needs_reauth)
        callback.assert_called_once()

    def test_connect_with_code_clears_flag(self):
        manager = get_manager()
        manager.needs_reauth = True
        manager._token_request = MagicMock()
        manager.connect_with_code("x" * 36)
        self.assertFalse(manager.needs_reauth)


class TestCallApiRateLimit(unittest.TestCase):
    def test_rate_limited_refresh_reraises_original_api_exception(self):
        # GIVEN an expired access token and a refresh that is rate limited
        config = Oauth2PSACCApiConfig()
        refresh = MagicMock(side_effect=RateLimitException("refresh_token_now"))
        config.set_refresh_callback(refresh)
        client = OauthAPIClient(config)
        unauthorized = ApiException(status=401, reason="Unauthorized")
        client._ApiClient__call_api = MagicMock(side_effect=unauthorized)

        # WHEN an api call is made
        # THEN the caller gets the ApiException it already handles, not a RateLimitException
        with self.assertRaises(ApiException) as ctx:
            client.call_api("/user/vehicles/{id}/status", "GET")
        self.assertIs(ctx.exception, unauthorized)
        refresh.assert_called_once()


class TestPSAClientReauth(unittest.TestCase):
    def test_vehicle_info_is_not_polled_when_login_expired(self):
        client = get_psa_client()
        client.manager.needs_reauth = True
        with mock.patch.object(client, "api") as api:
            self.assertIsNone(client.get_vehicle_info("VIN"))
        api.assert_not_called()

    def test_api_failure_from_expired_login_logs_one_readable_line(self):
        client = get_psa_client()

        def fail(*_):
            client.manager.needs_reauth = True  # what refresh_token_now does on invalid_grant
            raise ApiException(status=401, reason="Unauthorized")

        api = MagicMock()
        api.get_vehicle_status.side_effect = fail
        with mock.patch.object(client, "api", return_value=api), \
                self.assertLogs("psa_car_controller.psacc.application.psa_client", level="ERROR") as logs:
            self.assertIsNone(client.get_vehicle_info("VIN"))
        self.assertEqual(1, len(logs.output))
        self.assertIn(LOGIN_EXPIRED_MSG, logs.output[0])
        api.get_vehicle_status.assert_called_once()

    def test_rotated_refresh_token_is_saved_immediately(self):
        client = get_psa_client()
        with tempfile.TemporaryDirectory() as tmp:
            client.config_file = os.path.join(tmp, "config.json")
            client.manager._refresh_token = MagicMock()
            client.manager.refresh_token = "new_refresh_token"
            # call the callbacks directly: no real token request, no rate limit used
            for callback in client.manager.refresh_callbacks:
                callback()
            with open(client.config_file, encoding="utf-8") as f:
                self.assertIn("new_refresh_token", f.read())


class TestRemoteTokenReauth(unittest.TestCase):
    def test_remote_refresh_reports_login_expired(self):
        remote_client = get_remote_client()
        remote_client.manager.refresh_token_now.return_value = False
        remote_client.manager.needs_reauth = True
        with self.assertLogs("psa_car_controller.psa.RemoteClient", level="ERROR") as logs:
            self.assertFalse(remote_client._refresh_remote_token(force=True))
        self.assertIn(LOGIN_EXPIRED_MSG, logs.output[0])
        self.assertNotIn("otp", logs.output[0].lower())
