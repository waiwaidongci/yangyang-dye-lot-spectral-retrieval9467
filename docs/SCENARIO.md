# 染厂逐批色样光谱操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `stage-spectrum-profile` | version |
| 2 | `activate-spectrum-profile` | activation |
| 3 | `ingest-swatch` | admitted |
| 4 | `ingest-swatch` | admitted |
| 5 | `certify-lot` | control_version |
| 6 | `certify-lot` | control_version |
| 7 | `recall-dye-lots` | total, policy_version |
| 8 | `recall-dye-lots` | HTTP 422 |
| 9 | `issue-blend-proposal` | status, key |
| 10 | `ingest-swatch` | admitted |
| 11 | `get-swatch` | source |
| 12 | `stage-spectrum-profile` | version |
| 13 | `activate-spectrum-profile` | activation |
| 14 | `recall-dye-lots` | total, policy_version |
| 15 | `certify-lot` | control_version |
| 16 | `recall-dye-lots` | total |
| 17 | `activate-spectrum-profile` | activation, version |
| 18 | `recall-dye-lots` | total, policy_version |
| 19 | `ingest-swatch` | admitted |
| 20 | `recall-dye-lots` | total |
| 21 | `blend-proposal-history` | 动作执行成功 |

## 换版影子评估演示

`python3 -m service --db state/shadow.sqlite3 demo --scenario fixtures/shadow-rollout.json`
演示权重换版的完整链路：暂存新旧两版政策与证书 → 两条交班询单冻结双榜头名 →
四条验染回执使新版通过率严格领先（2/2 对 1/2）→ 排期待上线 → 晚到更正使新版不再
领先 → 待上线安排自动撤销，时间线留下 `go_live` 与 `cancel_go_live` 两个事件，
最后回读已答询单的双榜头名与回执。
