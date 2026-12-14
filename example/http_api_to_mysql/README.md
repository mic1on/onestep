# 定时 HTTP API -> MySQL 标杆案例

这个目录用一个独立的小案例演示：OneStep 定时触发、`http_fetcher` 拉取分页
API、处理函数转换字段、`table_sink` 批量幂等 upsert，以及只在目标提交成功后
才保存的持久进度。

## 立即跑一轮（SQLite）

从仓库根目录执行：

```bash
uv sync --frozen --extra dev
uv run --frozen python -m example.http_api_to_mysql.demo
```

演示会：

1. 在 `127.0.0.1` 的随机端口启动一个只接受本机访问的模拟订单 API。
2. 用真实 `IntervalSource` 立即触发一次任务，按 3 条一页拉取 7 条固定快照。
3. 每页转换后批量 upsert 到临时 SQLite，写成功后才保存下一页令牌。
4. 一轮结束后自动停止，逐键逐字段核对目标，并打印进度和重试数。

临时数据库随进程结束删除。要观察 429 后的有界重试：

```bash
ONESTEP_DEMO_API_429_PAGE=2 uv run --frozen python -m example.http_api_to_mysql.demo
```

第二次尝试成功时的实际输出如下（第一次 429 的失败栈会先打印一次，这是框架在
记录失败尝试；随后按 `ExponentialBackoff` 延迟重试）：

```text
page=1 fetched=3 confirmed=3/7 next=p2
page=2 fetched=3 confirmed=6/7 next=p3
page=3 fetched=1 confirmed=7/7 next=END
progress: done confirmed=7 pages=3 retries=1 pending=0
target: rows=7 expected=7 missing=0 extra=0 field_mismatches=0
```

认证参数从环境变量读取，默认值只用于本地模拟 API，不是真实凭据：

```bash
ONESTEP_DEMO_API_TOKEN=replace-me uv run --frozen python -m example.http_api_to_mysql.demo
```

## 临时隔离 MySQL 8

脚本会创建本案例独有的临时容器，只把端口发布到 `127.0.0.1`，结束后删除容器，
不会连接现有业务数据库：

```bash
bash example/http_api_to_mysql/run_mysql_demo.sh
```

也可以指向一个你自己准备的临时 MySQL：

```bash
ONESTEP_DEMO_MYSQL_DSN="mysql+asyncmy://user:$MYSQL_PASSWORD@127.0.0.1:3306/onestep_demo" \
  uv run --frozen python -m example.http_api_to_mysql.demo
```

## 测试

```bash
uv run --frozen pytest tests/test_http_api_to_mysql_example.py -q
```

测试覆盖：正常分页、一次 429 后重试成功、第 3 页失败后下一轮从同一进度恢复、
进度丢失后重放全部分页不新增重复行，以及令牌循环、令牌缺失和提前结束时不
无限请求或误报完成。

## 框架与样例各自负责什么

| 事项 | OneStep 框架 | 本样例代码 |
| --- | --- | --- |
| 定时触发 | `IntervalSource` 调度、重试、停机 | 选择立即触发一轮、周期和 payload |
| HTTP 调用 | `HttpFetcher` 发请求、解析 JSON、分类 4xx/5xx | 传认证头、读取 `items`/`total`/`next_page_token` |
| 重试策略 | `ExponentialBackoff` 有界次数和延迟 | 选择次数和延迟，不自己写循环重试 |
| 批量写入 | `table_sink` 批量 upsert | 选择目标表、唯一键和更新列 |
| 字段转换 | 无 | 嵌套字段展平、金额转分、时间转 UTC、状态规范化 |
| 进度 | `ctx.state` 持久化存储 | 何时算一页成功、令牌循环/缺失检查 |
| 对账 | 无 | 逐键、逐字段查询目标并输出差异 |

关键顺序是：**先 `sink.send(...)` 确认本页写入，再保存进度**。这个案例不使用
`emit=` 自动发送，因为自动 emit 发生在处理函数返回之后；如果处理函数先记进度
再由框架 emit，emit 失败或进程退出就会把未写入的数据记成已成功。

## 接入真实系统仍需自己写的逻辑

按优先级排列：

1. 用快照 ID、水位线或版本号锁定一次同步的数据边界，并校验分页排序稳定；
   本案例只假设固定的 7 条快照。
2. 决定进度和目标写入是否必须原子。若两者在同一个库，可把进度写进同一事务；
   跨库时只能依赖唯一键幂等重放，并补一个定时对账任务。
3. 处理 `Retry-After`、限流配额和 4xx/5xx 差异。当前任务级重试会把异常统一
   看成 `FailureKind.ERROR`，不能只对 429/5xx 重试而对 400 立即失败。
4. 多实例并发。`ctx.state` 没有 compare-and-set 或租约，本案例用
   `concurrency=1`；生产多实例需要表队列认领、tracked execution 或外部锁。
5. 凭据轮换、API 版本升级、令牌过期和分页契约变更的告警。
6. 更细的可观测性：已确认量、重试次数、未决量目前由样例打印和入库；框架
   默认只在失败尝试时打印完整 traceback，重试过程会比较吵。

## 前提与边界

- 案例假设 API 在同步期间提供稳定快照：`total` 不变、分页顺序稳定、令牌
  只在本次快照内有效。真实 API 需要用水位线、快照 ID 或版本号保证这一点。
- 进度键记录的是已提交页的下一页令牌。进程可能在“页写入成功、进度尚未保存”
  之间退出；下一轮会重放该页，靠唯一键 upsert 收敛，因此是至少一次语义，
  不是跨系统 exactly-once。
- 令牌重复、令牌缺失、`total` 变化和单轮页数超限都会报错，不会把未完成
  的数据当成完成。
- 样例没有实现限流响应头解析、退避抖动、独立死信表、并发分页或凭据轮换；
  这些是接入真实系统时需要补的业务逻辑。
