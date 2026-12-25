"""A LangChain document loader. Install it with pip install "parserkit[langchain]"."""

from __future__ import annotations

from typing import Any, AsyncIterator, Dict, Iterator, Literal, Optional

from ._client import DEFAULT_WAIT_TIMEOUT_S, AsyncParserkit, Parserkit
from ._loaders import source_of, texts_of
from ._types import FileInput, MarkdownResult

try:
    from langchain_core.document_loaders import BaseLoader
    from langchain_core.documents import Document
except ImportError as error:
    raise ImportError('parserkit.langchain needs langchain-core: pip install "parserkit[langchain]"') from error


class ParserkitLoader(BaseLoader):
    """Loads a document as Markdown: a file (path, bytes or binary file object), a file_url or an upload_id.

    Gives one Document per page, blank pages left out. mode="single" gives one per file, where a table that runs over
    a page end is whole. A ZIP or an email can hold several files.
    Charts and photos get a short written description; describe_figures=False keeps only the text printed on the page.
    Reads PARSERKIT_API_KEY when api_key is not passed.
    """

    def __init__(
        self,
        file: Optional[FileInput] = None,
        *,
        file_url: Optional[str] = None,
        upload_id: Optional[str] = None,
        file_name: Optional[str] = None,
        mode: Literal["page", "single"] = "page",
        describe_figures: Optional[bool] = None,
        password: Optional[str] = None,
        vault: Optional[bool] = None,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT_S,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
    ) -> None:
        if mode not in ("page", "single"):
            raise ValueError('mode must be "page" or "single"')
        self._source = source_of(file, file_url)
        self._by_page = mode == "page"
        self._client: Dict[str, Any] = {"api_key": api_key, "base_url": base_url}
        self._request: Dict[str, Any] = {
            "file": file,
            "file_url": file_url,
            "upload_id": upload_id,
            "file_name": file_name,
            "describe_figures": describe_figures,
            "password": password,
            "vault": vault,
            "wait_timeout": wait_timeout,
        }

    def lazy_load(self) -> Iterator[Document]:
        with Parserkit(**self._client) as client:
            result = client.markdown(**self._request)
        yield from self._documents(result)

    async def alazy_load(self) -> AsyncIterator[Document]:
        async with AsyncParserkit(**self._client) as client:
            result = await client.markdown(**self._request)
        for document in self._documents(result):
            yield document

    def _documents(self, result: MarkdownResult) -> Iterator[Document]:
        for text, metadata in texts_of(result, self._source, self._by_page):
            yield Document(page_content=text, metadata=metadata)
