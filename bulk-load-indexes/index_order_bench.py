"""
The index that throttled your ingestion: same rows, same final schema, three load orders.

Companion code for:
  https://vexpose.blog/  (Field Note: The Index That Throttled Your Ingestion)

Every INSERT maintains every secondary index: a B-tree insert, and the occasional page
split, per row, per index. That is the right trade for a read-heavy table. It is the
wrong trade during a bulk load, where the writes are the whole job.

This times one bulk load of a chunk-metadata table three ways:

  1. no secondary indexes        the ceiling: what the bare table can absorb
  2. 5 indexes, built first      what most pipelines do by accident
  3. load first, index after     the fix: same five indexes, built once at the end

    python3 index_order_bench.py
    python3 index_order_bench.py --rows 2000000 --reps 5

In-memory SQLite, so this measures index CPU, not disk. SQLite stands in for any
B-tree store. The absolute rates belong to the machine you run it on; compare the
strategies against each other, and re-run on your own engine before quoting anything.

Standard library only. Python 3.9+.
"""

import argparse
import hashlib
import sqlite3
import statistics
import time

TABLE = """
CREATE TABLE chunk_meta (
    id           INTEGER PRIMARY KEY,
    doc_id       INTEGER NOT NULL,
    chunk_no     INTEGER NOT NULL,
    source       TEXT    NOT NULL,
    section      TEXT    NOT NULL,
    created_at   INTEGER NOT NULL,
    content_hash TEXT    NOT NULL
)"""

INDEXES = [
    "CREATE INDEX ix_source   ON chunk_meta (source)",
    "CREATE INDEX ix_section  ON chunk_meta (section)",
    "CREATE INDEX ix_created  ON chunk_meta (created_at)",
    "CREATE INDEX ix_doc      ON chunk_meta (doc_id, chunk_no)",
    "CREATE INDEX ix_hash     ON chunk_meta (content_hash)",
]

CHUNKS_PER_DOC = 40
SOURCES = ["confluence", "sharepoint", "jira", "gdrive", "wiki", "pdf-upload", "email", "slack"]


def make_rows(n):
    """Build the rows once, outside the timed region. Deterministic, so every strategy
    and every repetition loads exactly the same data.

    Shaped like a real nightly embedding load: documents arrive one after another, each
    split into consecutive chunks, stamped with the load's advancing clock. So doc_id,
    chunk_no and created_at arrive in order (cheap, append-like index inserts), source
    and section are low-cardinality, and content_hash is effectively random, which is
    the expensive case for a B-tree: inserts land all over it.
    """
    rows = []
    for i in range(n):
        doc_id = i // CHUNKS_PER_DOC
        rows.append((
            doc_id,
            i % CHUNKS_PER_DOC,
            SOURCES[doc_id % len(SOURCES)],
            "section-%d" % ((i % CHUNKS_PER_DOC) // 4),
            1_700_000_000 + i // 50,
            hashlib.md5(b"%d" % i).hexdigest(),
        ))
    return rows


def load(con, rows, batch):
    insert = ("INSERT INTO chunk_meta (doc_id, chunk_no, source, section, created_at, content_hash) "
              "VALUES (?, ?, ?, ?, ?, ?)")
    for start in range(0, len(rows), batch):
        con.executemany(insert, rows[start:start + batch])
        con.commit()                                        # one transaction per batch


def run_once(strategy, rows, batch):
    con = sqlite3.connect(":memory:")
    con.execute(TABLE)
    t0 = time.perf_counter()
    if strategy == "indexes_first":
        for ddl in INDEXES:                                 # five indexes maintained per row
            con.execute(ddl)
        load(con, rows, batch)                              # every INSERT also updates five B-trees
    elif strategy == "load_then_index":
        load(con, rows, batch)                              # load into a bare table
        for ddl in INDEXES:                                 # then build each index once, in bulk
            con.execute(ddl)
    else:
        load(con, rows, batch)
    con.commit()
    elapsed = time.perf_counter() - t0

    # Guard: every strategy must end with the same rows, and 2 and 3 with the same indexes.
    count = con.execute("SELECT COUNT(*) FROM chunk_meta").fetchone()[0]
    n_idx = con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='index'").fetchone()[0]
    con.close()
    assert count == len(rows)
    assert n_idx == (0 if strategy == "no_indexes" else len(INDEXES))
    return elapsed


STRATEGIES = [
    ("no_indexes",      "1. no secondary indexes"),
    ("indexes_first",   "2. 5 indexes, built first"),
    ("load_then_index", "3. load first, index after"),
]


def main():
    ap = argparse.ArgumentParser(description="Bulk-load index ordering benchmark (SQLite, in memory).")
    ap.add_argument("--rows", type=int, default=500_000)
    ap.add_argument("--batch", type=int, default=10_000)
    ap.add_argument("--reps", type=int, default=7)
    args = ap.parse_args()

    rows = make_rows(args.rows)
    print("rows: %s  batch: %s  reps: %d  SQLite %s :memory:" % (
        format(args.rows, ","), format(args.batch, ","), args.reps, sqlite3.sqlite_version))
    print()
    print("%-30s %9s %11s   %s" % ("strategy", "median s", "rows/sec", "range s"))

    medians = {}
    for key, label in STRATEGIES:
        # Interleaving would be fairer against thermal drift; repetitions plus the
        # printed range are the honest minimum. Raise --reps if the ranges overlap.
        times = [run_once(key, rows, args.batch) for _ in range(args.reps)]
        med = statistics.median(times)
        medians[key] = med
        print("%-30s %9.2f %11s   %.2f-%.2f" % (
            label, med, format(int(args.rows / med), ","), min(times), max(times)))

    print()
    print("indexes built first vs built after:   %.1fx slower" % (
        medians["indexes_first"] / medians["load_then_index"]))
    print("indexes built first vs a bare table:  %.1fx slower" % (
        medians["indexes_first"] / medians["no_indexes"]))
    print()
    print("These ratios are from this machine and this SQLite build. Re-run on your own")
    print("engine and data shape before quoting them.")


if __name__ == "__main__":
    main()
