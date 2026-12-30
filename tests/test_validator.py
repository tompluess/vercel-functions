"""Unit tests for MocoWebhookValidator."""

import time

import pytest

from api.moco_webhook_validator import MocoWebhookValidator


def make_validator(secret: str = "shh", account: str = "solar") -> MocoWebhookValidator:
    return MocoWebhookValidator(secret=secret, expected_account_url=account)


def test_verify_signature_accepts_matching_hmac():
    v = make_validator()
    body = b'{"hello":"world"}'
    import hashlib, hmac
    sig = hmac.new(b"shh", body, hashlib.sha256).hexdigest()
    assert v.verify_signature(body, sig) is True


def test_verify_signature_rejects_mismatched_hmac():
    v = make_validator()
    assert v.verify_signature(b'{"hello":"world"}', "deadbeef") is False


def test_verify_signature_rejects_empty_header():
    v = make_validator()
    assert v.verify_signature(b'{"hello":"world"}', "") is False


def test_timestamp_fresh_accepts_now():
    v = make_validator()
    assert v.timestamp_fresh(str(int(time.time() * 1000))) is True


@pytest.mark.parametrize("age_seconds, fresh", [
    (20 * 60, True),         # one of Moco's later retries
    (24 * 3600 - 60, True), (24 * 3600 + 60, False),
    (-240, True), (-360, False),  # Moco's clock ahead of ours
])
def test_timestamp_fresh_window(age_seconds, fresh):
    sent = int((time.time() - age_seconds) * 1000)
    assert make_validator().timestamp_fresh(str(sent)) is fresh


def test_timestamp_fresh_rejects_non_numeric():
    v = make_validator()
    assert v.timestamp_fresh("not-a-number") is False


def test_account_matches():
    v = make_validator(account="solar")
    assert v.account_matches("solar") is True
    assert v.account_matches("other") is False
    assert v.account_matches("") is False
