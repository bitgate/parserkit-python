from __future__ import annotations

import email.utils
import json
import re
import time
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Mapping, Optional, TypedDict, Union

if TYPE_CHECKING:
    from ._types import Job

ApiErrorCode = Literal[
    "INVALID_REQUEST",
    "INVALID_SCHEMA",
    "UNAUTHORIZED",
    "INSUFFICIENT_CREDIT",
    "FORBIDDEN",
    "PLAN_REQUIRED",
    "HTTPS_REQUIRED",
    "NOT_FOUND",
    "SOURCE_NOT_FOUND",
    "JOB_NOT_FOUND",
    "METHOD_NOT_ALLOWED",
    "IDEMPOTENCY_CONFLICT",
    "CONFLICT",
    "UPLOAD_ALREADY_RECEIVED",
    "UPLOAD_EXPIRED",
    "FILE_TOO_LARGE",
    "UNSUPPORTED_FORMAT",
    "PASSWORD_REQUIRED",
    "TOO_MANY_PAGES",
    "CORRUPT_FILE",
    "LLM_REFUSED",
    "RATE_LIMITED",
    "BUSY",
    "CONTENT_REFUSALS",
    "INTERNAL",
    "NOT_IMPLEMENTED",
    "LLM_UNAVAILABLE",
    "OCR_UNAVAILABLE",
    "CONTAINER_UNAVAILABLE",
    "TIMEOUT",
]
"""Every code the API answers with."""

JobErrorCode = Literal[
    "CORRUPT_FILE",
    "PASSWORD_REQUIRED",
    "TOO_MANY_PAGES",
    "TOO_MANY_SCANNED_PAGES",
    "UNSUPPORTED_FORMAT",
    "FILE_TOO_LARGE",
    "SOURCE_NOT_FOUND",
    "SOURCE_CHANGED",
    "INSUFFICIENT_CREDIT",
    "LLM_REFUSED",
    "LLM_UNAVAILABLE",
    "OCR_UNAVAILABLE",
    "BUDGET_EXHAUSTED",
    "REMEDIATION_FAILED",
    "TIMEOUT",
    "CONTAINER_UNAVAILABLE",
    "RATE_LIMITED",
    "CONTENT_REFUSALS",
    "INTERNAL",
]
"""The codes a failed job carries in job["error"]["code"]."""

ClientErrorCode = Literal[
    "MISSING_API_KEY",
    "CONNECTION_ERROR",
    "REQUEST_TIMEOUT",
    "WAIT_TIMEOUT",
    "INVALID_SIGNATURE",
    "INVALID_RESPONSE",
    "DATA_UNAVAILABLE",
]
"""Codes the SDK raises itself."""

ErrorCode = Union[ApiErrorCode, JobErrorCode, ClientErrorCode]

# The status a request that waited for a failed job answers with, mirrored from the API
JOB_ERROR_STATUS: Dict[str, int] = {
    "CORRUPT_FILE": 422,
    "PASSWORD_REQUIRED": 422,
    "TOO_MANY_PAGES": 422,
    "TOO_MANY_SCANNED_PAGES": 422,
    "UNSUPPORTED_FORMAT": 415,
    "FILE_TOO_LARGE": 413,
    "SOURCE_NOT_FOUND": 422,
    "SOURCE_CHANGED": 409,
    "INSUFFICIENT_CREDIT": 402,
    "LLM_REFUSED": 422,
    "LLM_UNAVAILABLE": 502,
    "OCR_UNAVAILABLE": 502,
    "BUDGET_EXHAUSTED": 422,
    "REMEDIATION_FAILED": 422,
    "TIMEOUT": 504,
    "CONTAINER_UNAVAILABLE": 503,
    "RATE_LIMITED": 429,
    "CONTENT_REFUSALS": 429,
    "INTERNAL": 500,
}


class Issue(TypedDict):
    path: str
    message: str


MAX_MESSAGE_CHARS = 1_000
MAX_DETAILS_CHARS = 10_000
MAX_ISSUES = 100


def _cap(text: str, limit: int) -> str:
    return f"{text[:limit]}..." if len(text) > limit else text


def _cap_details(details: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return details if len(json.dumps(details)) <= MAX_DETAILS_CHARS else {}
    except (TypeError, ValueError, RecursionError):
        return {}


class ParserkitError(Exception):
    """Every error the SDK raises. Match on `code`; `status` is None when no HTTP answer was involved."""

    code: str
    message: str
    status: Optional[int]
    request_id: Optional[str]
    """The Request-Id of the answer behind the error, also at the end of the message; quote it to support."""
    issues: List[Issue]
    """Field problems on INVALID_REQUEST and INVALID_SCHEMA."""
    retry_after: Optional[int]
    """Seconds the API asked us to wait before trying again."""
    details: Dict[str, Any]
    """Any other fields of the error body, like balance_micros and billing_url on INSUFFICIENT_CREDIT."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: Optional[int] = None,
        request_id: Optional[str] = None,
        issues: Optional[List[Issue]] = None,
        retry_after: Optional[int] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        message = _cap(message, MAX_MESSAGE_CHARS)
        self.request_id = None if request_id is None else _cap(request_id, 200)
        if self.request_id is not None:
            message = f"{message} (request_id: {self.request_id})"
        super().__init__(message)
        self.code = _cap(code, 100)
        self.message = message
        self.status = status
        self.issues = [
            {"path": _cap(issue["path"], MAX_MESSAGE_CHARS), "message": _cap(issue["message"], MAX_MESSAGE_CHARS)}
            for issue in (issues or [])[:MAX_ISSUES]
        ]
        self.retry_after = retry_after
        self.details = _cap_details(details or {})

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    def __repr__(self) -> str:
        return f"{type(self).__name__}(code={self.code!r}, status={self.status!r}, message={self.message!r})"


class NetworkError(ParserkitError):
    """The API could not be reached, or the connection dropped."""

    def __init__(self, message: str, code: str = "CONNECTION_ERROR") -> None:
        super().__init__(code, message)


class RequestTimeoutError(NetworkError):
    def __init__(self, message: str) -> None:
        super().__init__(message, "REQUEST_TIMEOUT")


class JobFailedError(ParserkitError):
    """The job finished with status "failed". The job, with its error, is on `job`."""

    job: Job

    def __init__(self, job: Job, status: Optional[int] = None, request_id: Optional[str] = None) -> None:
        error: Any = job.get("error")
        if error is None:
            error = {"code": "INTERNAL", "message": f"job {job['id']} failed"}
        elif not (
            isinstance(error, dict) and isinstance(error.get("code"), str) and isinstance(error.get("message"), str)
        ):
            error = {"code": "INVALID_RESPONSE", "message": f"job {job['id']} failed with a malformed error"}
        super().__init__(
            error["code"],
            error["message"],
            status=status or JOB_ERROR_STATUS.get(error["code"], 500),
            request_id=request_id,
        )
        self.job = job


class WaitTimeoutError(ParserkitError):
    """The job was still running when the wait ran out. `job` is the last snapshot; wait on it again later."""

    job: Job

    def __init__(self, job: Job, waited: float) -> None:
        super().__init__("WAIT_TIMEOUT", f"job {job['id']} is still {job['status']} after {round(waited)} s")
        self.job = job


class WebhookVerificationError(ParserkitError):
    def __init__(self, message: str) -> None:
        super().__init__("INVALID_SIGNATURE", message)


_COUNT = re.compile(r"[0-9]{1,15}")
_REQUEST_ID = re.compile(r"[\x21-\x7e]{1,200}")


def request_id_of(headers: Mapping[str, str], body: object = None) -> Optional[str]:
    """The Request-Id header, or the error body's request_id when the header is missing or malformed."""
    header = headers.get("request-id", "").strip()
    if _REQUEST_ID.fullmatch(header):
        return header
    error = body.get("error") if isinstance(body, dict) else None
    quoted = error.get("request_id") if isinstance(error, dict) else None
    return quoted if isinstance(quoted, str) and _REQUEST_ID.fullmatch(quoted) else None


def parse_count(value: str) -> Optional[int]:
    """A header count of 1 to 15 ASCII digits; anything else is None, so a hostile value never reaches int()."""
    return int(value) if _COUNT.fullmatch(value) else None


def parse_retry_after(value: Optional[str]) -> Optional[int]:
    if value is None:
        return None
    value = value.strip()
    seconds = parse_count(value)
    if seconds is not None:
        return seconds
    try:
        at = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0, int(at.timestamp() - time.time() + 0.999))


def _issues(value: object) -> List[Issue]:
    if not isinstance(value, list):
        return []
    return [
        {"path": item["path"], "message": item["message"]}
        for item in value
        if isinstance(item, dict) and isinstance(item.get("path"), str) and isinstance(item.get("message"), str)
    ]


def error_from_response(
    status: int, headers: Mapping[str, str], body: object, text: str, request_id: Optional[str]
) -> ParserkitError:
    retry_after = parse_retry_after(headers.get("retry-after"))
    error = body.get("error") if isinstance(body, dict) else None

    if isinstance(error, dict) and isinstance(error.get("code"), str) and isinstance(error.get("message"), str):
        details = {key: value for key, value in error.items() if key not in ("code", "message", "issues", "request_id")}
        return ParserkitError(
            error["code"],
            error["message"],
            status=status,
            request_id=request_id,
            issues=_issues(error.get("issues")),
            retry_after=retry_after,
            details=details,
        )

    # Not our error shape, so a proxy or the edge answered; a short plain-text body still helps
    snippet = text.strip()
    readable = f": {snippet[:200]}" if snippet and not snippet.startswith("<") else ""
    return ParserkitError(
        f"HTTP_{status}",
        f"the API answered HTTP {status}{readable}",
        status=status,
        request_id=request_id,
        retry_after=retry_after,
    )
