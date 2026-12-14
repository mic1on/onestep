# SQLite crash-window recovery

This example runs a real OneStep runtime with a SQLite incremental source and
an idempotent SQLite table sink. It hard-exits one child process after order
42's target transaction commits but before the source cursor is saved, then
starts a second process against the same two database files.

Run it from the repository root:

```bash
uv run --python 3.11 --extra sqlite python example/sqlite_crash_recovery/demo.py
```

If `onestep` and `onestep-sql[sqlite]` are already installed, the shortest form
is `python example/sqlite_crash_recovery/demo.py`. The demo script lives in this
repository checkout; `pip install` alone does not provide it.

Expected output (the measured write-attempt count is printed, not hardcoded):

```text
[1/4] seeded 100 orders in .../source.db
[2/4] first child exited 97 after committing order 42; target_rows=42 cursor=[41] attempts=42
[3/4] second child exited 0; first replayed order=42 attempts_for_42=2
[4/4] verified target_rows=100 unique_ids=100 cursor=[100] write_attempts=101
{"status": "ok", ...}
```

The demo exits non-zero if the crash is not observed, the cursor is not `[41]`,
the target is not exactly orders 1-42 after the crash, order 42 is not replayed
first, the final cursor is not `[100]`, any event is missing or duplicated, or
any business field differs from the seeded source.

## Why replay is safe

OneStep sends the handler result to the sink before it acks the source
delivery. The incremental source persists its cursor only after that ack. The
crash therefore leaves a committed target row with the old cursor, so the
second process starts at order 42. The table sink uses `mode: upsert` keyed by
`order_id`; replaying order 42 rewrites the same row with the same values
instead of inserting a duplicate. One delivery is duplicated by design:
100 deliveries plus one replay produce 101 sink attempts.

This demonstrates at-least-once delivery with an idempotent sink. It does not
promise exactly-once delivery to arbitrary downstream systems. A non-idempotent
sink would duplicate order 42 on replay. It uses an incremental source and a
table sink, not the SQL table queue, so its retry counters are unrelated.

## Scope and limits

- Two temporary SQLite files are created per run and removed afterwards.
- The source uses the fixed state key `example:sqlite-crash-recovery:orders`,
  task concurrency 1, and one-row batches; each sink send is its own
  transaction.
- The first child uses a demo-only sink wrapper that calls `os._exit(97)` after
  the real `TableSink.send()` returns. This simulates a process crash at an
  exact application boundary, not a physical power loss, filesystem failure, or
  ambiguous commit.
- The source rows are seeded once and never modified; the cursor, target rows,
  and write-attempt audit are the only state that changes.
- SQLite single-writer behavior is sufficient for this deterministic demo; it
  is not a concurrency benchmark.
