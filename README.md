# 末班接驳调度 API

FastAPI + SQLite。录入一晚最多 10 趟车、12 条接驳；报实发（只记首次）；
按当前时刻查留车指令。所有时刻都是“当晚起算的整数分钟”。

## 启动

```bash
docker compose up --build -d
```

打开 <http://127.0.0.1:8000/docs> 即可试报实发、查指令。数据落在命名卷
`lastbus-data`（SQLite 文件 `/data/lastbus.db`），容器重建不丢当晚记录。

健康检查：`GET /health`；compose 里的 healthcheck 会调用它。

本地不装 Docker 时也可直接跑（Python 3.11）：

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --port 8000
pytest
```

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `PUT` | `/api/night` | 整晚录入（覆盖式；已有实发时需 `?force=true`） |
| `GET` | `/api/night` | 查看班次、接驳、实发 |
| `DELETE` | `/api/night` | 清空；已有实发时需 `?force=true` |
| `POST` | `/api/trips/{trip_id}/actual` | 报实发，body `{"minute": 72}`，只记首次 |
| `GET` | `/api/dispatch?current_minute=70` | 查留车指令 |
| `GET` | `/health` | 健康检查 |

`examples/demo.sh` 用 curl 跑完“录入 → 首次/重复上报 → 正常排班 → 取舍 →
待核 → 超窗实发”的完整流程：

```bash
BASE_URL=http://127.0.0.1:8000 ./examples/demo.sh
```

## 规则落到实现上的对应

- **录入上限**：`NightIn` 用 `max_length=10/12`，超限返回 422；另外校验车次
  编号唯一、接驳两端必须是本晚已录入车次、同一对前后车不重复、
  `latest >= planned`。
- **待发窗口**：下界 `max(当前时刻, 计划时刻)`，上界始终是录入的最晚时刻。
  当前时刻恰好等于最晚时刻时仍算待发（还有最后一分钟可发）。
- **实发固定**：有实发的车不再移动，`earliest_departure` 返回 `null`，
  `suggested_departure` 就是实发值。实发即使早于计划、晚于最晚也照实保留，
  响应里用 `outside_plan_window` 标出，并在报实发时提示。
- **待核**：`当前时刻 > 最晚时刻` 且无实发 → 该车 `status="overdue"`、
  `suggested_departure=null`；与它相连的接驳（作为前车或后车）单独进入
  `review_connection_ids`，既不参与“保住”计数也不参与优化。其余接驳照常排。
- **只记首次**：`actual_departures.trip_id` 是主键，写入用 `INSERT OR IGNORE`，
  并发的重复上报只有一条生效；第二次起返回 `created=false` 并给出已保留下
  的值。
- **同一份实发快照**：`/api/dispatch` 在**一个** `BEGIN … COMMIT` 读事务里读完
  班次、接驳和实发，然后才计算；响应中的 `actual_departures`、每趟车的
  `actual_departure`、以及参与排班的实发值全部来自这一份快照，并附
  `actual_snapshot.digest`（实发内容的 SHA-256 前缀）供对账。写入走
  `BEGIN IMMEDIATE`，读不到未提交数据。
- **排序目标**：先最大化保住的接驳条数，同条数时最小化待发车总晚点
  `sum(建议时刻 - 计划时刻)`（已实发车不计晚点）。

## 算法

设每趟车发车时刻为变量，接驳 (前车→后车, w) 保住当且仅当
`d_后 - d_前 >= w`。全部是差分约束：

1. 枚举“希望保住”的接驳子集（≤12 条，最多 4096 个）。
2. 对每个子集，用多源最长路（Bellman-Ford 形式，最多 n 轮）求逐分量最小
   解；超出某车上限或出现正环即该子集不可行，跳过。
3. 用实际得到的时刻重新判定真正保住了哪些接驳（子集外的接驳可能也顺带
   满足），按 `(保住条数降序, 总晚点升序)` 取最优。

正确性：任一可行排班所满足的接驳集合，其最小解不会更晚、不会少保，因此
最优排班一定与某个子集的最小解等价，枚举不会漏解。4096 × 12 条约束的
计算量在毫秒级；实测最坏约 100 ms（10 趟车 / 12 条接驳，含 5 趟已实发）。

平局时再按待发车时刻序列、接驳编号排序，保证同一输入（哪怕接驳录入顺序
不同）给出完全一致的结果。

## 测试

```bash
pytest        # 44 个用例
```

- `tests/test_scheduler.py`：算法单元测试（窗口、实发固定、待核隔离、
  取舍、环、不可能接驳等）。
- `tests/test_scheduler_bruteforce.py`：固定样例 + 150 组随机样例与
  “穷举所有整数发车时刻”的对拍，校验字典序最优。
- `tests/test_api.py`：接口层（上限 422、语义校验、首次上报、超窗保留、
  迟发上报、待核、重录保护、快照 digest 等）。
- `tests/test_concurrency.py`：8 线程同时报同一趟车的实发只有一条生效；
  写线程持续写入时，多次查指令的实发快照始终自洽；事务回滚。
