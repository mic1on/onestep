---
title: 快速开始 | 指南
outline: deep
---

# 快速开始

onestep 是一个轻量级 Python 异步任务运行时。它围绕 `OneStepApp`、`Source`、`Sink` 和任务处理函数组织代码，适合队列消费、定时同步、Webhook 接入和多阶段数据处理。

当前包版本为 `1.16.0`。文档站使用仓库锁定的 VitePress `1.6.4`。

## 安装

::: code-group

```bash [pip]
pip install onestep
```

```bash [uv]
uv add onestep
```

```bash [poetry]
poetry add onestep
```

:::

按使用场景安装 YAML 支持或连接器插件：

::: code-group

```bash [YAML]
pip install 'onestep[yaml]'
```

```bash [MySQL]
pip install 'onestep-sql[mysql]'
```

```bash [PostgreSQL]
pip install 'onestep-sql[postgres]'
```

```bash [RabbitMQ]
pip install onestep-mq
```

```bash [Redis]
pip install onestep-redis
```

```bash [AWS SQS]
pip install onestep-sqs
```

```bash [Cloudflare Queues]
pip install onestep-cf-queues
```

```bash [Kafka]
pip install onestep-kafka
```

```bash [Control Plane]
pip install 'onestep[control-plane]'
```

```bash [Feishu Bitable]
pip install onestep-feishu-bitable
```

```bash [全部]
pip install 'onestep[all]'
```

:::

`onestep[all]` 安装常用队列、数据库、Kafka、Cloudflare Queues、MongoDB、Elasticsearch/OpenSearch、ClickHouse、YAML 和 control-plane 依赖；Feishu Bitable 仍单独安装。

## 项目脚手架

不想手写 `worker.yaml` 时，可以用场景模板快速生成一个可直接运行的项目：

```bash
onestep init my-worker --template redis   # interval | webhook | redis | sql-cdc
cd my-worker
pip install -e .   # 脚手架依赖已固定模板所需的 extras
onestep run worker.yaml
```

`onestep init --help` 列出全部模板；每个模板生成一个最小的 `worker.yaml` 和 handler 包，并打印它需要的 `pip install` 命令。默认模板是 `interval`。

## 第一个任务

创建 `tasks.py`：

```python
from onestep import IntervalSource, OneStepApp

app = OneStepApp("demo")


@app.task(source=IntervalSource.every(seconds=10, immediate=True))
async def hello(ctx, _):
    scheduled_at = ctx.current.meta["scheduled_at"]
    print(f"hello from onestep: {scheduled_at}")


if __name__ == "__main__":
    app.run()
```

运行：

::: code-group

```bash [CLI]
onestep run tasks:app
```

```bash [Python]
python tasks.py
```

:::

生产环境建议使用 CLI，因为它可以在启动前检查目标：

```bash
onestep check tasks:app
onestep check --json tasks:app
onestep run tasks:app
```

`onestep tasks:app` 是 `onestep run tasks:app` 的简写。

从 1.7.2 开始，`onestep run` 默认把 INFO 级别的应用日志和任务生命周期事件写到 stdout。应用只需要使用标准库 logger，名称不要求以 `onestep` 开头：

```python
import logging

logger = logging.getLogger("billing.kpi_sync")
```

级别控制、任务事件开关和嵌入式运行边界见 [日志与任务事件](/guide/logging)。

## 处理队列消息

`MemoryQueue` 同时实现了 `Source` 和 `Sink`，适合本地开发和测试。

```python
import asyncio

from onestep import MemoryQueue, OneStepApp

app = OneStepApp("memory-pipeline")
source = MemoryQueue("incoming")
sink = MemoryQueue("processed")


@app.task(source=source, emit=sink, concurrency=2)
async def double(ctx, item):
    return {"value": item["value"] * 2}


async def main():
    await source.publish({"value": 21})
    await app.serve()


asyncio.run(main())
```

真实部署时通常把输入或输出的 `MemoryQueue` 换成外部系统连接器插件，例如 RabbitMQ、Redis Streams、AWS SQS、Cloudflare Queues、MySQL、PostgreSQL、Kafka、MongoDB、Feishu Bitable，或把结果发送到 HTTP Sink。

## 使用外部连接器

```python
from onestep import OneStepApp
from onestep_sql.mysql import MySQLConnector
from onestep_rabbitmq import RabbitMQConnector

app = OneStepApp("orders")
rmq = RabbitMQConnector("amqp://guest:guest@localhost/")
db = MySQLConnector("mysql+pymysql://user:pass@localhost/app")

jobs = rmq.queue("orders")
rows = db.table_sink(table="processed_orders", mode="upsert", keys=("id",))


@app.task(source=jobs, emit=rows, concurrency=8)
async def process_order(ctx, order):
    return {
        "id": order["id"],
        "status": "processed",
    }
```

## YAML 配置

安装 `onestep[yaml]` 后，可以把运行时资源和任务拓扑写进 `worker.yaml`：

```yaml
app:
  name: billing-sync

resources:
  tick:
    type: interval
    minutes: 5
    immediate: true

tasks:
  - name: sync_billing
    source: tick
    handler:
      ref: your_package.handlers:sync_billing
```

检查并运行：

```bash
onestep check --strict worker.yaml
onestep run worker.yaml
```

`resources` 是推荐写法。旧的 `connectors`、`sources` 和 `sinks` 仍可读取，但新文档统一使用 `resources`。

需要交给 worker agent 或控制面上传时，可以把 YAML worker 工程打包成 zip：

```bash
onestep build worker.yaml --strict --out dist/worker.zip
```

YAML 也支持把消息直接转发到 Sink。下面的任务没有 `handler`，运行时会把 `incoming` 的 payload 原样发送到 HTTP 端点：

```yaml
resources:
  incoming:
    type: memory
  notify:
    type: http_sink
    url: "https://example.com/hooks/billing"

tasks:
  - name: forward_billing_event
    source: incoming
    emit: notify
```

## 崩溃恢复示例

[SQLite 崩溃恢复示例](https://github.com/mic1on/onestep/blob/main/example/sqlite_crash_recovery/README.md)
演示"目标行已提交、源端游标未保存"时的重放窗口。脚本只存在于仓库源码中（不在 pip 包里），
因此要在包含 `example/sqlite_crash_recovery/` 的 main 分支仓库源码根目录执行，并先安装 `sqlite` extra：

```bash
uv run --python 3.11 --extra sqlite python example/sqlite_crash_recovery/demo.py
```

第一个子进程在第 42 笔订单提交后、源端保存游标前硬退出，此时目标表 42 行、游标停在 41。
重启后的第二个进程按 `order_id` 幂等 upsert 重放第 42 笔，最终校验 100 个唯一订单、游标 100，
以及 100 次投递加 1 次重放共 101 次写入尝试。

它只模拟进程崩溃与 at-least-once 重放，不是物理断电，也不是通用 exactly-once；换成非幂等的
Sink 会重复写入第 42 笔。该示例使用 incremental source 加 table sink，与
[SQL 表队列的重试计数](/core-reliability#sql-table-queue-attempt-counters)无关。

## 下一步

- [入门教程](/guide/tutorial) 通过几个完整例子串起核心概念。
- [连接器概览](/broker/) 帮你选择 Memory、Cron、Webhook、HTTP Sink、RabbitMQ、Redis、SQS、Cloudflare Queues、MySQL、PostgreSQL、Kafka、MongoDB 或 Feishu Bitable。
- [YAML 任务定义](/yaml-task-definition) 说明完整配置字段和严格校验。
- [生产部署](/guide/deploy) 介绍 CLI、systemd 和持久化状态。
- [Worker Runtime Image](/guide/worker-runtime-image) 介绍容器化运行 YAML worker。
- [核心可靠性](/core-reliability) 说明 at-least-once、ack、retry 和插件兼容契约。
