# 纸机单场试车：蒸汽流量 / 出纸含水率 滞后相关分析

FastAPI + SQLite 服务，用于单场试车（一次建档 = 一个 `trial_id`）的分析接口。

## 功能

- **建档**：`POST /trials` 设置最大滞后 `max_lag`（1～30 分钟）。
- **读数**：`PUT /trials/{id}/readings` 一次可提交两路分钟读数，同一请求既是补录、改值，也是标缺测（`missing: true`）。
- **配对规则**：含水率时刻 `t` 只有在其自身及前 `1..L` 分钟的蒸汽流量都齐全时入样；同一批样本用于所有滞后档，因此各档共用同一个样本数。
- **分析**：`GET /trials/{id}/analysis` 只读摘要表，返回共用样本数和每档 Pearson 系数；样本数 < 2 或任一列为常量时该档为 `null`。
- **增量回读**：补录 / 改值 / 标缺测时，只回读受改动分钟前后各一小时（`[t-1h, t+1h]`）的原始记录（多分钟改动取窗口并集），据此刷新受影响的入样点，再重算摘要。
- **原子生效**：读数和摘要在同一事务内写入；任何步骤失败整体回滚，接口返回 500，库中保留改前的读数和摘要。
- **补抄计划（两段式）**：`POST /trials/{id}/backfill-plans` 给定不超过 120 个整分点的含水率复核时段、至多 16 个可找回的蒸汽分钟和补抄额度，求解"在额度内恢复最多含水率样本"的抄录清单；多个含水率时点共用的蒸汽分钟只占一个名额，恢复数相同时取少抄。计划按当前已提交读数生成并落库；`POST .../backfill-plans/{plan_id}/commit` 凭计划回传清单实测值，提交前用库内最新读数核对（期间同场的补录照常生效，已补齐的分钟沿用库内值），若仍有计划内时点无法入样则返回 422 并列出时点、整批退回；核对通过后读数与摘要同一事务生效。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/trials` | 建档 `{"trial_id": "run-1", "max_lag": 3}`，重复建档返回 409 |
| GET | `/trials/{id}` | 查看档位 |
| PUT | `/trials/{id}/readings` | 提交读数，返回最新的摘要 |
| GET | `/trials/{id}/analysis` | 读取摘要（样本数 + 各档相关系数） |
| POST | `/trials/{id}/backfill-plans` | 生成补抄计划（求解最优清单），返回 201 |
| GET | `/trials/{id}/backfill-plans` | 列出本场全部补抄计划 |
| GET | `/trials/{id}/backfill-plans/{plan_id}` | 查看单个计划及提交状态 |
| POST | `/trials/{id}/backfill-plans/{plan_id}/commit` | 凭计划回传蒸汽实测值并核对生效 |

> 路径别名（便于对接）：建计划另有 `POST /trials/{id}/backfill-plan` 与
> `POST /trials/{id}/backfill`；提交另有 `.../backfill-plans/{plan_id}/submit`、
> `.../apply`，以及单数形式 `/trials/{id}/backfill-plan/{plan_id}/commit|submit|apply`。
> 请求字段也接受常用别名：`window_start/end` ↔ `start/end`，
> `candidate_steam_minutes` ↔ `recoverable_steam_minutes` / `steam_minutes`，
> `copy_quota` ↔ `quota` / `budget`；提交体的 `steam_flow` 也可写作 `values`。

读数格式（分钟须对齐到整分，`Z` 或 `+00:00` 均可）：

```json
{
  "steam_flow": [
    {"minute": "2026-01-01T08:00:00Z", "value": 12.3},
    {"minute": "2026-01-01T08:01:00Z", "missing": true}
  ],
  "moisture": [
    {"minute": "2026-01-01T08:00:00Z", "value": 6.1}
  ]
}
```

`value` 与 `missing: true` 二选一；同一请求内同一路同一分钟不可重复。

分析返回：

```json
{
  "trial_id": "run-1",
  "max_lag": 3,
  "sample_count": 86,
  "correlations": [
    {"lag": 0, "pearson": 0.12},
    {"lag": 1, "pearson": 0.68},
    {"lag": 2, "pearson": 0.97},
    {"lag": 3, "pearson": 0.55}
  ],
  "updated_at": "2026-01-01T08:30:00+00:00"
}
```

## 补抄计划 API（缺蒸汽段时决定抄哪些分钟）

场景：纸机试车的含水率复核时段内，有几段蒸汽分钟读数缺失。调试员从仪表归档里
能找回若干蒸汽分钟（候选，至多 16 个），并给出本次补抄额度（至多 16 个不同分钟）。
服务按现有配对规则（含水率 `t` 需要 `t..t-L` 的蒸汽齐全，所有滞后档共用同一批
样本）做枚举求解：在额度内选择能让最多窗口内含水率时点新入样的候选子集；
一个蒸汽分钟被多个含水率时点共用时只占一个名额；恢复数相同则选择抄录分钟更少的
方案（再按时间顺序确定）。

### 1) 生成计划

`window_start`/`window_end` 为含首尾整分点的闭区间，分钟点数
`(end-start)/60 + 1` 必须 ≤ 120（也可用 `window_minutes` 或嵌套
`"window": {"start": ..., "minutes": n}`）。`candidate_steam_minutes` 是可找回
的蒸汽分钟列表（≤ 16，不可重复）；`copy_quota` 是最多抄录的不同蒸汽分钟数
（0..16，省略时默认全部候选）。

```bash
curl -s -X POST localhost:8000/trials/curl-1/backfill-plans \
  -H 'Content-Type: application/json' \
  -d '{
    "window_start": "2026-01-01T08:10:00Z",
    "window_end":   "2026-01-01T08:30:00Z",
    "candidate_steam_minutes": [
      "2026-01-01T08:15:00Z",
      "2026-01-01T08:25:00Z"
    ],
    "copy_quota": 2
  }'
```

返回（节选）：

```json
{
  "plan_id": "bp-6976f1bd6891e46f55d0",
  "trial_id": "curl-1",
  "status": "planned",
  "window_start": "2026-01-01T08:10:00+00:00",
  "window_end": "2026-01-01T08:30:00+00:00",
  "window_minute_count": 21,
  "max_lag": 2,
  "copy_quota": 2,
  "candidate_minutes": ["2026-01-01T08:15:00+00:00", "2026-01-01T08:25:00+00:00"],
  "copy_list": [
    {"minute": "2026-01-01T08:15:00+00:00",
     "covers": ["2026-01-01T08:15:00+00:00", "2026-01-01T08:16:00+00:00", "2026-01-01T08:17:00+00:00"]},
    {"minute": "2026-01-01T08:25:00+00:00",
     "covers": ["2026-01-01T08:25:00+00:00", "2026-01-01T08:26:00+00:00", "2026-01-01T08:27:00+00:00"]}
  ],
  "selected_minutes": ["2026-01-01T08:15:00+00:00", "2026-01-01T08:25:00+00:00"],
  "expected_recovered_minutes": [
    "2026-01-01T08:15:00+00:00", "2026-01-01T08:16:00+00:00", "2026-01-01T08:17:00+00:00",
    "2026-01-01T08:25:00+00:00", "2026-01-01T08:26:00+00:00", "2026-01-01T08:27:00+00:00"
  ],
  "expected_recovered_count": 6,
  "already_sampled_count": 15,
  "unrecoverable_minutes": [],
  "snapshot_fingerprint": "9f3c…",
  "created_at": "2026-01-01T08:40:00+00:00"
}
```

`copy_list[].covers` 展示每个蒸汽分钟预计撑起的含水率时点——`08:15` 一个分钟
被 `08:15/16/17` 三个时点共用，但只占一个额度。`unrecoverable_minutes` 列出
即使把全部候选都抄完仍无法入样的窗口含水率时点（阻断蒸汽不在候选名单内）。
计划只读取已提交读数并落库，不会改动读数或摘要；`snapshot_fingerprint` 是求解
所依据读数区间的指纹。计划生成后同场仍可通过 `PUT /trials/{id}/readings`
补录并立即生效。

### 2) 凭计划回传实测值并核对生效

把清单里每个尚未入库的蒸汽分钟的归档实测值回传（字段名 `steam_flow` 或
`values` 均可）。服务在同一事务内先读取"回填生效前"的最新读数做模拟核对：

* 清单分钟若已被期间的补录/改值补齐，直接沿用库内值（`reused_from_database`），
  回传值不会覆盖；
* 其余分钟采用本次回传值；
* 若 `expected_recovered_minutes` 中仍有时点凑不齐 `t..t-L` 蒸汽（例如漏传了
  某个清单分钟，或期间有读数被标缺测），返回 **422** 且整批退回（不写任何读数、
  摘要不变、计划仍为 `planned`，可修正后重试）：

```bash
# 故意只回传 08:15，漏掉 08:25 -> 422，指出 08:25/26/27
curl -s -w '\nHTTP %{http_code}\n' -X POST \
  localhost:8000/trials/curl-1/backfill-plans/bp-6976f1bd6891e46f55d0/commit \
  -H 'Content-Type: application/json' \
  -d '{"steam_flow":[{"minute":"2026-01-01T08:15:00Z","value":14.2}]}'
# {"code":"backfill_verification_failed",
#  "unrecovered_minutes":["2026-01-01T08:25:00+00:00", ...], ...}
```

核对通过后，回传读数与分析摘要在同一事务生效，响应直接带最新摘要：

```bash
curl -s -X POST \
  localhost:8000/trials/curl-1/backfill-plans/bp-6976f1bd6891e46f55d0/commit \
  -H 'Content-Type: application/json' \
  -d '{
    "values": [
      {"minute":"2026-01-01T08:15:00Z","value":14.2},
      {"minute":"2026-01-01T08:25:00Z","value":18.7}
    ]
  }'
# 200: {"plan_id":..., "status":"committed", "sample_count":21,
#       "written_minutes":[...], "reused_from_database":[...],
#       "verified_recovered_minutes":[...], "correlations":[...], ...}
```

已提交的计划再次提交返回 409。可用 `GET /trials/{id}/backfill-plans/{plan_id}`
查看状态与 `commit` 明细（实际写入分钟、沿用库内值的分钟、核对过的恢复时点）。

可试跑的端到端脚本（仅标准库，会自动构造"共用缺口 + 计划期间补录"场景）：

```bash
python3 examples/backfill_demo.py                 # 默认 http://127.0.0.1:8000
python3 examples/backfill_demo.py http://host:8000
```

## Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health
```

数据库文件保存在命名卷 `trial-data` 中（容器内 `/data/trial.db`），可用 `DB_PATH` 覆盖。

## 试跑请求

`examples/demo.py` 只用标准库：建一个 `L=3` 的场次，回填 90 分钟两路读数，再把某分钟蒸汽标缺测，最后打印分析结果。

```bash
python3 examples/demo.py                      # 默认 http://127.0.0.1:8000
python3 examples/demo.py http://host:8000
```

补抄计划的端到端试跑（共用缺口、额度择优、计划期间补录与库内值沿用、提交核对）见
`examples/backfill_demo.py`，用法相同。

等价的 curl 最小流程：

```bash
curl -s -X POST localhost:8000/trials \
  -H 'Content-Type: application/json' \
  -d '{"trial_id":"curl-1","max_lag":2}'

curl -s -X PUT localhost:8000/trials/curl-1/readings \
  -H 'Content-Type: application/json' \
  -d '{
    "steam_flow": [
      {"minute":"2026-01-01T08:00:00Z","value":10.0},
      {"minute":"2026-01-01T08:01:00Z","value":11.0},
      {"minute":"2026-01-01T08:02:00Z","value":12.0},
      {"minute":"2026-01-01T08:03:00Z","value":13.0}
    ],
    "moisture": [
      {"minute":"2026-01-01T08:02:00Z","value":5.0},
      {"minute":"2026-01-01T08:03:00Z","value":6.0}
    ]
  }'

curl -s localhost:8000/trials/curl-1/analysis
```

## 本地测试（不依赖 Docker）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```
