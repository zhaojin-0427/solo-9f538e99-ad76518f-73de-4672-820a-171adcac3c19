# 多馆巡展图录 · 展期核准接口

几家分馆共用同一版线上图录连续展出。本服务基于 **FastAPI + SQLite** 实现展期核准与续签催办：
登记照片在各馆的许可起止日（首尾都算），编辑提交参展馆、各版位首选图/备图、
可选开幕日范围与展期天数，系统按规则自动择优排期并落单；许可可作废，
凭原单号可随时查询原排期与当前有效状态。分馆催续照片许可时，可按**馆号、核对日和
催办截止日**直接查续签清单，不必再翻整本台账。

## 业务规则

1. **许可闭区间**：一张照片在一个馆的许可 `[start_date, end_date]` 首尾两天都算有效；
   多段许可可以接续（前一段到期日的次日即下一段生效日，不算缺天）。
2. **每版位只选一张图**：从首选图、备图中二选一；入选图对所有参展馆、整个展期共用。
3. **一天不能缺**：每张入选图在每个馆的许可必须完整覆盖整个展期窗口。
4. **择优规则**：先取**换图版位最少**（未采用首选图的版位数最少）的方案；
   换图数相同再取**最早开幕日**。
5. **开幕日范围可选**：给了范围就在范围内逐日尝试；没给则从“今天”试到当前有效许可的最晚到期日。
6. **排不开**：任何一天都无法让各馆全期许可齐全时返回 `409 NO_AVAILABLE_SCHEDULE`，不落单。
7. **入账快照**：核准按入账时有效的许可办理，快照随单留存；查单时按**当前**有效许可复核。
8. **许可可作废**：误录许可可作废（不物理删除）；作废后原排期不变，状态重新评估：
   覆盖齐全原单仍 `valid`，缺许可则 `invalid` 并列出馆、版位、图和缺失日期；补录许可后可恢复有效。

### 续签催办清单（GET `/renewals`）

分馆按 `gallery_id`（馆号）、`check_date`（核对日）、`deadline`（催办截止日）查询，返回
该馆在**截止日当天或之前会断档**的照片清单：

* 只列**核对日当天仍有许可**的照片；核对日已断档的图不在本期催办范围内，不列出。
* 每条给出**图号**与**从核对日起第一次缺许可的日期** `first_missing_date`
  （`check_date ≤ first_missing_date ≤ deadline`；截止日当天断档仍列出）。
* 许可**重叠**或**到期次日接上**都算连续，区间先合并再判断（与排期引擎同一套口径）。
* **增量刷新**：补录 / 作废许可时在同一写事务内给对应馆 / 图打脏标记；查询刷新时只为
  “尚未整理或许可有变”的馆 / 图组合重读原始许可明细并合并区间，其余组合沿用上次物化结果。
* **同一时点**：刷新与清单读取在同一个 `BEGIN IMMEDIATE` 事务内完成，整份清单按同一时点
  已入账的许可计算；查询期间的补录 / 作废会阻塞到本次清单提交后才入账，**之后发起的新查询
  一定能看到该变动**。
* 物化结果与脏标记都落在 SQLite（`renewal_pairs` / `renewal_coverage` / `renewal_dirty` 三张表），
  随命名卷持久化。


## 启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 服务监听 http://localhost:8000
# 交互式文档： http://localhost:8000/docs
# SQLite 数据保存在命名卷 approval-data 中
```

### 本地直接运行

```bash
pip install -r requirements.txt
export APP_DB_PATH=./data/approvals.db   # 可选，默认 /data/approvals.db
uvicorn app.main:app --reload --port 8000
```

启动后打开 <http://localhost:8000/docs> 即可在 Swagger UI 中演示全部接口。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/licenses` | 登记一段许可（馆、图、起止日） |
| GET | `/licenses` | 许可列表（`include_voided=false` 只看有效），回包字段保持不变 |
| POST | `/licenses/{id}/void` | 作废误录许可，返回受影响单号 |
| GET | `/renewals` | 按馆号、核对日、催办截止日查续签催办清单 |
| POST | `/renewals/refresh` | 手动触发续签清单增量刷新（GET 查询时也会自动刷新） |
| POST | `/approvals` | 提交核准申请并自动排期，回包单号/开幕日/选图 |
| GET | `/approvals` | 全部核准单（含当前状态） |
| GET | `/approvals/{order_id}` | 凭原单号查原排期与当前状态、缺许可明细 |
| GET | `/health` | 健康检查 |

## 续签查询演示（可直接在 /docs 或 curl 中执行）

```bash
# 为 branch-sh 的 photo-001 登记两段许可：重叠 + 到期次日接上，合并后覆盖到 12-20
curl -s -X POST localhost:8000/licenses -H 'Content-Type: application/json' \
  -d '{"gallery_id":"branch-sh","image_id":"photo-001","start_date":"2026-12-01","end_date":"2026-12-15"}'
curl -s -X POST localhost:8000/licenses -H 'Content-Type: application/json' \
  -d '{"gallery_id":"branch-sh","image_id":"photo-001","start_date":"2026-12-10","end_date":"2026-12-20"}'
# photo-002 覆盖到次年，本期不会断档
curl -s -X POST localhost:8000/licenses -H 'Content-Type: application/json' \
  -d '{"gallery_id":"branch-sh","image_id":"photo-002","start_date":"2026-11-01","end_date":"2027-03-01"}'

# 查续签清单：核对日 12-07，催办截止日 12-31
curl -s "localhost:8000/renewals?gallery_id=branch-sh&check_date=2026-12-07&deadline=2026-12-31"
# => photo-001 在 12-21（到期次日）第一次缺许可；photo-002 不列出
# {
#   "gallery_id": "branch-sh", "check_date": "2026-12-07", "deadline": "2026-12-31",
#   "computed_at": "2026-12-07T08:00:00+00:00",
#   "items": [
#     {"gallery_id": "branch-sh", "image_id": "photo-001", "first_missing_date": "2026-12-21"}
#   ]
# }

# 再次查询：没有许可变动，增量刷新为空操作（也可显式调用 /renewals/refresh 查看整理了哪些组合）
curl -s -X POST localhost:8000/renewals/refresh -H 'Content-Type: application/json' -d '{"gallery_id":"branch-sh"}'
# => {"refreshed_pairs": [], "computed_at": "..."}
```

## 演示脚本（可直接在 /docs 或 curl 中执行）

```bash
# 1. 两馆登记首选图 p1、备图 b1 的许可
for g in branch-sh branch-bj; do
  curl -s -X POST localhost:8000/licenses -H 'Content-Type: application/json' \
    -d "{\"gallery_id\":\"$g\",\"image_id\":\"p1\",\"start_date\":\"2026-12-10\",\"end_date\":\"2026-12-20\"}"
  curl -s -X POST localhost:8000/licenses -H 'Content-Type: application/json' \
    -d "{\"gallery_id\":\"$g\",\"image_id\":\"b1\",\"start_date\":\"2026-12-10\",\"end_date\":\"2026-12-31\"}"
done

# 2. 提交核准：两馆、两个版位、7 天展期、开幕日范围 12-10 ~ 12-18
curl -s -X POST localhost:8000/approvals -H 'Content-Type: application/json' -d '{
  "gallery_ids": ["branch-sh", "branch-bj"],
  "slots": [
    {"slot_id": "wall-a", "preferred_image_id": "p1", "backup_image_id": "b1"}
  ],
  "duration_days": 7,
  "opening_range_start": "2026-12-10",
  "opening_range_end": "2026-12-18"
}'

# 3. 凭单号查询（许可齐全 -> status=valid）
curl -s localhost:8000/approvals/ORD-XXXXXXXX-XXXXXX

# 4. 作废一条误录许可后再查（-> status=invalid，issues 列出馆/图/缺的每一天）
curl -s -X POST localhost:8000/licenses/1/void
curl -s localhost:8000/approvals/ORD-XXXXXXXX-XXXXXX
```

### 核准成功响应示例

```json
{
  "order_id": "ORD-20261206-A1B2C3",
  "status": "valid",
  "opening_date": "2026-12-10",
  "closing_date": "2026-12-16",
  "duration_days": 7,
  "swap_count": 0,
  "galleries": ["branch-sh", "branch-bj"],
  "choices": [
    {"slot_id": "wall-a", "image_id": "p1", "used_backup": false}
  ],
  "scheduled_at": "2026-12-06T08:00:00+00:00"
}
```

### 缺许可时的查单响应（节选）

```json
{
  "order_id": "ORD-20261206-A1B2C3",
  "status": "invalid",
  "issues": [
    {
      "gallery_id": "branch-sh",
      "slot_id": "wall-a",
      "image_id": "p1",
      "missing_dates": ["2026-12-10", "2026-12-11", "2026-12-12"]
    }
  ]
}
```

## 目录结构

```
app/
  main.py         # FastAPI 路由与错误处理（含 /renewals 续签查询）
  scheduling.py   # 排期引擎：区间合并、缺口计算、择优排期、复核、首次缺许可日（纯函数）
  database.py     # SQLite 存储：许可表、核准单表（含快照）、续签物化区间/状态/脏标记表
  models.py       # Pydantic 请求/响应模型与校验
tests/            # pytest：引擎单测 + API 端到端（41 个用例，含续签 20 个）
Dockerfile
docker-compose.yml
requirements.txt
```

## 测试

```bash
pip install pytest httpx
python -m pytest tests/ -q
```

续签相关测试覆盖：筛选规则（核对日无许可 / 断档晚于截止日不列、截止日当天断档列）、
重叠与首尾相接的区间合并、增量刷新只重读脏组合 / 未整理组合、作废后补录的可见性，
以及**查询事务进行中并发作废**：作废阻塞到清单提交后入账，当份清单保持同一时点结果，
其后发起的新查询能看到作废变化。
