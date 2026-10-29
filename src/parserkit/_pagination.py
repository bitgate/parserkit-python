from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncIterator, Awaitable, Callable, Generic, Iterator, List, Optional, Set, Tuple, TypeVar

T = TypeVar("T")

MAX_PAGES = 10_000
"""A walk stops after this many pages."""

PageFetch = Callable[[Optional[str]], Tuple[List[T], Optional[str]]]
AsyncPageFetch = Callable[[Optional[str]], Awaitable[Tuple[List[T], Optional[str]]]]


@dataclass(frozen=True)
class Page(Generic[T]):
    items: List[T]
    next_cursor: Optional[str]


class _Walk:
    """Remembers every cursor, so a repeated one or a runaway walk ends it."""

    def __init__(self, cursor: Optional[str]) -> None:
        self.cursor = cursor
        self.seen: Set[str] = set() if cursor is None else {cursor}
        self.count = 0

    def advance(self, next_cursor: Optional[str]) -> bool:
        self.count += 1
        if next_cursor is None or next_cursor in self.seen or self.count >= MAX_PAGES:
            return False
        self.seen.add(next_cursor)
        self.cursor = next_cursor
        return True


class Paginator(Generic[T]):
    """Iterate it for every item across pages, or call pages() for whole pages. Nothing is fetched until you do."""

    def __init__(self, fetch: PageFetch[T], cursor: Optional[str] = None) -> None:
        self._fetch = fetch
        self._cursor = cursor

    def __iter__(self) -> Iterator[T]:
        for page in self.pages():
            yield from page.items

    def pages(self) -> Iterator[Page[T]]:
        walk = _Walk(self._cursor)
        while True:
            items, next_cursor = self._fetch(walk.cursor)
            yield Page(items, next_cursor)
            if not walk.advance(next_cursor):
                return

    def first_page(self) -> Page[T]:
        items, next_cursor = self._fetch(self._cursor)
        return Page(items, next_cursor)


class AsyncPaginator(Generic[T]):
    """Use async for for every item across pages, or pages() for whole pages. Nothing is fetched until you do."""

    def __init__(self, fetch: AsyncPageFetch[T], cursor: Optional[str] = None) -> None:
        self._fetch = fetch
        self._cursor = cursor

    def __aiter__(self) -> AsyncIterator[T]:
        return self._items()

    async def _items(self) -> AsyncIterator[T]:
        async for page in self.pages():
            for item in page.items:
                yield item

    async def pages(self) -> AsyncIterator[Page[T]]:
        walk = _Walk(self._cursor)
        while True:
            items, next_cursor = await self._fetch(walk.cursor)
            yield Page(items, next_cursor)
            if not walk.advance(next_cursor):
                return

    async def first_page(self) -> Page[T]:
        items, next_cursor = await self._fetch(self._cursor)
        return Page(items, next_cursor)
