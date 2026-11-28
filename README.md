# 还券召回决策 API（单标的，离线）

FastAPI + SQLite 的单标的还券召回试算服务。交易员录入现券股数、还券期限与
借出批次后，服务给出**费用最低的新增召回清单**（整批召回），并可在发函后
持续试算。无解时列出全部批次都已发函情况下各到期日的最坏缺口。

## 快速启动

```bash
docker compose up --build
# API:      http://127.0.0.1:8000
# Swagger:  http://127.0.0.1:8000/docs
# 健康检查:  http://127.0.0.1:8000/health
```

数据保存在命名卷 `recall-data` 的 `/data/recall.db`。

本地不用 Docker 时：

```bash
python3 -m pip install -r requirements.txt
uvicorn app.main:app --port 8000
```

### 一键演示

服务启动后执行合成请求演示（发函、改预计日、到账、结清前后试算）：

```bash
sh demo/demo.sh
# 自定义地址：BASE=http://127.0.0.1:8000 sh demo/demo.sh
```

## 业务规则

- 单标的：一本账。`on_hand_shares` 是现券底数；可用股数 =
  现券底数 + 已确认到账批次 − 已结清还券。
- 录入上限：还券记录 **至多 12 笔**，借出批次 **至多 18 批**；超出返回 409。
  股数必须为正整数，整批召回费必须为**非负整数**。
- 预计到券日**当日**即计入试算（`expected_arrival <= due_date`）。
- 稳健性：对**任一借券方**，假设其全部未到账批次同时落空，各到期日的
  累计可用券仍须覆盖累计还券需求。同一时点只考虑一个借券方整体落空；
  基准为可用券，发函/已发函批次按预计到账日贡献。
- 未发函（`pending`）批次在试算中不贡献股票；选中即视为发出新召回函并
  计入整批召回费。已发函（`recalled`）批次贡献股票但**不再计费**。已到账
  （`arrived`）批次已在可用股数中，不重复计入。
- 费用相同者优先选择**批次更少**的方案，再按批次 ID 升序字典序决定。
  无法在任何到期日前到账的新批次不会入选（只增费用）。
- **核对限额（可选）**：`GET /api/plan?check_budget=N`（`N` 取 2～1024）把
  覆盖核对限制在 N 次以内。候选子集按需生成，剪枝所用的可行性核对同样
  计数；响应以 `checks_used` 列出实际次数。预算内完成全部搜索时
  `optimal_proven=true`；预算耗尽而未证实全局最优时返回当前已核对可行的
  最优清单并置 `optimal_proven=false`。不传参数时执行未限额的完整穷举，
  行为与旧版一致（恒为已证实最优）。
- 无解时返回 `feasible=false`，`no_solution.dates` 给出“所有剩余批次都
  发函”下每个到期日的：全到账累计、最坏到券累计、最坏缺口 `gap`、
  全到账缺口 `all_batches_gap`，以及 `worst_gap_total`。只有全部发函仍
  覆盖不了到期还券时才按此口径报无解（此时 `optimal_proven=null`）。
- 已发函批次**不可撤回**：重复对已发函批次调用发函接口是幂等的空操作，
  不会重复计费。
- **发函复核（可选）**：`POST /api/recalls` 的请求体可带 `"verify": true`。
  入账前按当前账面与同一单借券方失约规则复核所选批次；计入后若仍有
  到期日缺券，整批退回（HTTP 409，返回各到期日缺口），账面与批次状态
  均不变。复核通过才发函，并按原 `PlanOut` 格式返回发函后试算；复核与
  回执复用同一份投影状态，**合计只做一次覆盖核对**（`checks_used=1`）。
  不传或传 `false` 时维持旧行为：不复核，直接发函。
- 发函后可修改预计到账日；已到账批次不可再改。
- 整批到账每批**只入账一次**：重复确认返回 200 但不会二次加股。
- 还券只能动用已到账股票：可用券足够时整笔结清并扣减；不足时返回 409，
  账面与还券状态均不变。同一笔还券不能重复结清。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/api/state` | 账面、还券记录、借出批次全量视图 |
| PUT | `/api/book` | 建立/更正现券账簿并重算可用股数 |
| POST | `/api/obligations` | 新增还券记录（期限、股数），最多 12 笔 |
| POST | `/api/batches` | 新增借出批次（借券方、股数、预计到账日、整批召回费），最多 18 批 |
| GET | `/api/plan` | 按最新账面求最低费用新增召回清单；无解返回最坏缺口 |
| GET | `/api/plan?check_budget=N` | 同上，但覆盖核对以 N 次（2～1024）为限，剪枝核对也计数 |
| POST | `/api/recalls` | 发出召回函（提交批次 ID，幂等）；`verify:true` 时先复核，不通过整批退回 |
| PATCH | `/api/batches/{id}/expected-arrival` | 发函后修改预计到账日 |
| POST | `/api/batches/{id}/arrive` | 确认整批到账（仅一次入账） |
| POST | `/api/obligations/{id}/settle` | 足额时整笔结清还券 |

`GET /api/plan` 主要字段：

```json
{
  "feasible": true,
  "current_available_shares": 900,
  "open_requirement_shares": 1500,
  "new_recalls": [1, 2, 4, 5, 6],
  "new_recall_letters": [{"batch_id": 1, "borrower": "中信证券", "shares": 300,
                           "expected_arrival": "2027-01-03", "recall_fee": 400}],
  "new_recall_shares": 1150,
  "new_fee_total": 1330,
  "already_recalled": [],
  "projection": [
    {"due_date": "2027-01-05", "required_cumulative": 300,
     "all_batches_available_cumulative": 1200,
     "worst_case_available_cumulative": 900,
     "worst_case_failed_borrower": "中信证券", "buffer": 600}
  ],
  "no_solution": null,
  "check_budget": null,
  "checks_used": 64,
  "optimal_proven": true
}
```

`check_budget` 为本次核对上限（未限额为 `null`）；`checks_used` 为实际
覆盖核对次数（含剪枝核对）；`optimal_proven` 表示清单是否已证实全局最优，
限额耗尽时为 `false`，无解场景为 `null`。

`projection` 中的 `all_batches_available_cumulative` 是该方案下（含已发函
批次与新增批次）全部按期到账的累计值；`worst_case_available_cumulative`
是再叠加“某一借券方整体落空”后的最坏累计值，`buffer` 为最坏值与需求的差。

## 可直接发送的 API 请求

```bash
BASE=http://127.0.0.1:8000

# 未限额试算（完整穷举，恒为已证实最优）
curl -fsS "$BASE/api/plan"

# 限额试算：覆盖核对最多 2 次；耗尽时 optimal_proven=false
curl -fsS "$BASE/api/plan?check_budget=2"

# 限额试算：上限 1024 次，预算充足时与未限额结果一致
curl -fsS "$BASE/api/plan?check_budget=1024"

# 带复核发函：通过才入账，复核与回执合计只做一次覆盖核对
curl -fsS -X POST "$BASE/api/recalls" \
  -H 'Content-Type: application/json' \
  -d '{"batch_ids":[1,2,4,5,6],"verify":true}'

# 复核不通过示例（HTTP 409，整批退回、账面不变，detail.shortfalls 列缺口）
curl -s -X POST "$BASE/api/recalls" \
  -H 'Content-Type: application/json' \
  -d '{"batch_ids":[7,8],"verify":true}'

# 旧行为：不复核直接发函（verify 缺省即 false）
curl -fsS -X POST "$BASE/api/recalls" \
  -H 'Content-Type: application/json' \
  -d '{"batch_ids":[1,2,4,5,6]}'
```

## 测试

```bash
python3 -m pytest -q
```

- `tests/test_planner.py`：费用最优、到账日边界、单借券方整体落空、
  同费平局、无解缺口、核对限额、发函复核等纯逻辑用例。
- `tests/test_api.py`：上限、校验、发函幂等、改期、到账只记一次、
  券不足账面不变、重复结清拒绝、限额试算与复核退回/通过等端到端用例。

规划器另用穷举子集做随机交叉校验：

```bash
python3 -I selftest/crosscheck_planner.py
# 800 组随机账册：限额 1024 时分支定界与穷举最优完全一致；
# 紧预算下不超额、返回清单独立复核可行且不会优于真实最优
```

## 目录

```
app/
  main.py      FastAPI 路由与业务编排
  planner.py   纯函数规划器（费用最优 + 最坏情形 + 核对限额 + 发函复核）
  db.py        SQLite 模式、事务与账本重算
  schemas.py   Pydantic 请求/响应模型
tests/         单元与 API 集成测试
selftest/      标准库随机交叉校验脚本
demo/demo.sh   合成请求一键演示
```
