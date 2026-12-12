# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 阅读损失汇整

值班员从已有阅览留痕（`record-score-symbol-trace`）和当前公开谱文发起一次汇整，
按来源表（谱文的 `table` 字段）汇整阅读损失和仍有歧义的待修谱文。

| 动作 | 用途 |
| --- | --- |
| `roll-up-reading-loss` | 发起一次汇整并生成可回读的发放单（支持 Idempotency-Key 重试） |
| `read-reading-loss-order` | 按单号回读发放范围、待补查表与待修谱文 |
| `list-reading-loss-orders` | 按 scope 列出各次发放单 |
| `read-rollup-evidence` | 按单号（可加 `table`、`trace`）回查每次受阻命中的来源表证据 |

一次汇整最多处理 8 张来源表、160 条谱文和 40 次查询（可用 `table_limit`、
`line_limit`、`query_limit` 在 1 到上限之间收紧）。超出容量的留痕和来源表进入下一次
汇整，发放单一经生成即不可变：晚到的留痕不会改写原单的发放范围与待修清单。

每张来源表给出四种状态：`empty`（本次无任何样本）、`evidence_insufficient`（有样本但
未命中该表）、`clear`（有命中且零受阻）、`degraded`（有受阻查询或仍有歧义谱文）。
一次失败同时命中多张表时，每张表都保留可回查的命中证据，但全局
`total_blocked_queries` 只记一次。当仍有证据不足的表或排队工作时，服务返回
`partial_release` 并列出 `pending_tables`；全部可交代时返回 `full_consolidation`。
