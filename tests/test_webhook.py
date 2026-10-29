from __future__ import annotations

import hashlib
import hmac
import json
import math
from typing import Any, Union

import pytest

from parserkit import Parserkit, WebhookVerificationError, verify_webhook

SECRET = "whsec_0123456789abcdef0123456789abcdef"
NOW = 1_790_000_000
EVENT = {
    "id": "evt_0123456789abcdef",
    "type": "job.succeeded",
    "created_at": "2026-10-29T01:00:00.000Z",
    "data": {"job": {"id": "job_0123456789abcdef"}},
}
BODY = json.dumps(EVENT)


def sign(body: Union[str, bytes], timestamp: int = NOW, secret: str = SECRET) -> str:
    raw = body.encode() if isinstance(body, str) else body
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + raw, hashlib.sha256).hexdigest()


def header(body: Union[str, bytes] = BODY, timestamp: int = NOW, secret: str = SECRET) -> str:
    return f"t={timestamp},v1={sign(body, timestamp, secret)}"


def test_returns_the_event_for_a_good_signature() -> None:
    event = verify_webhook(BODY, header(), SECRET, now=NOW)
    assert event["id"] == EVENT["id"]
    assert event["type"] == "job.succeeded"


def test_accepts_raw_bytes() -> None:
    raw = BODY.encode()
    assert verify_webhook(raw, header(raw), SECRET, now=NOW)["id"] == EVENT["id"]
    assert verify_webhook(memoryview(raw), header(raw), SECRET, now=NOW)["id"] == EVENT["id"]


def test_accepts_any_of_several_v1_values() -> None:
    value = f"t={NOW},v1={'0' * 64},v1={sign(BODY)}"
    assert verify_webhook(BODY, value, SECRET, now=NOW)["id"] == EVENT["id"]


def test_accepts_any_of_several_secrets() -> None:
    old = "whsec_old"
    assert verify_webhook(BODY, header(secret=old), [SECRET, old], now=NOW)["id"] == EVENT["id"]


@pytest.mark.parametrize(
    ("body", "signature", "secret"),
    [
        (BODY.replace("job.succeeded", "job.failed"), header(), SECRET),
        (BODY, header(), "whsec_wrong"),
        (BODY, f"t={NOW + 1},v1={sign(BODY)}", SECRET),
    ],
)
def test_rejects_a_signature_that_does_not_match(body: str, signature: str, secret: str) -> None:
    with pytest.raises(WebhookVerificationError) as info:
        verify_webhook(body, signature, secret, now=NOW)
    assert info.value.code == "INVALID_SIGNATURE"


@pytest.mark.parametrize("timestamp", [NOW - 301, NOW + 301])
def test_rejects_timestamps_outside_the_window(timestamp: int) -> None:
    with pytest.raises(WebhookVerificationError):
        verify_webhook(BODY, header(timestamp=timestamp), SECRET, now=NOW)


def test_takes_a_custom_tolerance() -> None:
    old = header(timestamp=NOW - 600)
    assert verify_webhook(BODY, old, SECRET, now=NOW, tolerance=900)["id"] == EVENT["id"]
    with pytest.raises(WebhookVerificationError):
        verify_webhook(BODY, header(timestamp=NOW - 1), SECRET, now=NOW, tolerance=0)


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", "v1=abc", f"t=soon,v1={sign(BODY)}", f"t={NOW}", f"t={NOW},v1=xyz", f"t=\u0663,v1={sign(BODY)}"],
)
def test_rejects_missing_or_malformed_headers(value: Any) -> None:
    with pytest.raises(WebhookVerificationError):
        verify_webhook(BODY, value, SECRET, now=NOW)


def test_rejects_more_than_ten_v1_values() -> None:
    value = f"t={NOW}," + ",".join(["v1=" + "0" * 64] * 10) + f",v1={sign(BODY)}"
    with pytest.raises(WebhookVerificationError):
        verify_webhook(BODY, value, SECRET, now=NOW)


@pytest.mark.parametrize(
    "options", [{"tolerance": -1}, {"tolerance": math.inf}, {"tolerance": math.nan}, {"now": -5}, {"now": math.nan}]
)
def test_validates_tolerance_and_now(options: Any) -> None:
    with pytest.raises(ValueError):
        verify_webhook(BODY, header(), SECRET, **{"now": NOW, **options})


def test_needs_a_secret() -> None:
    with pytest.raises(ValueError):
        verify_webhook(BODY, header(), "", now=NOW)
    with pytest.raises(ValueError):
        verify_webhook(BODY, header(), [], now=NOW)


@pytest.mark.parametrize("body", ["not json", "[1, 2]", '{"id": "evt_1"}'])
def test_rejects_a_signed_body_that_is_not_an_event(body: str) -> None:
    with pytest.raises(WebhookVerificationError):
        verify_webhook(body, header(body), SECRET, now=NOW)


def test_is_on_the_client_too() -> None:
    client = Parserkit("pkit_live_x")
    assert client.webhooks.verify(BODY, header(), SECRET, now=NOW)["id"] == EVENT["id"]
    client.close()
