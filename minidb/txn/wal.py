"""Page-level redo write-ahead log (``<db>.wal``).

Protocol
--------
* **Commit**: every page dirtied by the transaction is appended to the WAL
  as a full page image (a *page frame*), followed by a *commit frame*; the
  WAL is then ``fsync``-ed.  Only after that does ``COMMIT`` return.  The
  main database file is not touched (no-steal: uncommitted pages never
  reach the main file; rollback just drops the dirty pages in memory).
* **Reads**: a page that has a committed frame in the WAL is read from the
  WAL (latest frame wins) through an in-memory index ``page -> offset``.
* **Checkpoint**: the latest committed image of every page is copied into
  the main file, the main file is ``fsync``-ed, and only then is the WAL
  reset *through the same file handle* (new header with a new salt, then
  ``truncate``).  The WAL file is never deleted or renamed, which matters
  on Windows where an open file cannot be removed.
* **Recovery** (on open): frames are scanned from the start; frames of a
  transaction are applied only once its commit frame is reached.  The
  first frame that is incomplete or fails its checksum ends the scan, so a
  torn tail (crash in the middle of a commit) is discarded.

File layout::

    header (24 bytes):  8s magic | u32 version | u32 page size | u64 salt
    frame  (24 bytes):  u8 kind | 3x pad | u64 txn id | u32 page no |
                        u32 extra (commit: page count) | u32 checksum
                        [+ PAGE_SIZE bytes page image for page frames]

The frame checksum is CRC32 over ``salt + frame header (without the
checksum) + page image``.  Including the salt means frames left over from
before a reset can never be mistaken for valid ones.
"""

from __future__ import annotations

import os
import random
import struct
import zlib
from typing import Optional

from minidb.constants import (
    PAGE_SIZE,
    WAL_AUTOCHECKPOINT_FRAMES,
    WAL_FRAME_COMMIT,
    WAL_FRAME_HEADER_SIZE,
    WAL_FRAME_PAGE,
    WAL_HEADER_SIZE,
    WAL_MAGIC,
)
from minidb.errors import StorageError

_HEADER = struct.Struct(">8sIIQ")
_FRAME = struct.Struct(">B3xQIII")
_FRAME_NO_SUM = struct.Struct(">B3xQII")
WAL_VERSION = 1


class WriteAheadLog:
    """The redo log of one database file."""

    def __init__(self, db_path: str, autocheckpoint: int = WAL_AUTOCHECKPOINT_FRAMES) -> None:
        self.path = db_path + ".wal"
        self.db_path = db_path
        self.autocheckpoint = autocheckpoint
        self._file = open(self.path, "r+b" if os.path.exists(self.path) else "w+b")
        self.index: dict[int, int] = {}
        self.end = WAL_HEADER_SIZE
        self.frames = 0
        self.salt = 0
        self.next_txn = 1
        self.recovered_transactions = 0
        self.checkpoints = 0
        self._pager = None  # set by attach()

    # ------------------------------------------------------------------
    # Header / reset
    # ------------------------------------------------------------------
    def _write_header(self) -> None:
        self.salt = random.getrandbits(64)
        self._file.seek(0)
        self._file.write(_HEADER.pack(WAL_MAGIC, WAL_VERSION, PAGE_SIZE, self.salt))

    def reset(self) -> None:
        """Empty the log in place (same handle, no delete/rename)."""
        self._write_header()
        self._file.truncate(WAL_HEADER_SIZE)
        self._file.flush()
        os.fsync(self._file.fileno())
        self.index.clear()
        self.end = WAL_HEADER_SIZE
        self.frames = 0

    def size(self) -> int:
        self._file.seek(0, os.SEEK_END)
        return self._file.tell()

    def _checksum(self, header_no_sum: bytes, payload: bytes = b"") -> int:
        crc = zlib.crc32(self.salt.to_bytes(8, "big"))
        crc = zlib.crc32(header_no_sum, crc)
        return zlib.crc32(payload, crc) if payload else crc

    # ------------------------------------------------------------------
    # Recovery
    # ------------------------------------------------------------------
    def recover(self) -> int:
        """Apply committed transactions to the main file; return how many.

        Must run before the pager opens the main file, because a crash in
        the middle of a checkpoint can leave torn pages there (they are
        repaired by re-applying the WAL).
        """
        size = self.size()
        if size < WAL_HEADER_SIZE:
            self.reset()
            return 0
        self._file.seek(0)
        magic, version, page_size, salt = _HEADER.unpack(self._file.read(WAL_HEADER_SIZE))
        if magic != WAL_MAGIC or version != WAL_VERSION or page_size != PAGE_SIZE:
            # A torn header can only come from a reset, i.e. after the main
            # file was already synced: nothing in this log is needed.
            self.reset()
            return 0
        self.salt = salt
        committed: dict[int, int] = {}
        pending: dict[int, int] = {}
        pos = WAL_HEADER_SIZE
        txns = 0
        while pos + WAL_FRAME_HEADER_SIZE <= size:
            self._file.seek(pos)
            raw = self._file.read(WAL_FRAME_HEADER_SIZE)
            kind, txn, pgno, extra, checksum = _FRAME.unpack(raw)
            head = raw[: WAL_FRAME_HEADER_SIZE - 4]
            if kind == WAL_FRAME_PAGE:
                if pos + WAL_FRAME_HEADER_SIZE + PAGE_SIZE > size:
                    break
                image = self._file.read(PAGE_SIZE)
                if self._checksum(head, image) != checksum:
                    break
                pending[pgno] = pos + WAL_FRAME_HEADER_SIZE
                pos += WAL_FRAME_HEADER_SIZE + PAGE_SIZE
            elif kind == WAL_FRAME_COMMIT:
                if self._checksum(head) != checksum:
                    break
                committed.update(pending)
                pending = {}
                txns += 1
                pos += WAL_FRAME_HEADER_SIZE
            else:
                break
        if committed:
            main = open(self.db_path, "r+b" if os.path.exists(self.db_path) else "w+b")
            try:
                for pgno, offset in sorted(committed.items()):
                    self._file.seek(offset)
                    image = self._file.read(PAGE_SIZE)
                    main.seek(pgno * PAGE_SIZE)
                    main.write(image)
                main.flush()
                os.fsync(main.fileno())
            finally:
                main.close()
        self.reset()
        self.recovered_transactions = txns
        return txns

    # ------------------------------------------------------------------
    # Normal operation
    # ------------------------------------------------------------------
    def attach(self, pager) -> None:  # type: ignore[no-untyped-def]
        """Install the WAL as the pager's commit target and page source."""
        self._pager = pager
        pager.attach_wal(self.read_page, self.commit)

    def read_page(self, pgno: int) -> Optional[bytes]:
        offset = self.index.get(pgno)
        if offset is None:
            return None
        self._file.seek(offset)
        return self._file.read(PAGE_SIZE)

    def commit(self, images: dict[int, bytes], page_count: int) -> None:
        """Durably append one transaction (page frames + commit frame)."""
        txn = self.next_txn
        self.next_txn += 1
        parts: list[bytes] = []
        offsets: dict[int, int] = {}
        pos = self.end
        for pgno in sorted(images):
            image = images[pgno]
            if len(image) != PAGE_SIZE:
                raise StorageError("WAL frames must hold full pages")
            head = _FRAME_NO_SUM.pack(WAL_FRAME_PAGE, txn, pgno, 0)
            parts.append(head + self._checksum(head, image).to_bytes(4, "big"))
            parts.append(image)
            offsets[pgno] = pos + WAL_FRAME_HEADER_SIZE
            pos += WAL_FRAME_HEADER_SIZE + PAGE_SIZE
        head = _FRAME_NO_SUM.pack(WAL_FRAME_COMMIT, txn, 0, page_count)
        parts.append(head + self._checksum(head).to_bytes(4, "big"))
        pos += WAL_FRAME_HEADER_SIZE
        self._file.seek(self.end)
        self._file.write(b"".join(parts))
        self._file.flush()
        os.fsync(self._file.fileno())
        # Only now is the transaction durable; publish its pages.
        self.index.update(offsets)
        self.end = pos
        self.frames += len(images) + 1
        if self.autocheckpoint and self.frames >= self.autocheckpoint:
            self.checkpoint()

    def checkpoint(self) -> int:
        """Copy committed pages into the main file and reset the log."""
        pager = self._pager
        if pager is None:
            raise StorageError("WAL is not attached to a pager")
        if not self.index:
            return 0
        count = 0
        for pgno, offset in sorted(self.index.items()):
            self._file.seek(offset)
            pager.write_main_image(pgno, self._file.read(PAGE_SIZE))
            count += 1
        pager.sync_main()
        self.reset()
        self.checkpoints += 1
        return count

    def close(self) -> None:
        if not self._file.closed:
            self._file.close()

    @property
    def closed(self) -> bool:
        return self._file.closed
