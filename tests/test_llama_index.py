from __future__ import annotations

import asyncio
import pickle
from pathlib import Path

import fsspec  # type: ignore[import-untyped]
import pytest
from conftest import API_KEY, LETTER, REPORT, Mock, json_response, markdown_job
from llama_index.core import SimpleDirectoryReader
from llama_index.core.schema import MetadataMode

from parserkit import JobFailedError, ParserkitError, WaitTimeoutError
from parserkit.llama_index import ParserkitReader


def test_reads_one_document_per_page(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "report.pdf"
    path.write_bytes(b"%PDF-1.7")
    mock = Mock(json_response(markdown_job(REPORT))).install(monkeypatch)
    documents = ParserkitReader().load_data(path)

    shared = {"source": str(path), "file_name": "report.pdf", "pages": 2, "verification_status": "verified"}
    assert [(document.text, document.metadata) for document in documents] == [
        ("# Report", {**shared, "page": 1, "unconfirmed_numbers": ""}),
        (
            "Revenue was $1,204.",
            {**shared, "page": 2, "unconfirmed_numbers": "1,204; 7", "header": "Acme", "footer": "Page 2 of 2"},
        ),
    ]
    assert b'name="mode"\r\n\r\nmarkdown' in mock.calls[0].body


def test_reads_one_document_per_file(monkeypatch: pytest.MonkeyPatch) -> None:
    Mock(json_response(markdown_job(REPORT, LETTER))).install(monkeypatch)
    reader = ParserkitReader(split_by_page=False)
    documents = reader.load_data(file_url="https://example.com/october.zip")
    assert [document.text for document in documents] == ["# Report\n\nRevenue was $1,204.", "Dear Ann,"]
    assert documents[0].metadata == {
        "source": "https://example.com/october.zip",
        "file_name": "report.pdf",
        "pages": 2,
        "verification_status": "verified",
        "unconfirmed_numbers": "1,204; 7",
    }


def test_shows_the_llm_the_file_name_and_page_only(monkeypatch: pytest.MonkeyPatch) -> None:
    Mock(json_response(markdown_job(REPORT))).install(monkeypatch)
    document = ParserkitReader().load_data(b"%PDF-1.7")[1]
    assert document.get_content(MetadataMode.LLM) == "file_name: report.pdf\npage: 2\n\nRevenue was $1,204."
    assert document.get_content(MetadataMode.EMBED) == "file_name: report.pdf\n\nRevenue was $1,204."


def test_reads_with_the_async_client(monkeypatch: pytest.MonkeyPatch) -> None:
    Mock(json_response(markdown_job(REPORT, LETTER))).install(monkeypatch)
    documents = asyncio.run(ParserkitReader().aload_data(upload_id="upl_1", extra_info={"project": "october"}))
    assert [document.text for document in documents] == ["# Report", "Revenue was $1,204.", "Dear Ann,"]
    assert {document.metadata["project"] for document in documents} == {"october"}


@pytest.mark.parametrize("aio", [False, True])
def test_extracts_files_for_a_simple_directory_reader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, aio: bool
) -> None:
    (tmp_path / "notes.txt").write_text("plain text")
    path = tmp_path / "october.zip"
    path.write_bytes(b"PK")
    mock = Mock(json_response(markdown_job(REPORT, LETTER))).install(monkeypatch)
    directory = SimpleDirectoryReader(str(tmp_path), file_extractor={".zip": ParserkitReader()})
    documents = asyncio.run(directory.aload_data()) if aio else directory.load_data()

    assert len(mock.calls) == 1
    assert [document.text for document in documents] == ["plain text", "# Report", "Revenue was $1,204.", "Dear Ann,"]
    letter = documents[-1].metadata
    assert (letter["file_name"], letter["file_path"], letter["file_size"]) == ("letter.docx", str(path), 2)


@pytest.mark.parametrize("aio", [False, True])
def test_reads_from_an_fsspec_file_system(monkeypatch: pytest.MonkeyPatch, aio: bool) -> None:
    bucket = fsspec.filesystem("memory")
    bucket.pipe("/bucket/letter.docx", b"PK")
    mock = Mock(json_response(markdown_job(LETTER))).install(monkeypatch)
    reader = SimpleDirectoryReader("/bucket", fs=bucket, file_extractor={".docx": ParserkitReader()})
    (document,) = asyncio.run(reader.aload_data()) if aio else reader.load_data()
    assert b'name="file"; filename="letter.docx"' in mock.calls[0].body
    assert document.metadata["source"] == "/bucket/letter.docx"


def test_passes_its_options_on(monkeypatch: pytest.MonkeyPatch) -> None:
    mock = Mock(json_response(markdown_job(LETTER))).install(monkeypatch)
    other_key = API_KEY[::-1]
    reader = ParserkitReader(
        describe_figures=False, password="s3cret", vault=True, api_key=other_key, base_url="http://localhost:8787"
    )
    # SimpleDirectoryReader pickles the reader for its num_workers
    pickle.loads(pickle.dumps(reader)).load_data(file_url="https://example.com/download?id=7", file_name="letter.docx")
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


def test_keeps_the_key_and_password_to_itself() -> None:
    reader = ParserkitReader(password="s3cret", api_key=API_KEY)
    for shown in (repr(reader), str(reader), reader.to_json()):
        assert "s3cret" not in shown
        assert API_KEY not in shown


def test_raises_what_the_client_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    failed = markdown_job(status="failed", error={"code": "CORRUPT_FILE", "message": "damaged"})
    running = [json_response(markdown_job(status="running")) for _ in range(10)]
    Mock(json_response({"error": failed["error"], "job": failed}, 422), *running).install(monkeypatch)
    with pytest.raises(JobFailedError):
        ParserkitReader().load_data(b"%PDF")
    with pytest.raises(WaitTimeoutError):
        ParserkitReader(wait_timeout=5).load_data(b"%PDF")


def test_needs_an_api_key_at_once() -> None:
    with pytest.raises(ParserkitError) as info:
        ParserkitReader()
    assert info.value.code == "MISSING_API_KEY"
