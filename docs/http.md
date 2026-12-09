# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |
| GET | /v1/readback | 逐课回读：generation（默认当前代次）、chunk_size（分块合并校验） |
| GET | /v1/rework | 返工排序：generation、min_exposures（默认 5）、limit |
| POST | /v1/replay | 回放一批曝光与回执记录，需 Idempotency-Key；批次键重试不重复计 |

`/v1/readback` 返回 `generation`、每门课的 `course_id/title/exposures/completions/failures/completion_rate`、`totals`、与原始表对账的 `reconciliation`（含 `counts_checksum`）以及 `batch_reports`（整批上报与逐课回执的差异）。`/v1/rework` 额外返回 `queue`（证据充分、按收缩完成率与 Wilson 下界排序的返工队列）、`watch`（曝光不足的课程）和全量 `ranking`。`viewer` 可查询回读与排序；`editor`/`publisher` 可调用 `/v1/replay` 导入回放记录。`/v1/course-readback`、`/v1/completion`、`/v1/rework-queue`、`/v1/replay-batch` 为同义路径。

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。

## 返工回读与验收基准

```sh
python3 -m app --db data/example.sqlite3 replay examples/replay.json --key sample-replay
python3 -m app --db data/example.sqlite3 --actor coach-lin --role viewer readback examples/readback.json
python3 -m app --db data/example.sqlite3 --actor coach-lin --role viewer rework examples/rework.json
python3 -m app bench --records 5000 --workers 32
```

`app bench` 在临时库上回放确定性的 5,000 条曝光与回执（含“十门课整批上报完成、逐课仅一成”的开场批次），随后用屏障并发发起 32 个回读，输出 p50/p95/p99 耗时、进程峰值 RSS、分块一致性、同批重试去重和返工队首校验；p95 超过 250 毫秒、RSS 超过 256 MiB 或任一对账失败时以退出码 2 结束。
