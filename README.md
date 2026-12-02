# 大页批量预留演练服务（FastAPI）

宿主机明明有空闲内存，却未必凑得齐虚拟机要的连续大页。本服务用 FastAPI 做
**大页批量预留演练**：录入物理页的归属与可移动状态，对一批虚拟机申请做试算，
给出获选区间、搬页清单与未满足申请；确认时做乐观并发控制，页已变动则整批退回。
确认时还可填写**启动等待秒数**：虚拟机拿到大页后须在期限内凭计划号与虚拟机号
上报启动，到期未上报的预留整段被懒回收为空闲页。

## 业务规则

| 规则 | 实现位置 |
| --- | --- |
| 每批最多 6 台虚拟机，每台申请 2 或 4 页 | `app/main.py` 请求校验 + `app/planner.py` |
| 区间必须对齐且连续：2 页起点为偶数，4 页起点为 4 的倍数 | `planner.aligned_candidates` |
| 固定页（`movable=false`）不搬，含固定页/已预留页的区间直接淘汰 | `planner._is_blocking` / `_region_feasible` |
| 搬走的页必须落在**所有获选区间之外**的空闲页，且仍归原主 | `planner.plan_batch` 叶子可行性校验 + `store.confirm_plan` |
| 优化目标：先最大化满足申请数，同样多时最少搬页，且受搬页上限约束 | DFS 带回剪穷举（每批 ≤6，规模可控） |
| 试算期间普通页照常申请/释放 | `POST /pages/allocate`、`POST /pages/free` 不锁计划 |
| 确认时计划依赖页若已变动，整批退回（HTTP 409）并提示重算 | `store.confirm_plan` 快照逐页比对 |
| 确认通过则一次完成搬页与预留（同一把锁内原子提交） | `store.confirm_plan` |
| 确认可填 `startup_wait_seconds`（正整数），从确认成功起计时；不填照旧 | `store.confirm_plan` 记录 `confirmed_at/deadline_at` |
| 每台获选虚拟机凭计划号+虚拟机号上报启动；首次须在到期前 | `POST /plans/{id}/vms/{vm_id}/boot`、`store.report_boot` |
| 已成功的上报重试仍返回成功（幂等），其预留继续有效 | `store.report_boot` 的 `retry_count` 分支 |
| 到期只回收**未成功上报**虚拟机所占整段；搬走的普通页留在目的地 | `store._sweep_due_plans` |
| 回收是懒触发：到期后首次普通页申请、台账查询或大页试算即生效 | `allocate/state_view/create_plan/free/report_boot` 入口先 sweep |
| 迟到上报、旧回收操作都不能动已重新分配的页 | sweep 只释放仍 `reserved` 且归属该 VM 的页，`deadline_swept` 幂等 |
| 有期限计划可查各台启动状态（`pending/started/reclaimed`） | 计划视图 `startup.boot_status` |

状态用 `state_version` 乐观版本号跟踪：任何成功的台账变更（普通申请/释放、
确认提交、台账重置）都会让版本号 +1。试算时对计划依赖的每一页保存快照，
确认时逐页比对 `owner / movable / reserved`，任一不同即冲突。

## 目录结构

```
app/
  planner.py   # 纯函数规划器：对齐枚举、DFS 搜索、搬页落地约束
  store.py     # 线程安全内存存储、版本号、计划生命周期、确认提交、启动回收
  main.py      # FastAPI 路由与 pydantic 校验
tests/
  test_planner.py       # 规划器单元测试（16 个）
  test_api.py           # API 集成测试（7 个，httpx ASGI 驱动）
  test_boot_reclaim.py  # 启动上报与到期回收集成测试（12 个，注入虚拟时钟）
scripts/demo.sh         # 纯 curl 端到端演示（含启动/回收流程）
Dockerfile
docker-compose.yml
requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000，交互文档在 /docs
```

> 台账是**进程内内存存储**，compose 固定单 uvicorn worker；多 worker 会各自持有
> 独立状态。重启容器即清空。

不用 Docker 时的本地启动方式：

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 可运行的 API 请求

完整脚本见 `scripts/demo.sh`（服务起来后直接 `./scripts/demo.sh`）。核心请求：

### 1. 录入物理页台账

```bash
curl -X POST http://localhost:8000/admin/pages \
  -H 'Content-Type: application/json' \
  -d '{"pages": [
    {"pfn": 0, "owner": "db", "movable": false},
    {"pfn": 1, "owner": "db", "movable": false},
    {"pfn": 2, "owner": "app-x", "movable": true},
    {"pfn": 3},
    {"pfn": 4}
  ]}'
```

### 2. 批量试算

```bash
curl -X POST http://localhost:8000/plans \
  -H 'Content-Type: application/json' \
  -d '{
    "move_budget": 2,
    "requests": [
      {"vm_id": "vm-a", "size": 4},
      {"vm_id": "vm-b", "size": 2},
      {"vm_id": "vm-c", "size": 2}
    ]
  }'
```

返回 `satisfied`（获选区间）、`moves`（搬页清单：源页/原主/目的地）、
`unsatisfied`（未满足申请及原因 `no_feasible_region` 或 `move_budget_exceeded`）。

### 3. 试算期间普通页申请/释放

```bash
curl -X POST http://localhost:8000/pages/allocate \
  -H 'Content-Type: application/json' -d '{"owner": "job-1", "pfn": 14}'
curl -X POST http://localhost:8000/pages/free \
  -H 'Content-Type: application/json' -d '{"pfn": 14}'
```

### 4. 确认（冲突则 409 整批退回）

```bash
# 不带请求体：与旧行为一致，确认后无到期回收
curl -X POST http://localhost:8000/plans/<plan_id>/confirm

# 带启动等待秒数（正整数）：从确认成功这一刻起计时
curl -X POST http://localhost:8000/plans/<plan_id>/confirm \
  -H 'Content-Type: application/json' \
  -d '{"startup_wait_seconds": 30}'
```

冲突响应体 `detail.conflicts` 给出每一页的试算快照与当前值；释放侵入页后
重新 `POST /plans` 拿新计划再确认即可。确认响应里的 `startup` 段给出
`confirmed_at / deadline_at / deadline_due` 以及每台获选虚拟机的 `boot_status`。

### 5. 虚拟机启动上报与到期回收

```bash
# 每台获选虚拟机凭计划号 + 虚拟机号上报；首次必须在到期前
curl -X POST http://localhost:8000/plans/<plan_id>/vms/vm-a/boot
# 已成功的上报可任意重试：仍返回 200，retry_count 累加，预留继续有效
```

- 首次上报晚于 `deadline_at` 返回 **409**，其预留整段已（或将）被回收；
- 到期回收是**懒触发**：到期后的首次普通页申请（`/pages/allocate`）、
  台账查询（`GET /state`）或大页试算（`POST /plans`）都会先执行 sweep，
  之后看到的就是回收后的台账；
- sweep 只把未上报虚拟机**仍处于预留状态**的整段页置为空闲；确认时搬走的
  普通页留在目的地不动；已经被重新分配的页也不会被迟到上报或旧回收改写；
- 全部虚拟机都按期上报时，计划保持 `confirmed`，无任何页被回收。

### 其他端点

| 方法/路径 | 作用 |
| --- | --- |
| `GET /health` | 健康检查 |
| `GET /state` | 查看全部物理页与当前版本号（先做到期回收） |
| `GET /plans` / `GET /plans/{id}` | 计划列表/详情（含 `startup.boot_status`） |
| `POST /plans/{id}/cancel` | 取消待确认计划 |
| `POST /plans/{id}/vms/{vm_id}/boot` | 虚拟机启动上报（404：计划/VM 不存在；409：状态不对或迟到） |

## 实测结果

实测环境无 Docker，使用与镜像相同的 Python 3.11 + 锁定依赖版本，直接跑
uvicorn 验证；测试与演示均可在容器内原样复现。

### 单元/集成测试

```
$ python3 -m unittest discover -s tests
...................................
Ran 35 tests in 0.49s
OK
```

覆盖：对齐枚举、固定页阻挡、已预留页阻挡、预算剪枝、同等满足数下少搬页优先、
区间重叠不重复分配、搬页目的地必须在获选区间之外（无处落地时降级次优组合）、
6 台上限与 422 校验、确认冲突 409 整批退回、重算后提交、预留页/取消/顶替状态机；
以及启动期限计时、各台启动状态查询、按期上报与重试幂等、到期懒回收的三个
触发点、迟到上报 409、回收页重新分配后不被旧回收/迟到上报改写、全部按期
上报不回收、未填期限确认照旧、搬页目的地普通页回收后留在原地。

### 端到端演示（`scripts/demo.sh` 实跑摘要）

前半段（16 页混合台账、5 台申请）维持原流程：试算、试算期间普通申请/释放、
冲突确认 409、重算确认 200、第 7 台 422。新增第 10–14 步在独立 8 页台账上演示：

- 两台 2 页申请以 `startup_wait_seconds=2` 确认，`startup.boot_status` 均为
  `pending`，`deadline_at = confirmed_at + 2`；
- vm-a 到期前上报成功，重复上报仍 200 且 `retry_count=1`，其 `[0,2)` 预留保留；
- 等待越过到期时刻后，vm-b 的迟到上报先触发回收再返回 **409**；计划变为
  `expired`，vm-b 状态 `reclaimed`，`detail.reclaim.reclaimed_vms` 记录
  `freed_pfns=[2,3]`，两页变为空闲可移动页；
- 在回收出的 pfn2 上普通申请给 `new-job` 成功；再次到期后 pfn2 仍归 `new-job`，
  证明旧回收操作与迟到上报都动不了已重新分配的页；
- 不带请求体确认的计划无 `deadline_at`，对其上报启动返回 **409**，时间流逝
  也不触发回收。

## 设计取舍与余项

- 规划器用 DFS 穷举而非整数规划：每批 ≤6 个申请、候选区间数量小，穷举可在
  毫秒级给出确定最优解，且便于实现“满足数优先、搬页数其次”的字典序 tie-break。
- 搬页目的地按 pfn 升序选取区间外空闲页，保证结果可复现；未模拟真实 NUMA/
  cache 亲和性。
- 到期回收采用**懒触发**而非后台定时器：不依赖事件循环线程，所有入口在同一把
  锁内先 sweep 再处理业务，回收与申请天然原子，单 worker 模型下无竞态；代价是
  没有任何请求时，过期页不会在物理上提前归还（首次请求时即一致）。
- 时钟默认取 `time.time()`（墙上时间），`PageStore(clock=...)` 可注入虚拟时钟，
  测试无需真实等待即可覆盖到期边界；“首次上报须在到期前”实现为
  `now < deadline_at`，恰好等于到期时刻即判迟到。
- 数据仅存内存，重启即失；如需持久化可在 `store.py` 背后接数据库，规划器
  本身是纯函数，不需要改动。
- 单进程单 worker 模型；横向扩展需要把台账迁到共享存储并加重试/分布式锁。
