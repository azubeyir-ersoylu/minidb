# MiniDB architecture

This document describes how MiniDB stores data, keeps it consistent across
crashes, and turns SQL into a running plan. Constants named here live in
`minidb/constants.py`.

## 1. Layers

```
SQL text
  -> minidb.sql        lexer -> tokens -> recursive-descent parser -> AST
  -> minidb.planner    binding, predicate pushdown, cost model -> operator tree
  -> minidb.execution  Volcano operators, compiled expressions, DML
  -> minidb.catalog    schema + statistics (stored in system tables)
  -> minidb.storage    B+Trees over pages; pager + LRU buffer pool
  -> minidb.txn        write-ahead log, checkpoint, recovery, process lock
```

Each layer only talks to the layer below it. The B+Tree knows nothing about
SQL, and the pager knows nothing about B+Trees beyond how to decode a page.

## 2. File format

### Pages

The database file is an array of 4,096-byte pages; page `n` starts at byte
`n * 4096`. The last 4 bytes of every page hold a CRC32 of the first 4,092
bytes, and every read verifies it. A mismatch raises
`CorruptionError("page N: checksum mismatch")`.

The first byte of each page gives its type:

| Type | Content |
|---|---|
| header (page 0) | `magic "MiniDB format\0\0\1"`, format version, page size, page count, free-list head and length, schema cookie, change counter |
| `0x01` leaf | B+Tree leaf: cell count, next-leaf pointer, packed `(key, value)` cells |
| `0x02` internal | B+Tree internal node: cell count, right-most child, packed `(child, key)` cells |
| `0x03` overflow | next overflow page, payload length, payload (part of a large value) |
| `0x04` free | next free page (the free list is a singly linked list) |

Page 1 is the root of `minidb_master` (the schema) and page 2 is the root of
`minidb_stat` (planner statistics).

### Records

A table row is serialized as a varint column count, followed by one type tag
and payload per column: NULL (no payload), INTEGER (zig-zag varint), REAL
(8-byte IEEE double), TEXT (varint length + UTF-8), plus payload-free tags
for the integers 0 and 1. BOOLEAN values are stored as 0/1.

### Keys

B+Tree keys are byte strings built with an order-preserving encoding, so
`encode(a) < encode(b)` exactly when `a < b` in SQL order:

- `NULL` is `0x05`.
- A number is `0x10` + 8 bytes (an IEEE double with the sign bit flipped,
  or all bits inverted for negatives) + a 2-byte remainder. The remainder is
  `value - int(float(value))`, so 64-bit integers above 2^53 still compare
  exactly and `3` and `3.0` are equal.
- TEXT is `0x20` + UTF-8 with `00` escaped as `00 FF` + the terminator `00 00`.

Every component is prefix-free. Composite keys are therefore plain
concatenations, and inverting every bit of a component reverses its order,
which `ORDER BY ... DESC` sort keys use. Table keys are 8-byte rowids. Index
keys are `encode(column values) + encode(rowid)`, so duplicate values are
allowed and sorted by rowid. An index key may be at most 512 bytes.

## 3. Buffer pool

The pager caches *decoded* page objects: a B+Tree node is parsed once into
Python lists and only serialized again when it has to be written. There are
two pools:

- **clean pages** in an `OrderedDict` used as an LRU cache with a capacity
  of `DEFAULT_CACHE_PAGES` (1,024 pages = 4 MiB);
- **dirty pages** in a separate dict. They are never evicted (*no-steal*),
  which keeps uncommitted data out of the files. The cost is that a
  transaction must fit in memory.

Every write goes through `get_for_write(pgno)`. The first time a statement
touches a page, the pager records the page's previous state: a copy if it was
already dirty, or just "was clean" otherwise. This statement journal lets a
failing statement inside `BEGIN ... COMMIT` be undone without losing the
earlier statements of the transaction.

## 4. B+Tree

- All entries live in the leaves. Internal nodes hold separator keys: every
  key in child `i` is `< key[i]`, and every key in child `i+1` is `>= key[i]`.
- Leaves are linked left to right, so a range scan seeks once and then
  follows `next_leaf` pointers. `Cursor` provides `first()`, `seek()` and
  `next()`.
- **Capacity is measured in bytes**, because keys vary in length. A node larger
  than 4,092 bytes splits at its byte midpoint. One exception: when a key is
  appended at the end of the right-most leaf (ascending rowids), the left node
  is kept full and only the new key moves right. This "append split" gives
  ~100% full pages for bulk loads instead of ~50%.
- **Deletes**: a non-root node smaller than 1/4 of a page is merged with a
  sibling if the two fit in one page; otherwise their entries are redistributed
  evenly and the parent's separator is updated. A new separator can be longer
  than the old one, so a delete can also cause a split higher up.
- **The root page number never changes.** On a root split, the root's content
  moves to a new page. An internal root left with one child absorbs that
  child. The catalog can therefore store root page numbers once.
- Values over 800 bytes move to an overflow chain, so a leaf cell is at most
  about 1,330 bytes and both halves of a split always fit in a page.
- `check_invariants()` verifies key order and separator bounds,
  `len(children) == len(keys) + 1`, non-empty non-root nodes, equal leaf
  depth, accurate size counters, the leaf chain, overflow chain lengths, and
  that no page is used twice.

## 5. Catalog

`minidb_master` has one row per table or index:
`(type, name, tbl_name, rootpage, sql, definition)`. The `sql` column holds a
generated `CREATE` statement for humans. The schema is rebuilt from the JSON
`definition`, so the storage format does not depend on the SQL grammar.
`PRIMARY KEY` and `UNIQUE` constraints create automatic unique indexes
(`minidb_autoindex_<table>_<n>`). `ANALYZE` writes the row count and, per
column, the distinct count, NULL count, min and max into `minidb_stat`. After
every rollback the in-memory catalog is reloaded from these tables.

## 6. Write-ahead log, checkpoint and recovery

```
COMMIT
  1. serialize every dirty page (and the header page) to a full page image
  2. append page frames + a commit frame to app.db.wal in one write()
  3. os.fsync(wal)                      <- the transaction is durable here
  4. update the WAL index (page -> offset of its newest frame)
ROLLBACK
  drop the dirty pages (nothing was written anywhere)
READ page p
  dirty pool -> clean LRU pool -> WAL index -> main file
CHECKPOINT (every 2,000 frames and on close)
  1. copy the newest image of every page in the WAL index into app.db
  2. os.fsync(app.db)
  3. reset the WAL through the same file handle: write a header with a new
     random salt, truncate to the header size, fsync
```

Each frame carries a CRC32 over `salt + frame header + page image`. The salt
changes on every reset, so frames left over from an earlier generation can
never be mistaken for valid ones. The WAL file is never deleted or renamed;
on Windows an open file cannot be deleted, so truncating in place matters.

**Recovery** runs when the database is opened, *before* the pager reads the
main file. A crash in the middle of a checkpoint can leave torn pages in the
main file, and replaying the WAL repairs them. The recovery steps:

1. Scan the frames from the start, collecting page frames per transaction.
2. When a valid commit frame arrives, the transaction's pages become
   *committed*.
3. The first incomplete frame or bad checksum ends the scan, which discards
   a torn tail.
4. Write the committed pages into the main file, fsync it, and reset the WAL.

Because pages are only written to the main file by a checkpoint, and a
checkpoint only copies committed frames, uncommitted data can never reach
the main file.

**Locking.** `app.db.lock` is opened when the database opens, and its first
byte is locked with `msvcrt.locking(..., LK_NBLCK, 1)` (or `fcntl.flock` on
non-Windows systems). The lock depends on the OS lock, not on whether the
file exists. A second process gets `DatabaseLockedError`, and when the owner
dies the operating system releases the lock.

## 7. Execution

Operators implement `open()/next()/close()`. Internally each one is a
Python generator that pulls from its children (the Volcano iterator model).
Rows are tuples, and scans append the hidden `rowid` column.

| Operator | Notes |
|---|---|
| SeqScan | walks the table B+Tree in rowid order |
| IndexScan | equality on a prefix of the index columns plus an optional range on the next column; NULLs are excluded by the key range; rows are fetched by rowid |
| Filter / Project | compiled closures; a projection of plain columns uses one `itemgetter` |
| NestedLoopJoin | any condition, INNER/LEFT/CROSS; the inner input is materialized once (no correlation) |
| HashJoin | equality keys, builds on the right input, NULL keys never match, residual conditions checked on the joined row, INNER/LEFT |
| Sort | external merge sort: runs of `SORT_MEMORY_ROWS` rows are written to temp files, then merged k-way (multi-pass above 64 runs); files are always closed and deleted, even if the consumer stops early |
| HashAggregate | per-group accumulators with SQLite semantics (`COUNT` 0 on empty input, `AVG` always REAL, `SUM` overflow is an error, `TOTAL` never overflows) |
| Limit / Distinct | streaming |

**Expressions** are compiled once into closures, so the AST is not
interpreted per row. Comparisons return 1, 0 or NULL and implement
three-valued logic. Integer arithmetic checks for 64-bit overflow, and
division by zero gives NULL.

**DML** goes through `TableAccess`. It checks types and `NOT NULL`, probes
the unique indexes, and then writes the table B+Tree and every index. UPDATE
and DELETE first collect their target rows, then modify them (this avoids
the Halloween problem).

## 8. Planner

1. **Bind** the `FROM` clause into sources. Each source has a scope (its
   columns plus the hidden rowid).
2. **Split** `WHERE` and `INNER JOIN ... ON` into conjuncts and record which
   sources each one references.
3. **Push down predicates**: a conjunct that references a single source runs
   right at that source's scan. The exception is the null-supplying side of a
   `LEFT JOIN`, which only gets its own `ON` conjuncts. A `WHERE` condition on
   that side stays above the join, so the NULL-extended rows are filtered
   correctly.
4. **Access path.** For each index, the planner matches `col = const` on an
   index prefix, then `<, <=, >, >=, BETWEEN` (also written as `5 < col`) on
   the next column. Costs:
   - SeqScan: `N`
   - IndexScan: `log2(N) + M * 3`, where `M` is the estimated number of
     matches and 3 is the random-access penalty of fetching rows by rowid

   Selectivity comes from `ANALYZE` statistics: `1/ndistinct` for equality,
   min/max interpolation for numeric ranges. Without statistics the planner
   guesses 10 rows for an equality and 25% for a range. An index is used only
   when it is cheaper, so after `ANALYZE` a two-valued column falls back to a
   full scan.
5. **Joins** are built left-deep in `FROM` order. Equality conjuncts between
   the two sides become hash keys. A HashJoin costs `L + 1.5 * R` and a
   NestedLoopJoin costs `L * R`, and the cheaper one is chosen. Tiny inputs
   therefore use nested loops.
6. Then come HashAggregate, HAVING, projection, DISTINCT, Sort and Limit.
   A `GROUP BY` term may be an ordinal or an alias. Every selected column must
   be grouped or aggregated. `ORDER BY` may use aliases, ordinals or any
   expression; the latter are computed as hidden columns and removed after
   sorting.

`EXPLAIN` prints the operator tree with indentation and estimated row counts:

```
Limit limit=5  (est. rows=5)
  Sort [n DESC]  (est. rows=17)
    Project [title, n]  (est. rows=17)
      HashAggregate [d.title, COUNT(*)]  (est. rows=17)
        HashJoin INNER ON (e.dept = d.id)  (est. rows=167)
          IndexScan emp AS e USING emp_salary (salary >= 100 AND salary <= 200)  (est. rows=33)
          SeqScan dept AS d  (est. rows=50)
```

## 9. Testing strategy

- **Layer tests** cover every module: checksums, free list, LRU, the B+Tree,
  the parser with error positions, constraints, three-valued logic, joins,
  aggregates, the external sort, index maintenance and plan shapes.
- **Invariant checks**: `BTree.check_invariants()` and
  `Database.check_integrity()`. The latter verifies every tree, checks that
  each index matches its table, and confirms that every page has exactly one
  owner.
- **Stress**: 50,000 random B+Tree operations against a dict and a sorted list.
- **Crash**: a writer process is killed at random points (including during
  checkpoints), and the test then verifies atomicity and durability.
- **Differential**: random queries and DML run against `sqlite3`, with
  automatic shrinking of failures (`tests/sqlgen.py`).
