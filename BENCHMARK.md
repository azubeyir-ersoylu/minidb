# Benchmark: MiniDB vs. SQLite

Measured on 2026-12-10 with `python benchmarks/run_benchmarks.py --rows 100000`.
Every number below is a real measurement from that run, not an estimate.

## Machine

| | |
|---|---|
| OS | Windows-11-10.0.26300-SP0 |
| CPU | AMD64 Family 25 Model 117 Stepping 2, AuthenticAMD |
| Logical CPUs | 16 |
| Python | CPython 3.14.4 |
| SQLite (sqlite3 module) | 3.50.4 |
| RAM | 31.3 GiB |

## Workload

* `orders`: 100,000 rows (`id INTEGER PRIMARY KEY, customer_id, amount REAL, status TEXT, note TEXT`),
  inserted with `executemany` inside a single transaction.
* `customers`: 1,000 rows.
* "No index" queries use `id + 0` in the predicate, which hides the column from the index
  matcher in both engines and forces a full table scan.
* SQLite runs with the `sqlite3` module defaults (rollback journal, `synchronous=FULL`);
  MiniDB uses its write-ahead log and fsyncs on commit.

## Results

| Benchmark | Ops | MiniDB total | MiniDB per op | SQLite total | SQLite per op | MiniDB / SQLite |
|---|---:|---:|---:|---:|---:|---:|
| Insert rows (1 transaction) | 100,000 | 3.63 s | 36.3 µs | 119.86 ms | 1.2 µs | 30x |
| Point query, no index (full scan) | 5 | 2.62 s | 524.36 ms | 31.07 ms | 6.21 ms | 84x |
| Point query, primary key index | 1,000 | 232.72 ms | 232.7 µs | 54.43 ms | 54.4 µs | 4x |
| Range query ~0.1%, no index | 5 | 2.59 s | 518.91 ms | 33.16 ms | 6.63 ms | 78x |
| Range query ~0.1%, index | 1,000 | 932.99 ms | 933.0 µs | 93.60 ms | 93.6 µs | 10x |
| Join + filter (hash join), rows | 3 | 1.46 s | 485.46 ms | 39.40 ms | 13.13 ms | 37x |
| Join + GROUP BY over all rows | 3 | 2.06 s | 687.70 ms | 180.96 ms | 60.32 ms | 11x |

Database file size after the run: MiniDB 7.4 MiB, SQLite 4.2 MiB.

## Interpretation

* MiniDB is a pure-Python engine; SQLite is optimized C. In this run MiniDB was between
  4x (for "Point query, primary key index") and 84x (for "Point query, no index (full scan)")
  slower than SQLite. Timings vary between runs on the same machine (up to about 1.7x in our runs).
* The gap is smallest for indexed lookups. There both sides spend much of their time on
  fixed per-statement work (the Python call into the `sqlite3` module on one side,
  planning and compiling the query on the other) rather than on the lookup itself.
* The gap is largest for full scans, where SQLite's tight C loop over records
  competes with MiniDB decoding every record and calling Python closures for each row.
* Bulk insert: MiniDB sustains about 27,532 rows/s against SQLite's
  834,314 rows/s. Each MiniDB insert runs the full statement pipeline in Python:
  parse-cache lookup, compile the VALUES expressions, type checks, a unique-key probe of the
  primary-key index, and two B+Tree inserts.
* Indexes matter just as they do in SQLite: an indexed point or range lookup touches a few
  pages instead of scanning all 100,000 rows. Within MiniDB the indexed point query is
  2,253x and the indexed range query 556x faster than the full scan.
* The MiniDB file is larger mainly because its `INTEGER PRIMARY KEY` is a separate unique
  index (key + rowid per row), while in SQLite that column *is* the rowid. MiniDB's record and
  key encodings are also simpler (fixed 11-byte numeric keys, no prefix compression).
