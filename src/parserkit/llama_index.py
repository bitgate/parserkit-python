"""A LlamaIndex reader. Install it with pip install "parserkit[llama-index]"."""

from __future__ import annotations

import asyncio
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional

from ._client import DEFAULT_WAIT_TIMEOUT_S, AsyncParserkit, Parserkit
from ._loaders import source_of, texts_of
from ._types import FileInput, MarkdownResult

try:
    from llama_index.core.bridge.pydantic import Field, model_validator
    from llama_index.core.readers.base import BasePydanticReader
    from llama_index.core.schema import Document
except ImportError as error:
    raise ImportError('parserkit.llama_index needs llama-index-core: pip install "parserkit[llama-index]"') from error

# LlamaIndex writes metadata into the text it embeds and the text the LLM reads. We leave in the file name and,
# for the LLM, the page.
_NOT_FOR_LLM = ["source", "pages", "header", "footer", "verification_status", "unconfirmed_numbers"]
_NOT_EMBEDDED = [*_NOT_FOR_LLM, "page"]


class ParserkitReader(BasePydanticReader):
    """Reads documents as Markdown, on its own or as a file_extractor of SimpleDirectoryReader.

    Gives one Document per page, blank pages left out. split_by_page=False gives one per file, where a table that runs
    over a page end is whole. A ZIP or an email can hold several files.
    Charts and photos get a short written description; describe_figures=False keeps only the text printed on the page.
    Reads PARSERKIT_API_KEY when api_key is not passed.
    """

    is_remote: bool = True
    split_by_page: bool = True
    describe_figures: Optional[bool] = None
    password: Optional[str] = Field(default=None, repr=False, exclude=True)
    vault: Optional[bool] = None
    wait_timeout: float = DEFAULT_WAIT_TIMEOUT_S
    api_key: Optional[str] = Field(default=None, repr=False, exclude=True)
    base_url: Optional[str] = None

    @classmethod
    def class_name(cls) -> str:
        return "ParserkitReader"

    @model_validator(mode="after")
    def _check_client(self) -> ParserkitReader:
        # SimpleDirectoryReader prints and skips whatever load_data raises, so a missing key has to show here
        Parserkit(self.api_key, base_url=self.base_url).close()
        return self

    def load_data(
        self,
        file: Optional[FileInput] = None,
        extra_info: Optional[Dict[str, Any]] = None,
        fs: Any = None,
        *,
        file_url: Optional[str] = None,
        upload_id: Optional[str] = None,
        file_name: Optional[str] = None,
    ) -> List[Document]:
        """Reads a file (path, bytes or binary file object), a file_url or an upload_id. With fs, the path is on that file system."""
        source = source_of(file, file_url)
        if fs is not None:
            file_name = file_name or PurePosixPath(str(file)).name
            file = fs.cat_file(str(file))
        with Parserkit(self.api_key, base_url=self.base_url) as client:
            result = client.markdown(
                file, file_url=file_url, upload_id=upload_id, file_name=file_name, **self._settings()
            )
        return self._documents(result, source, extra_info)

    async def aload_data(
        self,
        file: Optional[FileInput] = None,
        extra_info: Optional[Dict[str, Any]] = None,
        fs: Any = None,
        *,
        file_url: Optional[str] = None,
        upload_id: Optional[str] = None,
        file_name: Optional[str] = None,
    ) -> List[Document]:
        """load_data on the async client."""
        source = source_of(file, file_url)
        if fs is not None:
            file_name = file_name or PurePosixPath(str(file)).name
            file = await asyncio.to_thread(fs.cat_file, str(file))
        async with AsyncParserkit(self.api_key, base_url=self.base_url) as client:
            result = await client.markdown(
                file, file_url=file_url, upload_id=upload_id, file_name=file_name, **self._settings()
            )
        return self._documents(result, source, extra_info)

    def _settings(self) -> Dict[str, Any]:
        return {
            "describe_figures": self.describe_figures,
            "password": self.password,
            "vault": self.vault,
            "wait_timeout": self.wait_timeout,
        }

    def _documents(
        self, result: MarkdownResult, source: Optional[str], extra_info: Optional[Dict[str, Any]]
    ) -> List[Document]:
        # extra_info has the file_name of the file on disk; ours is that of the document, also inside a ZIP or an email
        return [
            Document(
                text=text,
                metadata={**metadata, **(extra_info or {}), "file_name": metadata["file_name"]},
                excluded_embed_metadata_keys=[*_NOT_EMBEDDED],
                excluded_llm_metadata_keys=[*_NOT_FOR_LLM],
            )
            for text, metadata in texts_of(result, source, self.split_by_page)
        ]
