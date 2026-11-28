import os
import sys
import tempfile
import unittest
import asyncio
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))
_API_IMPORT_DIR = tempfile.TemporaryDirectory()
with patch.dict(os.environ, {
    "OMES_DATA_DIR": str(Path(_API_IMPORT_DIR.name) / "data"),
    "OMES_LICENSE_DB": str(Path(_API_IMPORT_DIR.name) / "licensing.db"),
    "OMES_REPORT_DIR": str(Path(_API_IMPORT_DIR.name) / "reports"),
}):
    from review import api

from review.licensing import LicensingStore


class AuthAPITests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = LicensingStore(Path(self.temp_dir.name) / "licensing.db")
        self.licensing_patch = patch.object(api, "licensing", self.store)
        self.licensing_patch.start()
        self.addCleanup(self.licensing_patch.stop)
        self.addCleanup(self.temp_dir.cleanup)

    @staticmethod
    def request(scheme="https"):
        return Request({
            "type": "http", "method": "POST", "path": "/api/auth/register",
            "headers": [], "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8080), "scheme": scheme, "query_string": b"",
        })

    def test_production_signup_requires_verification_and_resend_works(self):
        request = self.request(scheme="http")
        with patch.dict(os.environ, {"OMES_ENV": "production"}), patch.object(
            api, "_send_verification_email"
        ) as send_email:
            response = Response()
            result = api.register(
                api.Registration(email="verified@example.com", password="long-test-password"),
                request, response,
            )
            self.assertTrue(result["verification_required"])
            self.assertNotIn("omes_session", ";".join(response.headers.getlist("set-cookie")))
            self.assertIn("Secure", ";".join(response.headers.getlist("set-cookie")))
            user = self.store.authenticate("verified@example.com", "long-test-password")
            self.assertFalse(user["email_verified"])

            with self.assertRaises(HTTPException) as login_error:
                api.login(
                    api.Credentials(email="verified@example.com", password="long-test-password"),
                    request, Response(),
                )
            self.assertEqual(login_error.exception.status_code, 403)

            first_token = send_email.call_args.args[1]
            api.resend_verification(
                api.Credentials(email="verified@example.com", password="long-test-password"),
                request,
            )
            second_token = send_email.call_args.args[1]
            self.assertNotEqual(first_token, second_token)
            self.assertIsNone(self.store.verify_email(first_token))

            verified_response = Response()
            verified = api.verify_email(
                api.EmailVerification(token=second_token), request, verified_response,
            )
            self.assertEqual(verified["email"], "verified@example.com")
            self.assertIn("omes_session", ";".join(verified_response.headers.getlist("set-cookie")))
            self.assertIn("Secure", ";".join(verified_response.headers.getlist("set-cookie")))

    def test_development_signup_still_starts_a_session_immediately(self):
        request = self.request()
        with patch.dict(os.environ, {"OMES_ENV": "development"}):
            response = Response()
            result = api.register(
                api.Registration(email="local@example.com", password="long-test-password"),
                request, response,
            )
        self.assertFalse(result["verification_required"])
        self.assertIn("omes_session", ";".join(response.headers.getlist("set-cookie")))
        user = self.store.authenticate("local@example.com", "long-test-password")
        self.assertTrue(user["email_verified"])

    def test_revoked_contract_cannot_sign_in(self):
        user = self.store.register(
            "revoked@example.com", "long-test-password", "revoked-device",
        )
        self.store.set_entitlement(
            user["email"], "revoke", "operator@example.com", "Contract terminated",
        )
        with self.assertRaises(HTTPException) as login_error:
            api.login(
                api.Credentials(email=user["email"], password="long-test-password"),
                self.request(), Response(),
            )
        self.assertEqual(login_error.exception.status_code, 403)
        self.assertIn("revoked", login_error.exception.detail)

    def test_ses_failure_keeps_signup_pending_and_resend_is_retryable(self):
        request = self.request()
        credentials = api.Registration(
            email="delivery@example.com", password="long-test-password",
        )
        with patch.dict(os.environ, {"OMES_ENV": "production"}), patch.object(
            api, "_send_verification_email", side_effect=RuntimeError("SES unavailable"),
        ), patch.object(api.logger, "exception"):
            result = api.register(credentials, request, Response())
            self.assertTrue(result["verification_required"])
            self.assertFalse(result["verification_email_sent"])
            with self.assertRaises(HTTPException) as resend_error:
                api.resend_verification(
                    api.Credentials(email=credentials.email, password=credentials.password),
                    request,
                )
        self.assertEqual(resend_error.exception.status_code, 503)
        self.assertFalse(self.store.authenticate(
            credentials.email, credentials.password,
        )["email_verified"])

    def test_production_readiness_needs_no_payment_processor(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            estate_root = Path(temp_dir) / "estate"
            estate_root.mkdir()
            with patch.dict(os.environ, {
                "OMES_ENV": "production",
                "OMES_DATA_DIR": temp_dir,
                "OMES_PUBLIC_URL": "https://omes.example.com",
                "OMES_EMAIL_FROM": "OMES <no-reply@omes.example.com>",
                "OMES_CORS_ORIGINS": "https://omes.example.com",
                "OMES_AGENT_ONLY": "true",
            }, clear=True):
                api._validate_production_config()
                request = Request({
                    "type": "http", "method": "POST", "path": "/api/jobs/discovery",
                    "headers": [], "client": ("127.0.0.1", 12345),
                    "server": ("127.0.0.1", 8080), "scheme": "https", "query_string": b"",
                })
                with self.assertRaises(HTTPException) as scan_error:
                    api.start_discovery(
                        api.DiscoveryRequest(estate_roots=[str(estate_root)]), request,
                    )
                self.assertEqual(scan_error.exception.status_code, 403)
        paths = {route.path for route in api.app.routes}
        self.assertNotIn("/api/billing/checkout", paths)
        self.assertNotIn("/api/billing/webhook", paths)

    def test_production_hsts_is_set_when_proxy_uses_http_upstream(self):
        request = self.request(scheme="http")

        async def call_next(_request):
            return Response()

        with patch.dict(os.environ, {"OMES_ENV": "production"}):
            response = asyncio.run(api.security_headers(request, call_next))
        self.assertEqual(
            response.headers["Strict-Transport-Security"],
            "max-age=31536000; includeSubDomains",
        )


if __name__ == "__main__":
    unittest.main()
