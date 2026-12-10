"""The pager: fixed size pages, file header, buffer pool and free list.

Responsibilities

* Map page numbers to byte offsets in the database file
  (page ``n`` lives at ``n * PAGE_SIZE``).
* Validate every page read with its CRC32 checksum.
* Cache decoded page objects in an LRU buffer pool.
* Track dirty pages.  Dirty pages are *never* evicted (no-steal): they stay
  in memory until the transaction commits or rolls back.
* Allocate pages, reusing pages from the free list first.
* Statement-level undo: within a transaction every statement can be
  rolled back on its own without losing earlier statements.

The file header (page 0)::

    16s  magic                 FILE_MAGIC
    u32  format version
    u32  page size
    u32  page count            (including the header page)
    u32  free list head        (0 = empty)
    u32  free list length
    u32  schema cookie         (incremented by every DDL statement)
    u64  change counter        (incremented by every commit)
"""

from __future__ import annotations

import os
import struct
import zlib
from collections import OrderedDict
from typing import Callable

from minidb.constants import (
    CHECKSUM_SIZE,
    DEFAULT_CACHE_PAGES,
    FILE_MAGIC,
    FORMAT_VERSION,
    HEADER_PAGE,
    PAGE_SIZE,
    USABLE_PAGE_SIZE,
)
from minidb.errors import CorruptionError, StorageError
from minidb.storage.page import FreePage, PageObject, parse_page

_HEADER = struct.Struct(">16sIIIIIIQ")
_CRC = struct.Struct(">I")


def make_page_image(content: bytes) -> bytes:
    """Pad ``content`` to the usable size and append its CRC32."""
    if len(content) > USABLE_PAGE_SIZE:
        raise StorageError("page content too large")
    body = content.ljust(USABLE_PAGE_SIZE, b"\x00")
    return body + _CRC.pack(zlib.crc32(body))


def verify_page_image(image: bytes, pgno: int) -> bytes:
    """Return the usable part of ``image`` or raise :class:`CorruptionError`."""
    if len(image) != PAGE_SIZE:
        raise CorruptionError(f"page {pgno}: short read ({len(image)} of {PAGE_SIZE} bytes)")
    body = image[:USABLE_PAGE_SIZE]
    (stored,) = _CRC.unpack_from(image, USABLE_PAGE_SIZE)
    if zlib.crc32(body) != stored:
        raise CorruptionError(f"page {pgno}: checksum mismatch (file is corrupted)")
    return body


class Pager:
    """Page-level access to a single database file.

    The pager itself knows nothing about durability beyond "commit writes
    the dirty pages somewhere safe": the :class:`minidb.txn.wal.WriteAheadLog`
    plugged in via :meth:`attach_wal` decides where that is.
    """

    def __init__(self, path: str | os.PathLike[str], cache_pages: int = DEFAULT_CACHE_PAGES) -> None:
        self.path = os.fspath(path)
        self.cache_pages = max(8, cache_pages)
        exists = os.path.exists(self.path)
        self._file = open(self.path, "r+b" if exists else "w+b")
        self._clean: "OrderedDict[int, PageObject]" = OrderedDict()
        self._dirty: dict[int, PageObject] = {}
        self._in_txn = False
        self._txn_header: tuple[int, ...] | None = None
        self._stmt_journal: dict[int, PageObject | None] | None = None
        self._stmt_header: tuple[int, ...] | None = None
        self._header_dirty = False
        self.stats = {"hits": 0, "misses": 0, "evictions": 0, "reads": 0, "writes": 0}
        # Hooks installed by the WAL (see attach_wal).
        self._wal_read: Callable[[int], bytes | None] | None = None
        self._wal_commit: Callable[[dict[int, bytes], int], None] | None = None
        # Header fields.
        self.page_count = 1
        self.freelist_head = 0
        self.freelist_count = 0
        self.schema_cookie = 0
        self.change_counter = 0
        self.is_new = False
        self._load_header()

    # ------------------------------------------------------------------
    # Header
    # ------------------------------------------------------------------
    def _header_tuple(self) -> tuple[int, ...]:
        return (self.page_count, self.freelist_head, self.freelist_count, self.schema_cookie, self.change_counter)

    def _restore_header(self, state: tuple[int, ...]) -> None:
        (self.page_count, self.freelist_head, self.freelist_count, self.schema_cookie, self.change_counter) = state

    def _header_content(self) -> bytes:
        return _HEADER.pack(
            FILE_MAGIC,
            FORMAT_VERSION,
            PAGE_SIZE,
            self.page_count,
            self.freelist_head,
            self.freelist_count,
            self.schema_cookie,
            self.change_counter,
        )

    def main_file_size(self) -> int:
        self._file.seek(0, os.SEEK_END)
        return self._file.tell()

    def _load_header(self) -> None:
        """Read page 0, or mark the database as new if the file is empty."""
        if self.main_file_size() < PAGE_SIZE:
            # Empty (or torn during creation) file: start a fresh database.
            self.is_new = True
            self.page_count = 1
            self._header_dirty = True
            return
        self.is_new = False
        body = verify_page_image(self._read_main_image(HEADER_PAGE), HEADER_PAGE)
        self._parse_header(body)

    def _parse_header(self, body: bytes) -> None:
        magic, version, page_size, pc, fl_head, fl_count, cookie, counter = _HEADER.unpack_from(body, 0)
        if magic != FILE_MAGIC:
            raise CorruptionError("not a MiniDB database file (bad magic number)")
        if version != FORMAT_VERSION:
            raise CorruptionError(f"unsupported file format version {version}")
        if page_size != PAGE_SIZE:
            raise CorruptionError(f"unsupported page size {page_size}")
        self.page_count = pc
        self.freelist_head = fl_head
        self.freelist_count = fl_count
        self.schema_cookie = cookie
        self.change_counter = counter

    def reload_header(self) -> None:
        """Re-read the header through the WAL (used after recovery)."""
        image = self._read_image(HEADER_PAGE)
        self._parse_header(verify_page_image(image, HEADER_PAGE))
        self.is_new = False

    # ------------------------------------------------------------------
    # Raw I/O
    # ------------------------------------------------------------------
    def _read_main_image(self, pgno: int) -> bytes:
        self._file.seek(pgno * PAGE_SIZE)
        return self._file.read(PAGE_SIZE)

    def _read_image(self, pgno: int) -> bytes:
        if self._wal_read is not None:
            image = self._wal_read(pgno)
            if image is not None:
                return image
        return self._read_main_image(pgno)

    def write_main_image(self, pgno: int, image: bytes) -> None:
        """Write a full page image straight into the main file (checkpoint)."""
        self._file.seek(pgno * PAGE_SIZE)
        self._file.write(image)
        self.stats["writes"] += 1

    def sync_main(self) -> None:
        self._file.flush()
        os.fsync(self._file.fileno())

    def attach_wal(
        self,
        read_hook: Callable[[int], bytes | None],
        commit_hook: Callable[[dict[int, bytes], int], None],
    ) -> None:
        """Route page reads through the WAL index and commits into the WAL."""
        self._wal_read = read_hook
        self._wal_commit = commit_hook

    # ------------------------------------------------------------------
    # Buffer pool
    # ------------------------------------------------------------------
    def get(self, pgno: int) -> PageObject:
        """Return the (read-only) page object for ``pgno``.

        Callers must not mutate the object; use :meth:`get_for_write`.
        """
        obj = self._dirty.get(pgno)
        if obj is not None:
            self.stats["hits"] += 1
            return obj
        obj = self._clean.get(pgno)
        if obj is not None:
            self._clean.move_to_end(pgno)
            self.stats["hits"] += 1
            return obj
        if pgno <= HEADER_PAGE or pgno >= self.page_count:
            raise CorruptionError(f"page {pgno} out of range (page count {self.page_count})")
        self.stats["misses"] += 1
        self.stats["reads"] += 1
        body = verify_page_image(self._read_image(pgno), pgno)
        obj = parse_page(body)
        self._clean[pgno] = obj
        self._evict()
        return obj

    def _evict(self) -> None:
        clean = self._clean
        while len(clean) > self.cache_pages:
            clean.popitem(last=False)
            self.stats["evictions"] += 1

    def cached_page_count(self) -> int:
        return len(self._clean) + len(self._dirty)

    def dirty_page_numbers(self) -> list[int]:
        return sorted(self._dirty)

    def _require_txn(self) -> None:
        if not self._in_txn:
            raise StorageError("attempt to modify the database outside of a transaction")

    def _journal(self, pgno: int) -> None:
        """Remember the pre-statement state of ``pgno`` (first touch only)."""
        journal = self._stmt_journal
        if journal is not None and pgno not in journal:
            prev = self._dirty.get(pgno)
            journal[pgno] = prev.clone() if prev is not None else None

    def get_for_write(self, pgno: int) -> PageObject:
        """Return the page object for ``pgno`` and mark it dirty."""
        self._require_txn()
        obj = self._dirty.get(pgno)
        if obj is not None:
            if self._stmt_journal is not None and pgno not in self._stmt_journal:
                self._journal(pgno)
            return obj
        obj = self.get(pgno)
        self._journal(pgno)
        self._clean.pop(pgno, None)
        self._dirty[pgno] = obj
        return obj

    def put(self, pgno: int, obj: PageObject) -> None:
        """Replace the content of ``pgno`` with ``obj`` (marks it dirty)."""
        self._require_txn()
        self._journal(pgno)
        self._clean.pop(pgno, None)
        self._dirty[pgno] = obj

    def allocate(self, obj: PageObject) -> int:
        """Store ``obj`` on a new page, reusing the free list if possible."""
        self._require_txn()
        self._header_dirty = True
        if self.freelist_head:
            pgno = self.freelist_head
            free = self.get(pgno)
            if not isinstance(free, FreePage):
                raise CorruptionError(f"free list page {pgno} is not a free page")
            self.freelist_head = free.next_free
            self.freelist_count -= 1
        else:
            pgno = self.page_count
            self.page_count += 1
        self.put(pgno, obj)
        return pgno

    def free(self, pgno: int) -> None:
        """Return ``pgno`` to the free list."""
        self._require_txn()
        if pgno <= HEADER_PAGE or pgno >= self.page_count:
            raise StorageError(f"cannot free page {pgno}")
        self.put(pgno, FreePage(self.freelist_head))
        self.freelist_head = pgno
        self.freelist_count += 1
        self._header_dirty = True

    def bump_schema_cookie(self) -> None:
        self._require_txn()
        self.schema_cookie += 1
        self._header_dirty = True

    # ------------------------------------------------------------------
    # Transactions
    # ------------------------------------------------------------------
    @property
    def in_transaction(self) -> bool:
        return self._in_txn

    def begin(self) -> None:
        if self._in_txn:
            raise StorageError("transaction already active")
        self._in_txn = True
        self._txn_header = self._header_tuple()
        self._txn_header_dirty = self._header_dirty

    def has_changes(self) -> bool:
        return bool(self._dirty) or self._header_dirty

    def commit(self) -> None:
        """Make every dirty page durable and end the transaction."""
        if not self._in_txn:
            raise StorageError("no transaction to commit")
        self._stmt_journal = None
        if self.has_changes():
            self.change_counter += 1
            images = {pgno: make_page_image(obj.serialize()) for pgno, obj in self._dirty.items()}
            images[HEADER_PAGE] = make_page_image(self._header_content())
            if self._wal_commit is not None:
                self._wal_commit(images, self.page_count)
            else:
                for pgno in sorted(images):
                    self.write_main_image(pgno, images[pgno])
                self.sync_main()
            # Committed pages become ordinary clean cache entries.
            for pgno, obj in self._dirty.items():
                self._clean[pgno] = obj
            self._dirty.clear()
            self._evict()
            self._header_dirty = False
            self.is_new = False
        self._in_txn = False
        self._txn_header = None

    def rollback(self) -> None:
        """Discard every change made since :meth:`begin`."""
        if not self._in_txn:
            return
        self._dirty.clear()
        self._stmt_journal = None
        if self._txn_header is not None:
            self._restore_header(self._txn_header)
        self._header_dirty = self._txn_header_dirty
        self._in_txn = False
        self._txn_header = None

    def begin_statement(self) -> None:
        """Start a statement savepoint inside the current transaction."""
        self._require_txn()
        self._stmt_journal = {}
        self._stmt_header = self._header_tuple()
        self._stmt_header_dirty = self._header_dirty

    def release_statement(self) -> None:
        self._stmt_journal = None
        self._stmt_header = None

    def rollback_statement(self) -> None:
        """Undo the changes of the current statement only."""
        journal = self._stmt_journal
        if journal is None:
            return
        for pgno, prev in journal.items():
            if prev is None:
                self._dirty.pop(pgno, None)
            else:
                self._dirty[pgno] = prev
        if self._stmt_header is not None:
            self._restore_header(self._stmt_header)
        self._header_dirty = self._stmt_header_dirty
        self._stmt_journal = None
        self._stmt_header = None

    # ------------------------------------------------------------------
    def close(self) -> None:
        if self._in_txn:
            self.rollback()
        if not self._file.closed:
            self._file.close()
        self._clean.clear()
        self._dirty.clear()

    @property
    def closed(self) -> bool:
        return self._file.closed
