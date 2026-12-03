#!/usr/bin/env python3
"""井深核对端到端演示脚本：对已启动的 API 走一遍完整业务剧情。

用法（先启动服务，例如）：
    CORE_DB_PATH=/tmp/demo-core.db PYTHONUSERBASE=/tmp/pyuser \
        python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000 &
    python3 scripts/demo_depth_check.py --base-url http://127.0.0.1:8000

剧情（整数厘米，半开区间；缺失上下限含端点）：
  回次 R-DEMO：深度 [1000,1480)，进尺 480；4 个旧箱各原长 100，
  闭合所需箱间缺失总长 G=80，三个箱间 g0+g1+g2=80。
  v1 范围 g0∈[0,30]、g1∈[30,50]、g2∈[0,80]。
  样品 1（K-02 旧 [0,10)，拟报 [1130,1150)）要求 g0∈[30,40]；
  样品 2（K-03 旧 [0,10)，拟报 [1250,1265)）要求 g0+g1∈[50,55]。
  两项单独都可行；合并后与 v1 的 g1≥30 冲突。更正 v2 放宽 g1 后对齐。
"""
from __future__ import annotations

import argparse
import json
import sys

import httpx

V1_GAPS = [
    {"low_cm": 0, "high_cm": 30},
    {"low_cm": 30, "high_cm": 50},
    {"low_cm": 0, "high_cm": 80},
]
V2_GAPS = [
    {"low_cm": 0, "high_cm": 30},
    {"low_cm": 0, "high_cm": 50},
    {"low_cm": 0, "high_cm": 80},
]
BOXES = [{"old_box_no": f"K-0{i}", "length_cm": 100} for i in range(1, 5)]
S1 = {"old_box_no": "K-02", "old_start_cm": 0, "old_end_cm": 10,
      "report_start_cm": 1130, "report_end_cm": 1150}
S2 = {"old_box_no": "K-03", "old_start_cm": 0, "old_end_cm": 10,
      "report_start_cm": 1250, "report_end_cm": 1265}


def step(title: str) -> None:
    print("\n" + "=" * 72)
    print("▶ " + title)
    print("=" * 72)


def show(resp: httpx.Response, *, ok_status=(200, 201)) -> dict:
    try:
        body = resp.json()
    except json.JSONDecodeError:
        body = {"raw": resp.text}
    print(f"HTTP {resp.status_code}")
    print(json.dumps(body, ensure_ascii=False, indent=2))
    if resp.status_code not in ok_status:
        raise SystemExit(f"演示在 HTTP {resp.status_code} 处中止：{resp.text[:500]}")
    return body


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--round-no", default="R-DEMO-017")
    args = ap.parse_args()
    base = args.base_url.rstrip("/")

    with httpx.Client(base_url=base, timeout=20) as cli:
        step("0. 健康检查与 /docs")
        show(cli.get("/healthz"))
        docs = cli.get("/docs")
        print(f"GET /docs -> HTTP {docs.status_code}（Swagger UI 可交互演示）")
        spec = cli.get("/openapi.json").json()
        depth_paths = [p for p in spec["paths"] if "/depth-check" in p]
        print("井深核对端点：")
        for p in depth_paths:
            print("  ", ", ".join(m.upper() for m in spec["paths"][p]), p)

        step("1. 录入回次范围 v1（起止深度 + 出芯有序旧箱 + 箱间缺失上下限）")
        r = show(cli.post("/depth-check/rounds", json={
            "round_no": args.round_no, "start_cm": 1000, "end_cm": 1480,
            "boxes": BOXES, "gaps": V1_GAPS}))
        assert r["version"] == 1 and r["required_gap_cm"] == 80

        step("2. 单项样品 1 开单（单独可行）：返回缺失分配与样品深度")
        b1 = show(cli.post("/depth-check/sheets", json={
            "sheet_no": "CK-DEMO-S1", "round_no": args.round_no, "items": [S1]}))
        assert b1["gap_lengths_cm"] == [30, 30, 20]
        assert (b1["samples"][0]["depth_start_cm"],
                b1["samples"][0]["depth_end_cm"]) == (1130, 1140)

        step("3. 单项样品 2 开单（单独可行，分配与样品 1 不同）")
        b2 = show(cli.post("/depth-check/sheets", json={
            "sheet_no": "CK-DEMO-S2", "round_no": args.round_no, "items": [S2]}))
        assert b2["gap_lengths_cm"] == [0, 50, 30]
        assert (b2["samples"][0]["depth_start_cm"],
                b2["samples"][0]["depth_end_cm"]) == (1250, 1260)

        step("4. 两项合并提交整单：同一套分配不存在 -> 400 结构化冲突（核对单不保存）")
        resp = cli.post("/depth-check/sheets", json={
            "sheet_no": "CK-DEMO-BOTH", "round_no": args.round_no,
            "items": [S1, S2]})
        conflict = resp.json()
        print(f"HTTP {resp.status_code}")
        print(json.dumps(conflict, ensure_ascii=False, indent=2))
        assert resp.status_code == 400
        assert conflict["status"] == "conflict" and conflict["conflict_item"] == 2
        assert all(x["feasible_alone"] for x in conflict["solo"])
        assert cli.get("/depth-check/sheets/CK-DEMO-BOTH").status_code == 404
        print(">>> 结论：两项样品各自都能对齐，但 v1 范围下没有同一套缺失分配"
              "能同时容纳（g0 被样品1钉在30，样品2要求 g1≤25，而 v1 要求 g1≥30）。")

        step("5. 更正缺失范围：g1 下限 30 -> 0（新生效版本 v2，v1 快照保留）")
        v2 = show(cli.post(
            f"/depth-check/rounds/{args.round_no}/corrections",
            json={"start_cm": 1000, "end_cm": 1480, "boxes": BOXES, "gaps": V2_GAPS}))
        assert v2["version"] == 2

        step("6. 复查旧单 CK-DEMO-S1：按当前生效的 v2 重新求解，给出当前可行分配")
        recheck = show(cli.get("/depth-check/sheets/CK-DEMO-S1/recheck"))
        assert recheck["usable"] is True
        assert (recheck["saved_range_version"], recheck["current_range_version"]) == (1, 2)
        assert recheck["gap_lengths_cm"] == [30, 0, 50]
        print(">>> 旧单开单时快照分配为 [30,30,20]；按当前 v2 的可行分配为 [30,0,50]。")

        step("7. 更正后重新提交整单 CK-DEMO-BOTH-V2：保存核对单")
        ok = show(cli.post("/depth-check/sheets", json={
            "sheet_no": "CK-DEMO-BOTH-V2", "round_no": args.round_no,
            "items": [S1, S2]}))
        assert ok["range_version"] == 2
        assert ok["gap_lengths_cm"] == [30, 20, 30]
        print("\n" + "#" * 72)
        print("演示完成：冲突诊断 -> 范围更正 -> 旧单复查/整单开单全部符合预期。")
        print("在浏览器打开 http://127.0.0.1:8000/docs 可对所有端点交互式试调。")
        print("#" * 72)
    return 0


if __name__ == "__main__":
    sys.exit(main())
