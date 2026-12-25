from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from typing import Any, Awaitable, Iterator, List, TypeVar, cast

import httpx
import pytest
from conftest import API_KEY, LETTER, REPORT, Clock, Mock, api_error, job, json_response, markdown_job, output

from parserkit import AsyncParserkit, JobFailedError, NetworkError, ParserkitError, WaitTimeoutError, _flow

T = TypeVar("T")


def run(awaitable: Awaitable[T]) -> T:
    async def main() -> T:
        return await awaitable

    return asyncio.run(main())


def test_parses_a_file_and_returns_the_job() -> None:
    mock = Mock(json_response(job()))
    result = run(mock.async_client().parse(b"%PDF", file_name="invoice.pdf", preset="invoice"))
    assert result["id"] == "job_0123456789abcdef"
    assert mock.calls[0].headers["authorization"] == f"Bearer {API_KEY}"
    assert b'name="file"; filename="invoice.pdf"' in mock.calls[0].body


def test_retries_with_one_key_and_then_polls(clock: Clock) -> None:
    running = job(status="running", data=None, verification=None, outputs=[])
    mock = Mock(
        httpx.ConnectError("reset"),
        json_response(running, 202, {"retry-after": "2"}),
        json_response(running),
        json_response(job()),
    )
    result = run(mock.async_client().parse(file_url="https://example.com/a.pdf", preset="invoice"))
    assert result["status"] == "succeeded"
    assert mock.calls[0].headers["idempotency-key"] == mock.calls[1].headers["idempotency-key"]
    assert [call.method for call in mock.calls] == ["POST", "POST", "GET", "GET"]
    assert 2 in clock.sleeps


def test_raises_job_failed() -> None:
    failed = job(status="failed", error={"code": "PASSWORD_REQUIRED", "message": "locked"}, data=None, outputs=[])
    mock = Mock(json_response({"error": failed["error"], "job": failed}, 422))
    with pytest.raises(JobFailedError) as info:
        run(mock.async_client().parse(b"%PDF", preset="bank_statement"))
    assert info.value.code == "PASSWORD_REQUIRED"


def test_gives_the_markdown_of_every_document(clock: Clock) -> None:
    running = markdown_job(status="running")
    mock = Mock(json_response(running, 202, {"retry-after": "2"}), json_response(markdown_job(REPORT, LETTER)))
    result = run(mock.async_client().markdown(b"PK", file_name="october.zip", describe_figures=False, vault=True))
    assert result["markdown"].endswith("\n\nRevenue was $1,204.\n\n<!-- file: letter.docx -->\n\nDear Ann,")
    assert [document["name"] for document in result["documents"]] == ["report.pdf", "letter.docx"]
    assert b'name="mode"\r\n\r\nmarkdown' in mock.calls[0].body
    assert b'name="describe_figures"\r\n\r\nfalse' in mock.calls[0].body
    assert b'name="vault"\r\n\r\ntrue' in mock.calls[0].body
    assert clock.sleeps[0] == 2


def test_loads_markdown_too_big_to_come_inline() -> None:
    omitted = markdown_job(
        {**REPORT, "data": None, "verification": None},
        data_omitted=True,
        data_url="https://files.parserkit.com/d/x/data.json?exp=1&sig=s",
        data_url_expires_at="2999-01-01T00:00:00.000Z",
    )
    mock = Mock(json_response(omitted), json_response({"documents": [REPORT], "warnings": []}))
    result = run(mock.async_client().markdown(file_url="https://example.com/book.pdf"))
    assert result["pages"] == REPORT["data"]["pages"]


def test_raises_when_there_is_no_markdown_to_give() -> None:
    failed = markdown_job(status="failed", error={"code": "CORRUPT_FILE", "message": "damaged"})
    mock = Mock(json_response({"error": failed["error"], "job": failed}, 422))
    with pytest.raises(JobFailedError):
        run(mock.async_client().markdown(b"%PDF"))

    slow = Mock(*[json_response(markdown_job(status="running")) for _ in range(5)])
    with pytest.raises(WaitTimeoutError):
        run(slow.async_client().markdown(file_url="https://example.com/a.pdf", wait_timeout=3))


def test_sends_e_invoice() -> None:
    mock = Mock(json_response(job()))
    client = mock.async_client()
    run(client.parse(file_url="https://example.com/a.pdf", preset="invoice", e_invoice={"format": "peppol"}))
    assert mock.calls[0].json()["e_invoice"] == {"format": "peppol"}


def test_sends_the_options_of_a_preset() -> None:
    mock = Mock(json_response(job()), json_response(job()))
    client = mock.async_client()
    run(client.parse(file_url="https://example.com/a.zip", preset="purchase_match", tolerance={"quantity": 1}))
    run(client.parse(file_url="https://example.com/a.pdf", preset="auto", rename_pattern="{date}"))
    assert mock.calls[0].json()["tolerance"] == {"quantity": 1}
    assert mock.calls[1].json()["rename_pattern"] == "{date}"


def test_waits_on_a_job_until_the_timeout() -> None:
    running = job(status="running", data=None, verification=None, outputs=[])
    mock = Mock(*[json_response(running) for _ in range(5)])
    with pytest.raises(WaitTimeoutError):
        run(mock.async_client().jobs.wait("job_0123456789abcdef", wait_timeout=3))


def test_walks_pages_with_async_for() -> None:
    first = {"items": [{"id": "sch_a"}], "next_cursor": "c2"}
    second = {"items": [{"id": "sch_b"}], "next_cursor": None}
    mock = Mock(json_response(first), json_response(second))

    async def collect() -> List[Any]:
        return [item["id"] async for item in mock.async_client().schemas.list()]

    assert asyncio.run(collect()) == ["sch_a", "sch_b"]


def test_streams_a_big_file_from_its_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(_flow, "MULTIPART_MAX_BYTES", 3)
    monkeypatch.setattr(_flow, "CHUNK_BYTES", 2)
    path = tmp_path / "scan.pdf"
    path.write_bytes(b"12345")
    upload = {
        "upload_id": "upl_0123456789abcdef",
        "method": "PUT",
        "url": "https://files.parserkit.com/u/upl_0123456789abcdef?sig=s",
        "max_bytes": 5,
        "expires_at": "2026-10-29T02:00:00.000Z",
    }
    mock = Mock(
        json_response(upload, 201), json_response({"upload_id": upload["upload_id"], "bytes": 5}), json_response(job())
    )
    run(mock.async_client().parse(path, preset="invoice"))
    put = mock.calls[1]
    assert put.body == b"12345"
    assert put.headers["content-length"] == "5"
    assert "authorization" not in put.headers


def test_retries_creates_only_on_429() -> None:
    mock = Mock(api_error(502, "INTERNAL", "upstream"))
    with pytest.raises(ParserkitError):
        run(mock.async_client().schemas.create(name="Invoices", preset="invoice"))
    assert len(mock.calls) == 1


def test_sends_a_stable_key_with_a_sample() -> None:
    mock = Mock(api_error(500, "INTERNAL", "boom"), json_response(job(mode="schema_from_sample")))
    run(mock.async_client().schemas.from_sample(b"%PDF", file_name="sample.pdf"))
    first, second = (call.headers["idempotency-key"] for call in mock.calls)
    assert first == second


def test_redacts_the_message_of_every_failed_job_returned() -> None:
    signed = "https://files.parserkit.com/f/x/output.json?exp=1&sig=secret-signature"
    failed = job(status="failed", error={"code": "FETCH_FAILED", "message": f"cannot fetch {signed}"}, data=None)
    mock = Mock(json_response(failed), json_response({"items": [failed], "next_cursor": None}))
    client = mock.async_client()

    async def fetch() -> List[Any]:
        got = await client.jobs.get("job_0123456789abcdef")
        return [got, *[item async for item in client.jobs.list()]]

    redacted = "cannot fetch https://files.parserkit.com/f/x/output.json?[redacted]"
    assert [item["error"]["message"] for item in run(fetch())] == [redacted, redacted]


def test_downloads_to_a_path(tmp_path: Path) -> None:
    mock = Mock(httpx.Response(200, content=b"{}"))
    target = run(mock.async_client().files.download_to(output(bytes=2), tmp_path / "out.json"))
    assert target.read_bytes() == b"{}"
    assert os.listdir(tmp_path) == ["out.json"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_saves_downloads_for_the_owner_only(tmp_path: Path) -> None:
    mock = Mock(httpx.Response(200, content=b"{}"))
    previous = os.umask(0)
    try:
        target = run(mock.async_client().files.download_to(output(bytes=2), tmp_path / "out.json"))
    finally:
        os.umask(previous)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_checks_the_output_then_makes_directories_for_the_owner_only(tmp_path: Path) -> None:
    mock = Mock(httpx.Response(200, content=b"{}"))
    client = mock.async_client()
    with pytest.raises(ParserkitError):
        run(client.files.download_to(output(url="https://evil.example/f?sig=s"), tmp_path / "new" / "out.json"))
    assert os.listdir(tmp_path) == []
    previous = os.umask(0)
    try:
        run(client.files.download_to(output(bytes=2), tmp_path / "a" / "b" / "out.json"))
    finally:
        os.umask(previous)
    assert [stat.S_IMODE(os.stat(level).st_mode) for level in (tmp_path / "a", tmp_path / "a" / "b")] == [0o700, 0o700]


def test_cleans_up_a_failed_download(tmp_path: Path) -> None:
    def broken() -> Iterator[bytes]:
        yield b"partial"
        raise httpx.ReadError("connection reset")

    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            for chunk in broken():
                yield chunk

    mock = Mock(httpx.Response(200, stream=Broken()))
    with pytest.raises(NetworkError):
        run(mock.async_client().files.download_to(output(), tmp_path / "out.json"))
    assert os.listdir(tmp_path) == []


class Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks: bytes) -> None:
        self.chunks = chunks

    async def __aiter__(self) -> Any:
        for chunk in self.chunks:
            yield chunk


@pytest.mark.parametrize(("chunks", "why"), [((b"1234", b"5678"), "ran past 7 bytes"), ((b"12",), "after 2 of 7")])
def test_holds_a_download_to_its_size(tmp_path: Path, chunks: Any, why: str) -> None:
    mock = Mock(httpx.Response(200, stream=Chunks(*chunks)), httpx.Response(200, stream=Chunks(*chunks)))
    client = mock.async_client()
    with pytest.raises(ParserkitError) as fetched:
        run(client.files.download(output()))
    assert fetched.value.code == "INVALID_RESPONSE"
    assert why in fetched.value.message
    with pytest.raises(ParserkitError) as saved:
        run(client.files.download_to(output(), tmp_path / "out.json"))
    assert why in saved.value.message
    assert os.listdir(tmp_path) == []


def test_refuses_an_output_listed_over_max_download_bytes(tmp_path: Path) -> None:
    mock = Mock()
    client = mock.async_client(max_download_bytes=6)
    with pytest.raises(ParserkitError) as fetched:
        run(client.files.download(output()))
    assert fetched.value.code == "FILE_TOO_LARGE"
    with pytest.raises(ParserkitError) as saved:
        run(client.files.download_to(output(), tmp_path / "out.json"))
    assert saved.value.details == {"bytes": 7, "max_download_bytes": 6}
    expired = job(outputs=[output(expires_at="2001-01-01T00:00:00.000Z")])
    with pytest.raises(ParserkitError) as refreshed:
        run(client.files.download(expired, "output.json"))
    assert refreshed.value.code == "FILE_TOO_LARGE"
    assert mock.calls == []


def test_downloads_into_a_bytearray() -> None:
    mock = Mock(httpx.Response(200, stream=Chunks(b"1234", b"567")), httpx.Response(200, stream=Chunks(b"12", b"3")))
    client = mock.async_client()
    assert run(client.files.download(output())) == bytearray(b"1234567")
    unsized = {key: value for key, value in output().items() if key != "bytes"}
    data = run(client.files.download(cast(Any, unsized)))
    assert isinstance(data, bytearray)
    assert data == b"123"


def test_loads_omitted_data_from_data_url() -> None:
    document = {"index": 0, "name": "a.pdf", "data": {"total": 121}, "provenance": {}, "verification": None}
    omitted = job(
        data=None,
        data_omitted=True,
        documents=[{**document, "data": None, "provenance": None}],
        data_url="https://files.parserkit.com/d/x/data.json?exp=1&sig=s",
        data_url_expires_at="2999-01-01T00:00:00.000Z",
    )
    mock = Mock(json_response(omitted), json_response({"documents": [document], "warnings": []}))
    client = mock.async_client()
    result = run(client.jobs.get("job_0123456789abcdef"))
    assert result["data"] is None
    loaded = run(client.jobs.load_data(result))
    assert loaded["data"] == {"total": 121}
    assert loaded["documents"] == [document]
    assert run(client.jobs.load_data(loaded)) is loaded


def test_returns_a_refreshed_job_whose_data_came_inline() -> None:
    document = {"index": 0, "name": "a.pdf", "data": None, "provenance": None, "verification": None}
    omitted = job(
        data=None,
        data_omitted=True,
        documents=[document],
        data_url="https://files.parserkit.com/d/x/data.json?exp=1&sig=s",
        data_url_expires_at="2000-01-01T00:00:00.000Z",
    )
    mock = Mock(json_response(job()))
    assert run(mock.async_client().jobs.load_data(omitted)) == job()
    assert len(mock.calls) == 1


def test_redacts_the_request_id_of_a_data_file() -> None:
    document = {"index": 0, "name": "a.pdf", "data": None, "provenance": None, "verification": None}
    omitted = job(
        data=None,
        data_omitted=True,
        documents=[document],
        data_url="https://files.parserkit.com/d/x/data.json?exp=1&sig=s",
        data_url_expires_at="2999-01-01T00:00:00.000Z",
    )
    leaky = "https://files.parserkit.com/f/x?sig=secret-signature"
    mock = Mock(httpx.Response(200, content=b"not json", headers={"request-id": leaky}))
    with pytest.raises(ParserkitError) as info:
        run(mock.async_client().jobs.load_data(omitted))
    assert info.value.request_id == "https://files.parserkit.com/f/x?[redacted]"


def test_refuses_links_off_the_file_host() -> None:
    mock = Mock()
    with pytest.raises(ParserkitError) as info:
        run(mock.async_client().files.download(output(url="https://evil.example/f?sig=s")))
    assert info.value.code == "INVALID_RESPONSE"
    assert mock.calls == []


def test_closes_only_its_own_http_client() -> None:
    mine = httpx.AsyncClient(transport=httpx.MockTransport(Mock().ahandler))

    async def scenario() -> bool:
        await AsyncParserkit(API_KEY, http_client=mine).aclose()
        async with AsyncParserkit(API_KEY) as owned:
            http = owned._http
        return http.is_closed

    assert run(scenario())
    assert not mine.is_closed
