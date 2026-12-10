"""Every tunable constant of MiniDB lives in this module.

Keeping them in one place makes the on-disk format easy to audit and lets
tests shrink limits (for example the sort memory budget) without hunting
through the code base.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# File format
# ---------------------------------------------------------------------------

#: Size of every page in the database file, in bytes.
PAGE_SIZE: int = 4096

#: Bytes at the end of each page reserved for its CRC32 checksum.
CHECKSUM_SIZE: int = 4

#: Bytes of a page that are available to page content.
USABLE_PAGE_SIZE: int = PAGE_SIZE - CHECKSUM_SIZE

#: Magic bytes at the start of the database file (16 bytes).
FILE_MAGIC: bytes = b"MiniDB format\x00\x00\x01"

#: Version of the on-disk format written by this code.
FORMAT_VERSION: int = 1

#: Page number of the file header page.
HEADER_PAGE: int = 0

#: Root page of the schema table (``minidb_master``).
MASTER_ROOT_PAGE: int = 1

#: Root page of the statistics table (``minidb_stat``).
STAT_ROOT_PAGE: int = 2

# Page type tags (first byte of a page).
PAGE_TYPE_HEADER: int = 0x00
PAGE_TYPE_LEAF: int = 0x01
PAGE_TYPE_INTERNAL: int = 0x02
PAGE_TYPE_OVERFLOW: int = 0x03
PAGE_TYPE_FREE: int = 0x04

# ---------------------------------------------------------------------------
# Buffer pool
# ---------------------------------------------------------------------------

#: Default number of pages kept in the LRU buffer pool (4 MiB).
DEFAULT_CACHE_PAGES: int = 1024

# ---------------------------------------------------------------------------
# B+Tree
# ---------------------------------------------------------------------------

#: Maximum length of an encoded B+Tree key (index keys included).
MAX_KEY_SIZE: int = 512

#: Values longer than this are moved to a chain of overflow pages.
MAX_INLINE_VALUE: int = 800

#: Fixed bytes at the start of a B+Tree node page.
NODE_HEADER_SIZE: int = 7

#: A non-root node whose content is smaller than this is rebalanced.
NODE_UNDERFLOW_BYTES: int = USABLE_PAGE_SIZE // 4

#: Fixed bytes at the start of an overflow page (type, next page, length).
OVERFLOW_HEADER_SIZE: int = 7

#: Payload bytes carried by one overflow page.
OVERFLOW_PAYLOAD_SIZE: int = USABLE_PAGE_SIZE - OVERFLOW_HEADER_SIZE

# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------

INT64_MIN: int = -(2**63)
INT64_MAX: int = 2**63 - 1

# ---------------------------------------------------------------------------
# Write-ahead log
# ---------------------------------------------------------------------------

#: Magic bytes at the start of the WAL file (8 bytes).
WAL_MAGIC: bytes = b"MDBWAL\x00\x01"

#: Size of the WAL file header: magic, version, page size, salt, checksum.
WAL_HEADER_SIZE: int = 24

#: Size of a WAL frame header: kind, txn id, page number, extra, checksum.
WAL_FRAME_HEADER_SIZE: int = 24

WAL_FRAME_PAGE: int = 1
WAL_FRAME_COMMIT: int = 2

#: After a commit, checkpoint once the WAL holds more frames than this.
WAL_AUTOCHECKPOINT_FRAMES: int = 2000

# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

#: Rows a Sort operator may hold in memory before spilling a run to disk.
SORT_MEMORY_ROWS: int = 50_000

#: Rows the planner assumes for a table that has never been analyzed.
DEFAULT_TABLE_ROWS: int = 1000

#: Rows the planner assumes an equality lookup returns without statistics.
DEFAULT_EQ_ROWS: int = 10

#: Selectivity assumed for one range bound without statistics.
DEFAULT_RANGE_SELECTIVITY: float = 0.25

#: Relative cost of fetching one row through an index (random access).
INDEX_ROW_COST: float = 3.0

#: Relative cost of hashing one row into a hash table.
HASH_BUILD_COST: float = 1.5

# ---------------------------------------------------------------------------
# System tables
# ---------------------------------------------------------------------------

MASTER_TABLE: str = "minidb_master"
STAT_TABLE: str = "minidb_stat"
AUTOINDEX_PREFIX: str = "minidb_autoindex_"
