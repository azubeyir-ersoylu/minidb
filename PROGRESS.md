# MiniDB – Progress

## Completed phases

- [x] Phase 1 – Pager and file format (file header, LRU buffer pool, dirty-page tracking, free list, CRC32)
- [x] Phase 2 – Record serialization (varints, NULL/INTEGER/REAL/TEXT/BOOLEAN, overflow chains, order-preserving key encoding)
- [x] Phase 3 – B+Tree (insert/search/delete, byte-based splits, merge/redistribute, leaf chain, cursor, invariant checks, 50,000-operation stress test)
- [x] Phase 4 – Catalog (minidb_master and minidb_stat system tables; schemas survive close and reopen)
- [x] Phase 5 – SQL lexer and recursive-descent parser producing an AST (error messages with line/column)
- [x] Phase 6 – Constraints (PRIMARY KEY, NOT NULL, UNIQUE, DEFAULT, type checking, three-valued logic)
- [x] Phase 7 – Executor (Volcano: SeqScan, IndexScan, Filter, Project, NestedLoopJoin, HashJoin, external merge Sort, HashAggregate, Limit, Distinct)
- [x] Phase 8 – Secondary indexes (key + rowid, non-unique keys, kept in sync by INSERT/UPDATE/DELETE, `check_integrity()`)
- [x] Phase 9 – Cost-based planner (statistics, IndexScan vs. SeqScan, HashJoin vs. NestedLoop, predicate pushdown, EXPLAIN, ANALYZE)
- [x] Phase 10 – Transactions and durability (BEGIN/COMMIT/ROLLBACK, redo WAL, checkpoint, recovery, msvcrt lock, process-kill crash tests)
- [x] Phase 11 – CLI (REPL, multi-line statements, .tables/.schema/.indexes/.timer/.import/.export/.help/.quit, stdin redirection, -c option)
- [x] Phase 12 – Differential testing against sqlite3 (12 schemas × 200 = 2,400 queries + DML streams, automatic shrinker, regression tests, docs/SQLITE_DIFFERENCES.md)
- [x] Phase 13 – Benchmark (benchmarks/run_benchmarks.py, 100,000 rows, real measurements in BENCHMARK.md)
- [x] Phase 14 (bonus) – TCP server (127.0.0.1, JSON lines), client, `--serve`/`--connect`, multiple clients (global lock), per-client transactions
- [x] Documentation – README.md (with a mermaid architecture diagram), docs/ARCHITECTURE.md, docs/SQLITE_DIFFERENCES.md, MIT LICENSE

## Next step

All phases are complete. Current state: 311 fast + 7 slow tests, all passing (no skip/xfail).
Possible future work: join reordering, index use for OR/IN, VACUUM, concurrent readers.

## Decisions

1. **Page layout:** the last 4 bytes of each 4,096-byte page are a CRC32 checksum. Page 0 is the file
   header (magic, version, page size, page count, free-list head/length, schema cookie, change counter).
   Rationale: a trailing checksum keeps content offsets simple, and every read is verified.
2. **The buffer pool caches decoded objects:** the cache holds decoded page objects (a B+Tree node is
   a set of Python lists) instead of raw bytes; pages are serialized only at commit.
   Rationale: in pure Python, parsing a page on every access would be the dominant cost.
3. **No-steal, two pools:** clean pages live in an LRU `OrderedDict`, dirty pages in a separate dict.
   Dirty pages are never evicted; the capacity applies to clean pages only. Consequence: a
   transaction must fit in memory (known limitation).
4. **Statement-level rollback (statement savepoint):** the first time a statement writes a page, the
   page's previous dirty copy (or just "it was clean") is journaled. A failing statement inside an
   explicit transaction is undone without affecting earlier statements (SQLite behaviour).
5. **Free list:** freed pages form a singly linked list (each free page points to the next);
   allocation takes pages from the free list first.
6. **New file:** a file smaller than one page (empty, or torn during creation) is treated as a new
   database and initialized from scratch.
7. **Record format:** varint column count + a type tag and payload per column. INTEGER is a zig-zag
   varint, REAL an 8-byte double, TEXT a varint length + UTF-8. Payload-free tags exist for 0 and 1
   (used by BOOLEAN). BOOLEAN is not a separate stored type; it is the integer 0/1.
8. **Order-preserving (memcomparable) keys:** B+Tree keys are `bytes`, compared with byte comparison
   in C. NULL < numbers < TEXT. Numbers are encoded as `float(v)` + a 2-byte remainder, so INTEGER
   and REAL compare exactly even above 2**53. Every component is prefix-free, so a composite key is a
   plain concatenation, and inverting the bits reverses the order (used for ORDER BY DESC).
9. **Overflow:** values longer than 800 bytes move entirely to an overflow chain; the leaf keeps only
   a (total length, first page) reference. A leaf cell is therefore at most ~1,330 bytes and both
   halves of every split fit in a page.
10. **B+Tree capacity in bytes:** keys have variable length, so full/under-full decisions use bytes,
    not cell counts. An overflowing node splits at its byte midpoint; a non-root node less than a
    quarter full is merged with a sibling, or the entries are redistributed evenly if they do not fit.
    A changed separator can overflow the parent, so the delete path can also propagate a split upward.
11. **Fixed root page:** when the root splits, its content moves to a new page and the root number stays
    the same; an internal root with a single child absorbs that child. Root page numbers in the
    catalog therefore never change.
12. **Invariants:** key order and separator bounds, `len(keys)+1` children and at least one key per
    internal node, non-empty non-root leaves, equal leaf depth, accurate byte counters, a leaf chain
    matching the in-order leaves, correct overflow lengths, no page used twice. Minimum fill is *not*
    checked as an invariant: a shorter separator or a smaller replacement value can drop a node below
    the threshold without rebalancing; that affects space efficiency only, not correctness.
13. **The catalog stores a JSON definition:** a `minidb_master` row is (type, name, tbl_name, rootpage,
    sql, definition). `sql` is generated CREATE text for humans; the schema is rebuilt from the
    `definition` JSON on open. Rationale: the storage format stays independent of the SQL grammar and
    the catalog does not depend on the parser. Consequently DEFAULT accepts constant values only.
14. **Automatic indexes:** PRIMARY KEY and each UNIQUE group get a unique index named
    `minidb_autoindex_<table>_<n>` (one per distinct column list). PRIMARY KEY columns become NOT NULL.
    Automatic indexes cannot be dropped with DROP INDEX. Tables and indexes share one case-insensitive
    namespace; the `minidb_` prefix is reserved.
15. **Rowid:** a new row gets the largest rowid in the table + 1 (SQLite's behaviour without
    AUTOINCREMENT). The rowid of a deleted last row can be reused.
16. **Small reserved-word set:** only words that would cause ambiguity (SELECT, FROM, JOIN, NULL, ...)
    are reserved; KEY, TRANSACTION, CONSTRAINT and similar words are recognized by context, so column
    names like `name`, `key` and `value` work without quoting.
17. **Immutable, structurally comparable AST:** every node is a `frozen` dataclass and source positions
    are excluded from comparison, which lets the planner match a SELECT expression with a GROUP BY
    expression. The "column not in GROUP BY" error needs name resolution, so the planner (binder)
    raises it.
18. **Extra syntax:** CASE, CAST, EXISTS and (uncorrelated) scalar subqueries, `||` concatenation, `?`
    parameters and the `LIMIT a, b` form are supported. Subqueries in FROM are not.
19. **Expression compiler:** the AST is not interpreted per row; it is compiled once into a tree of
    Python closures (column access via `operator.itemgetter`, specialized closures for comparisons
    with constants).
20. **Volcano + generators:** every operator exposes `open/next/close`; internally Python generators
    are chained (pull-based, row-at-a-time, low overhead).
21. **Hidden rowid column:** table scans append the rowid to each row; `SELECT *` hides it but
    `SELECT rowid` works. UPDATE/DELETE collect their target rows first (Halloween problem).
22. **Strict type checking:** INTEGER columns accept integers (and integral REALs), REAL columns
    convert INTEGER to REAL, TEXT accepts text only, BOOLEAN accepts 0/1 only. SQLite's type-affinity
    conversions ('5' → 5) are not applied; an explicit type error is raised. Untyped (ANY) columns
    accept anything. Arithmetic on text is also a type error.
23. **INTEGER PRIMARY KEY auto-value:** when a single-column INTEGER PRIMARY KEY value is omitted,
    `max(pk)+1` is assigned (independent of the rowid, read from the PK's unique index).
24. **Sort keys:** ORDER BY keys are order-preserving byte strings with the bits of DESC components
    inverted, so both the in-memory sort and the external merge (heapq.merge) compare `bytes` only.
    The memory limit is a row count (`SORT_MEMORY_ROWS`); when exceeded, a sorted run is written to a
    file, more than 64 runs trigger a multi-pass merge, and files are closed and deleted in `finally`.
25. **NestedLoopJoin materializes the inner side once:** subqueries are uncorrelated, so the inner input
    does not depend on the outer row; it is materialized once instead of being rescanned per row.
26. **Statement errors inside an explicit transaction:** only that statement is undone and the
    transaction stays open (SQLite behaviour). In autocommit mode each statement runs in its own
    transaction.
27. **SUM overflow is an error, TOTAL never overflows;** REAL sums use Neumaier (Kahan) summation.
28. **Index key = column values + rowid:** in a non-unique index, equal values are distinguished by
    rowid and kept in rowid order. Uniqueness is checked with a prefix scan for another entry with the
    same prefix (excluding the rowid); keys containing NULL are treated as distinct.
29. **`check_integrity()`:** verifies every B+Tree invariant, that each index matches its table
    exactly, and that every page has exactly one owner (tree, overflow, free list, header). Tests
    and crash tests use it.
30. **The cost model counts row visits:** SeqScan = N, IndexScan = log2(N) + M·3 (random-access
    factor), HashJoin = L + 1.5·R, NestedLoop = L·R. Selectivity comes from ANALYZE statistics (row
    count, distinct values, NULL count, min/max); otherwise fixed guesses are used (10 rows for an
    equality, 25% for a range). As a result an indexed low-cardinality column uses IndexScan before
    ANALYZE and SeqScan after it (tested).
31. **IndexScan scope:** equality on a prefix of the index columns + a lower/upper bound on the next
    column (`<, <=, >, >=, BETWEEN`, including the reversed form `5 < x`). Bounds must be constant
    (literal, parameter, constant arithmetic). Consumed conditions are removed from the filter; range
    scans exclude NULLs through the key range. OR and IN lists do not use indexes.
32. **Join order is FROM order (left-deep);** joins are not reordered. The right input is the hash
    join's build side.
33. **WAL: full-page redo log.** A commit appends the dirty pages as full images + a commit record to
    the `.wal` file in a single `write` and calls `os.fsync`. Only checkpoints write to the main file.
    Reads consult the WAL index (page → offset) first. Each frame's CRC32 includes the WAL salt, so
    stale frames from before a reset are never considered valid.
34. **Checkpoint order:** the newest WAL versions are written to the main file → main file fsync →
    the WAL is reset through the same handle (new salted header + truncate + fsync). The WAL is never
    deleted or renamed. Automatic checkpoints run every 2,000 frames and on close.
35. **Recovery runs before the pager:** a crash during a checkpoint can leave torn pages in the main
    file; recovery re-applies the committed WAL frames before the main file is opened, then resets
    the WAL. The scan stops at the first invalid or incomplete frame (the torn tail is discarded).
36. **Lock:** the first byte of `<db>.lock` is locked with `msvcrt.locking(LK_NBLCK)` and held while the
    database is open. The lock relies on the OS lock, not on the file existing, and is released
    automatically when the process dies. On non-Windows systems (for portability only) `fcntl.flock`
    does the same job; that module is loaded lazily and only when msvcrt is unavailable.
37. **Crash-test verification:** the child process prints a number after each COMMIT; the parent calls
    `kill()` (TerminateProcess) at a random moment. Afterwards every reported transaction must be
    complete, numbers contiguous, no rows from the uncommitted large transaction present, and
    `check_integrity()` clean. Different auto-checkpoint thresholds also exercise crashes during a
    checkpoint.
38. **CLI output:** results are boxed tables; numbers right-aligned, text left-aligned; NULL printed
    as "NULL"; EXPLAIN printed as a raw indented tree. Errors go to stderr as `Error: ...` and
    processing continues; in script mode the exit code is 1 if any error occurred. The prompt is only
    shown on an interactive terminal. Error positions are relative to the statement.
39. **.import:** the first row holds column names. If the table does not exist it is created with types
    inferred from the data (INTEGER/REAL/TEXT); empty cells are NULL; all rows are inserted in one
    transaction. **.export** writes a header row and NULL as an empty cell.
40. **Dot commands run SQL** (queries on `minidb_master`), so the same shell works with both a local
    database and the TCP client.
41. **The differential test generates structured queries:** queries are small objects (`Query`), not
    text; on a mismatch the shrinker removes WHERE terms, HAVING/LIMIT/DISTINCT/ORDER BY and data rows
    (by halving) and prints a runnable SQL script. Comparison: an exact list when ORDER BY covers every
    output column, otherwise a multiset + the sequence of sort keys; REAL values with a 1e-9
    tolerance; an INTEGER/REAL type difference also counts as a mismatch.
42. **Differential test results:** besides the 2,400 queries in the suite, ~80,000 extra random queries
    were run during development. No engine bug was found; the only incompatibility was SQLite treating
    a constant integer expression in GROUP BY as a column ordinal (documented, excluded from the
    generator, regression test added). A generator bug that produced `--5` (a comment) was found at the
    same time.
43. **"No index" benchmark queries use `id + 0`:** the expression hides the column from the index matcher
    in both engines and forces a full scan, so indexed and unindexed queries run on the same table.
44. **Append split:** when an insert at the end of the right-most leaf overflows it, the left node stays
    full and only the new key moves right (the same applies to internal nodes). Bulk loads with
    ascending rowids produce ~100% instead of ~50% full pages (file size halved, tested).
45. **Server:** `ThreadingTCPServer`, one thread per client, 127.0.0.1 only. The buffer pool is not
    thread-safe, so all database calls are serialized by a single global lock (Condition). A
    transaction opened with BEGIN belongs to the client that opened it; other clients wait up to
    `busy_timeout` (default 5 s) and then get a "database is busy" error. A disconnected client's open
    transaction is rolled back. Error types travel in the JSON response and the client re-raises the
    same exception class.

## Known issues

No open bugs; no tests are marked skip/xfail. Limitations by design:

- A transaction must fit in memory (no-steal; dirty pages are not written before commit).
- Single writer process; no concurrent readers from other processes.
- The file never shrinks (free pages are reused, but there is no VACUUM).
- Joins run in FROM order; OR and IN conditions do not use indexes.
- Benchmark timings vary between runs on the same machine by up to ~1.7x.
