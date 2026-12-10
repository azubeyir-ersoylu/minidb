# MiniDB

MiniDB is a small relational database engine written from scratch in pure
Python (standard library only). Like SQLite, it keeps a whole database in a
single file, and it implements the main layers of a real engine: a pager
with a buffer pool, B+Trees, a SQL parser, a cost-based planner, a
Volcano-style executor, and a write-ahead log for crash-safe transactions.

It is a learning and portfolio project. Results are checked against SQLite
with differential testing on thousands of random queries.

## Features

- **Single-file storage**: 4 KiB pages with a CRC32 checksum on every page, a
  file header with magic number and version, and free-list page reuse.
- **Buffer pool**: an LRU cache of decoded pages with dirty-page tracking and a
  no-steal policy.
- **B+Trees** for tables (keyed by a hidden 64-bit rowid) and secondary indexes
  (key + rowid). They split, merge and redistribute by byte size, link their
  leaves for range scans, and store large values in overflow pages.
- **Order-preserving key encoding**: `NULL < numbers < TEXT`, and INTEGER/REAL
  compare exactly, so every key comparison is a plain `bytes` comparison.
- **SQL**: `CREATE/DROP TABLE`, `CREATE [UNIQUE]/DROP INDEX`, multi-row `INSERT`,
  `INSERT ... SELECT`, `UPDATE`, `DELETE`, and `SELECT` with `WHERE`, `INNER/LEFT/CROSS JOIN`,
  `GROUP BY`, `HAVING`, `ORDER BY`, `LIMIT/OFFSET`, `DISTINCT`, aggregates,
  `IN` (list or subquery), `BETWEEN`, `LIKE`, `CASE`, `CAST`, `EXISTS` and scalar
  subqueries. Syntax errors report the line and column.
- **Constraints**: `PRIMARY KEY`, `NOT NULL`, `UNIQUE`, `DEFAULT`, strict type checks
  and SQL three-valued logic.
- **Executor**: iterator-model operators (SeqScan, IndexScan, Filter, Project,
  NestedLoopJoin, HashJoin, an external merge Sort that spills to temporary
  files, HashAggregate, Limit, Distinct). Expressions are compiled into Python
  closures.
- **Cost-based planner**: predicate pushdown, choice between index and full scan,
  choice between hash join and nested loop, `ANALYZE` statistics, and `EXPLAIN`.
- **Transactions**: `BEGIN/COMMIT/ROLLBACK`, autocommit, and statement-level
  rollback. Commits go to a redo WAL with full page images and are fsynced. The
  log is checkpointed into the main file and replayed on open after a crash.
- **Single-writer lock** based on an OS byte-range lock, released automatically
  when the process dies.
- **CLI** with aligned table output, `.tables`, `.schema`, `.indexes`, `.timer`,
  `.import`/`.export` (CSV) and script mode (`python -m minidb app.db < script.sql`).
- **TCP server** (bonus): JSON-lines protocol on `127.0.0.1`, many clients, and
  per-client transactions.

## Architecture

```mermaid
flowchart TD
    CLI["CLI / REPL<br/>minidb.cli"] --> DB
    SRV["TCP server, JSON lines<br/>minidb.server"] --> DB
    DB["Database API<br/>minidb.database"] --> SQL["Lexer + parser to AST<br/>minidb.sql"]
    DB --> PLAN["Planner + cost model<br/>minidb.planner"]
    PLAN --> CAT["Catalog + statistics<br/>minidb.catalog"]
    PLAN --> EXEC["Volcano operators<br/>minidb.execution"]
    EXEC --> BT["B+Tree: tables and indexes<br/>minidb.storage.btree"]
    CAT --> BT
    BT --> PAGER["Pager + LRU buffer pool<br/>minidb.storage.pager"]
    PAGER --> WAL["Write-ahead log<br/>minidb.txn.wal"]
    PAGER --> F[("app.db")]
    WAL --> WF[("app.db.wal")]
    DB --> LOCK["Process lock<br/>minidb.txn.lock"]
    LOCK --> LF[("app.db.lock")]
```

The design is described in detail in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

| Package | Contents |
|---|---|
| `minidb/storage` | page formats, pager and buffer pool, record and key encoding, overflow chains, B+Tree |
| `minidb/catalog` | schema objects, the `minidb_master` / `minidb_stat` system tables |
| `minidb/sql` | lexer, AST, recursive-descent parser, expression printer |
| `minidb/planner` | binding, predicate pushdown, cost model, access path and join selection |
| `minidb/execution` | value semantics, expression compiler, operators, aggregates, DML with index maintenance |
| `minidb/txn` | write-ahead log and file lock |
| `minidb/cli` | REPL, dot commands, table formatting |
| `minidb/server` | TCP server and client |

## Installation

Requires Python 3.11 or newer. There are no runtime dependencies.

```bash
git clone https://github.com/azubeyir-ersoylu/minidb.git
cd minidb
python -m minidb library.db          # start the shell
```

Optional: `python -m pip install -e .` installs a `minidb` command, and
`python -m pip install pytest` installs the test runner.

## Example session

```text
$ python -m minidb library.db < demo.sql
+-------------------+-------+--------------------+
| name              | books | avg_price          |
+-------------------+-------+--------------------+
| Orhan Pamuk       |     2 |               15.0 |
| Stanislaw Lem     |     2 |             12.125 |
| Ursula K. Le Guin |     2 | 11.245000000000001 |
+-------------------+-------+--------------------+
(3 rows)
Project [title]  (est. rows=125)
  IndexScan books USING books_year (year >= 1960 AND year <= 1970)  (est. rows=125)
+----------------------+------+
| title                | year |
+----------------------+------+
| Solaris              | 1961 |
| The Cyberiad         | 1965 |
| A Wizard of Earthsea | 1968 |
+----------------------+------+
(3 rows)
Error: type mismatch: column books.year is INTEGER, got TEXT 'n/a'
```

with `demo.sql`:

```sql
CREATE TABLE authors (id INTEGER PRIMARY KEY, name TEXT NOT NULL, country TEXT);
CREATE TABLE books (id INTEGER PRIMARY KEY, author_id INTEGER, title TEXT NOT NULL,
                    year INTEGER, price REAL);
CREATE INDEX books_year ON books (year);
INSERT INTO authors (name, country) VALUES
  ('Ursula K. Le Guin', 'US'), ('Stanislaw Lem', 'PL'), ('Orhan Pamuk', 'TR');
INSERT INTO books (author_id, title, year, price) VALUES
  (1, 'The Dispossessed', 1974, 12.5), (1, 'A Wizard of Earthsea', 1968, 9.99),
  (2, 'Solaris', 1961, 11.0), (2, 'The Cyberiad', 1965, 13.25),
  (3, 'My Name Is Red', 1998, 15.0), (3, 'Snow', 2002, NULL);
SELECT a.name, COUNT(*) AS books, AVG(b.price) AS avg_price
FROM authors a JOIN books b ON b.author_id = a.id
GROUP BY a.name ORDER BY books DESC, a.name;
EXPLAIN SELECT title FROM books WHERE year BETWEEN 1960 AND 1970;
SELECT title, year FROM books WHERE year BETWEEN 1960 AND 1970 ORDER BY year;
INSERT INTO books (author_id, title, year) VALUES (1, 'The Dispossessed', 'n/a');
```

### Python API

```python
import minidb

with minidb.connect("app.db") as db:
    db.execute("CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
    db.execute("INSERT INTO users (name) VALUES (?), (?)", ["ada", "linus"])
    db.execute("BEGIN")
    db.executemany("INSERT INTO users (name) VALUES (?)", [("grace",), ("alan",)])
    db.execute("COMMIT")
    result = db.execute("SELECT id, name FROM users WHERE name LIKE ? ORDER BY id", ["a%"])
    print(result.columns, result.rows)   # ['id', 'name'] [(1, 'ada'), (4, 'alan')]
```

### Server mode

```bash
python -m minidb app.db --serve --port 5433      # listens on 127.0.0.1 only
python -m minidb --connect 127.0.0.1:5433        # the same shell, over TCP
```

## Supported SQL

| Category | Syntax |
|---|---|
| DDL | `CREATE TABLE [IF NOT EXISTS] t (col TYPE [PRIMARY KEY] [NOT NULL] [UNIQUE] [DEFAULT v], ..., [PRIMARY KEY (..)], [UNIQUE (..)])`, `DROP TABLE [IF EXISTS]`, `CREATE [UNIQUE] INDEX [IF NOT EXISTS] i ON t (cols)`, `DROP INDEX [IF EXISTS]` |
| Types | `INTEGER` (64-bit), `REAL`, `TEXT`, `BOOLEAN` (stored as 0/1); aliases such as `INT`, `VARCHAR(n)`, `DOUBLE`, `BOOL`; untyped columns accept anything |
| DML | `INSERT INTO t [(cols)] VALUES (..), (..)`, `INSERT INTO t SELECT ...`, `UPDATE t SET .. [WHERE]`, `DELETE FROM t [WHERE]` |
| Queries | `SELECT [DISTINCT] exprs / * / t.* FROM t [AS a] [INNER / LEFT [OUTER] / CROSS] JOIN .. ON .. WHERE .. GROUP BY .. HAVING .. ORDER BY .. [ASC/DESC] LIMIT n [OFFSET m]`; `SELECT` without `FROM` |
| Expressions | `+ - * / %`, `\|\|`, comparisons, `AND OR NOT`, `IS [NOT] NULL`, `IS [NOT]`, `[NOT] BETWEEN`, `[NOT] IN (list / subquery)`, `[NOT] LIKE`, `EXISTS`, scalar subqueries, `CASE`, `CAST`, `?` parameters |
| Functions | `COUNT(*)`, `COUNT/SUM/AVG/MIN/MAX/TOTAL([DISTINCT] x)`, `ABS, LENGTH, UPPER, LOWER, SUBSTR, TRIM/LTRIM/RTRIM, REPLACE, INSTR, ROUND, COALESCE, IFNULL, NULLIF, TYPEOF, MIN/MAX(a, b, ..)` |
| Transactions | `BEGIN [TRANSACTION]`, `COMMIT` / `END`, `ROLLBACK` |
| Other | `EXPLAIN <statement>`, `ANALYZE [table]`, `-- comments` and `/* comments */` |

The semantics follow SQLite, except where
[docs/SQLITE_DIFFERENCES.md](docs/SQLITE_DIFFERENCES.md) lists a difference
(mainly strict typing instead of type affinity).

## Tests

```bash
python -m pytest -q            # fast suite: 311 tests, about 25 s
python -m pytest -q -m slow    # slow suite: 7 tests (stress, crash, differential)
```

- **Unit and integration tests** cover every layer, from page checksums to the CLI.
- **B+Tree stress test**: 50,000 seeded random operations checked against a dict and
  a sorted list, with the tree invariants verified every 1,000 operations.
- **Crash tests**: a child process writes transactions and is killed at random
  moments (also during checkpoints). The database must then contain every
  reported commit, complete, and nothing that was not committed.
- **Differential tests against `sqlite3`**: 2,400 random queries (joins,
  aggregates, subqueries, NULL-heavy data) and random DML streams run on both
  engines and must give the same results. Failures are shrunk automatically
  into a minimal SQL script. During development about 80,000 more random
  queries were run this way.

## Benchmark

See [BENCHMARK.md](BENCHMARK.md) for the machine and the full table. Summary
for 100,000 rows: bulk insert runs at about 27,000 rows/s (SQLite: about
830,000 rows/s). Indexed point lookups are about 4x slower than SQLite, and
full scans about 50-80x slower. This is the cost of interpreting every row in
Python, and the benchmark reports it as measured.

## Known limitations

- One writer process at a time; there are no concurrent readers in other processes.
- A transaction must fit in memory, because dirty pages are never written before
  commit (no-steal).
- No correlated subqueries, subqueries in `FROM`, `UNION`, CTEs, window
  functions, views, triggers, `ALTER TABLE`, foreign keys or BLOBs.
- Joins run in `FROM` order (no join reordering). `OR` and `IN` predicates do
  not use indexes. Statistics are only refreshed by `ANALYZE`.
- The file never shrinks: free pages are reused but there is no `VACUUM`.
- Pure Python: see the benchmark.

## License

MIT, see [LICENSE](LICENSE).
