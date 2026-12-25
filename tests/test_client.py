from __future__ import annotations

import gzip
import hashlib
import json
import logging
import math
import os
import re
import stat
import time
import tracemalloc
from pathlib import Path
from typing import Any, Callable, Iterator, List, Optional, Tuple, cast, get_args

import httpx
import pytest
from conftest import (
    API_KEY,
    LETTER,
    REPORT,
    Clock,
    Mock,
    api_error,
    job,
    json_response,
    markdown_document,
    markdown_job,
    output,
)

from parserkit import (
    MAX_JOB_RESPONSE_BYTES,
    MAX_PAGES,
    MAX_RESPONSE_BYTES,
    CheckKind,
    DatevOptions,
    EditCheckData,
    EInvoice,
    EInvoiceOptions,
    JobFailedError,
    MarkdownData,
    NetworkError,
    Paginator,
    Parserkit,
    ParserkitError,
    Payer,
    PurchaseMatchData,
    ReadFrom,
    WaitTimeoutError,
    _client,
    _flow,
    default_file_hosts,
)
from parserkit._errors import error_from_response, parse_retry_after

KEY_PATTERN = re.compile(r"^[\x21-\x7e]{1,255}$")
UPLOAD: Any = {
    "upload_id": "upl_0123456789abcdef",
    "method": "PUT",
    "url": "https://files.parserkit.com/u/upl_0123456789abcdef?max=5&exp=1&sig=s",
    "max_bytes": 5,
    "expires_at": "2026-10-29T02:00:00.000Z",
}


def test_needs_an_api_key() -> None:
    with pytest.raises(ParserkitError) as info:
        Parserkit(http_client=httpx.Client())
    assert info.value.code == "MISSING_API_KEY"


def test_reads_the_key_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARSERKIT_API_KEY", API_KEY)
    mock = Mock(json_response(job()))
    Parserkit(http_client=httpx.Client(transport=httpx.MockTransport(mock.handler))).jobs.get("job_x")
    assert mock.calls[0].headers["authorization"] == f"Bearer {API_KEY}"


def test_keeps_the_key_out_of_reprs() -> None:
    client = Mock().client()
    assert API_KEY not in repr(client)
    assert API_KEY not in repr(client._config)
    assert API_KEY not in repr(vars(client))


def test_redacts_the_key_from_errors() -> None:
    mock = Mock(api_error(400, "INVALID_REQUEST", f"bad key {API_KEY}"))
    with pytest.raises(ParserkitError) as info:
        mock.client().jobs.get("job_x")
    assert API_KEY not in str(info.value)
    assert "[redacted]" in info.value.message


@pytest.mark.parametrize(
    "base_url",
    [
        "http://api.parserkit.com",
        "https://user:pass@api.parserkit.com",
        "https://api.parserkit.com/?region=eu",
        "https://api.parserkit.com/#top",
        "api.parserkit.com",
        "ftp://api.parserkit.com",
    ],
)
def test_refuses_unsafe_base_urls(base_url: str) -> None:
    with pytest.raises(ValueError):
        Mock().client(base_url=base_url)


def test_allows_plain_http_on_loopback() -> None:
    mock = Mock(json_response(job()), json_response(job()), json_response(job()))
    mock.client(base_url="http://localhost:8787/").jobs.get("job_x")
    mock.client(base_url="http://127.0.0.1:8787").jobs.get("job_x")
    mock.client(base_url="http://[::1]:8787").jobs.get("job_x")
    assert [call.url for call in mock.calls] == [
        "http://localhost:8787/v1/jobs/job_x",
        "http://127.0.0.1:8787/v1/jobs/job_x",
        "http://[::1]:8787/v1/jobs/job_x",
    ]


@pytest.mark.parametrize(
    "options",
    [
        {"timeout": 0},
        {"timeout": math.nan},
        {"timeout": -1},
        {"max_retries": -1},
        {"max_retries": 1.5},
        {"max_retries": True},
        {"max_retries": 11},
        {"max_download_bytes": 0},
        {"max_download_bytes": -1},
        {"max_download_bytes": 1.5},
        {"max_download_bytes": True},
    ],
)
def test_validates_timeout_and_retries(options: Any) -> None:
    with pytest.raises(ValueError):
        Mock().client(**options)


def test_caps_retries_at_ten() -> None:
    client = Mock(json_response(job())).client(max_retries=10)
    with pytest.raises(ValueError):
        client.jobs.get("job_x", max_retries=11)
    client.jobs.get("job_x", max_retries=10)


def test_parses_a_file_as_multipart_with_the_file_last() -> None:
    mock = Mock(json_response(job()))
    result = mock.client().parse(
        b"%PDF-1.7", file_name="invoice.pdf", preset="invoice", vault=False, metadata={"ref": "A-1"}
    )
    assert result["verification"] is not None
    assert result["verification"]["status"] == "verified"

    call = mock.calls[0]
    assert call.method == "POST"
    assert call.url == "https://api.parserkit.com/v1/parse?wait=60"
    assert call.headers["authorization"] == f"Bearer {API_KEY}"
    assert call.headers["content-type"].startswith("multipart/form-data")
    assert KEY_PATTERN.match(call.headers["idempotency-key"])
    body = call.body
    assert b'name="vault"\r\n\r\nfalse' in body
    assert b'name="metadata"\r\n\r\n{"ref": "A-1"}' in body
    assert body.index(b'name="file_name"') < body.index(b'name="file"; filename="invoice.pdf"')
    assert body.index(b'name="preset"') < body.index(b'name="file"; filename=')


def test_sends_urls_and_uploads_as_json() -> None:
    mock = Mock(json_response(job()), json_response(job()))
    client = mock.client()
    client.parse(file_url="https://example.com/r.jpg", file_name="r.jpg", preset="receipt")
    client.parse(upload_id="upl_0123456789abcdef", schema_id="sch_0123456789abcdef")
    assert mock.calls[0].json() == {"file_url": "https://example.com/r.jpg", "file_name": "r.jpg", "preset": "receipt"}
    assert mock.calls[1].json() == {"upload_id": "upl_0123456789abcdef", "schema_id": "sch_0123456789abcdef"}
    assert mock.calls[0].headers["content-type"] == "application/json"


def test_checks_the_source_and_target() -> None:
    client = Mock().client()
    with pytest.raises(TypeError):
        client.parse(preset="invoice")
    with pytest.raises(TypeError):
        client.parse(b"x", file_url="https://example.com/a.pdf", preset="invoice")
    with pytest.raises(TypeError):
        client.parse(b"x")
    with pytest.raises(TypeError):
        client.parse(b"x", preset="invoice", schema_id="sch_1")
    with pytest.raises(TypeError):
        client.parse(b"x", preset="invoice", field_rules=[{"field": "total", "transform": "iso_currency"}])


def test_sends_split_and_redact_jobs_without_a_target() -> None:
    mock = Mock(json_response(job(mode="redact", preset=None)), json_response(job(mode="split", preset=None)))
    client = mock.client()
    client.parse(b"%PDF-1.7", file_name="statement.pdf", mode="redact", redact_categories=["ssn", "name"])
    body = mock.calls[0].body
    assert b'name="mode"\r\n\r\nredact' in body
    assert b'name="redact_categories"\r\n\r\n["ssn", "name"]' in body
    client.parse(file_url="https://example.com/pile.pdf", mode="split")
    assert mock.calls[1].json() == {"file_url": "https://example.com/pile.pdf", "mode": "split"}


def test_sends_a_pdf_mode_by_itself() -> None:
    url = "https://example.com/brief.pdf"
    sign = {"kind": "covered_text", "title": "Text was covered up", "strength": "strong", "count": 1, "pages": [2]}
    data = {"verdict": "signs_found", "signs": [sign]}
    mock = Mock(
        json_response(job(mode="pdfa", preset=None)), json_response(job(mode="edit_check", preset=None, data=data))
    )
    client = mock.client()

    client.parse(file_url=url, mode="pdfa")
    assert mock.calls[0].json() == {"file_url": url, "mode": "pdfa"}
    checked = cast(EditCheckData, client.parse(file_url=url, mode="edit_check")["data"])
    assert [found["pages"] for found in checked["signs"]] == [[2]]
    with pytest.raises(TypeError):
        client.parse(b"x", mode="pdfa_check", preset="invoice")


def test_checks_the_mode() -> None:
    client = Mock().client()
    with pytest.raises(TypeError):
        client.parse(b"x", mode="split", preset="invoice")
    with pytest.raises(TypeError):
        client.parse(b"x", preset="invoice", redact_categories=["ssn"])
    with pytest.raises(TypeError):
        client.parse(b"x", mode="split", redact_categories=["ssn"])
    with pytest.raises(TypeError):
        client.parse(b"x", mode="redact", redact_categories="ssn")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        client.parse(b"x", mode="markdown", preset="invoice")


def test_sends_e_invoice_with_an_invoice_only() -> None:
    options: EInvoiceOptions = {
        "format": "xrechnung",
        "seller": {"name": "Acme GmbH", "vat_id": "DE123456789", "endpoint": {"scheme": "EM", "id": "ap@acme.de"}},
    }
    issue = {"rule": "BR-DE-15", "severity": "error", "field": "buyer_reference", "message": "it is missing"}
    written: EInvoice = {"format": "xrechnung", "file": "xrechnung.xml", "valid": False, "issues": [cast(Any, issue)]}
    source: ReadFrom = {
        "format": "cii",
        "profile": "EN 16931",
        "file": "factur-x.xml",
        "credit_note": False,
    }
    document = {**markdown_document(0, "invoice.pdf", "pdf"), "e_invoice": written, "read_from": source}
    mock = Mock(json_response(job(documents=[document])), json_response(job()))
    client = mock.client()

    parsed = client.parse(file_url="https://example.com/a.pdf", preset="invoice", e_invoice=options)["documents"][0]
    assert mock.calls[0].json() == {"file_url": "https://example.com/a.pdf", "preset": "invoice", "e_invoice": options}
    assert parsed["e_invoice"]["issues"][0]["rule"] == "BR-DE-15"
    assert parsed["read_from"]["format"] == "cii"

    client.parse(b"%PDF-1.7", preset="invoice", e_invoice={"format": "zugferd"})
    assert b'name="e_invoice"\r\n\r\n{"format": "zugferd"}' in mock.calls[1].body

    targets: List[Any] = [{"preset": "receipt"}, {"schema_id": "sch_1"}, {"mode": "markdown"}]
    for target in targets:
        with pytest.raises(TypeError, match="e_invoice goes with preset invoice"):
            client.parse(b"x", e_invoice=options, **target)


def test_sends_who_pays_and_whose_books_as_json_in_a_form() -> None:
    payer: Payer = {"name": "Acme GmbH", "iban": "DE89370400440532013000", "pay_on": "today"}
    datev: DatevOptions = {"consultant_number": 29098, "client_number": 55003, "chart": "SKR04"}
    mock = Mock(json_response(job()))
    client = mock.client()

    client.parse(b"%PDF-1.7", preset="invoice", payer=payer, datev=datev)
    body = mock.calls[0].body
    assert f'name="payer"\r\n\r\n{json.dumps(payer)}'.encode() in body
    assert f'name="datev"\r\n\r\n{json.dumps(datev)}'.encode() in body

    with pytest.raises(TypeError, match="payer goes with preset invoice"):
        client.parse(b"x", preset="receipt", payer=payer)
    with pytest.raises(TypeError, match="payer goes with preset invoice"):
        client.parse(b"x", preset="auto", payer=payer)
    with pytest.raises(TypeError, match="datev goes with preset invoice or receipt"):
        client.parse(b"x", preset="bank_statement", datev=datev)


def test_reads_any_document_as_what_it_is() -> None:
    recognized = {
        **markdown_document(0, "scan.pdf", "pdf"),
        "data": {"invoice_number": "INV-1"},
        "preset": "invoice",
        "confidence": 0.98,
        "runner_up": "receipt",
        "first_page": 1,
        "last_page": 2,
    }
    mock = Mock(json_response(job(preset="auto", data=None, documents=[recognized])))
    client = mock.client()

    parsed = client.parse(file_url="https://example.com/scan.pdf", preset="auto", rename_pattern="{date}_{from}")
    assert mock.calls[0].json() == {
        "file_url": "https://example.com/scan.pdf",
        "preset": "auto",
        "rename_pattern": "{date}_{from}",
    }
    assert parsed["documents"][0]["preset"] == "invoice"
    assert parsed["documents"][0]["last_page"] == 2

    with pytest.raises(TypeError, match="rename_pattern goes with a preset or schema"):
        client.parse(b"x", mode="split", rename_pattern="{date}")


def test_sends_the_options_of_a_resume_and_of_an_invoice_check() -> None:
    mock = Mock(json_response(job(preset="resume")), json_response(job(preset="purchase_match")))
    client = mock.client()

    client.parse(file_url="https://example.com/cv.pdf", preset="resume", anonymize={"schools": True})
    assert mock.calls[0].json()["anonymize"] == {"schools": True}

    matched = client.parse(
        file_url="https://example.com/march.zip", preset="purchase_match", tolerance={"price_percent": 1}
    )
    assert mock.calls[1].json()["tolerance"] == {"price_percent": 1}
    assert cast(PurchaseMatchData, matched["data"]) is not None

    with pytest.raises(TypeError, match="anonymize goes with preset resume"):
        client.parse(b"x", preset="invoice", anonymize={})
    with pytest.raises(TypeError, match="tolerance goes with preset purchase_match"):
        client.parse(b"x", preset="invoice", tolerance={"quantity": 1})


def test_gives_a_documents_markdown_with_its_pages() -> None:
    answer = markdown_job(REPORT)
    mock = Mock(json_response(answer))
    result = mock.client().markdown(b"%PDF-1.7", file_name="report.pdf", password="s3cret", metadata={"order": "42"})
    assert result["markdown"] == "# Report\n\nRevenue was $1,204."
    assert result["pages"] == REPORT["data"]["pages"]
    assert result["pages"][1]["footer"] == "Page 2 of 2"
    assert result["job"] == answer

    assert mock.calls[0].url == "https://api.parserkit.com/v1/parse?wait=60"
    body = mock.calls[0].body
    assert re.findall(rb'name="(\w+)"', body) == [b"mode", b"password", b"metadata", b"file_name", b"file"]
    assert b'name="mode"\r\n\r\nmarkdown' in body


def test_joins_the_markdown_of_several_documents() -> None:
    report = {**REPORT, "name": "report--final.pdf"}
    mock = Mock(json_response(markdown_job(report, LETTER)))
    result = mock.client().markdown(file_url="https://example.com/mail.eml")
    assert mock.calls[0].json() == {"file_url": "https://example.com/mail.eml", "mode": "markdown"}
    assert result["markdown"] == (
        "<!-- file: report- -final.pdf -->\n\n# Report\n\nRevenue was $1,204.\n\n"
        "<!-- file: letter.docx -->\n\nDear Ann,"
    )
    assert result["pages"] == [*REPORT["data"]["pages"], *LETTER["data"]["pages"]]
    assert result["documents"][1] == {
        "index": 1,
        "name": "letter.docx",
        "kind": "docx",
        "verification": LETTER["verification"],
        **LETTER["data"],
    }


def test_waits_for_the_markdown(clock: Clock) -> None:
    running = markdown_job(status="running")
    mock = Mock(json_response(running, 202, {"retry-after": "2"}), json_response(markdown_job(LETTER)))
    assert mock.client().markdown(upload_id="upl_1", wait_s=20)["markdown"] == "Dear Ann,"
    assert [call.url for call in mock.calls] == [
        "https://api.parserkit.com/v1/parse?wait=20",
        "https://api.parserkit.com/v1/jobs/job_0123456789abcdef?wait=20",
    ]
    assert clock.sleeps[0] == 2


def test_loads_markdown_too_big_to_come_inline() -> None:
    omitted = markdown_job(
        {**REPORT, "data": None, "verification": None},
        data_omitted=True,
        data_url="https://files.parserkit.com/d/x/data.json?exp=1&sig=s",
        data_url_expires_at="2999-01-01T00:00:00.000Z",
    )
    mock = Mock(json_response(omitted), json_response({"documents": [REPORT], "warnings": []}))
    result = mock.client().markdown(file_url="https://example.com/book.pdf")
    assert result["markdown"] == REPORT["data"]["markdown"]
    assert mock.calls[1].url == omitted["data_url"]


def test_raises_when_there_is_no_markdown_to_give() -> None:
    failed = markdown_job(status="failed", error={"code": "PASSWORD_REQUIRED", "message": "locked"})
    mock = Mock(json_response({"error": failed["error"], "job": failed}, 422))
    with pytest.raises(JobFailedError) as failure:
        mock.client().markdown(b"%PDF")
    assert failure.value.code == "PASSWORD_REQUIRED"

    slow = Mock(*[json_response(markdown_job(status="running")) for _ in range(10)])
    with pytest.raises(WaitTimeoutError):
        slow.client().markdown(file_url="https://example.com/a.pdf", wait_timeout=5)


@pytest.mark.parametrize("data", [None, {"pages": []}, {"markdown": "# Report"}])
def test_refuses_a_document_without_its_markdown(data: Any) -> None:
    mock = Mock(json_response(markdown_job({**REPORT, "data": data})))
    with pytest.raises(ParserkitError) as info:
        mock.client().markdown(file_url="https://example.com/a.pdf")
    assert info.value.code == "INVALID_RESPONSE"
    assert info.value.message == "document 0 of job job_0123456789abcdef came without its Markdown"


def test_parses_to_markdown_without_a_target() -> None:
    mock = Mock(json_response(markdown_job(LETTER)))
    parsed = mock.client().parse(file_url="https://example.com/letter.docx", mode="markdown")
    assert cast(MarkdownData, parsed["data"])["pages"][0]["markdown"] == "Dear Ann,"
    assert mock.calls[0].json() == {"file_url": "https://example.com/letter.docx", "mode": "markdown"}


def test_sends_describe_figures_with_markdown_only() -> None:
    mock = Mock(json_response(markdown_job(LETTER)), json_response(markdown_job(LETTER)))
    client = mock.client()
    client.markdown(b"%PDF-1.7", describe_figures=False)
    assert b'name="describe_figures"\r\n\r\nfalse' in mock.calls[0].body

    url = "https://example.com/letter.docx"
    client.parse(file_url=url, mode="markdown", describe_figures=True)
    assert mock.calls[1].json() == {"file_url": url, "mode": "markdown", "describe_figures": True}

    targets: List[Any] = [{"preset": "invoice"}, {"mode": "split"}, {"mode": "redact"}]
    for target in targets:
        with pytest.raises(TypeError, match="describe_figures goes with mode markdown"):
            client.parse(b"x", describe_figures=False, **target)


def test_reuses_one_idempotency_key_across_retries(clock: Clock) -> None:
    mock = Mock(api_error(503, "CONTAINER_UNAVAILABLE", "busy"), httpx.ConnectError("refused"), json_response(job()))
    mock.client().parse(file_url="https://example.com/a.pdf", preset="invoice")
    keys = {call.headers["idempotency-key"] for call in mock.calls}
    assert len(mock.calls) == 3
    assert len(keys) == 1
    assert len(clock.sleeps) == 2


def test_uses_the_callers_idempotency_key() -> None:
    mock = Mock(json_response(job()))
    mock.client().parse(file_url="https://example.com/a.pdf", preset="invoice", idempotency_key="order-77")
    assert mock.calls[0].headers["idempotency-key"] == "order-77"


def test_polls_a_running_job_after_its_retry_after(clock: Clock) -> None:
    running = job(status="running", data=None, verification=None, outputs=[])
    mock = Mock(json_response(running, 202, {"retry-after": "2", "location": "x"}), json_response(job()))
    result = mock.client().parse(file_url="https://example.com/a.pdf", preset="invoice")
    assert result["status"] == "succeeded"
    assert mock.calls[1].method == "GET"
    assert mock.calls[1].url == "https://api.parserkit.com/v1/jobs/job_0123456789abcdef?wait=60"
    assert clock.sleeps[0] == 2


def test_returns_a_running_job_without_waiting() -> None:
    running = job(status="running", data=None, verification=None, outputs=[])
    mock = Mock(json_response(running, 202, {"retry-after": "2"}))
    result = mock.client().parse(file_url="https://example.com/a.pdf", preset="invoice", wait=False)
    assert result["status"] == "running"
    assert mock.calls[0].url == "https://api.parserkit.com/v1/parse?wait=0"


def test_raises_job_failed_with_the_job() -> None:
    failed = job(
        status="failed",
        error={"code": "CORRUPT_FILE", "message": "the PDF is damaged"},
        data=None,
        verification=None,
        outputs=[],
    )
    mock = Mock(json_response({"error": failed["error"], "job": failed}, 422))
    with pytest.raises(JobFailedError) as info:
        mock.client().parse(b"%PDF", preset="invoice")
    assert info.value.code == "CORRUPT_FILE"
    assert info.value.status == 422
    assert info.value.job["id"] == failed["id"]
    assert len(mock.calls) == 1


def test_gives_up_waiting_after_wait_timeout(clock: Clock) -> None:
    running = job(status="running", data=None, verification=None, outputs=[])
    mock = Mock(json_response(running, 202, {"retry-after": "2"}), *[json_response(running) for _ in range(10)])
    with pytest.raises(WaitTimeoutError) as info:
        mock.client().parse(file_url="https://example.com/a.pdf", preset="invoice", wait_timeout=5)
    assert info.value.job["status"] == "running"
    assert clock.now - 1_000 == pytest.approx(5)


def test_waits_on_a_listed_job_by_fetching_it() -> None:
    summary: Any = {
        key: value for key, value in job().items() if key not in ("data", "verification", "documents", "warnings")
    }
    mock = Mock(json_response(job()))
    result = mock.client().jobs.wait(summary)
    assert result["data"] == job()["data"]
    assert mock.calls[0].url == "https://api.parserkit.com/v1/jobs/job_0123456789abcdef?wait=60"


def test_ignores_wait_s_without_wait() -> None:
    mock = Mock(json_response(job()), json_response(job(mode="schema_from_sample")))
    client = mock.client()
    client.parse(file_url="https://example.com/a.pdf", preset="invoice", wait=False, wait_s=30)
    client.schemas.from_sample(file_url="https://example.com/a.pdf", wait=False, wait_s=30)
    assert [call.url for call in mock.calls] == [
        "https://api.parserkit.com/v1/parse?wait=0",
        "https://api.parserkit.com/v1/schemas/from-sample?wait=0",
    ]


def test_clamps_wait_s() -> None:
    mock = Mock(json_response(job()), json_response(job()))
    client = mock.client()
    client.parse(file_url="https://example.com/a.pdf", preset="invoice", wait_s=500)
    client.jobs.get("job_x", wait_s=-4)
    assert mock.calls[0].url.endswith("/v1/parse?wait=60")
    assert mock.calls[1].url == "https://api.parserkit.com/v1/jobs/job_x"


def test_does_not_retry_other_4xx() -> None:
    issue = {"path": "preset", "message": "unknown preset"}
    mock = Mock(api_error(400, "INVALID_REQUEST", "check the fields", issues=[issue]))
    with pytest.raises(ParserkitError) as info:
        mock.client().parse(file_url="https://example.com/a.pdf", preset="invoice")
    assert info.value.issues == [issue]
    assert len(mock.calls) == 1


def test_honours_a_short_retry_after(clock: Clock) -> None:
    mock = Mock(api_error(429, "RATE_LIMITED", "slow down", {"retry-after": "5"}), json_response(job()))
    mock.client().jobs.get("job_x")
    assert 5 <= clock.sleeps[0] <= 5.25


def test_raises_at_once_on_a_long_retry_after() -> None:
    mock = Mock(api_error(429, "RATE_LIMITED", "daily cap", {"retry-after": "3600"}))
    with pytest.raises(ParserkitError) as info:
        mock.client().jobs.get("job_x")
    assert info.value.retry_after == 3600
    assert len(mock.calls) == 1


@pytest.mark.parametrize("value", ["9" * 5000, "1" * 16, "\u00b2", "\u0663", "+5", "5e1"])
def test_ignores_a_retry_after_that_is_not_1_to_15_digits(clock: Clock, value: str) -> None:
    assert parse_retry_after(value) is None
    busy = {"error": {"code": "CONTAINER_UNAVAILABLE", "message": "busy"}}
    mock = Mock(httpx.Response(503, json=busy, headers={b"retry-after": value.encode()}), json_response(job()))
    assert mock.client().jobs.get("job_x")["status"] == "succeeded"
    assert len(clock.sleeps) == 1 and clock.sleeps[0] < 5


def test_reads_a_retry_after_of_up_to_15_digits() -> None:
    assert parse_retry_after(" 07 ") == 7
    assert parse_retry_after("9" * 15) == 999_999_999_999_999


def test_walks_every_page_of_jobs() -> None:
    first = {"items": [job(id="job_a")], "next_cursor": "c2"}
    second = {"items": [job(id="job_b")], "next_cursor": None}
    mock = Mock(json_response(first), json_response(second))
    ids = [item["id"] for item in mock.client().jobs.list(status="succeeded", limit=1)]
    assert ids == ["job_a", "job_b"]
    assert mock.calls[0].url == "https://api.parserkit.com/v1/jobs?limit=1&status=succeeded"
    assert mock.calls[1].url == "https://api.parserkit.com/v1/jobs?limit=1&status=succeeded&cursor=c2"


def test_stops_on_a_cursor_it_has_seen() -> None:
    pages: List[Tuple[List[int], Optional[str]]] = [([1], "a"), ([2], "b"), ([3], "a")]
    assert list(Paginator(lambda cursor: pages.pop(0))) == [1, 2, 3]


def test_stops_after_max_pages() -> None:
    counter = iter(range(1, 1_000_000))
    walked = sum(1 for _ in Paginator(lambda cursor: ([], f"c{next(counter)}")).pages())
    assert walked == MAX_PAGES


def test_counts_a_404_on_a_retried_delete_as_done() -> None:
    mock = Mock(api_error(502, "INTERNAL", "upstream"), api_error(404, "NOT_FOUND", "no such schema"))
    assert mock.client().schemas.delete("sch_1") == {"id": "sch_1", "deleted": True}
    assert [call.method for call in mock.calls] == ["DELETE", "DELETE"]


def test_sends_big_files_through_an_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_flow, "MULTIPART_MAX_BYTES", 3)
    mock = Mock(
        json_response(UPLOAD, 201),
        json_response({"upload_id": UPLOAD["upload_id"], "bytes": 5, "sha256": "ab"}),
        json_response(job()),
    )
    mock.client().parse(b"12345", file_name="scan.pdf", preset="bank_statement", idempotency_key="big-1")

    create, put, parse = mock.calls
    assert create.url == "https://api.parserkit.com/v1/uploads"
    assert create.json() == {"file_name": "scan.pdf", "bytes": 5, "content_type": "application/pdf"}
    assert create.headers["idempotency-key"] != "big-1"
    assert put.method == "PUT"
    assert put.url == UPLOAD["url"]
    assert "authorization" not in put.headers
    assert put.headers["content-length"] == "5"
    assert put.body == b"12345"
    assert parse.headers["idempotency-key"] == "big-1"
    assert parse.json() == {"upload_id": UPLOAD["upload_id"], "preset": "bank_statement"}


def test_streams_a_big_file_from_its_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_flow, "MULTIPART_MAX_BYTES", 3)
    monkeypatch.setattr(_flow, "CHUNK_BYTES", 2)
    path = tmp_path / "statement.pdf"
    path.write_bytes(b"12345")
    mock = Mock(
        json_response(UPLOAD, 201),
        json_response({"upload_id": UPLOAD["upload_id"], "bytes": 5, "sha256": "ab"}),
        json_response(job()),
    )
    mock.client().parse(path, preset="bank_statement")

    put = mock.calls[1]
    assert put.body == b"12345"
    assert put.headers["content-length"] == "5"
    assert "transfer-encoding" not in put.headers
    assert mock.calls[0].json()["file_name"] == "statement.pdf"


def test_refuses_a_file_that_changes_while_it_uploads(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_flow, "MULTIPART_MAX_BYTES", 3)
    path = tmp_path / "growing.pdf"
    path.write_bytes(b"12345")

    def grow(request: httpx.Request) -> httpx.Response:
        with path.open("ab") as handle:
            handle.write(b"678")
        return json_response(UPLOAD, 201)

    mock = Mock(grow)
    with pytest.raises(OSError, match="changed size"):
        mock.client().parse(path, preset="invoice")
    assert [call.url for call in mock.calls] == ["https://api.parserkit.com/v1/uploads"]


SHA_12345 = hashlib.sha256(b"12345").hexdigest()


def already_received(sha256: str) -> httpx.Response:
    return api_error(409, "UPLOAD_ALREADY_RECEIVED", "this upload link already received a file", bytes=5, sha256=sha256)


def test_counts_an_upload_already_received_as_delivered_only_when_its_sha256_matches() -> None:
    lost = Mock(httpx.ConnectError("reset"), already_received(SHA_12345))
    assert lost.client().uploads.send(UPLOAD, b"12345") == {
        "upload_id": UPLOAD["upload_id"],
        "bytes": 5,
        "sha256": SHA_12345,
    }

    other = Mock(httpx.ConnectError("reset"), already_received(hashlib.sha256(b"54321").hexdigest()))
    with pytest.raises(ParserkitError) as info:
        other.client().uploads.send(UPLOAD, b"12345")
    assert info.value.code == "UPLOAD_ALREADY_RECEIVED"
    assert info.value.status == 409
    assert len(other.calls) == 2


def test_hashes_a_file_while_it_streams(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_flow, "CHUNK_BYTES", 2)
    path = tmp_path / "scan.pdf"
    path.write_bytes(b"12345")

    def read_again(self: Path) -> bytes:
        raise AssertionError("read the file again")

    monkeypatch.setattr(Path, "read_bytes", read_again)
    mock = Mock(httpx.ConnectError("reset"), already_received(SHA_12345.upper()))
    assert mock.client().uploads.send(UPLOAD, path)["sha256"] == SHA_12345


def test_retries_an_upload_while_another_put_is_in_flight(clock: Clock) -> None:
    mock = Mock(
        api_error(409, "CONFLICT", "another upload to this link is in progress", headers={"retry-after": "7"}),
        json_response({"upload_id": UPLOAD["upload_id"], "bytes": 5, "sha256": SHA_12345}),
    )
    assert mock.client().uploads.send(UPLOAD, b"12345")["sha256"] == SHA_12345
    assert [call.method for call in mock.calls] == ["PUT", "PUT"]
    assert len(clock.sleeps) == 1
    assert 7 <= clock.sleeps[0] < 7.25


def test_raises_an_expired_upload_link_without_retrying() -> None:
    mock = Mock(api_error(410, "UPLOAD_EXPIRED", "this upload link has expired"))
    with pytest.raises(ParserkitError) as info:
        mock.client().uploads.send(UPLOAD, b"12345")
    assert info.value.code == "UPLOAD_EXPIRED"
    assert len(mock.calls) == 1


def test_checks_the_upload_link_before_sending() -> None:
    mock = Mock()
    client = mock.client()
    wrong: Any = {**UPLOAD, "method": "POST"}
    small: Any = {**UPLOAD, "max_bytes": 2}
    with pytest.raises(ParserkitError) as wrong_method:
        client.uploads.send(wrong, b"1")
    assert wrong_method.value.code == "INVALID_RESPONSE"
    with pytest.raises(ParserkitError) as too_big:
        client.uploads.send(small, b"123")
    assert too_big.value.code == "FILE_TOO_LARGE"
    assert mock.calls == []


@pytest.mark.parametrize(
    "upload",
    [
        None,
        "upl_x",
        {key: value for key, value in UPLOAD.items() if key != "url"},
        {key: value for key, value in UPLOAD.items() if key != "upload_id"},
        {**UPLOAD, "url": None},
        {**UPLOAD, "upload_id": 5},
        {**UPLOAD, "max_bytes": "5"},
        {**UPLOAD, "max_bytes": True},
        {**UPLOAD, "max_bytes": None},
    ],
)
def test_refuses_a_malformed_upload_link(upload: Any) -> None:
    mock = Mock()
    with pytest.raises(ParserkitError) as info:
        mock.client().uploads.send(upload, b"1")
    assert info.value.code == "INVALID_RESPONSE"
    assert mock.calls == []


def test_refuses_a_malformed_upload_link_from_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_flow, "MULTIPART_MAX_BYTES", 3)
    mock = Mock(json_response({key: value for key, value in UPLOAD.items() if key != "url"}, 201))
    with pytest.raises(ParserkitError) as info:
        mock.client().parse(b"12345", preset="invoice")
    assert info.value.code == "INVALID_RESPONSE"
    assert len(mock.calls) == 1


@pytest.mark.parametrize("answer", [httpx.Response(200), json_response({"bytes": 5}), json_response(["upl_x"])])
def test_refuses_an_upload_answer_without_an_upload_id(answer: httpx.Response) -> None:
    with pytest.raises(ParserkitError) as info:
        Mock(answer).client().uploads.send(UPLOAD, b"12345")
    assert info.value.code == "INVALID_RESPONSE"


@pytest.mark.parametrize(
    "outputs",
    [None, "output.json", [None], [{"name": 1, "url": "https://files.parserkit.com/f/x"}], [{"name": "output.json"}]],
)
def test_refuses_malformed_outputs(outputs: Any) -> None:
    mock = Mock()
    with pytest.raises(ParserkitError) as info:
        mock.client().files.download(job(outputs=outputs), "output.json")
    assert info.value.code == "INVALID_RESPONSE"
    assert mock.calls == []


@pytest.mark.parametrize("entry", [{"name": "output.json"}, output(url=None), output(url=5)])
def test_refuses_an_output_without_a_url(entry: Any) -> None:
    with pytest.raises(ParserkitError) as info:
        Mock().client().files.download(entry)
    assert info.value.code == "INVALID_RESPONSE"


def test_refuses_a_link_that_is_not_a_string() -> None:
    client = Mock().client()
    with pytest.raises(ParserkitError) as info:
        _flow.check_link(client._config, cast(Any, None))
    assert info.value.code == "INVALID_RESPONSE"


def test_refuses_a_job_without_an_id() -> None:
    mock = Mock()
    client = mock.client()
    with pytest.raises(ParserkitError) as waited:
        client.jobs.wait(cast(Any, {"status": "running"}))
    assert waited.value.code == "INVALID_RESPONSE"
    stale = {key: value for key, value in job(outputs=[output(expires_at="2001-01-01T00:00:00.000Z")]).items()}
    del stale["id"]
    with pytest.raises(ParserkitError) as downloaded:
        client.files.download(cast(Any, stale), "output.json")
    assert downloaded.value.code == "INVALID_RESPONSE"
    assert mock.calls == []


@pytest.mark.parametrize("error", ["boom", [], {}, {"code": 5, "message": "x"}, {"code": "INTERNAL"}])
def test_raises_job_failed_for_a_malformed_job_error(error: Any) -> None:
    mock = Mock(json_response(job(status="failed", error=error)))
    with pytest.raises(JobFailedError) as info:
        mock.client().parse(file_url="https://example.com/a.pdf", preset="invoice")
    assert info.value.code == "INVALID_RESPONSE"
    assert info.value.job["status"] == "failed"


def test_refuses_json_nested_too_deep() -> None:
    mock = Mock(httpx.Response(200, content=b"[" * 100_000 + b"]" * 100_000))
    with pytest.raises(ParserkitError) as info:
        mock.client().jobs.get("job_x")
    assert info.value.code == "INVALID_RESPONSE"


def test_drops_details_too_deep_to_measure() -> None:
    deep: Any = []
    for _ in range(100_000):
        deep = [deep]
    body = {"error": {"code": "INVALID_REQUEST", "message": "bad", "deep": deep}}
    assert error_from_response(400, httpx.Headers(), body, "", None).details == {}


@pytest.mark.parametrize(
    ("link", "why"),
    [
        ("https://evil.example/f/x?sig=s", "not a Parserkit file host"),
        ("https://files.parserkit.com.evil.example/f/x?sig=s", "not a Parserkit file host"),
        ("http://files.parserkit.com/f/x?sig=s", "is not https"),
        ("https://user@files.parserkit.com/f/x?sig=s", "carries credentials"),
    ],
)
def test_refuses_signed_links_off_the_file_host(link: str, why: str) -> None:
    mock = Mock()
    with pytest.raises(ParserkitError) as info:
        mock.client().files.download(output(url=link))
    assert info.value.code == "INVALID_RESPONSE"
    assert why in info.value.message
    assert mock.calls == []


def test_allows_the_api_host_and_a_file_hosts_override() -> None:
    mock = Mock(httpx.Response(200, content=b"a"), httpx.Response(200, content=b"b"))
    assert mock.client().files.download(output(url="https://api.parserkit.com/f/x?sig=s", bytes=1)) == b"a"
    custom = mock.client(file_hosts=["cdn.example.com"])
    assert custom.files.download(output(url="https://cdn.example.com/f/x?sig=s", bytes=1)) == b"b"


def test_derives_the_file_hosts_from_the_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    assert default_file_hosts() == ("files.parserkit.com", "api.parserkit.com")
    assert default_file_hosts("https://api.example.com/v2/") == ("files.example.com", "api.example.com")
    assert default_file_hosts("http://localhost:8787") == ("files.localhost:8787", "localhost:8787")

    # The constructor asks it, so changing it changes which hosts a client trusts
    monkeypatch.setattr(_client, "default_file_hosts", lambda base_url: ("cdn.example.com",))
    mock = Mock(httpx.Response(200, content=b"a"))
    assert mock.client().files.download(output(url="https://cdn.example.com/f/x?sig=s", bytes=1)) == b"a"
    with pytest.raises(ParserkitError):
        mock.client().files.download(output(url="https://files.parserkit.com/f/x?sig=s"))


def test_allows_plain_http_links_only_to_a_local_api() -> None:
    mock = Mock(httpx.Response(200, content=b"a"))
    local = mock.client(base_url="http://localhost:8787")
    assert local.files.download(output(url="http://localhost:8787/f/x?sig=s", bytes=1)) == b"a"
    with pytest.raises(ParserkitError):
        local.files.download(output(url="http://files.localhost:8787/f/x?sig=s"))


def test_never_follows_a_redirect() -> None:
    mock = Mock(httpx.Response(302, headers={"location": "https://evil.example/"}))
    with pytest.raises(ParserkitError) as info:
        mock.client().files.download(output())
    assert info.value.code == "INVALID_RESPONSE"
    assert info.value.status == 302
    assert len(mock.calls) == 1


def test_downloads_without_the_api_key() -> None:
    mock = Mock(httpx.Response(200, content=b'{"a":1}'))
    assert mock.client().files.download(job(), "output.json") == b'{"a":1}'
    assert "authorization" not in mock.calls[0].headers


def test_refreshes_a_rejected_link_once() -> None:
    stale = job(outputs=[output(url="https://files.parserkit.com/f/old?sig=old", bytes=2)])
    fresh = job(outputs=[output(url="https://files.parserkit.com/f/new?sig=new", bytes=2)])
    mock = Mock(
        api_error(403, "FORBIDDEN", "this link is not valid or has expired"),
        json_response(fresh),
        httpx.Response(200, content=b"ok"),
    )
    mock.client().files.download(stale, "output.json")
    assert [call.url for call in mock.calls] == [
        "https://files.parserkit.com/f/old?sig=old",
        "https://api.parserkit.com/v1/jobs/job_0123456789abcdef",
        "https://files.parserkit.com/f/new?sig=new",
    ]


def test_refreshes_an_expired_link_before_using_it() -> None:
    stale = job(
        outputs=[output(url="https://files.parserkit.com/f/old?sig=old", expires_at="2001-01-01T00:00:00.000Z")]
    )
    fresh = job(outputs=[output(url="https://files.parserkit.com/f/new?sig=new", bytes=2)])
    mock = Mock(json_response(fresh), httpx.Response(200, content=b"ok"))
    mock.client().files.download(stale, "output.json")
    assert [call.url for call in mock.calls][1] == "https://files.parserkit.com/f/new?sig=new"


def test_refreshes_a_link_only_once() -> None:
    stale = job(
        outputs=[output(url="https://files.parserkit.com/f/old?sig=old", expires_at="2001-01-01T00:00:00.000Z")]
    )
    fresh = job(outputs=[output(url="https://files.parserkit.com/f/new?sig=new")])
    mock = Mock(json_response(fresh), api_error(403, "FORBIDDEN", "this link is not valid or has expired"))
    with pytest.raises(ParserkitError) as info:
        mock.client().files.download(stale, "output.json")
    assert info.value.code == "FORBIDDEN"
    assert len(mock.calls) == 2


def test_downloads_exactly_the_size_an_output_lists() -> None:
    mock = Mock(httpx.Response(200, content=iter([b"a,b\n", b"1,2\n"])))
    assert mock.client().files.download(output(bytes=8)) == b"a,b\n1,2\n"
    assert mock.calls[0].headers["accept-encoding"] == "identity"


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (httpx.Response(200, content=iter([b"1234", b"5678"])), "ran past 7 bytes"),
        (httpx.Response(200, content=iter([b"12"])), "after 2 of 7"),
        (httpx.Response(200, content=b"12345678"), "announced 8 bytes for an output of 7"),
        (httpx.Response(200, content=b"123456"), "announced 6 bytes for an output of 7"),
        (httpx.Response(200, content=b"1234567", headers={"content-length": "7 "}), None),
        (httpx.Response(200, content=b"1234567", headers={"content-length": "x7"}), "malformed Content-Length"),
    ],
)
def test_holds_a_download_to_the_size_its_output_lists(answer: httpx.Response, why: Optional[str]) -> None:
    client = Mock(answer).client()
    if why is None:
        assert client.files.download(output()) == b"1234567"
        return
    with pytest.raises(ParserkitError) as info:
        client.files.download(output())
    assert info.value.code == "INVALID_RESPONSE"
    assert why in info.value.message


def test_downloads_into_one_buffer_of_the_listed_size() -> None:
    size = 8_000_000
    piece = b"x" * 64_000
    mock = Mock(httpx.Response(200, content=(bytes(bytearray(piece)) for _ in range(size // len(piece)))))
    client = mock.client()
    tracemalloc.start()
    try:
        data = client.files.download(output(bytes=size))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert isinstance(data, bytearray)
    assert len(data) == size
    assert peak < size * 1.5


def test_stops_reading_a_download_past_its_size() -> None:
    pulled = 0

    def endless() -> Iterator[bytes]:
        nonlocal pulled
        while pulled < 1_000:
            pulled += 1
            yield b" " * 1_000

    mock = Mock(httpx.Response(200, content=endless()))
    with pytest.raises(ParserkitError):
        mock.client().files.download(output(bytes=10_000))
    assert pulled == 11


def test_counts_a_coded_download_after_decoding() -> None:
    packed = gzip.compress(b"a,b\n" * 100)
    mock = Mock(httpx.Response(200, content=packed, headers={"content-encoding": "gzip"}))
    assert mock.client().files.download(output(bytes=400)) == b"a,b\n" * 100

    bomb = gzip.compress(b"0" * 100_000)
    mock = Mock(httpx.Response(200, content=bomb, headers={"content-encoding": "gzip"}))
    with pytest.raises(ParserkitError) as info:
        mock.client().files.download(output(bytes=len(bomb)))
    assert "ran past" in info.value.message


def test_caps_an_output_without_a_size_at_max_download_bytes() -> None:
    unsized = {key: value for key, value in output().items() if key != "bytes"}
    mock = Mock(
        httpx.Response(200, content=iter([b"12345"])),
        httpx.Response(200, content=iter([b"123", b"456"])),
        httpx.Response(200, content=b"123456"),
    )
    client = mock.client(max_download_bytes=5)
    assert client.files.download(cast(Any, unsized)) == b"12345"
    for why in ("ran past 5 bytes", "announced 6 bytes, over 5"):
        with pytest.raises(ParserkitError) as info:
            client.files.download(cast(Any, unsized))
        assert why in info.value.message


@pytest.mark.parametrize("size", ["7", -1, True, 7.0, 2**53])
def test_refuses_an_output_with_a_malformed_size(size: Any) -> None:
    mock = Mock(httpx.Response(200, content=b"1234567"))
    with pytest.raises(ParserkitError) as info:
        mock.client().files.download(output(bytes=size))
    assert info.value.code == "INVALID_RESPONSE"
    assert mock.calls == []


def test_refuses_an_output_listed_over_max_download_bytes_before_any_request(tmp_path: Path) -> None:
    mock = Mock()
    client = mock.client(max_download_bytes=6)
    attempts: List[Callable[[], object]] = [
        lambda: client.files.download(output()),
        lambda: client.files.download(job(outputs=[output()]), "output.json"),
        lambda: client.files.download(job(outputs=[output(expires_at="2001-01-01T00:00:00.000Z")]), "output.json"),
        lambda: client.files.download_to(output(), tmp_path / "out.json"),
    ]
    for attempt in attempts:
        with pytest.raises(ParserkitError) as info:
            attempt()
        assert info.value.code == "FILE_TOO_LARGE"
        assert info.value.details == {"bytes": 7, "max_download_bytes": 6}
        assert "max_download_bytes" in info.value.message
    assert mock.calls == []
    assert os.listdir(tmp_path) == []


def test_downloads_an_output_listed_at_max_download_bytes() -> None:
    mock = Mock(httpx.Response(200, content=b"1234567"))
    assert mock.client(max_download_bytes=7).files.download(output()) == b"1234567"


def test_caps_downloads_at_128_mib_by_default() -> None:
    mock = Mock(httpx.Response(200, content=b"12"))
    client = mock.client()
    with pytest.raises(ParserkitError) as info:
        client.files.download(output(bytes=134_217_729))
    assert info.value.code == "FILE_TOO_LARGE"
    assert mock.calls == []
    with pytest.raises(ParserkitError) as info:
        client.files.download(output(bytes=134_217_728))
    assert "announced 2 bytes for an output of 134217728" in info.value.message


@pytest.mark.parametrize("body", [iter([b"1234", b"5678"]), iter([b"12"]), b"12345678"])
def test_removes_the_partial_file_of_a_download_off_its_size(tmp_path: Path, body: Any) -> None:
    mock = Mock(httpx.Response(200, content=body))
    with pytest.raises(ParserkitError) as info:
        mock.client().files.download_to(output(), tmp_path / "out.json")
    assert info.value.code == "INVALID_RESPONSE"
    assert os.listdir(tmp_path) == []


def test_returns_a_job_with_inline_data() -> None:
    mock = Mock(json_response(job()))
    result = mock.client().parse(file_url="https://example.com/a.pdf", preset="invoice")
    assert result["data"] == {"invoice_number": "INV-1", "total": 121.0}
    assert not result.get("data_omitted")


DATA_URL = "https://files.parserkit.com/d/x/job_0123456789abcdef/data.json?exp=1&sig=secret-signature"


def full_document(index: int, total: float) -> Any:
    check = {"kind": "sum", "path": "total", "fields": [], "status": "pass", "message": ""}
    return {
        "index": index,
        "name": f"invoice-{index}.pdf",
        "data": {"total": total},
        "provenance": {"total": {"origin": "text", "checks": ["math"], "confidence": 0.99}},
        "verification": {"status": "verified", "checks": [check]},
    }


def omitted_job(*documents: Any, **overrides: Any) -> Any:
    stripped = [{**document, "data": None, "provenance": None, "verification": None} for document in documents]
    fields = {"data_url": DATA_URL, "data_url_expires_at": "2999-01-01T00:00:00.000Z", **overrides}
    return job(data=None, verification=None, documents=stripped, data_omitted=True, **fields)


def data_file(*documents: Any, **headers: str) -> httpx.Response:
    return json_response({"documents": list(documents), "warnings": []}, headers=headers)


def test_returns_a_job_with_inline_data_as_it_is() -> None:
    mock = Mock(json_response(job()))
    client = mock.client()
    result = client.parse(file_url="https://example.com/a.pdf", preset="invoice")
    assert result["data"] == {"invoice_number": "INV-1", "total": 121.0}
    assert client.jobs.load_data(result) is result
    assert len(mock.calls) == 1


def test_loads_omitted_data_from_data_url() -> None:
    one = full_document(0, 121.0)
    mock = Mock(json_response(omitted_job(one)), data_file(one))
    client = mock.client()
    result = client.parse(file_url="https://example.com/a.pdf", preset="invoice")
    assert result["data"] is None
    loaded = client.jobs.load_data(result)
    assert loaded["documents"] == [one]
    assert loaded["data"] == {"total": 121.0}
    assert loaded["verification"] == one["verification"]
    assert loaded.get("data_omitted") is False
    assert loaded.get("data_url") is None
    assert loaded.get("data_url_expires_at") is None
    assert result.get("data_omitted") is True
    fetch = mock.calls[1]
    assert fetch.url == DATA_URL
    assert "authorization" not in fetch.headers
    assert fetch.headers["accept-encoding"] == "identity"


def test_loads_every_document_in_the_job_order() -> None:
    first, second = full_document(0, 1.0), full_document(1, 2.0)
    mock = Mock(data_file(second, first))
    loaded = mock.client().jobs.load_data(omitted_job(first, second))
    assert loaded["documents"] == [first, second]
    assert loaded["data"] is None
    assert loaded["verification"] is None


@pytest.mark.parametrize(
    "first",
    [
        api_error(403, "FORBIDDEN", "this link has expired"),
        "expired",
    ],
)
def test_refreshes_an_expired_data_url_once(first: Any) -> None:
    one = full_document(0, 121.0)
    fresh = omitted_job(one, data_url=DATA_URL.replace("exp=1", "exp=2"))
    answers: List[Any] = [json_response(fresh), data_file(one)]
    source = omitted_job(one)
    if first == "expired":
        source = omitted_job(one, data_url_expires_at="2000-01-01T00:00:00.000Z")
    else:
        answers.insert(0, first)
    mock = Mock(*answers)
    loaded = mock.client().jobs.load_data(source)
    assert loaded["data"] == {"total": 121.0}
    urls = [call.url for call in mock.calls]
    assert urls[-2:] == ["https://api.parserkit.com/v1/jobs/job_0123456789abcdef", fresh["data_url"]]


@pytest.mark.parametrize("expired", [True, False])
def test_returns_a_refreshed_job_whose_data_came_inline(expired: bool) -> None:
    one = full_document(0, 121.0)
    source = omitted_job(one, data_url_expires_at="2000-01-01T00:00:00.000Z" if expired else "2999-01-01T00:00:00Z")
    answers: List[Any] = [json_response(job())]
    if not expired:
        answers.insert(0, api_error(403, "FORBIDDEN", "this link has expired"))
    mock = Mock(*answers)
    assert mock.client().jobs.load_data(source) == job()
    assert len(mock.calls) == len(answers)


@pytest.mark.parametrize(
    ("source", "answers", "calls"),
    [
        (omitted_job(full_document(0, 1.0), data_url=None), [], 0),
        (
            omitted_job(full_document(0, 1.0), data_url_expires_at="2000-01-01T00:00:00.000Z"),
            [json_response(omitted_job(full_document(0, 1.0))), api_error(403, "FORBIDDEN", "expired")],
            2,
        ),
        (
            omitted_job(full_document(0, 1.0), data_url_expires_at="2000-01-01T00:00:00.000Z"),
            [json_response(omitted_job(full_document(0, 1.0), data_url_expires_at="2000-01-01T00:00:00.000Z"))],
            1,
        ),
        (
            omitted_job(full_document(0, 1.0)),
            [
                api_error(403, "FORBIDDEN", "expired"),
                json_response(omitted_job(full_document(0, 1.0))),
                api_error(403, "FORBIDDEN", "expired"),
            ],
            3,
        ),
        (omitted_job(full_document(0, 1.0)), [data_file(full_document(1, 1.0))], 1),
        (omitted_job(full_document(0, 1.0)), [data_file()], 1),
        (omitted_job(full_document(0, 1.0), full_document(1, 2.0)), [data_file(*[full_document(0, 1.0)] * 2)], 1),
        (omitted_job(full_document(0, 1.0)), [data_file({**full_document(0, 1.0), "index": "0"})], 1),
    ],
)
def test_raises_data_unavailable(source: Any, answers: List[Any], calls: int) -> None:
    mock = Mock(*answers)
    with pytest.raises(ParserkitError) as info:
        mock.client().jobs.load_data(source)
    assert info.value.code == "DATA_UNAVAILABLE"
    assert len(mock.calls) == calls


@pytest.mark.parametrize(
    ("source", "answer", "why"),
    [
        (omitted_job(full_document(0, 1.0)), httpx.Response(200, content=b"not json"), "is not valid JSON"),
        (omitted_job(full_document(0, 1.0)), json_response([]), "lacks a documents list"),
        (
            omitted_job(full_document(0, 1.0), data_url="https://evil.example/d?sig=s"),
            None,
            "not a Parserkit file host",
        ),
        (omitted_job(full_document(0, 1.0)), httpx.Response(200, content=iter([b"{" * 6] * 2)), "ran past 10 bytes"),
        (omitted_job(full_document(0, 1.0)), httpx.Response(200, content=b"{" * 11), "announced 11 bytes, over 10"),
        (job(data=None, data_omitted=True, documents=[{"index": "0"}]), None, "malformed documents list"),
        (
            omitted_job(full_document(0, 1.0), full_document(0, 1.0)),
            data_file(full_document(0, 1.0), full_document(0, 1.0)),
            "lists a document twice",
        ),
    ],
)
def test_refuses_data_that_is_off_host_too_big_or_malformed(source: Any, answer: Any, why: str) -> None:
    mock = Mock(*([] if answer is None else [answer]))
    with pytest.raises(ParserkitError) as info:
        mock.client(max_download_bytes=10).jobs.load_data(source)
    assert info.value.code == "INVALID_RESPONSE"
    assert why in info.value.message


def test_names_the_outputs_a_job_has() -> None:
    with pytest.raises(ParserkitError) as info:
        Mock().client().files.download(job(), "xero.csv")
    assert info.value.code == "NOT_FOUND"
    assert "output.json" in info.value.message


def test_downloads_to_a_path_atomically(tmp_path: Path) -> None:
    mock = Mock(httpx.Response(200, content=b"a,b\n1,2\n"))
    target = mock.client().files.download_to(
        job(outputs=[output(name="output.csv", bytes=8)]), tmp_path / "out" / "invoice.csv", name="output.csv"
    )
    assert target.read_bytes() == b"a,b\n1,2\n"
    assert os.listdir(tmp_path / "out") == ["invoice.csv"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_saves_downloads_for_the_owner_only(tmp_path: Path) -> None:
    mock = Mock(httpx.Response(200, content=b"1234567"))
    previous = os.umask(0)
    try:
        target = mock.client().files.download_to(output(), tmp_path / "out.json")
    finally:
        os.umask(previous)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_never_reuses_or_follows_an_existing_part_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    (tmp_path / "invoice.csv.part").symlink_to(victim)
    mock = Mock(httpx.Response(200, content=b"a,b\n"), httpx.Response(200, content=b"c,d\n"))
    client = mock.client()
    client.files.download_to(output(bytes=4), tmp_path / "invoice.csv")
    assert victim.read_text() == "keep me"

    # A collision on the random name fails instead of writing through the link
    monkeypatch.setattr("parserkit._client.secrets.token_hex", lambda size: "fixed")
    (tmp_path / ".again.csv.fixed.part").symlink_to(victim)
    with pytest.raises(FileExistsError):
        client.files.download_to(output(bytes=4), tmp_path / "again.csv")
    assert victim.read_text() == "keep me"
    assert (tmp_path / ".again.csv.fixed.part").is_symlink()
    assert sorted(os.listdir(tmp_path)) == [".again.csv.fixed.part", "invoice.csv", "invoice.csv.part", "victim.txt"]


@pytest.mark.parametrize(
    ("source", "code"),
    [
        (output(url="https://evil.example/f/out.json?sig=s"), "INVALID_RESPONSE"),
        (output(bytes=10**9), "FILE_TOO_LARGE"),
    ],
)
def test_checks_the_link_and_size_before_making_directories(tmp_path: Path, source: Any, code: str) -> None:
    mock = Mock()
    with pytest.raises(ParserkitError) as info:
        mock.client().files.download_to(source, tmp_path / "new" / "out.json")
    assert info.value.code == code
    assert mock.calls == []
    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_makes_missing_directories_for_the_owner_only(tmp_path: Path) -> None:
    os.chmod(tmp_path, 0o755)
    mock = Mock(httpx.Response(200, content=b"1234567"))
    previous = os.umask(0)
    try:
        mock.client().files.download_to(output(), tmp_path / "a" / "b" / "out.json")
    finally:
        os.umask(previous)
    modes = [stat.S_IMODE(os.stat(level).st_mode) for level in (tmp_path, tmp_path / "a", tmp_path / "a" / "b")]
    assert modes == [0o755, 0o700, 0o700]


def test_refuses_a_directory_path_that_is_a_file(tmp_path: Path) -> None:
    (tmp_path / "taken").write_text("")
    mock = Mock(httpx.Response(200, content=b"1234567"))
    with pytest.raises(OSError):
        mock.client().files.download_to(output(), tmp_path / "taken" / "out.json")
    assert mock.calls == []


def test_closes_and_removes_a_partial_file_it_cannot_wrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    given: List[int] = []

    def broken(fd: int, *args: Any, **kwargs: Any) -> Any:
        given.append(fd)
        raise OSError("fdopen failed")

    mock = Mock(httpx.Response(200, content=b"1234567"))
    client = mock.client()
    monkeypatch.setattr(os, "fdopen", broken)
    with pytest.raises(OSError, match="fdopen failed"):
        client.files.download_to(output(), tmp_path / "out.json")
    monkeypatch.undo()
    with pytest.raises(OSError):
        os.fstat(given[0])
    assert os.listdir(tmp_path) == []


def test_cleans_up_a_failed_download(tmp_path: Path) -> None:
    def broken() -> Iterator[bytes]:
        yield b"partial"
        raise httpx.ReadError("connection reset")

    mock = Mock(httpx.Response(200, content=broken()))
    with pytest.raises(NetworkError):
        mock.client().files.download_to(output(), tmp_path / "out.json")
    assert os.listdir(tmp_path) == []


def test_keeps_signed_links_and_the_key_out_of_network_errors() -> None:
    reason = f"refused for https://files.parserkit.com/f/x?sig=secret-signature with {API_KEY}"
    mock = Mock(httpx.ConnectError(reason))
    with pytest.raises(NetworkError) as info:
        mock.client(max_retries=0).files.download(output())
    error = info.value
    text = f"{error} {error.__cause__}"
    assert "refused for https://files.parserkit.com/f/x?[redacted]" in text
    assert "secret-signature" not in text
    assert API_KEY not in text
    assert error.__context__ is None
    assert error.__cause__ is not None and error.__cause__.__cause__ is None


def test_puts_the_sample_hint_in_the_query_for_multipart() -> None:
    mock = Mock(json_response(job(mode="schema_from_sample")))
    mock.client().schemas.from_sample(b"%PDF", hint="freight invoices")
    call = mock.calls[0]
    assert call.url == "https://api.parserkit.com/v1/schemas/from-sample?wait=60&hint=freight+invoices"
    assert call.body.count(b"Content-Disposition") == 1
    assert KEY_PATTERN.match(call.headers["idempotency-key"])


def test_puts_the_sample_hint_in_the_body_for_urls() -> None:
    mock = Mock(json_response(job(mode="schema_from_sample")))
    mock.client().schemas.from_sample(file_url="https://example.com/a.pdf", hint="receipts")
    assert mock.calls[0].json() == {"file_url": "https://example.com/a.pdf", "hint": "receipts"}


def test_retries_a_sample_like_parse_with_one_key() -> None:
    sample = job(mode="schema_from_sample")
    mock = Mock(api_error(503, "CONTAINER_UNAVAILABLE", "busy"), httpx.ConnectError("reset"), json_response(sample))
    mock.client().schemas.from_sample(file_url="https://example.com/a.pdf", idempotency_key="sample-1")
    assert [call.headers["idempotency-key"] for call in mock.calls] == ["sample-1", "sample-1", "sample-1"]


def test_retries_creates_and_updates_only_on_429() -> None:
    attempts: List[Callable[[Parserkit], object]] = [
        lambda client: client.schemas.create(name="Invoices", preset="invoice"),
        lambda client: client.inboxes.update("ibx_1", status="paused"),
        lambda client: client.vault.passwords.create(label="bank", password="hunter2"),
    ]
    for attempt in attempts:
        mock = Mock(api_error(503, "CONTAINER_UNAVAILABLE", "busy"))
        with pytest.raises(ParserkitError):
            attempt(mock.client())
        assert len(mock.calls) == 1

    refused = Mock(
        api_error(429, "RATE_LIMITED", "slow down", {"retry-after": "1"}), json_response({"id": "ibx_1"}, 201)
    )
    refused.client().inboxes.create(preset="invoice")
    assert len(refused.calls) == 2


def test_sends_only_the_fields_passed_on_update() -> None:
    mock = Mock(json_response({"id": "sch_1", "version": 3}), json_response({"id": "ibx_1"}))
    client = mock.client()
    client.schemas.update("sch_1", name="Invoices v2", description=None, version=2)
    client.inboxes.update("ibx_1", webhook_url=None, rotate_forwarding_address=True)
    assert mock.calls[0].method == "PATCH"
    assert mock.calls[0].json() == {"name": "Invoices v2", "description": None, "version": 2}
    assert mock.calls[1].json() == {"webhook_url": None, "rotate_forwarding_address": True}


def test_keeps_vault_passwords_under_vault() -> None:
    mock = Mock(json_response({"id": "pwd_1", "label": "bank", "created_at": ""}, 201))
    mock.client().vault.passwords.create(label="bank", password="hunter2")
    assert mock.calls[0].url == "https://api.parserkit.com/v1/vault/passwords"
    assert mock.calls[0].json() == {"label": "bank", "password": "hunter2"}


def test_refuses_a_body_declared_over_the_cap() -> None:
    mock = Mock(httpx.Response(200, content=b"{}", headers={"content-length": str(MAX_RESPONSE_BYTES + 1)}))
    with pytest.raises(ParserkitError) as info:
        mock.client().schemas.get("sch_x")
    assert info.value.code == "INVALID_RESPONSE"


def test_reads_a_job_bigger_than_the_plain_cap(clock: Clock) -> None:
    big = json.dumps(job(data={"blob": "x" * (MAX_RESPONSE_BYTES + 1)})).encode()
    running = json_response(job(status="running", data=None, verification=None, outputs=[]), 202)

    def streamed() -> httpx.Response:
        return httpx.Response(200, content=iter([big]))

    mock = Mock(streamed(), streamed(), running, streamed(), streamed(), streamed())
    client = mock.client()
    data = client.jobs.get("job_x")["data"]
    assert data is not None and len(data["blob"]) > MAX_RESPONSE_BYTES
    assert client.parse(file_url="https://example.com/a.pdf", preset="invoice")["status"] == "succeeded"
    assert client.parse(file_url="https://example.com/a.pdf", preset="invoice")["status"] == "succeeded"
    assert client.schemas.from_sample(file_url="https://example.com/a.pdf")["status"] == "succeeded"
    assert client.jobs.wait("job_x")["status"] == "succeeded"
    assert mock.responders == []

    with pytest.raises(ParserkitError) as info:
        Mock(streamed()).client().schemas.get("sch_x")
    assert info.value.code == "INVALID_RESPONSE"


def test_refuses_a_job_declared_over_the_job_cap() -> None:
    declared = {"content-length": str(MAX_JOB_RESPONSE_BYTES + 1)}
    mock = Mock(httpx.Response(200, content=b"{}", headers=declared))
    with pytest.raises(ParserkitError) as info:
        mock.client().jobs.get("job_x")
    assert info.value.code == "INVALID_RESPONSE"
    assert str(MAX_JOB_RESPONSE_BYTES) in info.value.message


@pytest.mark.parametrize("value", ["9" * 5000, "\u00b2", "\u0663", "-1", "1e3", "", "2, 2"])
def test_refuses_a_malformed_content_length(value: str) -> None:
    mock = Mock(httpx.Response(200, content=b"{}", headers={b"content-length": value.encode()}))
    with pytest.raises(ParserkitError) as info:
        mock.client().jobs.get("job_x")
    assert info.value.code == "INVALID_RESPONSE"
    assert "Content-Length" in info.value.message


def test_stops_reading_a_streamed_body_at_the_cap() -> None:
    pulled = 0

    def endless() -> Iterator[bytes]:
        nonlocal pulled
        while True:
            pulled += 1
            yield b" " * 1_000_000

    mock = Mock(httpx.Response(200, content=endless()))
    with pytest.raises(ParserkitError) as info:
        mock.client().schemas.get("sch_x")
    assert info.value.code == "INVALID_RESPONSE"
    assert pulled < 15


def test_caps_long_error_messages_and_details() -> None:
    mock = Mock(api_error(400, "INVALID_REQUEST", "x" * 5000, blob="y" * 20_000))
    with pytest.raises(ParserkitError) as info:
        mock.client().jobs.get("job_x")
    assert len(info.value.message) <= 1003
    assert info.value.details == {}


def test_redacts_the_key_from_a_failed_job() -> None:
    failed = job(
        status="failed",
        error={"code": "INTERNAL", "message": f"saw {API_KEY}"},
        data=None,
        verification=None,
        outputs=[],
    )
    mock = Mock(json_response({"error": failed["error"], "job": failed}, 500))
    with pytest.raises(JobFailedError) as info:
        mock.client().parse(file_url="https://example.com/a.pdf", preset="invoice")
    assert info.value.message == "saw [redacted]"
    assert API_KEY not in repr(info.value.job)
    assert len(mock.calls) == 1


def test_redacts_signed_links_in_httpx_logs(caplog: pytest.LogCaptureFixture) -> None:
    Parserkit(API_KEY, file_hosts=["cdn.example.com"])
    with caplog.at_level(logging.INFO, logger="httpx"):
        for link in (
            "https://files.parserkit.com/f/x?exp=1&sig=secret",
            "https://cdn.example.com/f/x?token=secret",
            "https://CDN.example.com/f/x#token=secret",
            "https://api.parserkit.com/v1/jobs?limit=5",
            "https://elsewhere.example.com/f/x?token=kept",
        ):
            logging.getLogger("httpx").info("HTTP Request: %s %s", "GET", httpx.URL(link))
    assert caplog.messages == [
        "HTTP Request: GET https://files.parserkit.com/f/x?[redacted]",
        "HTTP Request: GET https://cdn.example.com/f/x?[redacted]",
        "HTTP Request: GET https://cdn.example.com/f/x?[redacted]",
        "HTTP Request: GET https://api.parserkit.com/v1/jobs?[redacted]",
        "HTTP Request: GET https://elsewhere.example.com/f/x?token=kept",
    ]


SIGNED = "https://files.parserkit.com/f/x?exp=1&sig=secret-signature"
ESCAPED = SIGNED.replace("/", "\\/")


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(404, text=f"no object at {SIGNED}"),
        httpx.Response(404, text=f"no object at {ESCAPED}"),
        httpx.Response(400, json={"error": {"code": "NOT_FOUND", "message": f"no object at {SIGNED}", "url": SIGNED}}),
        httpx.Response(
            400,
            content=b'{"error":{"code":"NOT_FOUND","message":"no object at https:\\/\\/files.parserkit.com'
            b'\\/f\\/x\\u003fexp=1&sig=secret-signature","issues":[{"path":"url","message":"'
            + SIGNED.encode()
            + b'"}]}}',
        ),
    ],
)
def test_keeps_signed_links_out_of_file_host_errors(answer: httpx.Response) -> None:
    mock = Mock(answer)
    with pytest.raises(ParserkitError) as info:
        mock.client().files.download(output(url=SIGNED))
    text = f"{info.value!r} {info.value} {info.value.args} {info.value.details} {info.value.issues}"
    assert "secret-signature" not in text
    assert "files.parserkit.com" in text


def test_keeps_signed_links_out_of_upload_errors() -> None:
    mock = Mock(httpx.Response(400, text=f"no upload at {UPLOAD['url']}"))
    with pytest.raises(ParserkitError) as info:
        mock.client().uploads.send(UPLOAD, b"%PDF")
    assert UPLOAD["url"] not in str(info.value)
    assert "?[redacted]" in info.value.message


def test_keeps_url_queries_out_of_api_errors() -> None:
    link = "https://example.com/a.pdf?token=secret-token"
    mock = Mock(api_error(400, "INVALID_REQUEST", f"cannot fetch {link}", file_url=link))
    with pytest.raises(ParserkitError) as info:
        mock.client().jobs.get("job_x")
    assert "secret-token" not in f"{info.value} {info.value.details}"
    assert info.value.details == {"file_url": "https://example.com/a.pdf?[redacted]"}


def test_keeps_url_userinfo_out_of_errors() -> None:
    link = "https://user:secret-password@example.com/a.pdf?token=secret-token"
    escaped = "https:\\/\\/user:secret-password@example.com\\/a.pdf"
    mock = Mock(
        api_error(400, "INVALID_REQUEST", f"cannot fetch {link} or https://example.com/@me", file_url=link),
        httpx.Response(400, text=f"cannot fetch {escaped}"),
    )
    client = mock.client()
    with pytest.raises(ParserkitError) as quoted:
        client.jobs.get("job_x")
    clean = "https://[redacted]@example.com/a.pdf?[redacted]"
    assert quoted.value.message == f"cannot fetch {clean} or https://example.com/@me"
    assert quoted.value.details == {"file_url": clean}
    with pytest.raises(ParserkitError) as plain:
        client.jobs.get("job_x")
    assert plain.value.message == "the API answered HTTP 400: cannot fetch https:\\/\\/[redacted]@example.com\\/a.pdf"


def test_keeps_url_queries_out_of_a_failed_job() -> None:
    failed = job(
        status="failed",
        error={"code": "FETCH_FAILED", "message": "cannot fetch https://example.com/a.pdf?token=secret-token"},
        data=None,
        verification=None,
        outputs=[output()],
    )
    mock = Mock(json_response({"error": failed["error"], "job": failed}, 422))
    with pytest.raises(JobFailedError) as info:
        mock.client().parse(file_url="https://example.com/a.pdf", preset="invoice")
    assert info.value.message == "cannot fetch https://example.com/a.pdf?[redacted]"
    assert "secret-token" not in repr(info.value.job)
    assert info.value.job["outputs"] == [output()]


SIGNED = "https://files.parserkit.com/f/x/job_0123456789abcdef/output.json?exp=1&sig=secret-signature"


def failed_with_a_link() -> Any:
    error = {"code": "FETCH_FAILED", "message": f"cannot fetch {SIGNED}"}
    return job(status="failed", error=error, data=None, verification=None, outputs=[output()])


def test_redacts_the_message_of_every_failed_job_returned() -> None:
    redacted = "cannot fetch https://files.parserkit.com/f/x/job_0123456789abcdef/output.json?[redacted]"
    failed = failed_with_a_link()
    mock = Mock(
        json_response(failed),
        json_response({"items": [failed, job()], "next_cursor": None}),
        json_response(failed),
        json_response({**failed, "mode": "schema_from_sample"}),
    )
    client = mock.client()

    got = client.jobs.get("job_0123456789abcdef")
    assert got["error"] == {"code": "FETCH_FAILED", "message": redacted}
    assert got["outputs"] == [output()]

    listed = list(client.jobs.list())
    assert listed[0]["error"] == {"code": "FETCH_FAILED", "message": redacted}
    assert listed[1] == job()

    with pytest.raises(JobFailedError) as info:
        client.jobs.wait("job_0123456789abcdef")
    assert info.value.job["error"] == {"code": "FETCH_FAILED", "message": redacted}
    assert "secret-signature" not in info.value.message

    with pytest.raises(JobFailedError) as sample:
        client.schemas.from_sample(file_url="https://example.com/a.pdf")
    assert sample.value.job["error"] == {"code": "FETCH_FAILED", "message": redacted}
    assert "secret-signature" not in sample.value.message
    assert failed["error"]["message"] == f"cannot fetch {SIGNED}"


def test_knows_the_sign_and_debit_credit_checks() -> None:
    kinds: List[CheckKind] = ["sign", "debit_credit"]
    assert set(kinds) <= set(get_args(CheckKind))


def test_passes_through_values_it_does_not_know_yet() -> None:
    check: Any = {"kind": "brand_new_check", "path": "total", "fields": [], "status": "pass", "message": ""}
    check.update(expected=None, actual=None, difference=None, page=None)
    document = {
        "index": 0,
        "source": "carrier_pigeon",
        "provenance": {"total": {"origin": "telepathy", "checks": ["brand_new_field_check"], "confidence": 1}},
        "verification": {"status": "verified", "checks": [check]},
    }
    unknown = job(
        documents=[document],
        warnings=[{"code": "BRAND_NEW_WARNING", "message": "new", "document": 0, "page": None}],
        verification={"status": "verified", "checks": [check]},
    )
    mock = Mock(json_response(unknown), json_response(unknown))
    client = mock.client()
    assert client.jobs.get("job_0123456789abcdef") == unknown
    assert client.jobs.wait("job_0123456789abcdef") == unknown


def test_ends_error_messages_with_the_request_id() -> None:
    mock = Mock(
        api_error(404, "NOT_FOUND", "no such job", headers={"request-id": "req_header"}, request_id="req_body"),
        api_error(404, "NOT_FOUND", "no such job", request_id="req_body"),
        api_error(404, "NOT_FOUND", "no such job", headers={"request-id": "not one"}, request_id="req_body"),
        httpx.Response(404, text="not found", headers={"request-id": " req_plain "}),
        httpx.Response(200, text="not json", headers={"request-id": "req_text"}),
        api_error(404, "NOT_FOUND", "no such job"),
    )
    client = mock.client()
    seen: List[Tuple[Optional[str], str]] = []
    for _ in range(6):
        with pytest.raises(ParserkitError) as info:
            client.jobs.get("job_0123456789abcdef")
        seen.append((info.value.request_id, info.value.message))
    assert seen == [
        ("req_header", "no such job (request_id: req_header)"),
        ("req_body", "no such job (request_id: req_body)"),
        ("req_body", "no such job (request_id: req_body)"),
        ("req_plain", "the API answered HTTP 404: not found (request_id: req_plain)"),
        ("req_text", "the API answered with a body that is not JSON (request_id: req_text)"),
        (None, "no such job"),
    ]
    assert str(info.value) == "NOT_FOUND: no such job"


def test_puts_the_request_id_on_failed_jobs_and_downloads() -> None:
    failed = job(status="failed", error={"code": "CORRUPT_FILE", "message": "damaged"}, data=None)
    mock = Mock(
        json_response(failed, headers={"request-id": "req_poll"}),
        httpx.Response(200, content=b"12", headers={"request-id": "req_file"}),
    )
    client = mock.client()
    with pytest.raises(JobFailedError) as failure:
        client.jobs.wait("job_0123456789abcdef")
    assert failure.value.request_id == "req_poll"
    assert failure.value.message == "damaged (request_id: req_poll)"
    with pytest.raises(ParserkitError) as download:
        client.files.download(output())
    assert download.value.message == "the file host announced 2 bytes for an output of 7 (request_id: req_file)"


def test_caps_the_message_before_the_request_id() -> None:
    longest = "r" * 200
    mock = Mock(
        api_error(400, "INVALID_REQUEST", "x" * 2000, headers={"request-id": longest}),
        api_error(400, "INVALID_REQUEST", "too long", headers={"request-id": "r" * 201}),
    )
    client = mock.client()
    with pytest.raises(ParserkitError) as capped:
        client.jobs.get("job_0123456789abcdef")
    assert capped.value.request_id == longest
    assert capped.value.message == f"{'x' * 1000}... (request_id: {longest})"
    with pytest.raises(ParserkitError) as refused:
        client.jobs.get("job_0123456789abcdef")
    assert refused.value.request_id is None
    assert refused.value.message == "too long"


def test_redacts_request_ids() -> None:
    leaky = "https://user:pw@files.parserkit.com/f/x?sig=secret-signature"
    clean = "https://[redacted]@files.parserkit.com/f/x?[redacted]"
    header = {"request-id": leaky}
    failed = job(status="failed", error={"code": "CORRUPT_FILE", "message": "damaged"}, data=None)
    mock = Mock(
        api_error(404, "NOT_FOUND", "no such job", headers=header),
        api_error(404, "NOT_FOUND", "no such job", request_id=leaky),
        httpx.Response(200, text="not json", headers=header),
        json_response(failed, headers=header),
        json_response({"error": {**failed["error"], "request_id": leaky}, "job": failed}, 422),
        httpx.Response(200, content=b"12", headers=header),
        httpx.Response(200, content=b"not json", headers=header),
        api_error(404, "NOT_FOUND", "no such job", headers={"request-id": f"req_{API_KEY}"}),
    )
    client = mock.client()
    attempts: List[Callable[[], object]] = [
        lambda: client.jobs.get("job_0123456789abcdef"),
        lambda: client.jobs.get("job_0123456789abcdef"),
        lambda: client.jobs.get("job_0123456789abcdef"),
        lambda: client.jobs.wait("job_0123456789abcdef"),
        lambda: client.parse(file_url="https://example.com/a.pdf", preset="invoice"),
        lambda: client.files.download(output()),
        lambda: client.jobs.load_data(omitted_job(full_document(0, 1.0))),
    ]
    for attempt in attempts:
        with pytest.raises(ParserkitError) as info:
            attempt()
        assert (info.value.request_id, info.value.message[-len(clean) - 14 :]) == (clean, f"(request_id: {clean})")
    with pytest.raises(ParserkitError) as keyed:
        client.jobs.get("job_0123456789abcdef")
    assert keyed.value.request_id == "req_[redacted]"
    assert API_KEY not in keyed.value.message


def test_redacts_long_answers_in_linear_time() -> None:
    mock = Mock(httpx.Response(404, text="http://" * 20_000))
    started = time.perf_counter()
    with pytest.raises(ParserkitError):
        mock.client().files.download(output())
    assert time.perf_counter() - started < 2


def test_closes_only_its_own_http_client() -> None:
    mine = httpx.Client(transport=httpx.MockTransport(Mock().handler))
    Parserkit(API_KEY, http_client=mine).close()
    assert not mine.is_closed
    with Parserkit(API_KEY) as owned:
        http = owned._http
    assert http.is_closed
