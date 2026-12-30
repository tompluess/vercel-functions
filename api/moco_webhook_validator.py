"""MocoWebhookValidator — verifies authenticity of inbound Moco webhooks."""

import hashlib
import hmac
import time


class MocoWebhookValidator:
    """Validates Moco webhook authenticity: HMAC signature, timestamp freshness,
    and that the event originated from the expected account."""

    # Moco repeats a failed webhook for a while, with the timestamp of the
    # first attempt. A narrow window would refuse those retries, and whatever
    # an upstream outage of more than a few minutes interrupted would be lost.
    MAX_AGE_SECONDS = 24 * 60 * 60
    MAX_CLOCK_SKEW_SECONDS = 300

    def __init__(self, *, secret: str, expected_account_url: str):
        self._secret = secret.encode()
        self._expected_account_url = expected_account_url

    def verify_signature(self, raw_body: bytes, header_signature: str) -> bool:
        if not header_signature:
            return False
        expected = hmac.new(self._secret, raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, header_signature)

    def timestamp_fresh(self, header_timestamp: str) -> bool:
        try:
            ts_ms = int(header_timestamp)
        except ValueError:
            return False
        age_seconds = time.time() - ts_ms / 1000
        return -self.MAX_CLOCK_SKEW_SECONDS <= age_seconds <= self.MAX_AGE_SECONDS

    def account_matches(self, header_account_url: str) -> bool:
        return header_account_url == self._expected_account_url
