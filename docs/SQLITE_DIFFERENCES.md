# MiniDB vs. SQLite: behavioural differences

MiniDB follows SQLite's semantics wherever it is practical, and the
differential test suite (`tests/test_differential.py`) checks this by running
thousands of random queries against Python's built-in `sqlite3` module.
The random generator (`tests/sqlgen.py`) deliberately stays inside the subset
described here. This document lists what MiniDB copies from SQLite and
where it intentionally differs.

## Behaviour copied from SQLite (checked by the differential test)

| Area | Behaviour |
|------|-----------|
| Value ordering | `NULL` < numbers < `TEXT`; INTEGER and REAL compare numerically; TEXT uses binary (code point) order |
| `ORDER BY` | `NULL`s first in ascending order, last in descending order |
| `LIKE` | `%` and `_` wildcards; case-insensitive for ASCII letters only (`'É' LIKE 'é'` is false) |
| Integer arithmetic | `/` truncates toward zero, `%` takes the sign of the dividend, `x / 0` and `x % 0` are `NULL` |
| `%` on REAL | operands are truncated to integers first, result is REAL (`5.5 % 2 = 1.0`) |
| Three-valued logic | `AND`/`OR`/`NOT`, `IN` (including `NULL` in the list or subquery), `BETWEEN`, `IS [NOT]` |
| Aggregates | `COUNT` of an empty set is 0; `SUM`/`AVG`/`MIN`/`MAX` of an empty set are `NULL`; all skip `NULL`s; `AVG` is always REAL; `SUM` of integers is an integer; `TOTAL` is always REAL |
| `GROUP BY` | `NULL`s form one group; `1` and `1.0` fall in the same group |
| `DISTINCT` | `NULL`s are equal to each other; `1` and `1.0` are duplicates |
| `UNIQUE` | any number of rows may hold `NULL` |
| `UPPER`/`LOWER` | ASCII letters only |
| Scalar `MIN`/`MAX` | `NULL` if any argument is `NULL` |
| `REAL` columns | integer values are stored as REAL (`3` becomes `3.0`) |
| Errors in a transaction | only the failing statement is undone; the transaction stays open |

## Intentional differences

1. **Strict typing instead of type affinity.** A value must match its
   column's type: INTEGER columns take integers (and integral REALs), REAL
   columns take numbers, TEXT columns take text, BOOLEAN takes 0/1. SQLite
   would silently convert `'5'` to `5`; MiniDB raises a type mismatch error.
   Columns declared without a type (`ANY`) accept anything.
   *Generator rule:* every inserted value matches its column type.
2. **No implicit conversion in expressions.** Arithmetic on TEXT is an error
   in MiniDB (`'a' + 1`); SQLite converts the text to a number.
   Comparisons between TEXT and numbers never convert either side (numbers
   always sort before text); SQLite applies column affinity first, which can
   change the result. *Generator rule:* comparisons, `BETWEEN`, `IN`, `CASE`
   and `COALESCE` only combine values of the same declared type.
3. **Integer overflow is an error.** `9223372036854775807 + 1` fails with
   "integer overflow"; SQLite switches to REAL. An integer literal outside the
   64-bit range is a syntax error (SQLite reads it as REAL).
   *Generator rule:* small integers and shallow expressions, so overflow
   cannot happen.
4. **BOOLEAN is a real column type.** It stores the integers 0 and 1 and
   rejects anything else. SQLite has no BOOLEAN type (NUMERIC affinity).
   *Generator rule:* no BOOLEAN columns.
5. **Bare columns in aggregate queries are rejected.** `SELECT a, COUNT(*)
   FROM t` (or a column that is neither grouped nor aggregated) is an
   error; SQLite returns a value from an arbitrary row.
   *Generator rule:* aggregate queries only select GROUP BY expressions and
   aggregates.
6. **Constant expressions in `GROUP BY`.** Only a plain integer literal is a
   column ordinal (`GROUP BY 2`). SQLite also treats a constant integer
   *expression* such as `-(-5)` as an ordinal (and reports "term out of
   range"); MiniDB groups by its value. This was found by the differential
   test. *Generator rule:* grouping expressions always reference a column.
7. **`SELECT DISTINCT ... ORDER BY x` requires `x` in the select list.**
   SQLite accepts it.
8. **Row order without `ORDER BY` is unspecified** in both engines, but it
   differs in practice (MiniDB returns hash-aggregate and hash-join order).
   *Comparison rule:* results are compared as multisets unless `ORDER BY`
   fixes the order; with a partial `ORDER BY` the sequence of sort keys
   must match. `LIMIT`/`OFFSET` are only generated when `ORDER BY` covers
   every output column.
9. **REAL results are compared with a tolerance of 1e-9.** Both engines sum
   floats with compensated (Kahan-Babuska-Neumaier) summation, but rows reach
   the aggregate in a different order.
10. **REAL to TEXT conversion** (`||` with a REAL operand, `CAST(x AS TEXT)`)
    uses Python's float formatting for very large or very small numbers
    (`1e+20` vs. SQLite's `1.0e+20`). *Generator rule:* `||` only on TEXT.
11. **`INTEGER PRIMARY KEY` is not an alias of the rowid.** Every table has its
    own hidden rowid; the primary key gets a unique index. A missing
    `INTEGER PRIMARY KEY` value is still filled in automatically
    (`max(pk) + 1`), as in SQLite. Primary key columns are always `NOT NULL`
    (SQLite allows `NULL` in non-integer primary keys for historical reasons).
12. **`DEFAULT` values are constants** evaluated at `CREATE TABLE` time;
    expressions such as `CURRENT_TIMESTAMP` are not supported.
13. **Index keys are limited to 512 bytes** (column values + rowid); a longer
    key is an explicit error. SQLite has no such limit.
14. **Names starting with `minidb_` are reserved** for system tables
    (`minidb_master`, `minidb_stat`) and automatic indexes.

## Not supported (rejected with an error)

Correlated subqueries, subqueries in `FROM`, `UNION`/`INTERSECT`/`EXCEPT`,
common table expressions, window functions, views, triggers, `ALTER TABLE`,
foreign keys, collations, `BLOB` values, `LIKE ... ESCAPE`, `GLOB`, `NATURAL`
and `USING` joins, `RIGHT`/`FULL` joins, `INSERT OR REPLACE`/upsert,
`RETURNING`, savepoints and concurrent writers (one process at a time).
