from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Dict, List, Union

import httpx
import pytest

from parserkit import AsyncParserkit, Parserkit, _client, _flow

API_KEY = "pkit_live_0123456789abcdefghijABCDEFGHIJKL"

Responder = Union[httpx.Response, Exception, Callable[[httpx.Request], httpx.Response]]


@dataclass
class Seen:
    method: str
    url: str
    headers: httpx.Headers
    body: bytes

    def json(self) -> Any:
        return httpx.Response(200, content=self.body).json()


class Mock:
    """Answers requests in order from its responders and records what it saw."""

    def __init__(self, *responders: Responder) -> None:
        self.responders: List[Responder] = list(responders)
        self.calls: List[Seen] = []

    def _answer(self, request: httpx.Request, body: bytes) -> httpx.Response:
        self.calls.append(Seen(request.method, str(request.url), request.headers, body))
        if not self.responders:
            raise AssertionError(f"unexpected request {request.method} {request.url}")
        responder = self.responders.pop(0)
        if isinstance(responder, Exception):
            raise responder
        if isinstance(responder, httpx.Response):
            return responder
        return responder(request)

    def handler(self, request: httpx.Request) -> httpx.Response:
        return self._answer(request, request.read())

    async def ahandler(self, request: httpx.Request) -> httpx.Response:
        return self._answer(request, await request.aread())

    def client(self, **options: Any) -> Parserkit:
        http = httpx.Client(transport=httpx.MockTransport(self.handler))
        return Parserkit(options.pop("api_key", API_KEY), http_client=http, **options)

    def async_client(self, **options: Any) -> AsyncParserkit:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.ahandler))
        return AsyncParserkit(options.pop("api_key", API_KEY), http_client=http, **options)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Mock:
        """Answers the clients that the loaders make themselves."""
        transport, atransport = httpx.MockTransport(self.handler), httpx.MockTransport(self.ahandler)
        monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=transport))
        monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=atransport))
        monkeypatch.setenv("PARSERKIT_API_KEY", API_KEY)
        return self


class Clock:
    """Stands in for time: sleeping moves it forward instantly."""

    def __init__(self) -> None:
        self.now = 1_000.0
        self.sleeps: List[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    async def asleep(self, seconds: float) -> None:
        self.sleep(seconds)


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(_client, "_sleep", fake.sleep)
    monkeypatch.setattr(_client, "_asleep", fake.asleep)
    monkeypatch.setattr(_flow, "now", lambda: fake.now)
    monkeypatch.delenv("PARSERKIT_API_KEY", raising=False)
    return fake


def json_response(body: Any, status: int = 200, headers: Union[Dict[str, str], None] = None) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers)


def api_error(
    status: int, code: str, message: str, headers: Union[Dict[str, str], None] = None, **extra: Any
) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": message, **extra}}, headers=headers)


def output(**overrides: Any) -> Any:
    base: Dict[str, Any] = {
        "name": "output.json",
        "url": "https://files.parserkit.com/f/x/job_0123456789abcdef/output.json?exp=1&sig=secret-signature",
        "bytes": 7,
        "expires_at": "2999-01-01T00:00:00.000Z",
    }
    base.update(overrides)
    return base


def job(**overrides: Any) -> Any:
    base: Dict[str, Any] = {
        "id": "job_0123456789abcdef",
        "status": "succeeded",
        "source": "api",
        "mode": "parse",
        "preset": "invoice",
        "schema_id": None,
        "inbox_id": None,
        "file": {"name": "invoice.pdf", "bytes": 4, "kind": "pdf"},
        "pages": 1,
        "digital_pages": 1,
        "ocr_pages": 0,
        "repaired_fields": 0,
        "cost_usd": 0.01,
        "verification_status": "verified",
        "duplicate": None,
        "outputs": [output()],
        "webhook_status": None,
        "error": None,
        "metadata": {},
        "created_at": "2026-10-29T01:00:00.000Z",
        "started_at": "2026-10-29T01:00:00.100Z",
        "finished_at": "2026-10-29T01:00:02.000Z",
        "data": {"invoice_number": "INV-1", "total": 121.0},
        "verification": {
            "status": "verified",
            "math_balanced": True,
            "coverage": {"values": 2, "checked": 2},
            "checks": [],
            "repairs": [],
            "barcodes": [],
        },
        "documents": [],
        "warnings": [],
    }
    base.update(overrides)
    return base


def markdown_page(page: int, markdown: str, **overrides: Any) -> Any:
    return {"page": page, "markdown": markdown, "header": None, "footer": None, "unconfirmed_numbers": [], **overrides}


def markdown_document(index: int, name: str, kind: str, *pages: Any) -> Any:
    return {
        "index": index,
        "name": name,
        "source": "file",
        "kind": kind,
        "pages": len(pages),
        "data": {"markdown": "\n\n".join(page["markdown"] for page in pages), "pages": list(pages)},
        "provenance": None,
        "verification": job()["verification"],
        "duplicate": None,
    }


def markdown_job(*documents: Any, **overrides: Any) -> Any:
    data = documents[0]["data"] if len(documents) == 1 else None
    return job(**{"mode": "markdown", "preset": None, "data": data, "documents": list(documents), **overrides})


REPORT = markdown_document(
    0,
    "report.pdf",
    "pdf",
    markdown_page(1, "# Report"),
    markdown_page(2, "Revenue was $1,204.", header="Acme", footer="Page 2 of 2", unconfirmed_numbers=["1,204", "7"]),
)
LETTER = markdown_document(1, "letter.docx", "docx", markdown_page(1, "Dear Ann,"))
