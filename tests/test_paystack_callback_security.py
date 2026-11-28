"""HTML escaping, response headers, webhook statuses and admin 401 coverage."""
import hashlib
import hmac
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "test-service-key")

from fastapi.testclient import TestClient

import bot
import main


PAYLOAD = b'{"event":"charge.success","data":{"reference":"ref-123"}}'


def signed_request(body: bytes, secret: str = "paystack-secret", signature=None):
    if signature is None:
        signature = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()
    return {"X-Paystack-Signature": signature, "Content-Type": "application/json"}


class EscapeHelperTests(unittest.TestCase):
    def test_escape_helper_neutralises_user_data(self):
        self.assertEqual(
            bot.tg_escape("<script>alert('x')</script> & Co"),
            "&lt;script&gt;alert('x')&lt;/script&gt; &amp; Co",
        )
        self.assertEqual(bot.tg_escape("12 <Ojo> Street & 5"), "12 &lt;Ojo&gt; Street &amp; 5")
        self.assertEqual(bot.tg_escape(None), "")


class PaystackCallbackPageTests(unittest.TestCase):
    def test_reference_is_escaped_and_security_headers_are_set(self):
        payload = '<script>alert("xss")</script>'
        response = TestClient(main.app).get("/paystack/callback", params={"reference": payload})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("<script>", response.text)
        self.assertIn("&lt;script&gt;", response.text)
        self.assertEqual(
            response.headers["content-security-policy"],
            "default-src 'none'; style-src 'unsafe-inline'",
        )
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")

    def test_trxref_is_escaped_too(self):
        response = TestClient(main.app).get(
            "/paystack/callback", params={"trxref": "<img src=x onerror=alert(1)>"}
        )
        self.assertNotIn("<img", response.text)
        self.assertIn("&lt;img", response.text)

    def test_other_html_pages_carry_the_security_headers(self):
        # An invalid code takes the 404 HTML branch of /t/{public_code}.
        response = TestClient(main.app).get("/t/bad%20code")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")
        self.assertIn("default-src 'none'", response.headers["content-security-policy"])
        self.assertIn("style-src 'unsafe-inline'", response.headers["content-security-policy"])


class PaystackWebhookStatusTests(unittest.TestCase):
    def post(self, body=PAYLOAD, headers=None, secret="paystack-secret"):
        with patch.object(main, "PAYSTACK_SECRET_KEY", secret):
            return TestClient(main.app).post(
                "/webhook/paystack", content=body,
                headers=headers if headers is not None else signed_request(body, secret),
            )

    def test_missing_or_invalid_signature_is_401(self):
        self.assertEqual(self.post(headers={"Content-Type": "application/json"}).status_code, 401)
        self.assertEqual(self.post(headers=signed_request(PAYLOAD, signature="deadbeef")).status_code, 401)

    def test_unparseable_json_is_400(self):
        body = b"{not json"
        self.assertEqual(self.post(body=body, headers=signed_request(body)).status_code, 400)

    def test_ignored_event_is_200(self):
        body = b'{"event":"account.created"}'
        self.assertEqual(self.post(body=body, headers=signed_request(body)).status_code, 200)

    def test_duplicate_confirmation_is_200(self):
        with patch.object(main, "confirm_paystack_payment", AsyncMock(return_value={"status": "already processed"})) as confirm:
            response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "already processed")
        confirm.assert_awaited_once()

    def test_unexpected_error_after_valid_signature_is_500(self):
        with patch.object(main, "confirm_paystack_payment", AsyncMock(side_effect=RuntimeError("boom"))), \
             patch.object(main.logger, "error") as error:
            response = self.post()
        self.assertEqual(response.status_code, 500)
        self.assertIn("ref-123", error.call_args.args)


class AdminKeyTests(unittest.TestCase):
    def test_wrong_and_missing_admin_key_are_401(self):
        main._admin_failed_attempts.clear()
        with patch.object(main, "ADMIN_API_KEY", "correct-key"):
            client = TestClient(main.app)
            wrong = client.post("/admin/reload-delivery-bots", headers={"X-Admin-Key": "wrong"})
            missing = client.post("/admin/reload-delivery-bots")
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(missing.status_code, 401)


if __name__ == "__main__":
    unittest.main()
