# Examples

All examples assume you run them from the repo root with:

```bash
PYTHONPATH=src python3 example/<file>.py
```

Files:

- `cli_app.py`: minimal module shape for `onestep run package.module:app`
- `cli_app.yaml`: YAML app definition that reuses `example.cli_app:sync_users`
- `yaml_project/`: standalone project-style demo with `worker.yaml`, `tasks.py`, `transforms.py`, and `hooks.py`
- `memory_pipeline.py`: in-memory source and sink with a simple transform
- `interval_source.py`: fixed-interval scheduling
- `cron_source.py`: wall-clock scheduling with cron expressions
- `webhook_source.py`: standalone webhook ingestion endpoint
- `runtime_showcase.py`: webhook -> queue -> worker -> dead-letter showcase
- `mysql_table_queue.py`: table-backed queue using `status` transitions
- `mysql_incremental.py`: incremental sync using a durable cursor store
- `mysql_binlog.py`: MySQL binlog CDC source -> table sink usage
- `mysql_binlog.yaml`: YAML version of the MySQL binlog CDC example
- `sqlite_crash_recovery/`: SQLite incremental source -> upsert sink with an
  exact crash-between-commit-and-cursor window and a replay run; run from the
  repo root with
  `uv run --python 3.11 --extra sqlite python example/sqlite_crash_recovery/demo.py`
  (needs the `sqlite` extra; the script lives in this checkout, not the pip
  package). See [`sqlite_crash_recovery/README.md`](sqlite_crash_recovery/README.md).
- `control_plane_mysql_demo.py`: interval -> handler -> MySQL table sink demo with optional
  control-plane reporting; run it from the repo root with
  `uv run onestep run example.control_plane_mysql_demo:app` so it uses this workspace's
  onestep 1.5.0 package and MySQL plugin
- `feishu_bitable_sync/`: live Feishu Bitable incremental source -> upsert sink debugging project
- `rabbitmq_queue.py`: RabbitMQ source/sink usage
- `sqs_queue.py`: SQS source/sink usage
- `control_plane_reporter_demo.py`: long-running reporter demo for local control plane smoke testing;
  cycles `ok -> retry_once -> fail -> slow` so you can observe success, retry, timeout, and
  dead-letter behavior from the control plane
- `prometheus/`: Docker Compose monitoring stack (onestep + Prometheus + Grafana with a
  provisioned dashboard) exercising `onestep run --metrics-addr`; run it with
  `cd example/prometheus && docker compose up -d`, then open Grafana on
  http://localhost:3300

Control plane reporting is documented in the top-level `README.md`. For a quick local demo, install
`onestep[control-plane]`, start `onestep-control-plane`, and then run
`control_plane_reporter_demo.py`.

When the control plane is unavailable, the demo agent now reconnects automatically with backoff.
Its low-priority `metrics` and `events` buffers are capped so a long outage does not grow memory
without bound.
