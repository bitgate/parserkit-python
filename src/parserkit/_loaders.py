"""What the LangChain loader and the LlamaIndex reader share: a Markdown result as texts with metadata."""

from __future__ import annotations

import os
from typing import Dict, Iterator, List, Optional, Tuple, Union

from ._flow import given
from ._types import FileInput, MarkdownPage, MarkdownResult

Metadata = Dict[str, Union[str, int]]


def source_of(file: Optional[FileInput], file_url: Optional[str]) -> Optional[str]:
    return os.fspath(file) if isinstance(file, (str, os.PathLike)) else file_url


def _unconfirmed(pages: List[MarkdownPage]) -> str:
    return "; ".join(number for page in pages for number in page["unconfirmed_numbers"])


def _of_page(page: MarkdownPage) -> Metadata:
    running = given(header=page.get("header"), footer=page.get("footer"))
    return {"page": page["page"], "unconfirmed_numbers": _unconfirmed([page]), **running}


def texts_of(result: MarkdownResult, source: Optional[str], by_page: bool) -> Iterator[Tuple[str, Metadata]]:
    """One text per page, or one per document, without the blank ones: embedding APIs refuse an empty text.

    Vector stores refuse lists and nulls in metadata, so it has neither.
    """
    for document in result["documents"]:
        pages, verification = document["pages"], document["verification"]
        shared: Metadata = {
            "source": source or result["job"]["file"]["name"] or document["name"],
            "file_name": document["name"],
            "pages": len(pages),
            "verification_status": "unverified" if verification is None else verification["status"],
        }
        texts: List[Tuple[str, Metadata]] = [(document["markdown"], {"unconfirmed_numbers": _unconfirmed(pages)})]
        if by_page:
            texts = [(page["markdown"], _of_page(page)) for page in pages]
        for text, metadata in texts:
            if text.strip():
                yield text, {**shared, **metadata}
