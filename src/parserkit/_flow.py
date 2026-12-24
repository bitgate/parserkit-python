"""The request logic, written once as generators and run by the sync and async drivers in _client.

A flow yields Send (do this HTTP request, send back a Received or throw the httpx.RequestError)
and Sleep effects, and returns its result.
"""

from __future__ import annotations

import hashlib
import json
import math
import mimetypes
import os
import random
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any,
    AsyncIterator,
    Dict,
    FrozenSet,
    Generator,
    Iterator,
    List,
    Literal,
    Mapping,
    Optional,
    Tuple,
    TypeVar,
    Union,
    cast,
)
from urllib.parse import quote, urlencode

import httpx

from ._errors import (
    JobFailedError,
    NetworkError,
    ParserkitError,
    RequestTimeoutError,
    WaitTimeoutError,
    error_from_response,
    parse_count,
    parse_retry_after,
    request_id_of,
)
from ._types import (
    FileInput,
    Job,
    JobDocument,
    JobOutput,
    JobSummary,
    MarkdownDocument,
    MarkdownResult,
    Upload,
    UploadedFile,
)

T = TypeVar("T")

MULTIPART_MAX_BYTES = 25_000_000
"""Files up to this many bytes go straight into POST /v1/parse; bigger ones go through POST /v1/uploads."""

MAX_RESPONSE_BYTES = 10_000_000
"""The most the SDK reads of a JSON answer, except one that carries a job."""

MAX_JOB_RESPONSE_BYTES = 72_000_000
"""The most the SDK reads of an answer that carries a job, whose inline data can run to 64 MB."""

MAX_RETRIES = 10
"""The most retries a client or a single call may ask for."""

MAX_WAIT_S = 60
MAX_RETRY_AFTER_S = 60
MAX_CAUSE_CHARS = 500
POLL_GAP_S = 2.0
EXPIRY_MARGIN_S = 30.0
MAX_SAFE_INTEGER = 2**53 - 1
CHUNK_BYTES = 1 << 20
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

RetryPolicy = Literal["transient", "refusal"]
"""transient: retry 408, 429, 5xx (not 501) and network failures. refusal: retry only 429, for calls the API cannot deduplicate."""

# Everything after the scheme is optional, so a match never backtracks past one authority and stays linear
_URL_PARTS = re.compile(r"(https?:(?:\\?/){2})([^\s/\\?#\"'<>]*@)?([^\s?#\"'<>]*)([?#][^\s\"'<>]*)?", re.IGNORECASE)


def _redact_url(match: re.Match[str]) -> str:
    scheme, userinfo, rest, query = match.groups()
    return f"{scheme}{'' if userinfo is None else '[redacted]@'}{rest}{'' if query is None else '?[redacted]'}"


class _Omit:
    def __repr__(self) -> str:
        return "OMIT"


OMIT: Any = _Omit()
"""Marks a keyword argument that was not passed, so None can still mean null."""


def now() -> float:
    return time.monotonic()


@dataclass(frozen=True)
class Config:
    base_url: str
    timeout: float
    max_retries: int
    user_agent: str
    file_hosts: FrozenSet[str]
    local: bool
    max_download_bytes: int
    api_key: str = field(repr=False)

    def redact(self, text: str) -> str:
        return _URL_PARTS.sub(_redact_url, text.replace(self.api_key, "[redacted]"))

    def request_id(self, headers: Mapping[str, str], body: object = None) -> Optional[str]:
        """The answer's request id, redacted like any other text it carries."""
        found = request_id_of(headers, body)
        return None if found is None else self.redact(found)

    def redact_json(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, list):
            return [self.redact_json(item) for item in value]
        if isinstance(value, dict):
            return {self.redact(str(key)): self.redact_json(item) for key, item in value.items()}
        return value


@dataclass(frozen=True)
class Options:
    timeout: Optional[float] = None
    max_retries: Optional[int] = None


def check_timeout(value: object, name: str = "timeout") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive number of seconds")
    return float(value)


def check_retries(value: object, name: str = "max_retries") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_RETRIES:
        raise ValueError(f"{name} must be a whole number from 0 to {MAX_RETRIES}")
    return value


def options_of(timeout: Optional[float], max_retries: Optional[int]) -> Options:
    return Options(
        None if timeout is None else check_timeout(timeout),
        None if max_retries is None else check_retries(max_retries),
    )


def clamp_wait(value: Optional[float], fallback: int) -> int:
    if value is None:
        return fallback
    if isinstance(value, bool) or not isinstance(value, (int, float)) or math.isnan(value):
        raise ValueError("wait_s must be a number of seconds")
    if math.isinf(value):
        return MAX_WAIT_S if value > 0 else 0
    return min(MAX_WAIT_S, max(0, math.floor(value)))


def check_wait_timeout(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or math.isnan(value) or value < 0:
        raise ValueError("wait_timeout must be a number of seconds, 0 or more")
    return float(value)


@dataclass(frozen=True)
class Payload:
    name: str
    named: bool
    size: int
    content_type: Optional[str]
    data: Optional[bytes] = None
    path: Optional[Path] = None
    sent: List[str] = field(default_factory=list, compare=False)
    """The sha256 of each complete pass over the file, taken while it streamed."""

    def read(self) -> bytes:
        if self.data is not None:
            return self.data
        assert self.path is not None
        return self.path.read_bytes()

    def sha256(self) -> str:
        if self.data is None and self.sent:
            return self.sent[-1]
        return hashlib.sha256(self.read()).hexdigest()

    def content(self, asynchronous: bool) -> Union[bytes, Iterator[bytes], AsyncIterator[bytes]]:
        if self.data is not None:
            return self.data
        return self._achunks() if asynchronous else self._chunks()

    def _chunks(self) -> Iterator[bytes]:
        assert self.path is not None
        left = self.size
        digest = hashlib.sha256()
        with self.path.open("rb") as handle:
            while left > 0:
                chunk = handle.read(min(CHUNK_BYTES, left))
                if not chunk:
                    break
                left -= len(chunk)
                digest.update(chunk)
                yield chunk

            # The upload link was made for the size we measured, so a file that changed since cannot go out
            if left or handle.read(1):
                raise OSError(f"{self.path.name} changed size while it was being sent")
        self.sent.append(digest.hexdigest())

    async def _achunks(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks():
            yield chunk


def _guess_type(name: str) -> Optional[str]:
    return mimetypes.guess_type(name)[0]


def load_payload(file: FileInput, file_name: Optional[str], content_type: Optional[str]) -> Payload:
    if isinstance(file, (str, os.PathLike)):
        path = Path(file)
        name = file_name or path.name
        return Payload(name, True, path.stat().st_size, content_type or _guess_type(name), path=path)

    if isinstance(file, (bytes, bytearray, memoryview)):
        data = bytes(file)
        found: Optional[str] = None
    elif hasattr(file, "read"):
        data = file.read()
        if not isinstance(data, bytes):
            raise TypeError("open the file in binary mode")
        raw = getattr(file, "name", None)
        found = os.path.basename(raw) if isinstance(raw, str) and raw else None
    else:
        raise TypeError("file must be a path, bytes or a binary file object")

    chosen = file_name or found
    if chosen is None:
        return Payload("document", False, len(data), content_type, data=data)
    return Payload(chosen, True, len(data), content_type or _guess_type(chosen), data=data)


_UNSET: Any = object()


@dataclass
class Call:
    method: str
    url: str
    auth: bool
    retry: RetryPolicy
    body: Any = _UNSET
    form: Optional[Tuple[Dict[str, str], Payload]] = None
    payload: Optional[Payload] = None
    idempotency_key: Optional[str] = None
    extra_timeout: float = 0.0
    stream: bool = False
    done_on_retry: Tuple[int, ...] = ()
    """Statuses that mean success when an earlier attempt failed in any way."""
    retry_codes: Tuple[str, ...] = ()
    """Error codes retried with backoff on top of the retry policy."""
    options: Options = field(default_factory=Options)
    max_bytes: int = MAX_RESPONSE_BYTES


@dataclass(frozen=True)
class Send:
    call: Call


@dataclass(frozen=True)
class Sleep:
    seconds: float


Effect = Union[Send, Sleep]
Flow = Generator[Effect, object, T]


@dataclass(frozen=True)
class Received:
    status: int
    headers: httpx.Headers
    content: bytes = b""
    complete: bool = True
    response: Optional[httpx.Response] = None
    """Set, unread, for a successful streamed call; whoever takes it closes it."""
    bad_length: bool = False


class BodyReader:
    """Collects a response body and stops at its cap, so a hostile or broken answer cannot exhaust memory."""

    def __init__(self, response: httpx.Response, limit: int) -> None:
        self.limit = limit
        self.status = response.status_code
        self.headers = response.headers
        self.chunks: List[bytes] = []
        self.size = 0
        declared = response.headers.get("content-length")
        length = None if declared is None else parse_count(declared.strip())
        self.bad_length = declared is not None and length is None
        self.complete = not self.bad_length and (length is None or length <= limit)

    def feed(self, chunk: bytes) -> bool:
        if self.size + len(chunk) > self.limit:
            self.complete = False
            return False
        self.chunks.append(chunk)
        self.size += len(chunk)
        return True

    def received(self) -> Received:
        return Received(self.status, self.headers, b"".join(self.chunks), self.complete, bad_length=self.bad_length)


@dataclass(frozen=True)
class Reply:
    status: int
    headers: httpx.Headers
    body: Any
    response: Optional[httpx.Response] = None
    request_id: Optional[str] = None


def build_request(config: Config, call: Call, asynchronous: bool) -> httpx.Request:
    headers = {"Accept": "application/json", "User-Agent": config.user_agent}
    if call.auth:
        headers["Authorization"] = f"Bearer {config.api_key}"
    if call.idempotency_key is not None:
        headers["Idempotency-Key"] = call.idempotency_key
    if call.stream:
        headers["Accept-Encoding"] = "identity"

    base = config.timeout if call.options.timeout is None else call.options.timeout
    extensions = {"timeout": httpx.Timeout(base, read=base + call.extra_timeout).as_dict()}

    if call.payload is not None:
        headers["Content-Length"] = str(call.payload.size)
        if call.payload.content_type:
            headers["Content-Type"] = call.payload.content_type
        content = call.payload.content(asynchronous)
        return httpx.Request(call.method, call.url, headers=headers, content=content, extensions=extensions)
    if call.form is not None:
        fields, file = call.form
        files = {"file": (file.name, file.read(), file.content_type or "application/octet-stream")}
        return httpx.Request(call.method, call.url, headers=headers, data=fields, files=files, extensions=extensions)
    if call.body is not _UNSET:
        return httpx.Request(call.method, call.url, headers=headers, json=call.body, extensions=extensions)
    return httpx.Request(call.method, call.url, headers=headers, extensions=extensions)


_NOT_JSON: Any = object()


def _parse_json(text: str) -> Any:
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return _NOT_JSON


def _backoff(attempt: int) -> float:
    return min(8.0, 0.5 * 2.0 ** (attempt - 1)) + random.random() * 0.25


# A Retry-After past a minute is a daily cap or similar, so we hand it to the caller instead of sleeping
def _retry_delay(retry_after: Optional[int], attempt: int) -> Optional[float]:
    if retry_after is None:
        return _backoff(attempt)
    if retry_after > MAX_RETRY_AFTER_S:
        return None
    return retry_after + random.random() * 0.25


def _retryable(status: int, policy: RetryPolicy) -> bool:
    if status == 429:
        return True
    if policy == "refusal":
        return False
    return status == 408 or (status >= 500 and status != 501)


# A failed job answers 4xx or 5xx with the job attached; that is a result, never something to retry
def is_job_answer(body: object) -> bool:
    if not isinstance(body, dict):
        return False
    job = body.get("job")
    return isinstance(job, dict) and isinstance(job.get("id"), str) and isinstance(job.get("status"), str)


def netloc_of(url: httpx.URL) -> str:
    return url.netloc.decode("ascii", errors="replace").lower()


def _host_of(link: str) -> str:
    try:
        return netloc_of(httpx.URL(link)) or "the API"
    except httpx.InvalidURL:
        return "the API"


def check_link(config: Config, link: str) -> None:
    """Signed upload and download links must be https on a known file host, so a forged answer cannot send a file elsewhere."""

    def refuse(why: str) -> ParserkitError:
        return ParserkitError("INVALID_RESPONSE", f"the signed link {why}")

    try:
        url = httpx.URL(link)
    except (httpx.InvalidURL, TypeError):
        raise refuse("is not a valid URL") from None
    plain_loopback = url.scheme == "http" and config.local and url.host in LOOPBACK_HOSTS
    if url.scheme != "https" and not plain_loopback:
        raise refuse("is not https")
    if url.userinfo:
        raise refuse("carries credentials")
    if netloc_of(url) not in config.file_hosts:
        raise refuse(f"points at {netloc_of(url)}, which is not a Parserkit file host")


def _cause_text(error: BaseException) -> str:
    parts: List[str] = []
    current: Optional[BaseException] = error
    for _ in range(4):
        if current is None:
            break
        message = str(current)
        parts.append(f"{type(current).__name__}: {message}" if message else type(current).__name__)
        current = current.__cause__ or current.__context__
    return " <- ".join(parts)


# The cause keeps a redacted description only, never the original exception with its request and headers
def network_error(config: Config, error: httpx.RequestError, link: str) -> NetworkError:
    host = _host_of(link)
    failure: NetworkError
    if isinstance(error, httpx.TimeoutException):
        failure = RequestTimeoutError(f"no answer from {host} in time")
    else:
        failure = NetworkError(f"could not reach {host}")
    failure.__cause__ = Exception(config.redact(_cause_text(error))[:MAX_CAUSE_CHARS])
    failure.__suppress_context__ = True
    return failure


def request_flow(config: Config, call: Call) -> Flow[Reply]:
    if not call.auth:
        check_link(config, call.url)
    max_retries = config.max_retries if call.options.max_retries is None else call.options.max_retries
    attempt = 0
    while True:
        attempt += 1
        can_retry = attempt <= max_retries
        failure: Optional[httpx.RequestError] = None
        result: object = None
        try:
            result = yield Send(call)
        except httpx.RequestError as caught:
            failure = caught

        # We raise outside the except block, so the original error stays off __context__ too
        if failure is not None:
            if not can_retry or call.retry != "transient":
                raise network_error(config, failure, call.url)
            yield Sleep(_backoff(attempt))
            continue
        if not isinstance(result, Received):
            raise TypeError("a Send effect must be answered with a Received")
        status = result.status
        request_id = config.request_id(result.headers)

        # Redirects are never followed: the key must not travel, and a signed link must not leave the file host
        if 300 <= status < 400:
            raise ParserkitError(
                "INVALID_RESPONSE",
                f"{_host_of(call.url)} answered with a redirect, which the SDK does not follow",
                status=status,
                request_id=request_id,
            )
        if result.response is not None:
            return Reply(status, result.headers, None, result.response, request_id)
        if result.bad_length:
            raise ParserkitError(
                "INVALID_RESPONSE",
                f"{_host_of(call.url)} answered with a malformed Content-Length",
                status=status,
                request_id=request_id,
            )

        # The API never echoes the key, but nothing it answers should carry it into an error or a log
        text = result.content.decode("utf-8", errors="replace").replace(config.api_key, "[redacted]")
        body = _parse_json(text) if result.complete else _NOT_JSON
        done = attempt > 1 and status in call.done_on_retry
        if 200 <= status < 300 or done:
            if not result.complete:
                raise ParserkitError(
                    "INVALID_RESPONSE",
                    f"the API answered with more than {call.max_bytes} bytes",
                    status=status,
                    request_id=request_id,
                )
            if body is _NOT_JSON:
                raise ParserkitError(
                    "INVALID_RESPONSE",
                    "the API answered with a body that is not JSON",
                    status=status,
                    request_id=request_id,
                )
            return Reply(status, result.headers, body, request_id=request_id)
        if is_job_answer(body):
            return Reply(status, result.headers, body, request_id=config.request_id(result.headers, body))

        # An error quoting a signed link or any other URL keeps its path but loses the query
        try:
            quoted = None if body is _NOT_JSON else config.redact_json(body)
        except RecursionError:
            quoted = None
        request_id = config.request_id(result.headers, quoted)
        error = error_from_response(status, result.headers, quoted, config.redact(text), request_id)
        if not can_retry or not (_retryable(status, call.retry) or error.code in call.retry_codes):
            raise error
        delay = _retry_delay(error.retry_after, attempt)
        if delay is None:
            raise error
        yield Sleep(delay)


def url(config: Config, path: str, query: Optional[Dict[str, Any]] = None) -> str:
    pairs = {key: str(value) for key, value in (query or {}).items() if value is not None}
    return f"{config.base_url}{path}{'?' + urlencode(pairs) if pairs else ''}"


def segment(value: str) -> str:
    return quote(value, safe="")


def present(**fields: Any) -> Dict[str, Any]:
    return {key: value for key, value in fields.items() if value is not OMIT}


def given(**fields: Any) -> Dict[str, Any]:
    return {key: value for key, value in fields.items() if value is not None and value is not OMIT}


def call_flow(config: Config, method: str, path: str, retry: RetryPolicy, options: Options, **extra: Any) -> Flow[Any]:
    reply = yield from request_flow(
        config, Call(method, url(config, path), auth=True, retry=retry, options=options, **extra)
    )
    return reply.body


def delete_flow(config: Config, path: str, resource_id: str, options: Options) -> Flow[Dict[str, Any]]:
    yield from request_flow(
        config, Call("DELETE", url(config, path), auth=True, retry="transient", done_on_retry=(404,), options=options)
    )
    return {"id": resource_id, "deleted": True}


def page_flow(
    config: Config, path: str, query: Dict[str, Any], options: Options
) -> Flow[Tuple[List[Any], Optional[str]]]:
    reply = yield from request_flow(
        config, Call("GET", url(config, path, query), auth=True, retry="transient", options=options)
    )
    body = reply.body
    if not isinstance(body, dict) or not isinstance(body.get("items"), list):
        raise ParserkitError(
            "INVALID_RESPONSE", "the API answered without a list of items", request_id=reply.request_id
        )
    cursor = body.get("next_cursor")
    return body["items"], cursor if isinstance(cursor, str) else None


def clean_job(config: Config, job: Any) -> Any:
    """A failed job's message can quote signed links, so it is redacted on every job returned."""
    error = job.get("error") if isinstance(job, dict) else None
    if not isinstance(error, dict) or not isinstance(error.get("message"), str):
        return job
    return {**job, "error": {**error, "message": config.redact(error["message"])}}


def job_of(config: Config, reply: Reply) -> Job:
    body = reply.body
    job = body.get("job") if isinstance(body, dict) and isinstance(body.get("job"), dict) else body
    if not isinstance(job, dict) or not isinstance(job.get("id"), str) or not isinstance(job.get("status"), str):
        raise ParserkitError("INVALID_RESPONSE", "the API answered without a job", request_id=reply.request_id)
    return cast(Job, clean_job(config, job))


def _terminal(job: JobSummary) -> bool:
    return job["status"] in ("succeeded", "failed")


def get_job_flow(config: Config, job_id: str, wait_s: int, options: Options) -> Flow[Job]:
    reply = yield from _poll_flow(config, job_id, wait_s, options)
    return job_of(config, reply)


def _poll_flow(config: Config, job_id: str, wait_s: int, options: Options) -> Flow[Reply]:
    call = Call(
        "GET",
        url(config, f"/v1/jobs/{segment(job_id)}", {"wait": wait_s if wait_s > 0 else None}),
        auth=True,
        retry="transient",
        extra_timeout=float(wait_s),
        options=options,
        max_bytes=MAX_JOB_RESPONSE_BYTES,
    )
    return (yield from request_flow(config, call))


def wait_flow(
    config: Config,
    job_id: str,
    start: Optional[Job],
    deadline: float,
    wait_s: int,
    options: Options,
    first_gap: float = 0.0,
) -> Flow[Job]:
    started = now()
    job = start
    gap = first_gap
    request_id: Optional[str] = None
    while job is None or not _terminal(job):
        if gap > 0:
            yield Sleep(min(gap, max(0.0, deadline - now())))
        remaining = deadline - now()
        if job is not None and remaining <= 0:
            raise WaitTimeoutError(job, now() - started)

        # Each poll holds open on the API side; a quick answer still leaves a short gap before the next one
        polled = now()
        reply = yield from _poll_flow(config, job_id, max(0, min(wait_s, int(remaining))), options)
        job, request_id = job_of(config, reply), reply.request_id
        gap = POLL_GAP_S - (now() - polled)

    if job["status"] == "failed":
        raise JobFailedError(job, request_id=request_id)
    return job


def settle_flow(config: Config, reply: Reply, wait: bool, deadline: float, wait_s: int, options: Options) -> Flow[Job]:
    job = job_of(config, reply)
    if job["status"] == "failed":
        raise JobFailedError(job, reply.status if reply.status >= 400 else None, reply.request_id)
    if not wait or job["status"] == "succeeded":
        return job
    retry_after = min(parse_retry_after(reply.headers.get("retry-after")) or 0, MAX_WAIT_S)
    return (yield from wait_flow(config, job["id"], job, deadline, wait_s, options, float(retry_after)))


def create_upload_flow(
    config: Config,
    file_name: str,
    size: int,
    content_type: Optional[str],
    idempotency_key: Optional[str],
    options: Options,
) -> Flow[Upload]:
    body: Dict[str, Any] = {"file_name": file_name, "bytes": size}
    if content_type:
        body["content_type"] = content_type
    reply = yield from request_flow(
        config,
        Call(
            "POST",
            url(config, "/v1/uploads"),
            auth=True,
            retry="transient",
            body=body,
            idempotency_key=idempotency_key or str(uuid.uuid4()),
            options=options,
        ),
    )
    return _upload_of(reply.body, reply.request_id)


def is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_SAFE_INTEGER


def _upload_of(upload: object, request_id: Optional[str] = None) -> Upload:
    if (
        not isinstance(upload, dict)
        or not isinstance(upload.get("upload_id"), str)
        or not isinstance(upload.get("url"), str)
        or not is_count(upload.get("max_bytes"))
    ):
        raise ParserkitError(
            "INVALID_RESPONSE", "the upload link lacks a valid upload_id, url or max_bytes", request_id=request_id
        )
    return cast(Upload, upload)


def send_upload_flow(config: Config, upload: Upload, payload: Payload, options: Options) -> Flow[UploadedFile]:
    upload = _upload_of(upload)
    method = upload.get("method")
    if method != "PUT":
        raise ParserkitError("INVALID_RESPONSE", f"the upload link expects {method}, not PUT")
    if payload.size > upload["max_bytes"]:
        raise ParserkitError(
            "FILE_TOO_LARGE", f"the file is {payload.size} bytes; this upload link takes at most {upload['max_bytes']}"
        )

    # CONFLICT means another PUT to this link is still in flight, so we back off and try again
    call = Call(
        "PUT",
        upload["url"],
        auth=False,
        retry="transient",
        payload=payload,
        retry_codes=("CONFLICT",),
        options=options,
    )
    try:
        reply = yield from request_flow(config, call)
    except ParserkitError as error:
        if error.code != "UPLOAD_ALREADY_RECEIVED":
            raise

        # The link already took a file: ours only when its sha256 matches what we sent
        sent = payload.sha256()
        received = error.details.get("sha256")
        if not isinstance(received, str) or received.lower() != sent:
            raise
        return {"upload_id": upload["upload_id"], "bytes": payload.size, "sha256": sent}
    if not isinstance(reply.body, dict) or not isinstance(reply.body.get("upload_id"), str):
        raise ParserkitError(
            "INVALID_RESPONSE", "the file host answered the upload without an upload_id", request_id=reply.request_id
        )
    return cast(UploadedFile, reply.body)


def upload_flow(
    config: Config, payload: Payload, idempotency_key: Optional[str], options: Options
) -> Flow[UploadedFile]:
    upload = yield from create_upload_flow(
        config, payload.name, payload.size, payload.content_type, idempotency_key, options
    )
    return (yield from send_upload_flow(config, upload, payload, options))


@dataclass(frozen=True)
class Source:
    file: Optional[FileInput] = None
    file_url: Optional[str] = None
    upload_id: Optional[str] = None
    file_name: Optional[str] = None
    content_type: Optional[str] = None


Prepared = Union[Dict[str, Any], Payload]


def prepare_flow(config: Config, source: Source, options: Options, with_name: bool) -> Flow[Prepared]:
    count = sum(value is not None for value in (source.file, source.file_url, source.upload_id))
    if count != 1:
        raise TypeError("pass exactly one of file, file_url or upload_id")

    if source.file is not None:
        payload = load_payload(source.file, source.file_name, source.content_type)
        if payload.size <= MULTIPART_MAX_BYTES:
            return payload
        uploaded = yield from upload_flow(config, payload, None, options)
        return {"upload_id": uploaded["upload_id"]}
    if source.file_url is not None:
        fields: Dict[str, Any] = {"file_url": source.file_url}
        if with_name and source.file_name is not None:
            fields["file_name"] = source.file_name
        return fields
    return {"upload_id": source.upload_id}


# Multipart fields carry JSON for objects, arrays and booleans; the file part goes last because the API streams it
def attach(call: Call, prepared: Prepared, fields: Dict[str, Any], with_name: bool) -> None:
    if isinstance(prepared, Payload):
        form = {key: value if isinstance(value, str) else json.dumps(value) for key, value in fields.items()}
        if with_name and prepared.named:
            form["file_name"] = prepared.name
        call.form = (form, prepared)
    else:
        call.body = {**prepared, **fields}


@dataclass(frozen=True)
class ParseRequest:
    source: Source
    fields: Dict[str, Any]
    wait: bool
    wait_s: int
    wait_timeout: float
    idempotency_key: Optional[str]
    options: Options


def parse_flow(config: Config, request: ParseRequest) -> Flow[Job]:
    deadline = now() + request.wait_timeout
    key = request.idempotency_key or str(uuid.uuid4())
    prepared = yield from prepare_flow(config, request.source, request.options, True)

    call = Call(
        "POST",
        url(config, "/v1/parse", {"wait": request.wait_s}),
        auth=True,
        retry="transient",
        idempotency_key=key,
        extra_timeout=float(request.wait_s),
        options=request.options,
        max_bytes=MAX_JOB_RESPONSE_BYTES,
    )
    attach(call, prepared, request.fields, True)
    reply = yield from request_flow(config, call)
    return (yield from settle_flow(config, reply, request.wait, deadline, request.wait_s, request.options))


def from_sample_flow(config: Config, request: ParseRequest, hint: Optional[str]) -> Flow[Job]:
    deadline = now() + request.wait_timeout
    key = request.idempotency_key or str(uuid.uuid4())
    prepared = yield from prepare_flow(config, request.source, request.options, False)

    # A multipart sample takes its hint from the query string, JSON takes it in the body
    multipart = isinstance(prepared, Payload)
    query: Dict[str, Any] = {"wait": request.wait_s, "hint": hint if multipart else None}
    call = Call(
        "POST",
        url(config, "/v1/schemas/from-sample", query),
        auth=True,
        retry="transient",
        idempotency_key=key,
        extra_timeout=float(request.wait_s),
        options=request.options,
        max_bytes=MAX_JOB_RESPONSE_BYTES,
    )
    attach(call, prepared, {} if multipart or hint is None else {"hint": hint}, False)
    reply = yield from request_flow(config, call)
    return (yield from settle_flow(config, reply, request.wait, deadline, request.wait_s, request.options))


def _is_output(output: object) -> bool:
    return isinstance(output, dict) and isinstance(output.get("name"), str) and isinstance(output.get("url"), str)


def output_of(job: JobSummary, name: str) -> JobOutput:
    outputs: object = job.get("outputs")
    if not isinstance(outputs, list) or not all(_is_output(output) for output in outputs):
        raise ParserkitError("INVALID_RESPONSE", f"job {job.get('id')} has a malformed outputs list")
    for output in outputs:
        if output["name"] == name:
            return cast(JobOutput, output)
    names = ", ".join(output["name"] for output in outputs) or "no outputs"
    raise ParserkitError("NOT_FOUND", f"job {job.get('id')} has no {name} (it has {names})")


def _expires_soon(expires_at: object, margin: float = EXPIRY_MARGIN_S) -> bool:
    try:
        expires = datetime.fromisoformat(cast(str, expires_at).replace("Z", "+00:00"))
    except (ValueError, AttributeError, TypeError):
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return (expires - datetime.now(timezone.utc)).total_seconds() < margin


def _file_call(link: str, options: Options) -> Call:
    return Call("GET", link, auth=False, retry="transient", stream=True, options=options)


@dataclass(frozen=True)
class Opened:
    response: httpx.Response
    """Unread; whoever takes it closes it."""
    expected: Optional[int]
    """The size the output lists, or None when it lists none."""


def size_of(config: Config, output: JobOutput) -> Optional[int]:
    """The size an output lists, checked before any request; None when it lists none."""
    size: object = output.get("bytes")
    if size is None:
        return None
    if not is_count(size):
        raise ParserkitError("INVALID_RESPONSE", "the output lists a size that is not a whole number of bytes")
    count = cast(int, size)

    # The cap is the caller's, so a size the server lists can never raise it
    if count > config.max_download_bytes:
        raise ParserkitError(
            "FILE_TOO_LARGE",
            f"the output is {count} bytes, over max_download_bytes ({config.max_download_bytes}); "
            "raise max_download_bytes to download it",
            details={"bytes": count, "max_download_bytes": config.max_download_bytes},
        )
    return count


def _output_from(source: Union[JobSummary, JobOutput], name: Optional[str]) -> JobOutput:
    if "outputs" not in source:
        if not _is_output(source):
            raise ParserkitError("INVALID_RESPONSE", "the output lacks a name or a url")
        return source
    if name is None:
        raise TypeError('pass the output name, like "output.json"')
    return output_of(cast(JobSummary, source), name)


def check_output(config: Config, source: Union[JobSummary, JobOutput], name: Optional[str]) -> None:
    """Checks an output's link and size without any request."""
    output = _output_from(source, name)
    check_link(config, output["url"])
    size_of(config, output)


def _fetch_output(config: Config, output: JobOutput, options: Options) -> Flow[Opened]:
    expected = size_of(config, output)
    reply = yield from request_flow(config, _file_call(output["url"], options))
    assert reply.response is not None
    return Opened(reply.response, expected)


class DownloadMeter:
    """Holds a download to exactly the size its output lists, or to max_download_bytes when it lists none."""

    def __init__(self, config: Config, opened: Opened) -> None:
        self.expected = opened.expected
        self.limit = config.max_download_bytes if opened.expected is None else opened.expected
        self.size = 0
        headers = opened.response.headers
        self.request_id = config.request_id(headers)
        declared = headers.get("content-length")
        if declared is None:
            return
        length = parse_count(declared.strip())
        if length is None:
            raise self.refuse("the file host answered with a malformed Content-Length")

        # A coded body is counted after decoding, so its Content-Length says nothing about the size
        if headers.get("content-encoding", "").strip().lower() not in ("", "identity"):
            return
        if self.expected is not None and length != self.expected:
            raise self.refuse(f"the file host announced {length} bytes for an output of {self.expected}")
        if length > self.limit:
            raise self.refuse(f"the file host announced {length} bytes, over {self.limit}")

    def refuse(self, why: str) -> ParserkitError:
        return ParserkitError("INVALID_RESPONSE", why, request_id=self.request_id)

    def count(self, chunk: bytes) -> bytes:
        self.size += len(chunk)
        if self.size > self.limit:
            raise self.refuse(f"the download ran past {self.limit} bytes")
        return chunk

    def buffer(self) -> bytearray:
        """Room for the whole download when its size is known, so every byte is copied once."""
        return bytearray(self.expected or 0)

    def fill(self, buffer: bytearray, chunk: bytes) -> None:
        start = self.size
        self.count(chunk)
        if self.expected is None:
            buffer.extend(chunk)
        else:
            buffer[start : self.size] = chunk

    def finish(self) -> None:
        if self.expected is not None and self.size != self.expected:
            raise self.refuse(f"the download ended after {self.size} of {self.expected} bytes")


def _document_indexes(job: Job) -> List[int]:
    documents: object = job.get("documents")
    if not isinstance(documents, list) or not all(
        isinstance(document, dict) and is_count(document.get("index")) for document in documents
    ):
        raise ParserkitError("INVALID_RESPONSE", f"job {job.get('id')} has a malformed documents list")
    indexes = [document["index"] for document in documents]
    if len(set(indexes)) != len(indexes):
        raise ParserkitError("INVALID_RESPONSE", f"job {job.get('id')} lists a document twice")
    return indexes


def open_data_flow(config: Config, job: Job, options: Options) -> Flow[Tuple[Job, Optional[Opened]]]:
    """Opens the data_url of a job whose data was omitted, refreshing the job through jobs.get once if it expired.

    Nothing is opened when the refreshed job came back with its data inline.
    """
    job_id = job.get("id")
    if not isinstance(job_id, str):
        raise ParserkitError("INVALID_RESPONSE", "the job has no id")
    _document_indexes(job)
    current = job
    for margin in (EXPIRY_MARGIN_S, 0.0):
        link = current.get("data_url")
        if not isinstance(link, str):
            raise ParserkitError("DATA_UNAVAILABLE", f"job {job_id} omits its data and has no data_url")
        if not _expires_soon(current.get("data_url_expires_at"), margin):
            try:
                reply = yield from request_flow(config, _file_call(link, options))
            except ParserkitError as error:
                if error.status != 403:
                    raise
            else:
                assert reply.response is not None
                return current, Opened(reply.response, None)
        if margin:
            current = yield from get_job_flow(config, job_id, 0, options)
            if current.get("data_omitted") is not True:
                return current, None
    raise ParserkitError("DATA_UNAVAILABLE", f"the data_url of job {job_id} is still expired after a refresh")


def with_data(job: Job, raw: Union[bytes, bytearray], request_id: Optional[str]) -> Job:
    """The job as if its data had come inline, from the documents its data_url holds."""

    def refuse(code: str, why: str) -> ParserkitError:
        return ParserkitError(code, f"the data of job {job['id']} {why}", request_id=request_id)

    try:
        loaded = json.loads(raw)
    except (ValueError, RecursionError):
        raise refuse("INVALID_RESPONSE", "is not valid JSON") from None
    documents = loaded.get("documents") if isinstance(loaded, dict) else None
    if not isinstance(documents, list) or not all(isinstance(document, dict) for document in documents):
        raise refuse("INVALID_RESPONSE", "lacks a documents list")

    # Every document of the job, each once, or the data belongs to something else
    wanted = _document_indexes(job)
    found = [document.get("index") for document in documents]
    if not all(is_count(index) for index in found) or sorted(found) != sorted(wanted):
        raise refuse("DATA_UNAVAILABLE", "does not hold the job's documents")
    by_index = dict(zip(found, documents))
    ordered = [by_index[index] for index in wanted]
    single = ordered[0] if len(ordered) == 1 else None
    loaded_job = {
        **job,
        "documents": ordered,
        "data": None if single is None else single.get("data"),
        "verification": None if single is None else single.get("verification"),
        "data_omitted": False,
        "data_url": None,
        "data_url_expires_at": None,
    }
    return cast(Job, loaded_job)


def _markdown_document(job: Job, document: JobDocument) -> MarkdownDocument:
    data = document.get("data")
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("markdown"), str)
        or not isinstance(data.get("pages"), list)
    ):
        why = f"document {document['index']} of job {job['id']} came without its Markdown"
        raise ParserkitError("INVALID_RESPONSE", why)
    return {
        "index": document["index"],
        "name": document["name"],
        "kind": document["kind"],
        "verification": document["verification"],
        "markdown": data["markdown"],
        "pages": data["pages"],
    }


# As in output.md, a document among several starts with a comment that names it
def _named_markdown(document: MarkdownDocument) -> str:
    name = document["name"].replace("--", "- -")
    return f"<!-- file: {name} -->\n\n{document['markdown']}"


def markdown_of(job: Job) -> MarkdownResult:
    _document_indexes(job)
    documents = [_markdown_document(job, document) for document in job["documents"]]
    several = len(documents) > 1
    texts = [_named_markdown(document) if several else document["markdown"] for document in documents]
    return {
        "markdown": "\n\n".join(texts),
        "pages": [page for document in documents for page in document["pages"]],
        "documents": documents,
        "job": job,
    }


def open_output_flow(
    config: Config,
    source: Union[JobSummary, JobOutput],
    name: Optional[str],
    options: Options,
) -> Flow[Opened]:
    check_output(config, source, name)
    output = _output_from(source, name)
    if "outputs" not in source:
        return (yield from _fetch_output(config, output, options))

    # A link is refreshed through jobs.get once: before use when it expires, else when the file host rejects it
    job = cast(JobSummary, source)
    output_name = output["name"]
    if not isinstance(job.get("id"), str):
        raise ParserkitError("INVALID_RESPONSE", "the job has no id")
    expired = _expires_soon(output.get("expires_at"))
    if expired:
        output = output_of((yield from get_job_flow(config, job["id"], 0, options)), output_name)
    try:
        return (yield from _fetch_output(config, output, options))
    except ParserkitError as error:
        if error.status != 403 or expired:
            raise
    output = output_of((yield from get_job_flow(config, job["id"], 0, options)), output_name)
    return (yield from _fetch_output(config, output, options))
