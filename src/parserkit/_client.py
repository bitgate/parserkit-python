"""Parserkit and AsyncParserkit: thin drivers over the request flows in _flow."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import time
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO, Dict, List, Literal, Optional, Sequence, Set, Tuple, Type, TypeVar, Union, cast

import httpx

from . import _flow
from ._errors import ParserkitError
from ._flow import OMIT, Call, Config, Flow, Options, ParseRequest, Received, Sleep, Source
from ._pagination import AsyncPaginator, Paginator
from ._presets import Preset
from ._types import (
    AnonymizeOptions,
    DatevOptions,
    Deleted,
    EInvoiceOptions,
    FieldRule,
    FileInput,
    GlAccount,
    Inbox,
    InboxEvent,
    Job,
    JobOutput,
    JobPreset,
    JobSource,
    JobStatus,
    JobSummary,
    JsonSchema,
    MarkdownResult,
    MatchTolerance,
    OutputName,
    ParseMode,
    Payer,
    RedactCategory,
    Schema,
    Upload,
    UploadedFile,
    VaultPassword,
    WebhookEvent,
)
from ._version import VERSION
from ._webhook import DEFAULT_TOLERANCE_S, verify_webhook

T = TypeVar("T")

DEFAULT_BASE_URL = "https://api.parserkit.com"

DEFAULT_TIMEOUT_S = 60.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_WAIT_TIMEOUT_S = 900.0
DEFAULT_MAX_DOWNLOAD_BYTES = 134_217_728

FileSource = Union[JobSummary, JobOutput]
StrPath = Union[str, "os.PathLike[str]"]
InboxStatus = Literal["active", "paused"]


class _SignedLinkFilter(logging.Filter):
    """httpx logs every request URL at INFO; links to a file host lose their query string on the way."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_link(arg) for arg in record.args)
        return True


def _redact_link(arg: object) -> object:
    if isinstance(arg, httpx.URL) and (arg.query or arg.fragment) and _flow.netloc_of(arg) in _LOGGED_FILE_HOSTS:
        return f"{str(arg).split('?', 1)[0].split('#', 1)[0]}?[redacted]"
    return arg


logging.getLogger("httpx").addFilter(_SignedLinkFilter())


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


async def _asleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _parse_base_url(value: str) -> Tuple[str, str, bool]:
    try:
        parsed = httpx.URL(value)
    except (httpx.InvalidURL, TypeError):
        raise ValueError("base_url must be an absolute https URL") from None
    if not parsed.scheme or not parsed.host:
        raise ValueError("base_url must be an absolute https URL")
    local = parsed.host in _flow.LOOPBACK_HOSTS
    if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
        raise ValueError("base_url must use https; http is only allowed for localhost")
    if parsed.userinfo:
        raise ValueError("base_url must not carry a username or password")
    if parsed.query or parsed.fragment:
        raise ValueError("base_url must not have a query or a fragment")
    netloc = _flow.netloc_of(parsed)
    return f"{parsed.scheme}://{netloc}{parsed.path.rstrip('/')}", netloc, local


def default_file_hosts(base_url: str = DEFAULT_BASE_URL) -> Tuple[str, ...]:
    """Where signed links may point for a base URL: files.<its host minus "api."> and its own host."""
    host = _parse_base_url(base_url)[1]
    return (f"files.{re.sub(r'^api[.]', '', host)}", host)


_LOGGED_FILE_HOSTS: Set[str] = set(default_file_hosts())


def _config(
    api_key: Optional[str],
    base_url: Optional[str],
    timeout: float,
    max_retries: int,
    file_hosts: Optional[Sequence[str]],
    max_download_bytes: int,
) -> Config:
    key = os.environ.get("PARSERKIT_API_KEY") if api_key is None else api_key
    if not isinstance(key, str) or not key.strip():
        raise ParserkitError("MISSING_API_KEY", "pass api_key or set the PARSERKIT_API_KEY environment variable")
    base, _, local = _parse_base_url(DEFAULT_BASE_URL if base_url is None else base_url)
    if isinstance(file_hosts, str):
        raise TypeError("file_hosts must be a list of hosts, not one string")
    hosts = default_file_hosts(base) if file_hosts is None else tuple(file_hosts)
    if not _flow.is_count(max_download_bytes) or max_download_bytes == 0:
        raise ValueError("max_download_bytes must be a whole number of bytes, more than 0")
    config = Config(
        base_url=base,
        timeout=_flow.check_timeout(timeout),
        max_retries=_flow.check_retries(max_retries),
        user_agent=f"parserkit-python/{VERSION}",
        file_hosts=frozenset(value.strip().lower() for value in hosts),
        local=local,
        max_download_bytes=max_download_bytes,
        api_key=key.strip(),
    )
    _LOGGED_FILE_HOSTS.update(config.file_hosts)
    return config


class _Driver:
    def __init__(self, config: Config, http: httpx.Client) -> None:
        self.config = config
        self.http = http

    def run(self, flow: Flow[T]) -> T:
        value: object = None
        error: Optional[httpx.RequestError] = None
        try:
            while True:
                try:
                    effect = flow.send(value) if error is None else flow.throw(error)
                except StopIteration as stop:
                    return cast(T, stop.value)
                value, error = None, None
                if isinstance(effect, Sleep):
                    if effect.seconds > 0:
                        _sleep(effect.seconds)
                    continue
                try:
                    value = self.receive(effect.call)
                except httpx.RequestError as caught:
                    error = caught
        finally:
            flow.close()

    def receive(self, call: Call) -> Received:
        request = _flow.build_request(self.config, call, asynchronous=False)
        response = self.http.send(request, stream=True, auth=None, follow_redirects=False)
        if call.stream and response.is_success:
            return Received(response.status_code, response.headers, response=response)
        reader = _flow.BodyReader(response, call.max_bytes)
        try:
            if reader.complete:
                for chunk in response.iter_bytes():
                    if not reader.feed(chunk):
                        break
        finally:
            response.close()
        return reader.received()


class _AsyncDriver:
    def __init__(self, config: Config, http: httpx.AsyncClient) -> None:
        self.config = config
        self.http = http

    async def run(self, flow: Flow[T]) -> T:
        value: object = None
        error: Optional[httpx.RequestError] = None
        try:
            while True:
                try:
                    effect = flow.send(value) if error is None else flow.throw(error)
                except StopIteration as stop:
                    return cast(T, stop.value)
                value, error = None, None
                if isinstance(effect, Sleep):
                    if effect.seconds > 0:
                        await _asleep(effect.seconds)
                    continue
                try:
                    value = await self.receive(effect.call)
                except httpx.RequestError as caught:
                    error = caught
        finally:
            flow.close()

    async def receive(self, call: Call) -> Received:
        request = _flow.build_request(self.config, call, asynchronous=True)
        response = await self.http.send(request, stream=True, auth=None, follow_redirects=False)
        if call.stream and response.is_success:
            return Received(response.status_code, response.headers, response=response)
        reader = _flow.BodyReader(response, call.max_bytes)
        try:
            if reader.complete:
                async for chunk in response.aiter_bytes():
                    if not reader.feed(chunk):
                        break
        finally:
            await response.aclose()
        return reader.received()


def _parse_request(
    file: Optional[FileInput],
    file_url: Optional[str],
    upload_id: Optional[str],
    file_name: Optional[str],
    content_type: Optional[str],
    fields: Dict[str, Any],
    wait: bool,
    wait_s: Optional[float],
    wait_timeout: float,
    idempotency_key: Optional[str],
    options: Options,
) -> ParseRequest:
    # Without wait the API must answer at once, so wait_s does not apply
    hold_s = _flow.clamp_wait(wait_s, _flow.MAX_WAIT_S)
    return ParseRequest(
        source=Source(file, file_url, upload_id, file_name, content_type),
        fields=fields,
        wait=wait,
        wait_s=hold_s if wait else 0,
        wait_timeout=_flow.check_wait_timeout(wait_timeout),
        idempotency_key=idempotency_key,
        options=options,
    )


def _parse_fields(
    mode: Optional[ParseMode],
    preset: Optional[JobPreset],
    schema_id: Optional[str],
    schema: Optional[JsonSchema],
    field_rules: Optional[List[FieldRule]],
    redact_categories: Optional[Sequence[RedactCategory]],
    e_invoice: Optional[EInvoiceOptions],
    payer: Optional[Payer],
    datev: Optional[DatevOptions],
    anonymize: Optional[AnonymizeOptions],
    tolerance: Optional[MatchTolerance],
    rename_pattern: Optional[str],
    describe_figures: Optional[bool],
    **settings: Any,
) -> Dict[str, Any]:
    targets = sum(value is not None for value in (preset, schema_id, schema))
    if mode is not None and mode != "parse":
        if targets != 0:
            raise TypeError(f"mode {mode} takes no preset, schema_id or schema")
    elif targets != 1:
        raise TypeError("pass exactly one of preset, schema_id or schema")
    if field_rules is not None and schema is None:
        raise TypeError("field_rules go with an inline schema")
    if redact_categories is not None and mode != "redact":
        raise TypeError("redact_categories go with mode redact")
    if isinstance(redact_categories, str):
        raise TypeError("redact_categories takes a list of categories")
    for name, option, presets in (
        ("e_invoice", e_invoice, ("invoice",)),
        ("payer", payer, ("invoice",)),
        ("datev", datev, ("invoice", "receipt")),
        ("anonymize", anonymize, ("resume",)),
        ("tolerance", tolerance, ("purchase_match",)),
    ):
        if option is not None and preset not in presets:
            raise TypeError(f"{name} goes with preset {' or '.join(presets)}")
    if rename_pattern is not None and targets == 0:
        raise TypeError("rename_pattern goes with a preset or schema")
    if describe_figures is not None and mode != "markdown":
        raise TypeError("describe_figures goes with mode markdown")
    categories = None if redact_categories is None else list(redact_categories)
    return _flow.given(
        mode=mode,
        preset=preset,
        schema_id=schema_id,
        schema=schema,
        field_rules=field_rules,
        redact_categories=categories,
        e_invoice=e_invoice,
        payer=payer,
        datev=datev,
        anonymize=anonymize,
        tolerance=tolerance,
        rename_pattern=rename_pattern,
        describe_figures=describe_figures,
        **settings,
    )


def _list_query(limit: Optional[int], **extra: Any) -> Dict[str, Any]:
    return _flow.given(limit=limit, **extra)


def _paged(
    config: Config, path: str, query: Dict[str, Any], options: Options, cursor: Optional[str]
) -> Flow[Tuple[List[Any], Optional[str]]]:
    return _flow.page_flow(config, path, {**query, "cursor": cursor}, options)


def _job_page(
    config: Config, query: Dict[str, Any], options: Options, cursor: Optional[str]
) -> Flow[Tuple[List[Any], Optional[str]]]:
    items, next_cursor = yield from _paged(config, "/v1/jobs", query, options, cursor)
    return [_flow.clean_job(config, item) for item in items], next_cursor


def _job_id(job: Union[str, JobSummary]) -> str:
    job_id = job if isinstance(job, str) else job.get("id")
    if not isinstance(job_id, str):
        raise ParserkitError("INVALID_RESPONSE", "the job has no id")
    return job_id


def _partial_of(target: Path) -> Path:
    return target.parent / f".{target.name}.{secrets.token_hex(8)}.part"


def _read_all(config: Config, opened: _flow.Opened) -> bytearray:
    response = opened.response
    failure: Optional[httpx.RequestError] = None
    try:
        meter = _flow.DownloadMeter(config, opened)
        data = meter.buffer()
        try:
            for chunk in response.iter_bytes():
                meter.fill(data, chunk)
        except httpx.RequestError as caught:
            failure = caught
        else:
            meter.finish()
            return data
    finally:
        response.close()
    raise _flow.network_error(config, failure, str(response.request.url))


async def _aread_all(config: Config, opened: _flow.Opened) -> bytearray:
    response = opened.response
    failure: Optional[httpx.RequestError] = None
    try:
        meter = _flow.DownloadMeter(config, opened)
        data = meter.buffer()
        try:
            async for chunk in response.aiter_bytes():
                meter.fill(data, chunk)
        except httpx.RequestError as caught:
            failure = caught
        else:
            meter.finish()
            return data
    finally:
        await response.aclose()
    raise _flow.network_error(config, failure, str(response.request.url))


def _open_private(path: Path) -> BinaryIO:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        return os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        path.unlink(missing_ok=True)
        raise


def _mkdir_private(directory: Path) -> None:
    """Creates each missing level of the directory for the owner only."""
    missing: List[Path] = []
    while not directory.is_dir() and directory.parent != directory:
        missing.append(directory)
        directory = directory.parent
    for level in reversed(missing):
        try:
            os.mkdir(level, 0o700)
        except FileExistsError:
            if not level.is_dir():
                raise


class Jobs:
    def __init__(self, driver: _Driver) -> None:
        self._driver = driver
        self._config = driver.config

    def get(
        self,
        job_id: str,
        *,
        wait_s: Optional[float] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Job:
        """Fetches a job. With wait_s (0..60) the API holds the request until the job finishes or the time runs out. A failed job is returned, not raised."""
        options = _flow.options_of(timeout, max_retries)
        return self._driver.run(_flow.get_job_flow(self._config, job_id, _flow.clamp_wait(wait_s, 0), options))

    def list(
        self,
        *,
        status: Optional[JobStatus] = None,
        source: Optional[JobSource] = None,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Paginator[JobSummary]:
        """Jobs, newest first. Iterate it for every job; it fetches pages as you go."""
        options = _flow.options_of(timeout, max_retries)
        query = _list_query(limit, status=status, source=source)
        return Paginator(lambda at: self._driver.run(_job_page(self._config, query, options, at)), cursor)

    def wait(
        self,
        job: Union[str, JobSummary],
        *,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT_S,
        wait_s: Optional[float] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Job:
        """Waits until the job finishes. Raises JobFailedError when it fails and WaitTimeoutError when wait_timeout runs out."""
        options = _flow.options_of(timeout, max_retries)
        deadline = _flow.now() + _flow.check_wait_timeout(wait_timeout)
        flow = _flow.wait_flow(
            self._config, _job_id(job), None, deadline, _flow.clamp_wait(wait_s, _flow.MAX_WAIT_S), options
        )
        return self._driver.run(flow)

    def load_data(self, job: Job, *, timeout: Optional[float] = None, max_retries: Optional[int] = None) -> Job:
        """Returns the job with its data: as it is when it came inline, else fetched from data_url (data_omitted)."""
        if job.get("data_omitted") is not True:
            return job
        options = _flow.options_of(timeout, max_retries)
        current, opened = self._driver.run(_flow.open_data_flow(self._config, job, options))
        if opened is None:
            return current
        request_id = self._config.request_id(opened.response.headers)
        return _flow.with_data(current, _read_all(self._config, opened), request_id)


class Uploads:
    def __init__(self, driver: _Driver) -> None:
        self._driver = driver
        self._config = driver.config

    def create(
        self,
        *,
        file_name: str,
        bytes: int,
        content_type: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Upload:
        """Reserves a signed upload link for one file of exactly `bytes` bytes. The link works once, for an hour."""
        options = _flow.options_of(timeout, max_retries)
        return self._driver.run(
            _flow.create_upload_flow(self._config, file_name, bytes, content_type, idempotency_key, options)
        )

    def send(
        self, upload: Upload, file: FileInput, *, timeout: Optional[float] = None, max_retries: Optional[int] = None
    ) -> UploadedFile:
        """Sends the file to an upload link from create(). The API key never goes to the link."""
        payload = _flow.load_payload(file, None, None)
        return self._driver.run(
            _flow.send_upload_flow(self._config, upload, payload, _flow.options_of(timeout, max_retries))
        )

    def upload(
        self,
        file: FileInput,
        *,
        file_name: Optional[str] = None,
        content_type: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> UploadedFile:
        """create() and send() in one go. Pass the upload_id to parse()."""
        payload = _flow.load_payload(file, file_name, content_type)
        return self._driver.run(
            _flow.upload_flow(self._config, payload, idempotency_key, _flow.options_of(timeout, max_retries))
        )


class Schemas:
    def __init__(self, driver: _Driver) -> None:
        self._driver = driver
        self._config = driver.config

    def list(
        self,
        *,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Paginator[Schema]:
        options = _flow.options_of(timeout, max_retries)
        query = _list_query(limit)
        return Paginator(lambda at: self._driver.run(_paged(self._config, "/v1/schemas", query, options, at)), cursor)

    def get(self, schema_id: str, *, timeout: Optional[float] = None, max_retries: Optional[int] = None) -> Schema:
        path = f"/v1/schemas/{_flow.segment(schema_id)}"
        return cast(
            Schema,
            self._driver.run(
                _flow.call_flow(self._config, "GET", path, "transient", _flow.options_of(timeout, max_retries))
            ),
        )

    def create(
        self,
        *,
        name: str,
        preset: Optional[Preset] = None,
        json_schema: Optional[JsonSchema] = None,
        description: Optional[str] = None,
        field_rules: Optional[List[FieldRule]] = None,
        gl_accounts: Optional[List[GlAccount]] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Schema:
        """Saves a schema: a preset, a JSON Schema or both. Only retried on 429; a name that already exists answers CONFLICT."""
        body = _flow.given(
            name=name,
            preset=preset,
            json_schema=json_schema,
            description=description,
            field_rules=field_rules,
            gl_accounts=gl_accounts,
        )
        options = _flow.options_of(timeout, max_retries)
        return cast(
            Schema,
            self._driver.run(_flow.call_flow(self._config, "POST", "/v1/schemas", "refusal", options, body=body)),
        )

    def update(
        self,
        schema_id: str,
        *,
        version: Optional[int] = None,
        name: str = OMIT,
        preset: Optional[Preset] = OMIT,
        json_schema: JsonSchema = OMIT,
        description: Optional[str] = OMIT,
        field_rules: List[FieldRule] = OMIT,
        gl_accounts: List[GlAccount] = OMIT,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Schema:
        """Changes the fields you pass. With version, only if the schema is still at that version; a mismatch answers CONFLICT."""
        body = _flow.present(
            name=name,
            preset=preset,
            json_schema=json_schema,
            description=description,
            field_rules=field_rules,
            gl_accounts=gl_accounts,
        )
        if version is not None:
            body["version"] = version
        path = f"/v1/schemas/{_flow.segment(schema_id)}"
        options = _flow.options_of(timeout, max_retries)
        return cast(
            Schema, self._driver.run(_flow.call_flow(self._config, "PATCH", path, "refusal", options, body=body))
        )

    def delete(self, schema_id: str, *, timeout: Optional[float] = None, max_retries: Optional[int] = None) -> Deleted:
        path = f"/v1/schemas/{_flow.segment(schema_id)}"
        return cast(
            Deleted,
            self._driver.run(_flow.delete_flow(self._config, path, schema_id, _flow.options_of(timeout, max_retries))),
        )

    def from_sample(
        self,
        file: Optional[FileInput] = None,
        *,
        file_url: Optional[str] = None,
        upload_id: Optional[str] = None,
        file_name: Optional[str] = None,
        content_type: Optional[str] = None,
        hint: Optional[str] = None,
        wait: bool = True,
        wait_s: Optional[float] = None,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT_S,
        idempotency_key: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Job:
        """Proposes a schema from one sample document; the job's data holds {"schema", "sample"}. Bills one page."""
        request = _parse_request(
            file,
            file_url,
            upload_id,
            file_name,
            content_type,
            {},
            wait,
            wait_s,
            wait_timeout,
            idempotency_key,
            _flow.options_of(timeout, max_retries),
        )
        return self._driver.run(_flow.from_sample_flow(self._config, request, hint))


class Inboxes:
    def __init__(self, driver: _Driver) -> None:
        self._driver = driver
        self._config = driver.config

    def list(
        self,
        *,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Paginator[Inbox]:
        options = _flow.options_of(timeout, max_retries)
        query = _list_query(limit)
        return Paginator(lambda at: self._driver.run(_paged(self._config, "/v1/inboxes", query, options, at)), cursor)

    def get(self, inbox_id: str, *, timeout: Optional[float] = None, max_retries: Optional[int] = None) -> Inbox:
        path = f"/v1/inboxes/{_flow.segment(inbox_id)}"
        return cast(
            Inbox,
            self._driver.run(
                _flow.call_flow(self._config, "GET", path, "transient", _flow.options_of(timeout, max_retries))
            ),
        )

    def create(
        self,
        *,
        local_part: Optional[str] = None,
        preset: Optional[JobPreset] = None,
        schema_id: Optional[str] = None,
        webhook_url: Optional[str] = None,
        allowed_senders: Optional[List[str]] = None,
        allowed_domains: Optional[List[str]] = None,
        accept_anyone: Optional[bool] = None,
        daily_page_cap: Optional[int] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Inbox:
        """Creates an email inbox that parses what it receives with a preset or a saved schema. Only retried on 429."""
        body = _flow.given(
            local_part=local_part,
            preset=preset,
            schema_id=schema_id,
            webhook_url=webhook_url,
            allowed_senders=allowed_senders,
            allowed_domains=allowed_domains,
            accept_anyone=accept_anyone,
            daily_page_cap=daily_page_cap,
        )
        options = _flow.options_of(timeout, max_retries)
        return cast(
            Inbox, self._driver.run(_flow.call_flow(self._config, "POST", "/v1/inboxes", "refusal", options, body=body))
        )

    def update(
        self,
        inbox_id: str,
        *,
        preset: Optional[JobPreset] = OMIT,
        schema_id: Optional[str] = OMIT,
        webhook_url: Optional[str] = OMIT,
        allowed_senders: List[str] = OMIT,
        allowed_domains: List[str] = OMIT,
        accept_anyone: bool = OMIT,
        daily_page_cap: int = OMIT,
        status: InboxStatus = OMIT,
        rotate_forwarding_address: Literal[True] = OMIT,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Inbox:
        """Changes the fields you pass; None clears webhook_url. Only retried on 429."""
        body = _flow.present(
            preset=preset,
            schema_id=schema_id,
            webhook_url=webhook_url,
            allowed_senders=allowed_senders,
            allowed_domains=allowed_domains,
            accept_anyone=accept_anyone,
            daily_page_cap=daily_page_cap,
            status=status,
            rotate_forwarding_address=rotate_forwarding_address,
        )
        path = f"/v1/inboxes/{_flow.segment(inbox_id)}"
        options = _flow.options_of(timeout, max_retries)
        return cast(
            Inbox, self._driver.run(_flow.call_flow(self._config, "PATCH", path, "refusal", options, body=body))
        )

    def delete(self, inbox_id: str, *, timeout: Optional[float] = None, max_retries: Optional[int] = None) -> Deleted:
        path = f"/v1/inboxes/{_flow.segment(inbox_id)}"
        return cast(
            Deleted,
            self._driver.run(_flow.delete_flow(self._config, path, inbox_id, _flow.options_of(timeout, max_retries))),
        )

    def events(
        self,
        inbox_id: str,
        *,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Paginator[InboxEvent]:
        """Mail the inbox turned away, newest first."""
        options = _flow.options_of(timeout, max_retries)
        path = f"/v1/inboxes/{_flow.segment(inbox_id)}/events"
        query = _list_query(limit)
        return Paginator(lambda at: self._driver.run(_paged(self._config, path, query, options, at)), cursor)


class VaultPasswords:
    def __init__(self, driver: _Driver) -> None:
        self._driver = driver
        self._config = driver.config

    def list(
        self,
        *,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Paginator[VaultPassword]:
        options = _flow.options_of(timeout, max_retries)
        query = _list_query(limit)
        return Paginator(
            lambda at: self._driver.run(_paged(self._config, "/v1/vault/passwords", query, options, at)), cursor
        )

    def create(
        self, *, label: str, password: str, timeout: Optional[float] = None, max_retries: Optional[int] = None
    ) -> VaultPassword:
        """Saves a password the API tries on locked files. It is never shown again. Only retried on 429."""
        options = _flow.options_of(timeout, max_retries)
        body = {"label": label, "password": password}
        return cast(
            VaultPassword,
            self._driver.run(
                _flow.call_flow(self._config, "POST", "/v1/vault/passwords", "refusal", options, body=body)
            ),
        )

    def delete(
        self, password_id: str, *, timeout: Optional[float] = None, max_retries: Optional[int] = None
    ) -> Deleted:
        path = f"/v1/vault/passwords/{_flow.segment(password_id)}"
        return cast(
            Deleted,
            self._driver.run(
                _flow.delete_flow(self._config, path, password_id, _flow.options_of(timeout, max_retries))
            ),
        )


class Vault:
    def __init__(self, driver: _Driver) -> None:
        self.passwords = VaultPasswords(driver)


class Files:
    def __init__(self, driver: _Driver) -> None:
        self._driver = driver
        self._config = driver.config

    def download(
        self,
        source: FileSource,
        name: Optional[OutputName] = None,
        *,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> bytearray:
        """Fetches an output into a bytearray: pass an output, or a job and the output name. Expired links are refreshed once."""
        opened = self._driver.run(
            _flow.open_output_flow(self._config, source, name, _flow.options_of(timeout, max_retries))
        )
        return _read_all(self._config, opened)

    def download_to(
        self,
        source: FileSource,
        path: StrPath,
        *,
        name: Optional[OutputName] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Path:
        """Streams an output to a file. It lands under its final name only once complete."""
        target = Path(os.path.abspath(path))
        _flow.check_output(self._config, source, name)
        _mkdir_private(target.parent)
        opened = self._driver.run(
            _flow.open_output_flow(self._config, source, name, _flow.options_of(timeout, max_retries))
        )
        response = opened.response

        # A fresh random name created exclusively, for the owner only, never reuses or follows what is already there
        partial = _partial_of(target)
        created = False
        failure: Optional[httpx.RequestError] = None
        try:
            meter = _flow.DownloadMeter(self._config, opened)
            with _open_private(partial) as handle:
                created = True
                try:
                    for chunk in response.iter_bytes():
                        handle.write(meter.count(chunk))
                except httpx.RequestError as caught:
                    failure = caught
                else:
                    meter.finish()
            if failure is None:
                os.replace(partial, target)
        except BaseException:
            if created:
                partial.unlink(missing_ok=True)
            raise
        finally:
            response.close()
        if failure is not None:
            partial.unlink(missing_ok=True)
            raise _flow.network_error(self._config, failure, str(response.request.url))
        return target


class Webhooks:
    def verify(
        self,
        raw_body: Union[bytes, bytearray, memoryview, str],
        signature_header: Optional[str],
        secret: Union[str, Sequence[str]],
        *,
        tolerance: float = DEFAULT_TOLERANCE_S,
        now: Optional[float] = None,
    ) -> WebhookEvent:
        """Same as parserkit.verify_webhook."""
        return verify_webhook(raw_body, signature_header, secret, tolerance=tolerance, now=now)


class Parserkit:
    """The Parserkit API client. Reads PARSERKIT_API_KEY when api_key is not passed."""

    jobs: Jobs
    uploads: Uploads
    schemas: Schemas
    inboxes: Inboxes
    vault: Vault
    files: Files
    webhooks: Webhooks

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
        file_hosts: Optional[Sequence[str]] = None,
        max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        self._config = _config(api_key, base_url, timeout, max_retries, file_hosts, max_download_bytes)
        self._owns_http = http_client is None
        self._http = http_client if http_client is not None else httpx.Client(follow_redirects=False)
        driver = _Driver(self._config, self._http)
        self._driver = driver
        self.jobs = Jobs(driver)
        self.uploads = Uploads(driver)
        self.schemas = Schemas(driver)
        self.inboxes = Inboxes(driver)
        self.vault = Vault(driver)
        self.files = Files(driver)
        self.webhooks = Webhooks()

    @property
    def base_url(self) -> str:
        return self._config.base_url

    def __repr__(self) -> str:
        return f"Parserkit(base_url={self._config.base_url!r})"

    def parse(
        self,
        file: Optional[FileInput] = None,
        *,
        file_url: Optional[str] = None,
        upload_id: Optional[str] = None,
        file_name: Optional[str] = None,
        content_type: Optional[str] = None,
        mode: Optional[ParseMode] = None,
        preset: Optional[JobPreset] = None,
        schema_id: Optional[str] = None,
        schema: Optional[JsonSchema] = None,
        field_rules: Optional[List[FieldRule]] = None,
        redact_categories: Optional[Sequence[RedactCategory]] = None,
        e_invoice: Optional[EInvoiceOptions] = None,
        payer: Optional[Payer] = None,
        datev: Optional[DatevOptions] = None,
        anonymize: Optional[AnonymizeOptions] = None,
        tolerance: Optional[MatchTolerance] = None,
        rename_pattern: Optional[str] = None,
        describe_figures: Optional[bool] = None,
        password: Optional[str] = None,
        vault: Optional[bool] = None,
        gl_accounts: Optional[List[GlAccount]] = None,
        enrich: Optional[bool] = None,
        retain_source: Optional[bool] = None,
        webhook_url: Optional[str] = None,
        metadata: Optional[Dict[str, str]] = None,
        wait: bool = True,
        wait_s: Optional[float] = None,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT_S,
        idempotency_key: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Job:
        """Parses one document: a file (path, bytes or binary file object), a file_url or an upload_id.

        mode="split" cuts a pile of scans into one PDF per document and mode="redact" blacks out personal data
        (redact_categories, default all); mode="markdown" gives back Markdown (see markdown()). The PDF modes rework or
        check one PDF: pdfa, pdfa_check, remediate, accessibility_check and edit_check. None of them takes a preset or
        schema. preset="auto" recognizes each document and reads it as its own type. With preset="invoice", e_invoice also
        writes each invoice as an e-invoice, payer a SEPA file that pays them and datev a booking batch; anonymize goes
        with resume and tolerance with purchase_match. rename_pattern names the files of renamed.zip. Files over 25 MB
        go through an upload link first. With wait (the default) it returns the finished job and raises JobFailedError
        when the job fails; with wait=False it returns the job as it stands, sends ?wait=0 and ignores wait_s.
        """
        fields = _parse_fields(
            mode,
            preset,
            schema_id,
            schema,
            field_rules,
            redact_categories,
            e_invoice,
            payer,
            datev,
            anonymize,
            tolerance,
            rename_pattern,
            describe_figures,
            password=password,
            vault=vault,
            gl_accounts=gl_accounts,
            enrich=enrich,
            retain_source=retain_source,
            webhook_url=webhook_url,
            metadata=metadata,
        )
        options = _flow.options_of(timeout, max_retries)
        request = _parse_request(
            file,
            file_url,
            upload_id,
            file_name,
            content_type,
            fields,
            wait,
            wait_s,
            wait_timeout,
            idempotency_key,
            options,
        )
        return self._driver.run(_flow.parse_flow(self._config, request))

    def markdown(
        self,
        file: Optional[FileInput] = None,
        *,
        file_url: Optional[str] = None,
        upload_id: Optional[str] = None,
        file_name: Optional[str] = None,
        content_type: Optional[str] = None,
        describe_figures: Optional[bool] = None,
        password: Optional[str] = None,
        vault: Optional[bool] = None,
        retain_source: Optional[bool] = None,
        webhook_url: Optional[str] = None,
        metadata: Optional[Dict[str, str]] = None,
        wait_s: Optional[float] = None,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT_S,
        idempotency_key: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> MarkdownResult:
        """Turns a document into Markdown: a file (path, bytes or binary file object), a file_url or an upload_id.

        Waits for the result like parse and raises JobFailedError when the job fails. A ZIP or an email can hold
        several documents: markdown joins them, each under a comment with its name, and documents has each one on its
        own. Charts and photos get a short written description; describe_figures=False keeps only the text printed on
        the page.
        """
        job = self.parse(
            file,
            file_url=file_url,
            upload_id=upload_id,
            file_name=file_name,
            content_type=content_type,
            mode="markdown",
            describe_figures=describe_figures,
            password=password,
            vault=vault,
            retain_source=retain_source,
            webhook_url=webhook_url,
            metadata=metadata,
            wait_s=wait_s,
            wait_timeout=wait_timeout,
            idempotency_key=idempotency_key,
            timeout=timeout,
            max_retries=max_retries,
        )
        return _flow.markdown_of(self.jobs.load_data(job, timeout=timeout, max_retries=max_retries))

    def close(self) -> None:
        """Closes the HTTP client, unless you passed your own."""
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> Parserkit:
        return self

    def __exit__(
        self, kind: Optional[Type[BaseException]], error: Optional[BaseException], trace: Optional[TracebackType]
    ) -> None:
        self.close()


class AsyncJobs:
    def __init__(self, driver: _AsyncDriver) -> None:
        self._driver = driver
        self._config = driver.config

    async def get(
        self,
        job_id: str,
        *,
        wait_s: Optional[float] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Job:
        """Fetches a job. With wait_s (0..60) the API holds the request until the job finishes or the time runs out. A failed job is returned, not raised."""
        options = _flow.options_of(timeout, max_retries)
        return await self._driver.run(_flow.get_job_flow(self._config, job_id, _flow.clamp_wait(wait_s, 0), options))

    def list(
        self,
        *,
        status: Optional[JobStatus] = None,
        source: Optional[JobSource] = None,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> AsyncPaginator[JobSummary]:
        """Jobs, newest first. Use async for to get every job; it fetches pages as you go."""
        options = _flow.options_of(timeout, max_retries)
        query = _list_query(limit, status=status, source=source)
        return AsyncPaginator(lambda at: self._driver.run(_job_page(self._config, query, options, at)), cursor)

    async def wait(
        self,
        job: Union[str, JobSummary],
        *,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT_S,
        wait_s: Optional[float] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Job:
        """Waits until the job finishes. Raises JobFailedError when it fails and WaitTimeoutError when wait_timeout runs out."""
        options = _flow.options_of(timeout, max_retries)
        deadline = _flow.now() + _flow.check_wait_timeout(wait_timeout)
        flow = _flow.wait_flow(
            self._config, _job_id(job), None, deadline, _flow.clamp_wait(wait_s, _flow.MAX_WAIT_S), options
        )
        return await self._driver.run(flow)

    async def load_data(self, job: Job, *, timeout: Optional[float] = None, max_retries: Optional[int] = None) -> Job:
        """Returns the job with its data: as it is when it came inline, else fetched from data_url (data_omitted)."""
        if job.get("data_omitted") is not True:
            return job
        options = _flow.options_of(timeout, max_retries)
        current, opened = await self._driver.run(_flow.open_data_flow(self._config, job, options))
        if opened is None:
            return current
        request_id = self._config.request_id(opened.response.headers)
        return _flow.with_data(current, await _aread_all(self._config, opened), request_id)


class AsyncUploads:
    def __init__(self, driver: _AsyncDriver) -> None:
        self._driver = driver
        self._config = driver.config

    async def create(
        self,
        *,
        file_name: str,
        bytes: int,
        content_type: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Upload:
        """Reserves a signed upload link for one file of exactly `bytes` bytes. The link works once, for an hour."""
        options = _flow.options_of(timeout, max_retries)
        return await self._driver.run(
            _flow.create_upload_flow(self._config, file_name, bytes, content_type, idempotency_key, options)
        )

    async def send(
        self, upload: Upload, file: FileInput, *, timeout: Optional[float] = None, max_retries: Optional[int] = None
    ) -> UploadedFile:
        """Sends the file to an upload link from create(). The API key never goes to the link."""
        payload = _flow.load_payload(file, None, None)
        return await self._driver.run(
            _flow.send_upload_flow(self._config, upload, payload, _flow.options_of(timeout, max_retries))
        )

    async def upload(
        self,
        file: FileInput,
        *,
        file_name: Optional[str] = None,
        content_type: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> UploadedFile:
        """create() and send() in one go. Pass the upload_id to parse()."""
        payload = _flow.load_payload(file, file_name, content_type)
        return await self._driver.run(
            _flow.upload_flow(self._config, payload, idempotency_key, _flow.options_of(timeout, max_retries))
        )


class AsyncSchemas:
    def __init__(self, driver: _AsyncDriver) -> None:
        self._driver = driver
        self._config = driver.config

    def list(
        self,
        *,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> AsyncPaginator[Schema]:
        options = _flow.options_of(timeout, max_retries)
        query = _list_query(limit)
        return AsyncPaginator(
            lambda at: self._driver.run(_paged(self._config, "/v1/schemas", query, options, at)), cursor
        )

    async def get(
        self, schema_id: str, *, timeout: Optional[float] = None, max_retries: Optional[int] = None
    ) -> Schema:
        path = f"/v1/schemas/{_flow.segment(schema_id)}"
        options = _flow.options_of(timeout, max_retries)
        return cast(Schema, await self._driver.run(_flow.call_flow(self._config, "GET", path, "transient", options)))

    async def create(
        self,
        *,
        name: str,
        preset: Optional[Preset] = None,
        json_schema: Optional[JsonSchema] = None,
        description: Optional[str] = None,
        field_rules: Optional[List[FieldRule]] = None,
        gl_accounts: Optional[List[GlAccount]] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Schema:
        """Saves a schema: a preset, a JSON Schema or both. Only retried on 429; a name that already exists answers CONFLICT."""
        body = _flow.given(
            name=name,
            preset=preset,
            json_schema=json_schema,
            description=description,
            field_rules=field_rules,
            gl_accounts=gl_accounts,
        )
        options = _flow.options_of(timeout, max_retries)
        return cast(
            Schema,
            await self._driver.run(_flow.call_flow(self._config, "POST", "/v1/schemas", "refusal", options, body=body)),
        )

    async def update(
        self,
        schema_id: str,
        *,
        version: Optional[int] = None,
        name: str = OMIT,
        preset: Optional[Preset] = OMIT,
        json_schema: JsonSchema = OMIT,
        description: Optional[str] = OMIT,
        field_rules: List[FieldRule] = OMIT,
        gl_accounts: List[GlAccount] = OMIT,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Schema:
        """Changes the fields you pass. With version, only if the schema is still at that version; a mismatch answers CONFLICT."""
        body = _flow.present(
            name=name,
            preset=preset,
            json_schema=json_schema,
            description=description,
            field_rules=field_rules,
            gl_accounts=gl_accounts,
        )
        if version is not None:
            body["version"] = version
        path = f"/v1/schemas/{_flow.segment(schema_id)}"
        options = _flow.options_of(timeout, max_retries)
        return cast(
            Schema, await self._driver.run(_flow.call_flow(self._config, "PATCH", path, "refusal", options, body=body))
        )

    async def delete(
        self, schema_id: str, *, timeout: Optional[float] = None, max_retries: Optional[int] = None
    ) -> Deleted:
        path = f"/v1/schemas/{_flow.segment(schema_id)}"
        options = _flow.options_of(timeout, max_retries)
        return cast(Deleted, await self._driver.run(_flow.delete_flow(self._config, path, schema_id, options)))

    async def from_sample(
        self,
        file: Optional[FileInput] = None,
        *,
        file_url: Optional[str] = None,
        upload_id: Optional[str] = None,
        file_name: Optional[str] = None,
        content_type: Optional[str] = None,
        hint: Optional[str] = None,
        wait: bool = True,
        wait_s: Optional[float] = None,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT_S,
        idempotency_key: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Job:
        """Proposes a schema from one sample document; the job's data holds {"schema", "sample"}. Bills one page."""
        request = _parse_request(
            file,
            file_url,
            upload_id,
            file_name,
            content_type,
            {},
            wait,
            wait_s,
            wait_timeout,
            idempotency_key,
            _flow.options_of(timeout, max_retries),
        )
        return await self._driver.run(_flow.from_sample_flow(self._config, request, hint))


class AsyncInboxes:
    def __init__(self, driver: _AsyncDriver) -> None:
        self._driver = driver
        self._config = driver.config

    def list(
        self,
        *,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> AsyncPaginator[Inbox]:
        options = _flow.options_of(timeout, max_retries)
        query = _list_query(limit)
        return AsyncPaginator(
            lambda at: self._driver.run(_paged(self._config, "/v1/inboxes", query, options, at)), cursor
        )

    async def get(self, inbox_id: str, *, timeout: Optional[float] = None, max_retries: Optional[int] = None) -> Inbox:
        path = f"/v1/inboxes/{_flow.segment(inbox_id)}"
        options = _flow.options_of(timeout, max_retries)
        return cast(Inbox, await self._driver.run(_flow.call_flow(self._config, "GET", path, "transient", options)))

    async def create(
        self,
        *,
        local_part: Optional[str] = None,
        preset: Optional[JobPreset] = None,
        schema_id: Optional[str] = None,
        webhook_url: Optional[str] = None,
        allowed_senders: Optional[List[str]] = None,
        allowed_domains: Optional[List[str]] = None,
        accept_anyone: Optional[bool] = None,
        daily_page_cap: Optional[int] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Inbox:
        """Creates an email inbox that parses what it receives with a preset or a saved schema. Only retried on 429."""
        body = _flow.given(
            local_part=local_part,
            preset=preset,
            schema_id=schema_id,
            webhook_url=webhook_url,
            allowed_senders=allowed_senders,
            allowed_domains=allowed_domains,
            accept_anyone=accept_anyone,
            daily_page_cap=daily_page_cap,
        )
        options = _flow.options_of(timeout, max_retries)
        return cast(
            Inbox,
            await self._driver.run(_flow.call_flow(self._config, "POST", "/v1/inboxes", "refusal", options, body=body)),
        )

    async def update(
        self,
        inbox_id: str,
        *,
        preset: Optional[JobPreset] = OMIT,
        schema_id: Optional[str] = OMIT,
        webhook_url: Optional[str] = OMIT,
        allowed_senders: List[str] = OMIT,
        allowed_domains: List[str] = OMIT,
        accept_anyone: bool = OMIT,
        daily_page_cap: int = OMIT,
        status: InboxStatus = OMIT,
        rotate_forwarding_address: Literal[True] = OMIT,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Inbox:
        """Changes the fields you pass; None clears webhook_url. Only retried on 429."""
        body = _flow.present(
            preset=preset,
            schema_id=schema_id,
            webhook_url=webhook_url,
            allowed_senders=allowed_senders,
            allowed_domains=allowed_domains,
            accept_anyone=accept_anyone,
            daily_page_cap=daily_page_cap,
            status=status,
            rotate_forwarding_address=rotate_forwarding_address,
        )
        path = f"/v1/inboxes/{_flow.segment(inbox_id)}"
        options = _flow.options_of(timeout, max_retries)
        return cast(
            Inbox, await self._driver.run(_flow.call_flow(self._config, "PATCH", path, "refusal", options, body=body))
        )

    async def delete(
        self, inbox_id: str, *, timeout: Optional[float] = None, max_retries: Optional[int] = None
    ) -> Deleted:
        path = f"/v1/inboxes/{_flow.segment(inbox_id)}"
        options = _flow.options_of(timeout, max_retries)
        return cast(Deleted, await self._driver.run(_flow.delete_flow(self._config, path, inbox_id, options)))

    def events(
        self,
        inbox_id: str,
        *,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> AsyncPaginator[InboxEvent]:
        """Mail the inbox turned away, newest first."""
        options = _flow.options_of(timeout, max_retries)
        path = f"/v1/inboxes/{_flow.segment(inbox_id)}/events"
        query = _list_query(limit)
        return AsyncPaginator(lambda at: self._driver.run(_paged(self._config, path, query, options, at)), cursor)


class AsyncVaultPasswords:
    def __init__(self, driver: _AsyncDriver) -> None:
        self._driver = driver
        self._config = driver.config

    def list(
        self,
        *,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> AsyncPaginator[VaultPassword]:
        options = _flow.options_of(timeout, max_retries)
        query = _list_query(limit)
        return AsyncPaginator(
            lambda at: self._driver.run(_paged(self._config, "/v1/vault/passwords", query, options, at)), cursor
        )

    async def create(
        self, *, label: str, password: str, timeout: Optional[float] = None, max_retries: Optional[int] = None
    ) -> VaultPassword:
        """Saves a password the API tries on locked files. It is never shown again. Only retried on 429."""
        options = _flow.options_of(timeout, max_retries)
        body = {"label": label, "password": password}
        flow = _flow.call_flow(self._config, "POST", "/v1/vault/passwords", "refusal", options, body=body)
        return cast(VaultPassword, await self._driver.run(flow))

    async def delete(
        self, password_id: str, *, timeout: Optional[float] = None, max_retries: Optional[int] = None
    ) -> Deleted:
        path = f"/v1/vault/passwords/{_flow.segment(password_id)}"
        options = _flow.options_of(timeout, max_retries)
        return cast(Deleted, await self._driver.run(_flow.delete_flow(self._config, path, password_id, options)))


class AsyncVault:
    def __init__(self, driver: _AsyncDriver) -> None:
        self.passwords = AsyncVaultPasswords(driver)


class AsyncFiles:
    def __init__(self, driver: _AsyncDriver) -> None:
        self._driver = driver
        self._config = driver.config

    async def download(
        self,
        source: FileSource,
        name: Optional[OutputName] = None,
        *,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> bytearray:
        """Fetches an output into a bytearray: pass an output, or a job and the output name. Expired links are refreshed once."""
        opened = await self._driver.run(
            _flow.open_output_flow(self._config, source, name, _flow.options_of(timeout, max_retries))
        )
        return await _aread_all(self._config, opened)

    async def download_to(
        self,
        source: FileSource,
        path: StrPath,
        *,
        name: Optional[OutputName] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Path:
        """Streams an output to a file. It lands under its final name only once complete."""
        target = Path(os.path.abspath(path))
        _flow.check_output(self._config, source, name)
        _mkdir_private(target.parent)
        opened = await self._driver.run(
            _flow.open_output_flow(self._config, source, name, _flow.options_of(timeout, max_retries))
        )
        response = opened.response

        # A fresh random name created exclusively, for the owner only, never reuses or follows what is already there
        partial = _partial_of(target)
        created = False
        failure: Optional[httpx.RequestError] = None
        try:
            meter = _flow.DownloadMeter(self._config, opened)
            with _open_private(partial) as handle:
                created = True
                try:
                    async for chunk in response.aiter_bytes():
                        handle.write(meter.count(chunk))
                except httpx.RequestError as caught:
                    failure = caught
                else:
                    meter.finish()
            if failure is None:
                os.replace(partial, target)
        except BaseException:
            if created:
                partial.unlink(missing_ok=True)
            raise
        finally:
            await response.aclose()
        if failure is not None:
            partial.unlink(missing_ok=True)
            raise _flow.network_error(self._config, failure, str(response.request.url))
        return target


class AsyncParserkit:
    """The async Parserkit API client. Reads PARSERKIT_API_KEY when api_key is not passed."""

    jobs: AsyncJobs
    uploads: AsyncUploads
    schemas: AsyncSchemas
    inboxes: AsyncInboxes
    vault: AsyncVault
    files: AsyncFiles
    webhooks: Webhooks

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
        file_hosts: Optional[Sequence[str]] = None,
        max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self._config = _config(api_key, base_url, timeout, max_retries, file_hosts, max_download_bytes)
        self._owns_http = http_client is None
        self._http = http_client if http_client is not None else httpx.AsyncClient(follow_redirects=False)
        driver = _AsyncDriver(self._config, self._http)
        self._driver = driver
        self.jobs = AsyncJobs(driver)
        self.uploads = AsyncUploads(driver)
        self.schemas = AsyncSchemas(driver)
        self.inboxes = AsyncInboxes(driver)
        self.vault = AsyncVault(driver)
        self.files = AsyncFiles(driver)
        self.webhooks = Webhooks()

    @property
    def base_url(self) -> str:
        return self._config.base_url

    def __repr__(self) -> str:
        return f"AsyncParserkit(base_url={self._config.base_url!r})"

    async def parse(
        self,
        file: Optional[FileInput] = None,
        *,
        file_url: Optional[str] = None,
        upload_id: Optional[str] = None,
        file_name: Optional[str] = None,
        content_type: Optional[str] = None,
        mode: Optional[ParseMode] = None,
        preset: Optional[JobPreset] = None,
        schema_id: Optional[str] = None,
        schema: Optional[JsonSchema] = None,
        field_rules: Optional[List[FieldRule]] = None,
        redact_categories: Optional[Sequence[RedactCategory]] = None,
        e_invoice: Optional[EInvoiceOptions] = None,
        payer: Optional[Payer] = None,
        datev: Optional[DatevOptions] = None,
        anonymize: Optional[AnonymizeOptions] = None,
        tolerance: Optional[MatchTolerance] = None,
        rename_pattern: Optional[str] = None,
        describe_figures: Optional[bool] = None,
        password: Optional[str] = None,
        vault: Optional[bool] = None,
        gl_accounts: Optional[List[GlAccount]] = None,
        enrich: Optional[bool] = None,
        retain_source: Optional[bool] = None,
        webhook_url: Optional[str] = None,
        metadata: Optional[Dict[str, str]] = None,
        wait: bool = True,
        wait_s: Optional[float] = None,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT_S,
        idempotency_key: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> Job:
        """Parses one document: a file (path, bytes or binary file object), a file_url or an upload_id.

        mode="split" cuts a pile of scans into one PDF per document and mode="redact" blacks out personal data
        (redact_categories, default all); mode="markdown" gives back Markdown (see markdown()). The PDF modes rework or
        check one PDF: pdfa, pdfa_check, remediate, accessibility_check and edit_check. None of them takes a preset or
        schema. preset="auto" recognizes each document and reads it as its own type. With preset="invoice", e_invoice also
        writes each invoice as an e-invoice, payer a SEPA file that pays them and datev a booking batch; anonymize goes
        with resume and tolerance with purchase_match. rename_pattern names the files of renamed.zip. Files over 25 MB
        go through an upload link first. With wait (the default) it returns the finished job and raises JobFailedError
        when the job fails; with wait=False it returns the job as it stands, sends ?wait=0 and ignores wait_s.
        """
        fields = _parse_fields(
            mode,
            preset,
            schema_id,
            schema,
            field_rules,
            redact_categories,
            e_invoice,
            payer,
            datev,
            anonymize,
            tolerance,
            rename_pattern,
            describe_figures,
            password=password,
            vault=vault,
            gl_accounts=gl_accounts,
            enrich=enrich,
            retain_source=retain_source,
            webhook_url=webhook_url,
            metadata=metadata,
        )
        options = _flow.options_of(timeout, max_retries)
        request = _parse_request(
            file,
            file_url,
            upload_id,
            file_name,
            content_type,
            fields,
            wait,
            wait_s,
            wait_timeout,
            idempotency_key,
            options,
        )
        return await self._driver.run(_flow.parse_flow(self._config, request))

    async def markdown(
        self,
        file: Optional[FileInput] = None,
        *,
        file_url: Optional[str] = None,
        upload_id: Optional[str] = None,
        file_name: Optional[str] = None,
        content_type: Optional[str] = None,
        describe_figures: Optional[bool] = None,
        password: Optional[str] = None,
        vault: Optional[bool] = None,
        retain_source: Optional[bool] = None,
        webhook_url: Optional[str] = None,
        metadata: Optional[Dict[str, str]] = None,
        wait_s: Optional[float] = None,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT_S,
        idempotency_key: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ) -> MarkdownResult:
        """Turns a document into Markdown: a file (path, bytes or binary file object), a file_url or an upload_id.

        Waits for the result like parse and raises JobFailedError when the job fails. A ZIP or an email can hold
        several documents: markdown joins them, each under a comment with its name, and documents has each one on its
        own. Charts and photos get a short written description; describe_figures=False keeps only the text printed on
        the page.
        """
        job = await self.parse(
            file,
            file_url=file_url,
            upload_id=upload_id,
            file_name=file_name,
            content_type=content_type,
            mode="markdown",
            describe_figures=describe_figures,
            password=password,
            vault=vault,
            retain_source=retain_source,
            webhook_url=webhook_url,
            metadata=metadata,
            wait_s=wait_s,
            wait_timeout=wait_timeout,
            idempotency_key=idempotency_key,
            timeout=timeout,
            max_retries=max_retries,
        )
        return _flow.markdown_of(await self.jobs.load_data(job, timeout=timeout, max_retries=max_retries))

    async def aclose(self) -> None:
        """Closes the HTTP client, unless you passed your own."""
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> AsyncParserkit:
        return self

    async def __aexit__(
        self, kind: Optional[Type[BaseException]], error: Optional[BaseException], trace: Optional[TracebackType]
    ) -> None:
        await self.aclose()
