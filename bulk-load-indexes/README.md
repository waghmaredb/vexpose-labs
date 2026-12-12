# Bulk load vs secondary indexes: ordering is the fix

Companion code for **[Field Note: The Index That Throttled Your Ingestion](https://vexpose.blog/)** on vExpose.blog.

Every `INSERT` maintains every secondary index, per row, per index. That is the right trade for a read-heavy table and the wrong one during a bulk load. Load into a bare table, then build each index once at the end.

| File | What it shows |
|------|---------------|
| [`index_order_bench.py`](./index_order_bench.py) | One bulk load of a chunk-metadata table, timed three ways: no secondary indexes, five indexes built first, and load-then-index. Median of repeated runs, with the range. |

## Run it

Standard library only. Python 3.9+. About 30 seconds at the defaults.

```bash
python3 index_order_bench.py
python3 index_order_bench.py --rows 2000000 --reps 5
```

Example output:

```
rows: 500,000  batch: 10,000  reps: 7  SQLite 3.53.1 :memory:

strategy                        median s    rows/sec   range s
1. no secondary indexes             0.28   1,807,397   0.26-0.30
2. 5 indexes, built first           2.48     201,947   2.31-2.53
3. load first, index after          0.87     577,640   0.74-0.91

indexes built first vs built after:   2.9x slower
indexes built first vs a bare table:  8.9x slower
```

> **This run came from a 2-vCPU cloud sandbox.** The absolute rates belong to that machine, and the ratios moved between runs and with the shape of the data. Treat the direction as the finding (indexes built first is the slowest way to end up with the same table) and re-run on your own engine before quoting a multiple.

## What is being measured

- **Same rows, same final schema.** Strategies 2 and 3 end with the identical five indexes; the script asserts it.
- **In-memory SQLite,** so this is index CPU, not disk. On disk the gap usually widens, because per-row index maintenance also means random page writes.
- **Data shaped like a nightly embedding load:** documents arrive in order, each as consecutive chunks. `doc_id`, `chunk_no` and `created_at` insert in order, which is cheap; `content_hash` is effectively random, which is the expensive case for a B-tree.
- **One transaction per batch** in every strategy.

## Carrying it to a real database

SQLite stands in for any B-tree store, but the numbers do not transfer. The pattern does:

- **Postgres:** `COPY` into an unindexed table, then `CREATE INDEX`. For a table that must stay online, load a new partition and attach it once its indexes are built.
- **Any engine:** dropping an index on a live table removes it for readers too. Defer indexes on a staging table or partition, not on the table serving queries.
- **Unique and primary-key indexes** enforce correctness. Do not drop those to load faster.
