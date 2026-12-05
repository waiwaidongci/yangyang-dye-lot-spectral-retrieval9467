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

## 换版影子评估动作

| 动作 | 用途 |
| --- | --- |
| `open-shadow-trial` | 登记交班询单，冻结旧榜（当日生效政策）与新榜（候选版本）的头名和证据 |
| `record-dye-check` | 为某条询单的 `old`/`new` 臂头名登记验染回执，晚到更正按入账时间追加 |
| `shadow-batch-scoreboard` | 同批通过率：仅统计双头名都有回执的询单，给出 `new_wins` 与待决清单 |
| `shadow-inquiry` | 回读单条已答询单的双榜头名、回执、计入状态与切换依据 |
| `schedule-shadow-go-live` | 新版严格领先时排期待上线；否则 409 拒绝 |
| `confirm-shadow-go-live` | 再次确认领先并登记上线；入账时已不领先则拒绝 |
| `shadow-rollout-timeline` | 读取上线、撤销与回切事件流水及当前安排状态 |
| `shadow-effective-policy` | 按日期返回真正生效的政策版本及来源（渠道激活或影子换版） |

四个写动作（询单、回执、排期、确认上线）支持 Idempotency-Key；三个读取动作
（记分板、询单回读、时间线、生效版本查询）始终重读最新状态，不缓存回执。
回执入账时间必须晚于同批此前所有询单与回执，否则返回 409 `booking_out_of_order`。
