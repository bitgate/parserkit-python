from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, List

import pytest
from conftest import API_KEY, LETTER, REPORT, Mock, json_response, markdown_document, markdown_job, markdown_page
from langchain_core.document_loaders import BaseLoader
from langchain_core.documents import Document

from parserkit import JobFailedError, ParserkitError, WaitTimeoutError
from parserkit.langchain import ParserkitLoader


def test_loads_one_document_per_page(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "report.pdf"
    path.write_bytes(b"%PDF-1.7")
    mock = Mock(json_response(markdown_job(REPORT))).install(monkeypatch)
    loader = ParserkitLoader(path)
    assert isinstance(loader, BaseLoader)

    shared = {"source": str(path), "file_name": "report.pdf", "pages": 2, "verification_status": "verified"}
    assert loader.load() == [
        Document(page_content="# Report", metadata={**shared, "page": 1, "unconfirmed_numbers": ""}),
        Document(
            page_content="Revenue was $1,204.",
            metadata={
                **shared,
                "page": 2,
                "unconfirmed_numbers": "1,204; 7",
                "header": "Acme",
                "footer": "Page 2 of 2",
            },
        ),
    ]
    assert b'name="mode"\r\n\r\nmarkdown' in mock.calls[0].body
    assert b'name="file"; filename="report.pdf"' in mock.calls[0].body


def test_loads_one_document_per_file(monkeypatch: pytest.MonkeyPatch) -> None:
    unchecked = {**LETTER, "verification": None}
    Mock(json_response(markdown_job(REPORT, unchecked))).install(monkeypatch)
    url = "https://example.com/october.zip"
    assert ParserkitLoader(file_url=url, mode="single").load() == [
        Document(
            page_content="# Report\n\nRevenue was $1,204.",
            metadata={
                "source": url,
                "file_name": "report.pdf",
                "pages": 2,
                "verification_status": "verified",
                "unconfirmed_numbers": "1,204; 7",
            },
        ),
        Document(
            page_content="Dear Ann,",
            metadata={
                "source": url,
                "file_name": "letter.docx",
                "pages": 1,
                "verification_status": "unverified",
                "unconfirmed_numbers": "",
            },
        ),
    ]


def test_leaves_out_blank_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = [markdown_page(1, ""), markdown_page(2, " \n", footer="Page 2 of 3"), markdown_page(3, "Dear Ann,")]
    letter, blank = (
        markdown_document(0, "letter.pdf", "pdf", *pages),
        markdown_document(1, "blank.pdf", "pdf", pages[0]),
    )
    Mock(*[json_response(markdown_job(letter, blank)) for _ in range(2)]).install(monkeypatch)

    (page,) = ParserkitLoader(b"PK").load()
    assert (page.page_content, page.metadata["page"], page.metadata["pages"]) == ("Dear Ann,", 3, 3)
    assert [document.metadata["file_name"] for document in ParserkitLoader(b"PK", mode="single").load()] == [
        "letter.pdf"
    ]


def test_loads_lazily(monkeypatch: pytest.MonkeyPatch) -> None:
    mock = Mock(json_response(markdown_job(REPORT))).install(monkeypatch)
    documents = ParserkitLoader(file_url="https://example.com/report.pdf").lazy_load()
    assert mock.calls == []
    assert next(documents).page_content == "# Report"


def test_loads_with_the_async_client(monkeypatch: pytest.MonkeyPatch) -> None:
    Mock(json_response(markdown_job(REPORT)), json_response(markdown_job(LETTER))).install(monkeypatch)

    async def load() -> List[Document]:
        documents = [document async for document in ParserkitLoader(b"%PDF-1.7").alazy_load()]
        return [*documents, *await ParserkitLoader(upload_id="upl_1").aload()]

    documents = asyncio.run(load())
    assert [document.page_content for document in documents] == ["# Report", "Revenue was $1,204.", "Dear Ann,"]


def test_names_the_file_of_the_job_as_the_source_of_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = markdown_job(LETTER, file={"name": "mail.eml", "bytes": 4, "kind": "eml"})
    Mock(json_response(answer)).install(monkeypatch)
    (document,) = ParserkitLoader(b"From", file_name="mail.eml").load()
    assert (document.metadata["source"], document.metadata["file_name"]) == ("mail.eml", "letter.docx")


def test_passes_its_options_on(monkeypatch: pytest.MonkeyPatch) -> None:
    mock = Mock(json_response(markdown_job(LETTER))).install(monkeypatch)
    other_key = API_KEY[::-1]
    ParserkitLoader(
        file_url="https://example.com/download?id=7",
        file_name="letter.docx",
        describe_figures=False,
        password="s3cret",
        vault=True,
        api_key=other_key,
        base_url="http://localhost:8787",
    ).load()
    assert mock.calls[0].url == "http://localhost:8787/v1/parse?wait=60"
    assert mock.calls[0].headers["authorization"] == f"Bearer {other_key}"
    assert mock.calls[0].json() == {
        "file_url": "https://example.com/download?id=7",
        "file_name": "letter.docx",
        "mode": "markdown",
        "describe_figures": False,
        "password": "s3cret",
        "vault": True,
    }


def test_raises_what_the_client_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = markdown_job(status="failed", error={"code": "CORRUPT_FILE", "message": "damaged"})
    running = [json_response(markdown_job(status="running")) for _ in range(10)]
    Mock(json_response({"error": failed["error"], "job": failed}, 422), *running).install(monkeypatch)
    with pytest.raises(JobFailedError):
        ParserkitLoader(b"%PDF").load()
    with pytest.raises(WaitTimeoutError):
        ParserkitLoader(b"%PDF", wait_timeout=5).load()

    monkeypatch.delenv("PARSERKIT_API_KEY")
    with pytest.raises(ParserkitError) as info:
        ParserkitLoader(b"%PDF").load()
    assert info.value.code == "MISSING_API_KEY"


def test_refuses_an_unknown_mode() -> None:
    mode: Any = "elements"
    with pytest.raises(ValueError, match="page"):
        ParserkitLoader("report.pdf", mode=mode)
