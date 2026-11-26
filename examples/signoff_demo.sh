#!/usr/bin/env bash
# 夜班签单端到端演示：
#   录入班表 -> 交错报实发/签单（含整单退回）-> 重复签单返回原号
#   -> 停运车补报实发（只记首次 + 实发附记，结论照旧）
#   -> 清空后查原单 -> 重录后同号车次上报不串旧单。
#
# 用法: BASE_URL=http://127.0.0.1:8000 ./examples/signoff_demo.sh
set -euo pipefail
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
J() { python3 -m json.tool; }

# 从 stdin 的 JSON 里抽取关键字段（不依赖 jq），支持 a.0.b 下标。
pick() {
  python3 -c '
import json,sys
d=json.load(sys.stdin)
keys=sys.argv[1:]
out={}
for k in keys:
    cur=d
    ok=True
    for part in k.split("."):
        if isinstance(cur,dict) and part in cur:
            cur=cur[part]
        elif isinstance(cur,list) and part.isdigit() and int(part) < len(cur):
            cur=cur[int(part)]
        else:
            ok=False; break
    if ok: out[k]=cur
print(json.dumps(out,ensure_ascii=False,indent=2))
' "$@"
}

echo "== 0. 清空当晚（幂等） =="
curl -sS -X DELETE "$BASE_URL/api/night?force=true" | pick deleted

echo
echo "== 1. 录入 3 车 2 接驳 =="
curl -sS -X PUT "$BASE_URL/api/night" -H 'Content-Type: application/json' -d '{
  "trips": [
    {"trip_id": "G1001", "planned_departure": 60, "latest_departure": 90},
    {"trip_id": "G1002", "planned_departure": 65, "latest_departure": 95},
    {"trip_id": "G2001", "planned_departure": 80, "latest_departure": 120}
  ],
  "connections": [
    {"connection_id": "C1", "from_trip_id": "G1001", "to_trip_id": "G2001", "min_transfer_minutes": 15},
    {"connection_id": "C2", "from_trip_id": "G1002", "to_trip_id": "G2001", "min_transfer_minutes": 30}
  ]
}' > /dev/null && echo "night put ok"

echo
echo "== 2. 先给 G1001 报实发 72 =="
curl -sS -X POST "$BASE_URL/api/trips/G1001/actual" -H 'Content-Type: application/json' \
  -d '{"minute": 72}' | pick trip_id created actual_departure

echo
echo "== 3. 第一次签单故意出错：G1001 已有实发却又报停运（两项都有），"
echo "      G1002/G2001 无结果（缺少结果），G9 是班表外车次 =="
curl -sS -w '\nHTTP_STATUS=%{http_code}\n' -X POST "$BASE_URL/api/signoffs" \
  -H 'Content-Type: application/json' \
  -d '{"suspended_trip_ids": ["G1001", "G9"]}' \
  | python3 -c 'import sys; s=sys.stdin.read(); body,_,status=s.rpartition("\nHTTP_STATUS="); import json; d=json.loads(body); print("HTTP_STATUS="+status.strip()); print(json.dumps({k:d.get(k) for k in ("missing_trip_ids","both_trip_ids","unknown_trip_ids","message")}, ensure_ascii=False, indent=2))'

echo
echo "== 4. 再给 G2001 报实发 80（与签单交错）；C1 间隔 8 < 15 将判失接 =="
curl -sS -X POST "$BASE_URL/api/trips/G2001/actual" -H 'Content-Type: application/json' \
  -d '{"minute": 80}' | pick trip_id created actual_departure

echo
echo "== 5. 正式签单：G1002 确认停运 =="
SIGN_JSON="$(curl -sS -X POST "$BASE_URL/api/signoffs" -H 'Content-Type: application/json' \
  -d '{"suspended_trip_ids": ["G1002"], "operator": "station-li", "note": "construction"}')"
echo "$SIGN_JSON" | pick sheet_id sheet_code created actual_trip_ids suspended_trip_ids kept_connection_ids missed_connection_ids suspended_connection_ids
SID="$(echo "$SIGN_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["sheet_id"])')"
echo "SID=$SID"

echo
echo "== 6. 再签一次（body 甚至不同）：应返回原单号、created=false =="
curl -sS -X POST "$BASE_URL/api/signoffs" -H 'Content-Type: application/json' \
  -d '{"suspended_trip_ids": ["NO-MATTER"]}' \
  | pick sheet_id created already_signed

echo
echo "== 7. 停运车 G1002 补报实发 96（首次）：回带附记 =="
curl -sS -X POST "$BASE_URL/api/trips/G1002/actual" -H 'Content-Type: application/json' \
  -d '{"minute": 96}' \
  | pick trip_id created actual_departure sheet_id message

echo
echo "== 8. G1002 再报 120：只记首次，仍保留 96 =="
curl -sS -X POST "$BASE_URL/api/trips/G1002/actual" -H 'Content-Type: application/json' \
  -d '{"minute": 120}' | pick trip_id created actual_departure

echo
echo "== 9. 凭单号查单：附记 96 可见；G1002 结论仍 suspended，C2 仍列停运接驳 =="
curl -sS "$BASE_URL/api/signoffs/$SID" | python3 -c '
import json,sys
d=json.load(sys.stdin)
t=next(x for x in d["trips"] if x["trip_id"]=="G1002")
c2=next(x for x in d["connections"] if x["connection_id"]=="C2")
print(json.dumps({
  "sheet_id": d["sheet_id"],
  "G1002_result": t["result"],
  "G1002_issued_actual": t["actual_departure"],
  "G1002_supplementary_actual": t["supplementary_actual"],
  "annotation_minute": (t.get("annotation") or {}).get("minute"),
  "C2_verdict": c2["verdict"],
  "suspended_connection_ids": d["suspended_connection_ids"],
  "missed_connection_ids": d["missed_connection_ids"],
  "annotations_count": len(d["annotations"]),
}, ensure_ascii=False, indent=2))'

echo
echo "== 10. 清空班表后，旧单与附记仍可凭单号查询 =="
curl -sS -X DELETE "$BASE_URL/api/night?force=true" | pick deleted
curl -sS "$BASE_URL/api/signoffs/$SID" \
  | pick sheet_id suspended_trip_ids annotations.0.minute

echo
echo "== 11. 重录同号车次（时刻不同），并对新班表 G1002 报实发 211 =="
curl -sS -X PUT "$BASE_URL/api/night?force=true" -H 'Content-Type: application/json' -d '{
  "trips": [
    {"trip_id": "G1001", "planned_departure": 200, "latest_departure": 260},
    {"trip_id": "G1002", "planned_departure": 210, "latest_departure": 260},
    {"trip_id": "G2001", "planned_departure": 230, "latest_departure": 300}
  ],
  "connections": []
}' > /dev/null && echo "rerecord ok"
curl -sS -X POST "$BASE_URL/api/trips/G1002/actual" -H 'Content-Type: application/json' \
  -d '{"minute": 211}' | pick trip_id created actual_departure annotation

echo
echo "== 12. 旧单不受同号上报影响：快照时刻 65、附记仍 96 =="
curl -sS "$BASE_URL/api/signoffs/$SID" | python3 -c '
import json,sys
d=json.load(sys.stdin)
t=next(x for x in d["trips"] if x["trip_id"]=="G1002")
print(json.dumps({
  "old_sheet_id": d["sheet_id"],
  "snapshot_planned_departure": t["planned_departure"],
  "result": t["result"],
  "supplementary_actual": t["supplementary_actual"],
}, ensure_ascii=False, indent=2))'

echo
echo "== 13. 旧单的单级补报入口现在应 409（不串写） =="
curl -sS -o /dev/null -w 'supplement_old_sheet_http=%{http_code}\n' \
  -X POST "$BASE_URL/api/signoffs/$SID/supplements" \
  -H 'Content-Type: application/json' -d '{"trip_id":"G1002","minute":212}'

echo
echo "== 14. 新班表签单（G1001/G2001 停运，G1002 已实发）得到新单号 =="
curl -sS -X POST "$BASE_URL/api/signoffs" -H 'Content-Type: application/json' \
  -d '{"suspended_trip_ids": ["G1001", "G2001"]}' \
  | pick sheet_id created actual_trip_ids suspended_trip_ids

echo
echo "DEMO DONE"
