"""井深核对并发自测：更正范围与开单交错提交。

真实拉起 uvicorn + 多线程 httpx 碰撞 SQLite 写锁，验证：
- 更正版本连续递增、每次更正都是一份完整范围；
- 每张核对单保存时只引用当时一份已生效范围（range_id/version 快照），
  其返回分配严格满足所钉版本的上下限与闭合约束；
- 交错过程中无 5xx、无半版本读取。
"""
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    db_dir = tmp_path_factory.mktemp("depth-conc")
    db_path = db_dir / "depth_conc.db"
    port = _free_port()
    env = os.environ.copy()
    env["CORE_DB_PATH"] = str(db_path)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(REPO_ROOT), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            if httpx.get(base + "/healthz", timeout=1).status_code == 200:
                break
        except httpx.TransportError:
            time.sleep(0.2)
    else:
        proc.terminate()
        out = proc.stdout.read() if proc.stdout else ""
        pytest.fail(f"server did not start:\n{out}")
    yield base
    proc.terminate()
    proc.wait(timeout=10)


BOXES = [{"old_box_no": f"DC-{i}", "length_cm": 100} for i in range(1, 5)]
# 两套都满足闭合 G=80 的间隙范围，交替更正
GAPS_A = [{"low_cm": 0, "high_cm": 40},
          {"low_cm": 0, "high_cm": 40},
          {"low_cm": 0, "high_cm": 40}]
GAPS_B = [{"low_cm": 10, "high_cm": 30},
          {"low_cm": 20, "high_cm": 60},
          {"low_cm": 0, "high_cm": 40}]


def _spec(gaps):
    return {"start_cm": 0, "end_cm": 480, "boxes": BOXES, "gaps": gaps}


def test_corrections_and_sheets_interleave_each_sheet_pins_one_version(server):
    base = server
    r = httpx.post(base + "/depth-check/rounds",
                   json={"round_no": "RCONC", **_spec(GAPS_A)}, timeout=15)
    assert r.status_code == 201, r.text

    n_corrections = 6
    n_sheets = 24

    def correct(i):
        gaps = GAPS_B if i % 2 == 0 else GAPS_A
        return httpx.post(base + "/depth-check/rounds/RCONC/corrections",
                          json=_spec(gaps), timeout=20)

    def open_sheet(i):
        # 样品在 0 号箱箱首 [0,10)，P0 恒为 0，任何版本下都落入 [0,20)
        return httpx.post(base + "/depth-check/sheets", json={
            "sheet_no": f"CK-CONC-{i:03d}",
            "round_no": "RCONC",
            "items": [{"old_box_no": "DC-1", "old_start_cm": 0, "old_end_cm": 10,
                       "report_start_cm": 0, "report_end_cm": 20}],
        }, timeout=20)

    with ThreadPoolExecutor(max_workers=10) as pool:
        corr_futs = [pool.submit(correct, i) for i in range(n_corrections)]
        sheet_futs = [pool.submit(open_sheet, i) for i in range(n_sheets)]
        corr_resp = [f.result() for f in corr_futs]
        sheet_resp = [f.result() for f in sheet_futs]

    # 所有交错请求都得到确定性结果，不允许 5xx
    assert all(r.status_code < 500 for r in corr_resp + sheet_resp), \
        [r.text for r in corr_resp + sheet_resp if r.status_code >= 500]
    assert all(r.status_code == 201 for r in corr_resp), \
        [r.text for r in corr_resp if r.status_code != 201]
    assert all(r.status_code == 201 for r in sheet_resp), \
        [r.text for r in sheet_resp if r.status_code != 201]

    # 版本连续：v1 初始 + 6 次更正 -> 当前 v7
    cur = httpx.get(base + "/depth-check/rounds/RCONC", timeout=10).json()
    assert cur["version"] == 1 + n_corrections
    versions = {v: httpx.get(
        base + f"/depth-check/rounds/RCONC/versions/{v}", timeout=10).json()
        for v in range(1, cur["version"] + 1)}
    assert len(versions) == cur["version"]

    # 每张单：钉住的版本存在且 range_id 一致；分配满足所钉版本的界与闭合；
    # 样品深度完整落入拟报段。
    for resp in sheet_resp:
        sheet = resp.json()
        v = sheet["range_version"]
        pinned = versions[v]
        assert sheet["range_id"] == pinned["range_id"]
        assert sheet["round_no"] == "RCONC"
        assert len(sheet["gap_lengths_cm"]) == 3
        # 与快照版本的上下限逐项一致（gaps 段由开单时范围行读出）
        for g_out, g_spec in zip(sheet["gaps"], pinned["gaps"]):
            assert g_out["low_cm"] == g_spec["low_cm"]
            assert g_out["high_cm"] == g_spec["high_cm"]
            assert g_spec["low_cm"] <= g_out["length_cm"] <= g_spec["high_cm"]
        # 闭合：各箱原长 + 各缺失 = 进尺 480
        assert sum(sheet["box_lengths_cm"]) + sum(sheet["gap_lengths_cm"]) == 480
        for s in sheet["samples"]:
            assert s["report_start_cm"] <= s["depth_start_cm"]
            assert s["depth_end_cm"] <= s["report_end_cm"]

    # 旧单按当前版本复查仍全部可用（样品约束与版本无关地恒成立）
    for i in range(n_sheets):
        rr = httpx.get(base + f"/depth-check/sheets/CK-CONC-{i:03d}/recheck", timeout=15)
        assert rr.status_code == 200, rr.text
        assert rr.json()["usable"] is True
