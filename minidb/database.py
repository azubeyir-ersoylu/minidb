"""Public entry point: the :class:`Database` connection object."""

from __future__ import annotations

import os

from minidb.catalog.catalog import Catalog
from minidb.constants import DEFAULT_CACHE_PAGES
from minidb.storage.pager import Pager


class Database:
    """A connection to a MiniDB database file.

    Use it as a context manager so the file is always closed::

        with Database("app.db") as db:
            ...
    """

    def __init__(self, path: str | os.PathLike[str], cache_pages: int = DEFAULT_CACHE_PAGES) -> None:
        self.path = os.fspath(path)
        self.pager = Pager(self.path, cache_pages=cache_pages)
        try:
            if self.pager.is_new:
                self.pager.begin()
                Catalog.initialize(self.pager)
                self.pager.commit()
            self.catalog = Catalog(self.pager)
        except BaseException:
            self.pager.close()
            raise

    def close(self) -> None:
        """Close the database (rolls back an open transaction)."""
        if not self.pager.closed:
            self.pager.close()

    @property
    def closed(self) -> bool:
        return self.pager.closed

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
