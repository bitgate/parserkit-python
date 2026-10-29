from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import time
from typing import List, Optional, Sequence, Tuple, Union, cast

from ._errors import WebhookVerificationError
from ._types import WebhookEvent

SIGNATURE_HEADER = "Parserkit-Signature"
DEFAULT_TOLERANCE_S = 300
MAX_SIGNATURES = 10

_TIMESTAMP = re.compile(r"[0-9]{1,12}")
_SIGNATURE = re.compile(r"[0-9a-fA-F]{64}")


def _parse_header(header: str) -> Tuple[Optional[str], List[str]]:
    timestamp: Optional[str] = None
    signatures: List[str] = []
    for part in header.split(","):
        key, sep, value = part.partition("=")
        if not sep:
            continue
        key, value = key.strip(), value.strip()
        if key == "t":
            timestamp = value
        elif key == "v1":
            signatures.append(value)
    return timestamp, signatures


def verify_webhook(
    raw_body: Union[bytes, bytearray, memoryview, str],
    signature_header: Optional[str],
    secret: Union[str, Sequence[str]],
    *,
    tolerance: float = DEFAULT_TOLERANCE_S,
    now: Optional[float] = None,
) -> WebhookEvent:
    """Checks a webhook delivery and returns its event.

    Pass the raw request body exactly as received, the Parserkit-Signature header and your whsec_ secret
    (or several, while you rotate). Raises WebhookVerificationError on a missing, malformed, stale or wrong
    signature.
    """
    if (
        isinstance(tolerance, bool)
        or not isinstance(tolerance, (int, float))
        or not math.isfinite(tolerance)
        or tolerance < 0
    ):
        raise ValueError("tolerance must be a finite number of seconds, 0 or more")
    current = time.time() if now is None else now
    if isinstance(current, bool) or not isinstance(current, (int, float)) or not math.isfinite(current) or current < 0:
        raise ValueError("now must be a finite number of Unix seconds, 0 or more")
    if signature_header is None or not signature_header.strip():
        raise WebhookVerificationError(f"the {SIGNATURE_HEADER} header is missing")
    secrets = [value for value in ([secret] if isinstance(secret, str) else list(secret)) if value]
    if not secrets:
        raise ValueError("pass the webhook secret")

    timestamp, signatures = _parse_header(signature_header)
    if len(signatures) > MAX_SIGNATURES:
        raise WebhookVerificationError(f"the {SIGNATURE_HEADER} header has more than {MAX_SIGNATURES} v1= signatures")
    if timestamp is None or not _TIMESTAMP.fullmatch(timestamp):
        raise WebhookVerificationError(f"the {SIGNATURE_HEADER} header has no valid t= timestamp")
    candidates = [value.lower() for value in signatures if _SIGNATURE.fullmatch(value)]
    if not candidates:
        raise WebhookVerificationError(f"the {SIGNATURE_HEADER} header has no valid v1= signature")

    if abs(current - int(timestamp)) > tolerance:
        raise WebhookVerificationError("the signature timestamp is outside the tolerance")

    # The API signs "<t>.<raw body>" with HMAC-SHA256, keyed by the whole whsec_ string
    body = raw_body.encode("utf-8") if isinstance(raw_body, str) else bytes(raw_body)
    signed = timestamp.encode("ascii") + b"." + body
    matched = False
    for value in secrets:
        expected = hmac.new(value.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        for candidate in candidates:
            if hmac.compare_digest(expected, candidate):
                matched = True
    if not matched:
        raise WebhookVerificationError("no signature matches this body and secret")

    try:
        event = json.loads(body)
    except ValueError:
        raise WebhookVerificationError("the signed body is not JSON") from None
    if not isinstance(event, dict) or not isinstance(event.get("id"), str) or not isinstance(event.get("type"), str):
        raise WebhookVerificationError("the signed body is not a webhook event")
    return cast(WebhookEvent, event)
