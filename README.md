# 无声段落课·字幕校练路线

无声段落课的 5 位辅导员带兼职字幕员练习听障字幕。学员在交片空档挑练习，辅导员从校读票据核对节拍、说话人和非对白音效的掌握程度。

交接结果为逐条解释前置资格和用时的下一次字幕训练路线。

## 本地运行

使用 Python 3.11.2。应用只依赖标准库，SQLite 以 WAL 模式保存状态。
在新数据文件上运行演示。命令接受 JSON 文件，也可使用 `-` 从标准输入读取。

```sh
export CATALOG_DB=data/example.sqlite3
python3 -m app seed
python3 -m app demo
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m app --actor demo-viewer --role viewer search examples/after-query.json
python3 -m app deltas --limit 4
python3 -m unittest
```

正常样例首条结果为 `CP-SPOT-1`。异常样例命令报告结构化输入错误。
可在已配置 pytest 的测试环境中运行 `pytest -q`。

## 业务流程

- 09:30 以促读练习标签申请一组在 20 分钟内完成的短片。
- 09:35 从说话者轮次短片续练，同课重复校读只保留一份计分证据。
- 10:10 辅导员核对当班切片、课程修订和实际抽检错项。
- 10:20 第二份合格碰轨练习生效，开放同场景的阅读速度练习。
- 15:10 辅导员撤销错绑切片的校读票据，课程入口马上恢复到前置练习。
- 15:20 学员重查路线，按新面板的限时顺序完成下一个片段。

## HTTP 服务

通过环境变量传入三枚不同、长度至少 24 位的 ASCII 令牌。
`viewer` 可查询和反馈，`editor` 可导入和预演，`publisher` 可发布、回滚和审计。
`CATALOG_DB` 指定本地 SQLite 文件。`CATALOG_PORT` 可覆盖 Compose 的宿主机端口。

```sh
export CATALOG_VIEWER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_EDITOR_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_PUBLISHER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
docker compose up --build -d
```

默认 Compose 端口为 19816，健康检查为 `/healthz`。本地可运行 `python3 -m app serve --seed`。
可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。

## 逐课完成回读与返工排序

辅导员从曝光和完成回执排出要返工的字幕课。一次搜索带出的十门课落在同一条曝光批次里，
整批视图可能上报“全部完成”，但逐课原始完成回执往往只有一成。新的回读链路只认真实的
`impressions.ids` 与 `responses`（`event=completed`），按发布代次给出每门课的
曝光数、完成数和完成率，并与原始回执逐行对账：

```sh
export CATALOG_DB=data/example.sqlite3
python3 -m app seed
python3 -m app replay examples/replay.json --key sample-replay
python3 -m app --actor coach-lin --role viewer readback examples/readback.json
python3 -m app --actor coach-lin --role viewer rework examples/rework.json
```

- 回读固定一个发布代次：发布切换与并发回读同时发生时，每个回读只看到同一代次的完整逐课计数；
  发布失败（CAS 不符、预检不过、修订不存在）整体回滚，旧代次计数不变。
- 同一批曝光分块查回后按印象粒度相加合并，各课完成率与一次全量回读完全一致
  （`readback --chunk_size` 对应 HTTP `?chunk_size=`）。
- 返工排序用向全局完成率先验收缩的比率和 Wilson 下界，并把曝光数低于 `min_exposures`
  （默认 5）的课移入 `watch` 观察区：只有一两次未完成的小样本课不会排到返工队首。
- 回放同一批回执（相同 `batch_key` 或相同幂等键）不重复计数；同键不同内容报冲突。
- 性能验收：`python3 -m app bench` 回放 5,000 条记录后并发 32 个回读，
  要求 p95 ≤ 250 毫秒、峰值 RSS ≤ 256 MiB，并自检对账、分块一致、重试去重与排序结论。
  计数投影由 `course_counts` 上的事务触发器维护，回读热路径是按代次的主键范围扫描。

对应测试：`tests/test_completion.py`（21 个用例，含 5,000 条 / 32 并发 / 阈值与
发布切换并发一致性、失败保留旧版、重试幂等、HTTP 与 CLI 端到端）。

## 目录结构

```text
app/                  Python 应用入口、命令和 HTTP 服务
  access.py           三角色授权与请求身份
  cli*.py             JSON 子命令、输入解析和错误退出
  http_api.py         ThreadingHTTPServer 与请求并发上限
  protocol.py         版本化 HTTP 路由及 JSON 请求边界
  db.py / schema.py   SQLite WAL 初始化、事务和表约束
  inventory.py        有序输入、软撤回与草稿快照
  postings.py         版本化倒排词项及增量更新
  releases.py         发布代次、校验与回滚
  release_checks.py   样例预演及校验签名
  search.py           请求读取固定代次并分发给领域引擎
  mutations.py        在同一事务内执行领域操作和重新发布
  feedback.py        曝光与反馈登记
  journal.py         幂等回执和审计事件
  completion.py      逐课曝光/完成回读、分块合并、小样本返工排序与 5000 条场景
  bench.py           5,000 条回放 + 32 并发回读的 p95/内存验收基准
  domain/            本业务查询、写入规则与演示数据
    contracts.py    项目约定、演示数据和可用操作
    engine.py       在线检索、推荐或答案选择
    workflow.py     业务变更校验及生成记录变更
    mastery.py       查询和写入共用的业务规则
tests/               unittest 业务规则、并发、发布与端到端测试
  test_completion.py 逐课回读、返工排序、回放幂等、代次一致性与性能阈值
examples/            正常查询、异常查询、上线操作、回读参数与回放批次 JSON
docs/                HTTP 合约和发布运行说明
Dockerfile           固定到 Python 3.11.2 的基础镜像
compose.yaml         API 服务和 SQLite 命名卷
requirements.txt     空依赖清单
pyproject.toml       工程元数据和可选 pytest 发现配置
```
