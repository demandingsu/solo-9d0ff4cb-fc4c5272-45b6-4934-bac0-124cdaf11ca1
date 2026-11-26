#!/usr/bin/env bash
# 端到端演示：录入 -> 报实发 -> 查留车指令（含待核与取舍）。
# 用法: BASE_URL=http://127.0.0.1:8000 ./examples/demo.sh
set -euo pipefail
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"

show() { python3 -m json.tool; }

echo "== 清空当晚（幂等） =="
curl -sS -X DELETE "$BASE_URL/api/night?force=true" | show

echo "== 场景 A：3 趟车 / 2 条接驳，G1001 已实发 72 =="
curl -sS -X PUT "$BASE_URL/api/night" -H 'Content-Type: application/json' -d '{
  "trips": [
    {"trip_id": "G1001", "planned_departure": 60, "latest_departure": 75},
    {"trip_id": "G2001", "planned_departure": 68, "latest_departure": 120},
    {"trip_id": "G3001", "planned_departure": 100, "latest_departure": 130}
  ],
  "connections": [
    {"connection_id": "C1", "from_trip_id": "G1001", "to_trip_id": "G2001", "min_transfer_minutes": 10},
    {"connection_id": "C2", "from_trip_id": "G2001", "to_trip_id": "G3001", "min_transfer_minutes": 25}
  ]
}' > /dev/null

echo "-- G1001 首次报实发 72 --"
curl -sS -X POST "$BASE_URL/api/trips/G1001/actual" -H 'Content-Type: application/json' -d '{"minute": 72}' | show

echo "-- G1001 重复上报 99（应保留 72） --"
curl -sS -X POST "$BASE_URL/api/trips/G1001/actual" -H 'Content-Type: application/json' -d '{"minute": 99}' | show

echo "-- 当前时刻 70：两趟待发都被安排来接上 --"
curl -sS "$BASE_URL/api/dispatch?current_minute=70" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps({k:d[k] for k in ("current_minute","actual_departures","kept_connection_ids","unkept_connection_ids","review_connection_ids","overdue_trip_ids","total_delay_minutes")}, ensure_ascii=False, indent=2)); print(json.dumps([{k:t[k] for k in ("trip_id","status","earliest_departure","suggested_departure")} for t in d["trips"]], ensure_ascii=False, indent=2))'

echo
echo "== 场景 B：接驳取舍（保住 C2，放弃 C1；总晚点 0） =="
curl -sS -X PUT "$BASE_URL/api/night?force=true" -H 'Content-Type: application/json' -d '{
  "trips": [
    {"trip_id": "A", "planned_departure": 10, "latest_departure": 100},
    {"trip_id": "B", "planned_departure": 20, "latest_departure": 100},
    {"trip_id": "C", "planned_departure": 30, "latest_departure": 100}
  ],
  "connections": [
    {"connection_id": "C1", "from_trip_id": "A", "to_trip_id": "B", "min_transfer_minutes": 20},
    {"connection_id": "C2", "from_trip_id": "B", "to_trip_id": "C", "min_transfer_minutes": 10}
  ]
}' > /dev/null
curl -sS -X POST "$BASE_URL/api/trips/C/actual" -H 'Content-Type: application/json' -d '{"minute": 30}' > /dev/null
curl -sS "$BASE_URL/api/dispatch?current_minute=0" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps({k:d[k] for k in ("kept_connection_ids","unkept_connection_ids","total_delay_minutes")}, ensure_ascii=False)); print(json.dumps([{k:c[k] for k in ("connection_id","status","gap_minutes","slack_minutes")} for c in d["connections"]], ensure_ascii=False))'

echo
echo "== 场景 C：过了最晚仍未实发 -> 车与相关接驳待核 =="
curl -sS -X PUT "$BASE_URL/api/night?force=true" -H 'Content-Type: application/json' -d '{
  "trips": [
    {"trip_id": "G1001", "planned_departure": 60, "latest_departure": 75},
    {"trip_id": "G2001", "planned_departure": 68, "latest_departure": 120},
    {"trip_id": "G3001", "planned_departure": 100, "latest_departure": 130}
  ],
  "connections": [
    {"connection_id": "C1", "from_trip_id": "G1001", "to_trip_id": "G2001", "min_transfer_minutes": 10},
    {"connection_id": "C2", "from_trip_id": "G2001", "to_trip_id": "G3001", "min_transfer_minutes": 25}
  ]
}' > /dev/null
curl -sS "$BASE_URL/api/dispatch?current_minute=80" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps({k:d[k] for k in ("overdue_trip_ids","review_connection_ids","kept_connection_ids","unkept_connection_ids","total_delay_minutes")}, ensure_ascii=False)); print(json.dumps([{k:t[k] for k in ("trip_id","status","earliest_departure","suggested_departure")} for t in d["trips"]], ensure_ascii=False))'

echo
echo "== 场景 D：超出窗口的实发照实保留（G1001 实发 140 > 最晚 75） =="
curl -sS -X POST "$BASE_URL/api/trips/G1001/actual" -H 'Content-Type: application/json' -d '{"minute": 140}' | show
curl -sS "$BASE_URL/api/dispatch?current_minute=80" \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps({k:d[k] for k in ("overdue_trip_ids","review_connection_ids","kept_connection_ids","unkept_connection_ids","total_delay_minutes")}, ensure_ascii=False)); print(json.dumps([{k:t[k] for k in ("trip_id","status","suggested_departure","outside_plan_window")} for t in d["trips"]], ensure_ascii=False))'
