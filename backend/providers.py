"""
Connections to outside services. Keys come from environment variables (see .env.example);
nothing secret is stored in code.

OTP_PROVIDER
    console  development only: the code is printed in the server window, no SMS is sent
    twilio   Twilio Verify sends and checks the code (TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN,
             TWILIO_VERIFY_SID)
    msg91    MSG91 OTP API sends and checks the code (MSG91_AUTH_KEY, MSG91_TEMPLATE_ID; the
             template must be DLT-approved)

Razorpay (RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET, RAZORPAY_WEBHOOK_SECRET)
    Orders API to collect money, payment fetch to confirm it, HMAC checks for the checkout
    signature and for webhooks. Use rzp_test_ keys until the business is approved for live.
"""

import hashlib
import hmac
import logging
import os
import secrets

import requests

log = logging.getLogger("providers")
TIMEOUT = 15


class ProviderError(Exception):
    """A service is misconfigured or refused the request. The message is safe to show."""


def env(name, required=True):
    value = os.environ.get(name, "").strip()
    if required and not value:
        raise ProviderError(f"Server setting {name} is missing. Add it to the .env file, or online to the "
                            "hosting dashboard's environment settings.")
    return value


# ------------------------------------------------------------------------------- OTP
class ConsoleOTP:
    """Generates the code here; the caller stores its hash. Never use in production."""
    name = "console"
    own_codes = True

    def send(self, phone, code):
        if os.environ.get("APP_ENV") == "production":
            raise ProviderError("The console OTP provider is disabled in production.")
        # Shown only in the server window, for testing without an SMS account.
        print(f"\n*** DEV OTP for +91 {phone}: {code} (valid 5 minutes) ***\n", flush=True)


class TwilioOTP:
    """Twilio Verify keeps the code itself; we only ask it to send and to check."""
    name = "twilio"
    own_codes = False

    def _auth(self):
        return env("TWILIO_ACCOUNT_SID"), env("TWILIO_AUTH_TOKEN")

    def _url(self, path):
        return f"https://verify.twilio.com/v2/Services/{env('TWILIO_VERIFY_SID')}/{path}"

    def send(self, phone, code=None):
        r = requests.post(self._url("Verifications"), auth=self._auth(), timeout=TIMEOUT,
                          data={"To": f"+91{phone}", "Channel": "sms"})
        if r.status_code >= 400:
            log.warning("Twilio send failed %s: %s", r.status_code, r.text[:300])
            raise ProviderError("We couldn't send the code. Check the number and try again.")

    def check(self, phone, code):
        r = requests.post(self._url("VerificationCheck"), auth=self._auth(), timeout=TIMEOUT,
                          data={"To": f"+91{phone}", "Code": code})
        if r.status_code == 404:  # expired or already used
            return False
        if r.status_code >= 400:
            log.warning("Twilio check failed %s: %s", r.status_code, r.text[:300])
            raise ProviderError("We couldn't check the code. Try again.")
        return r.json().get("status") == "approved"


class Msg91OTP:
    """MSG91 OTP API v5. The SMS template must be approved on DLT before codes are delivered."""
    name = "msg91"
    own_codes = False
    BASE = "https://control.msg91.com/api/v5/otp"

    def _headers(self):
        return {"authkey": env("MSG91_AUTH_KEY"), "accept": "application/json"}

    def send(self, phone, code=None):
        r = requests.post(self.BASE, headers=self._headers(), timeout=TIMEOUT,
                          params={"template_id": env("MSG91_TEMPLATE_ID"), "mobile": f"91{phone}",
                                  "otp_length": 6, "otp_expiry": 5})
        if r.status_code >= 400 or r.json().get("type") == "error":
            log.warning("MSG91 send failed %s: %s", r.status_code, r.text[:300])
            raise ProviderError("We couldn't send the code. Check the number and try again.")

    def check(self, phone, code):
        r = requests.get(f"{self.BASE}/verify", headers=self._headers(), timeout=TIMEOUT,
                         params={"otp": code, "mobile": f"91{phone}"})
        if r.status_code >= 500:
            raise ProviderError("We couldn't check the code. Try again.")
        return r.json().get("type") == "success"


def otp_provider():
    name = os.environ.get("OTP_PROVIDER", "console").strip().lower()
    providers = {"console": ConsoleOTP, "twilio": TwilioOTP, "msg91": Msg91OTP}
    if name not in providers:
        raise ProviderError(f"OTP_PROVIDER must be one of {', '.join(providers)}.")
    return providers[name]()


def new_code():
    return f"{secrets.randbelow(1_000_000):06d}"


# -------------------------------------------------------------------------- Razorpay
class Razorpay:
    API = "https://api.razorpay.com/v1"

    def __init__(self):
        self.key_id = env("RAZORPAY_KEY_ID")
        self.key_secret = env("RAZORPAY_KEY_SECRET")
        if os.environ.get("APP_ENV") != "production" and not self.key_id.startswith("rzp_test_"):
            raise ProviderError("Use Razorpay test keys (rzp_test_...) outside production.")

    @property
    def test_mode(self):
        return self.key_id.startswith("rzp_test_")

    def _call(self, method, path, **kw):
        r = requests.request(method, self.API + path, auth=(self.key_id, self.key_secret), timeout=TIMEOUT, **kw)
        if r.status_code >= 400:
            log.warning("Razorpay %s %s failed %s: %s", method, path, r.status_code, r.text[:300])
            raise ProviderError("The payment service refused the request. Try again shortly.")
        return r.json()

    def create_order(self, amount_paise, receipt, notes):
        return self._call("POST", "/orders", json={"amount": amount_paise, "currency": "INR",
                                                   "receipt": receipt, "notes": notes})

    def fetch_payment(self, payment_id):
        return self._call("GET", f"/payments/{payment_id}")

    def checkout_signature_ok(self, order_id, payment_id, signature):
        expected = hmac.new(self.key_secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature or "")


def webhook_signature_ok(raw_body: bytes, signature: str):
    secret = env("RAZORPAY_WEBHOOK_SECRET")
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature or "")
