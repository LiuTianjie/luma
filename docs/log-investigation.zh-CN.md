# 应用日志分析 {#application-log-investigation}

使用 `luma app log-query` 查询保留的历史日志，使用 `luma app logs` 查看当前 Nomad 实例的日志尾部和实时流。历史查询依赖 Observe 日志读取接口及 VictoriaLogs，不增加服务或公网端口。

```sh
luma app alerts my-app --format json
luma observe tasks my-app --since 1h --view events --outcome problem --format json
luma app log-query my-app --since 1h --errors --format json
luma app log-query my-app --since 2026-11-01T08:00:00Z --until 2026-11-01T09:00:00Z --task worker --contains 'request-id' --format json
luma app log-query my-app --cursor 'NEXT_CURSOR' --format json
```

## 应用筛选器 {#saved-filters}

在「应用 → 日志 → 应用筛选器」或 CLI 中操作。在固定时间窗用草稿预览，再保存；预览和保存后查询走同一读取接口。`failed` 选失败的**完成记录行**，包括框架成功但业务失败；`problems` 还选正在重试的完成记录。两者都不等于所有重试之后的最终失败。`errors` 范围更宽，会保留异常证据。可用模式直接从当前 Observe 镜像读取；在 v1 协议内新增模式，无需更新 CLI、Control 或 Dashboard。

```sh
luma app log-filter modes my-app
luma app log-query my-app --mode failed --since 2026-11-01T08:00:00Z --until 2026-11-01T09:00:00Z
luma app log-filter save my-app worker-problems --mode failed --expected-revision 0
luma app log-query my-app --filter worker-problems --since 1h
luma app log-filter history my-app worker-problems
luma app log-filter save my-app worker-problems --mode problems --expected-revision CURRENT_REVISION
luma app log-filter rollback my-app worker-problems --to-revision EARLIER_REVISION --expected-revision CURRENT_REVISION
```

每个应用最多保存 32 个筛选器，每个保留最近 10 个版本。可保存 `mode`、`field`／`equals`、`task`、`stream`、`contains`、`exclude`；条件取交集，时间、实例、条数和游标按次指定。不要保存含凭证的字面值。更新须传 `list` 或 `history` 返回的当前版本；并发冲突会拒绝覆盖。回退到不同的定义会生成新版本，同一定义不重复写入。删除会一并删除历史。分页固定筛选器版本；若已淘汰，须明确重开查询。保存筛选器不会更改默认错误口径、统计、告警或通知。

## 组件升级 {#component-upgrades}

先更新 **Observe 的 `log-alerts` 镜像**（保留 `/sync` 和 `/preview`，复用仅回环可达的 9109 端口提供 v1 查询），再更新 **Control** 以接入鉴权转发、应用范围、脱敏、游标与配置存储。更新 Dashboard 或 CLI 才有新编辑入口；旧 CLI 的 `--errors` 可直接配合已更新的两个组件。新 Control 配旧或缺失的读取接口会明确报不可用，不返回伪空结果，也不回退到旧正则。升级前的错误筛选游标需重新查询。无需改 SDK、重发业务或迁移／重采日志。若回滚，先还原 Control 再降低 Observe 版本。日后调整受支持的筛选条件时，两者都不用发布，下一次新查询即生效。

## API {#api}

`GET /v1/logs/query` 与其他 Control 读取接口使用相同的 deploy-token 或控制台会话认证。VictoriaLogs 仍仅监听 manager 回环地址；客户端不需要 Grafana 凭证，也不需要直接访问存储。

| 参数 | 含义 |
| --- | --- |
| `app` | 必填，精确的应用／栈 ID |
| `task`, `allocation` | 可选，精确的任务和实例 ID |
| `stream` | 可选，`stdout` 或 `stderr` |
| `since`, `until` | Unix 秒数、含时区的 RFC3339，或相对当前时间的时长；默认最近一小时 |
| `contains`, `exclude` | 字面子串过滤，不支持正则或任意 LogsQL |
| `errors` | `true` 筛选 SDK 失败／重试证据、明确的错误级别和启发式匹配的错误文本 |
| `mode`, `field`, `equals` | Observe 模式，可附加 JSON 字段路径／值的精确匹配 |
| `filter` | 当前应用的已保存名称，替代 `errors`／`mode`／JSON 条件；其他文本和范围条件与其取交集 |
| `limit` | 1–500，默认 100 |
| `cursor` | 不透明的下一页游标；仅携带 `app`、`cursor` 和可选的 `limit` |

`GET /v1/logs/filters?app=APP` 列当前版本，附 `name` 可读历史；`GET /v1/logs/filters/modes?app=APP` 读取当前可用模式。`POST /v1/logs/filters/{save,rollback,delete}` 需要 `app`、`name`、`expectedRevision`，保存另传 `definition`，回退另传 `revision`。均须管理身份。

日志查询响应包含 `source`、`app`、规范化的 `query`、绝对时间 `range`、`entries`、`returned`、`page: {limit, hasMore, nextCursor}`、`warnings` 和 `updatedAt`。每条记录包含 `observedAt`、`line`、`task`、`allocationId`、`stream`、`node`、`app` 和 `truncated`，不重复提供旧式 `logs` 数组或逐行游标。`returned` 是当前页条数，不是匹配总数。常见凭证格式通过共享日志样本清理器脱敏；任意个人数据不会自动脱敏。

每次查询限定一个应用、最多 24 小时、四个并发后端读取、五秒存储查询时间和 8 MiB 响应。游标偏移上限为 10,000；超过后需缩小时间范围或过滤条件。无效参数、存储故障和超时会明确报错，不会伪装成成功的空结果。

分页固定查询时间窗口，并按观察时间及次级排序字段确定顺序，但不是不可变的存储快照。延迟采集和保留策略可能改变分页内容，同时间戳批次不保证原始行顺序。相同日志行会保留，不做去重。时间过滤使用采集器观察时间，不是消息内嵌的应用时间戳。

`--errors` 选择 Observe 读取接口内置的 `errors` 模式，并非客户端正则或告警规则。返回的是**日志行**，不是失败任务数。对已知 SDK 生命周期事件，按失败事件、框架／业务结果或阶段失败匹配，不按队列名等元数据匹配。框架执行成功也可能上报业务失败。定位问题执行请用「执行记录 → 失败与重试」；统计完成尝试数请用任务总览。`stderr` 是输出流，不是严重级别。

读取异常堆栈上下文时，移除文本／错误过滤，在观察时间附近查询相同任务和实例。未被采集或已过期的日志无法由此接口恢复。保留周期由 observe 部署配置，CLI 不负责配置。

`luma app alerts APP` 封装 `GET /v1/alerting/incidents?app=APP`，支持 `limit`、`cursor` 和可选的 `status`，保留已有事件 ID、证据摘要和链接。事件已恢复不代表业务任务已恢复。

[luma-logs Skill](../skills/luma-logs/SKILL.md) 提供 Agent 工作流。查询编译器使用文档定义的 [LogsQL 排序与偏移管道](https://docs.victoriametrics.com/victorialogs/logsql/#sort-pipe)。
