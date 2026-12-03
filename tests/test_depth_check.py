"""井深核对功能自测：回次范围版本、单项可行/整单冲突、更正沿用与复查。

用临时 SQLite + FastAPI TestClient，不依赖外部服务。
数值场景与任务要求的“单项可行但整单冲突 → 更正后复查”一一对应：

回次 R1：深度 [1000, 1480)（进尺 480cm），4 个旧箱各原长 100cm，
闭合所需箱间缺失总长 G = 480 - 400 = 80cm，三个箱间 g0+g1+g2=80。

v1 量测范围：g0∈[0,30]、g1∈[30,50]、g2∈[0,80]（紧耦合）。
- 样品 1（K-02 旧 [0,10)，拟报 [1130,1150)）迫使 g0∈[30,40]；
- 样品 2（K-03 旧 [0,10)，拟报 [1250,1265)）迫使 P2=g0+g1∈[50,55]。
各自单独可行；合并后样品 1 把 g0 钉在 30，样品 2 又要求 g1≤25，
与 v1 的 g1≥30 冲突。更正 v2 把 g1 放宽到 [0,50] 后整单可对齐，
分配为 [30,20,30]。
"""
import sqlite3

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "depth.db"
    monkeypatch.setenv("CORE_DB_PATH", str(db_path))
    from app.core.db import init_db
    from app.main import app

    init_db(str(db_path))
    with TestClient(app) as c:
        c.db_path = str(db_path)  # type: ignore[attr-defined]
        yield c


V1_GAPS = [
    {"low_cm": 0, "high_cm": 30},
    {"low_cm": 30, "high_cm": 50},
    {"low_cm": 0, "high_cm": 80},
]
V2_GAPS = [
    {"low_cm": 0, "high_cm": 30},
    {"low_cm": 0, "high_cm": 50},   # 更正：放宽 g1 下限
    {"low_cm": 0, "high_cm": 80},
]
V3_GAPS = [
    {"low_cm": 0, "high_cm": 30},
    {"low_cm": 60, "high_cm": 70},  # 更正：反向收紧，旧单可能失效
    {"low_cm": 0, "high_cm": 80},
]
BOXES_4 = [{"old_box_no": f"K-0{i}"} for i in range(1, 5)]
BOXES_4_LENGTHS = [
    {"old_box_no": f"K-0{i}", "length_cm": 100} for i in range(1, 5)
]

S1 = {  # 第 1 项：K-02 箱首 10cm，拟报 [1130,1150)
    "old_box_no": "K-02", "old_start_cm": 0, "old_end_cm": 10,
    "report_start_cm": 1130, "report_end_cm": 1150,
}
S2 = {  # 第 2 项：K-03 箱首 10cm，拟报 [1250,1265)
    "old_box_no": "K-03", "old_start_cm": 0, "old_end_cm": 10,
    "report_start_cm": 1250, "report_end_cm": 1265,
}


def _round_payload(gaps=V1_GAPS, round_no="R1", boxes=None,
                   start=1000, end=1480):
    return {
        "round_no": round_no, "start_cm": start, "end_cm": end,
        "boxes": boxes if boxes is not None else BOXES_4_LENGTHS,
        "gaps": gaps,
    }


def _create_round(client, **kw):
    r = client.post("/depth-check/rounds", json=_round_payload(**kw))
    assert r.status_code == 201, r.text
    return r.json()


def _sheet(client, sheet_no, items, round_no="R1"):
    return client.post("/depth-check/sheets", json={
        "sheet_no": sheet_no, "round_no": round_no, "items": items})


# ---------- 范围录入与版本 ----------

def test_create_round_range_shape_and_queries(client):
    body = _create_round(client)
    assert body["round_no"] == "R1"
    assert body["version"] == 1
    assert body["advance_cm"] == 480
    assert body["total_box_length_cm"] == 400
    assert body["required_gap_cm"] == 80
    assert [b["pos"] for b in body["boxes"]] == [0, 1, 2, 3]
    assert [b["old_box_no"] for b in body["boxes"]] == ["K-01", "K-02", "K-03", "K-04"]
    assert all(b["length_source"] == "input" for b in body["boxes"])
    assert [g["between"] for g in body["gaps"]] == [
        ["K-01", "K-02"], ["K-02", "K-03"], ["K-03", "K-04"]]
    assert body["gaps"][1] == {"gap_index": 1, "between": ["K-02", "K-03"],
                               "low_cm": 30, "high_cm": 50}
    assert body["version_count"] == 1

    r = client.get("/depth-check/rounds/R1")
    assert r.status_code == 200 and r.json()["version"] == 1
    r = client.get("/depth-check/rounds")
    assert [x["round_no"] for x in r.json()["rounds"]] == ["R1"]
    assert client.get("/depth-check/rounds/R1/versions/1").status_code == 200
    assert client.get("/depth-check/rounds/R1/versions/2").status_code == 404
    assert client.get("/depth-check/rounds/NOPE").status_code == 404


def test_duplicate_round_create_is_409(client):
    _create_round(client)
    r = client.post("/depth-check/rounds", json=_round_payload())
    assert r.status_code == 409


def test_box_lengths_resolved_from_ledger_including_consumed(client):
    """旧箱省略 length_cm 时按台账汇总：已取走的岩芯仍计入原长。"""
    for i in range(1, 5):
        box = f"K-0{i}"
        r = client.post("/boxes/register", json={
            "box_no": box, "old_box_no": box, "length_cm": 100})
        assert r.status_code == 201, r.text
    # 从 K-02 箱首取走 [0,10)（化验样品已确认）
    r = client.post("/orders/confirm", json={
        "order_no": "O-CONSUMED",
        "items": [{"old_box_no": "K-02", "start_cm": 0, "end_cm": 10}]})
    assert r.status_code == 200, r.text

    body = _create_round(client, boxes=BOXES_4)  # 不传 length_cm
    by_label = {b["old_box_no"]: b for b in body["boxes"]}
    assert all(b["length_cm"] == 100 for b in body["boxes"])
    assert all(b["length_source"] == "ledger" for b in body["boxes"])
    assert by_label["K-02"]["length_cm"] == 100  # 余段 90 + 耗用 10


def test_range_closure_failure_on_create_saves_nothing(client):
    # 两箱各 100，进尺 250 -> 需缺失 50；唯一间隙上限仅 10
    payload = _round_payload(
        round_no="R-BAD", start=0, end=250,
        boxes=[{"old_box_no": "A", "length_cm": 100},
               {"old_box_no": "B", "length_cm": 100}],
        gaps=[{"low_cm": 0, "high_cm": 10}])
    r = client.post("/depth-check/rounds", json=payload)
    assert r.status_code == 400
    assert "无法与整回次对齐" in r.json()["detail"]
    assert client.get("/depth-check/rounds/R-BAD").status_code == 404
    assert client.get("/depth-check/rounds").json()["rounds"] == []


# ---------- 更正：失败沿用原范围，成功出新版本 ----------

def test_failed_correction_keeps_original_range(client):
    _create_round(client)
    bad = _round_payload(gaps=[
        {"low_cm": 0, "high_cm": 10},
        {"low_cm": 0, "high_cm": 10},
        {"low_cm": 0, "high_cm": 10}])
    r = client.post("/depth-check/rounds/R1/corrections", json=bad)
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert "原生效范围继续沿用" in detail
    # 当前仍是 v1，原 g1 下限 30 未变；v2 不存在
    cur = client.get("/depth-check/rounds/R1").json()
    assert cur["version"] == 1
    assert cur["gaps"][1]["low_cm"] == 30
    assert cur["gaps"][0]["high_cm"] == 30
    assert client.get("/depth-check/rounds/R1/versions/2").status_code == 404


def test_successful_correction_becomes_current_version_but_old_version_remains(client):
    _create_round(client)
    r = client.post("/depth-check/rounds/R1/corrections", json=_round_payload(gaps=V2_GAPS))
    assert r.status_code == 201, r.text
    assert r.json()["version"] == 2
    cur = client.get("/depth-check/rounds/R1").json()
    assert cur["version"] == 2
    assert cur["gaps"][1]["low_cm"] == 0      # 新范围
    v1 = client.get("/depth-check/rounds/R1/versions/1").json()
    assert v1["version"] == 1
    assert v1["gaps"][1]["low_cm"] == 30      # 旧快照原样保留


def test_correction_unknown_round_404(client):
    r = client.post("/depth-check/rounds/NOPE/corrections", json=_round_payload())
    assert r.status_code == 404


# ---------- 核心场景：单项可行、整单冲突、更正后对齐 ----------

def test_single_items_feasible_but_combined_conflicts(client):
    _create_round(client)

    # 单项 1：可保存，分配确定为 [30,30,20]，深度 [1130,1140)
    r1 = _sheet(client, "CK-S1", [S1])
    assert r1.status_code == 201, r1.text
    b1 = r1.json()
    assert b1["range_version"] == 1
    assert b1["gap_lengths_cm"] == [30, 30, 20]
    assert (b1["samples"][0]["depth_start_cm"],
            b1["samples"][0]["depth_end_cm"]) == (1130, 1140)
    # 分配满足该版上下限与闭合
    for g in b1["gaps"]:
        assert g["low_cm"] <= g["length_cm"] <= g["high_cm"]
    assert sum(b1["box_lengths_cm"]) + sum(b1["gap_lengths_cm"]) == 480

    # 单项 2：单独也可行，分配 [0,50,30]，深度 [1250,1260)
    r2 = _sheet(client, "CK-S2", [S2])
    assert r2.status_code == 201, r2.text
    b2 = r2.json()
    assert b2["gap_lengths_cm"] == [0, 50, 30]
    assert (b2["samples"][0]["depth_start_cm"],
            b2["samples"][0]["depth_end_cm"]) == (1250, 1260)

    # 整单合并：无同一套分配 -> 400 结构化冲突
    rc = _sheet(client, "CK-BOTH", [S1, S2])
    assert rc.status_code == 400, rc.text
    body = rc.json()
    assert body["status"] == "conflict"
    assert body["sheet_no"] == "CK-BOTH"
    assert body["range_version"] == 1
    assert body["conflict_item"] == 2
    assert body["closure_ok"] is True
    assert body["required_gap_cm"] == 80
    assert body["gap_sum_bounds"] == [30, 160]
    assert "第 2 项" in body["reason"]
    # 逐项试算：两项单独都可行 —— 正是“单项可行但整单冲突”
    assert len(body["solo"]) == 2
    assert all(x["feasible_alone"] is True for x in body["solo"])
    assert [x["item_seq"] for x in body["solo"]] == [1, 2]

    # 冲突单未保存
    assert client.get("/depth-check/sheets/CK-BOTH").status_code == 404

    # 试算端点给出同样结论但不落库、不抛 400
    rt = client.post("/depth-check/trial",
                     json={"sheet_no": "CK-TRIAL", "round_no": "R1", "items": [S1, S2]})
    assert rt.status_code == 200
    tb = rt.json()
    assert tb["feasible"] is False
    assert tb["result"] is None
    assert tb["conflict"]["conflict_item"] == 2
    assert all(x["feasible_alone"] for x in tb["conflict"]["solo"])
    assert client.get("/depth-check/sheets/CK-TRIAL").status_code == 404


def test_correction_then_combined_sheet_succeeds(client):
    _create_round(client)
    rc = _sheet(client, "CK-BOTH", [S1, S2])
    assert rc.status_code == 400  # v1 整单冲突

    # 更正缺失范围（放宽 g1）
    corr = client.post("/depth-check/rounds/R1/corrections", json=_round_payload(gaps=V2_GAPS))
    assert corr.status_code == 201 and corr.json()["version"] == 2

    # 更正后重新提交整单 -> 保存，分配 [30,20,30]
    ok = _sheet(client, "CK-BOTH-V2", [S1, S2])
    assert ok.status_code == 201, ok.text
    body = ok.json()
    assert body["range_version"] == 2
    assert body["gap_lengths_cm"] == [30, 20, 30]
    s = {x["item_seq"]: x for x in body["samples"]}
    assert (s[1]["depth_start_cm"], s[1]["depth_end_cm"]) == (1130, 1140)
    assert (s[2]["depth_start_cm"], s[2]["depth_end_cm"]) == (1250, 1260)
    # 完整落入各自拟报段
    assert body["samples"][0]["report_start_cm"] <= body["samples"][0]["depth_start_cm"] \
        and body["samples"][0]["depth_end_cm"] <= body["samples"][0]["report_end_cm"]
    assert body["samples"][1]["report_start_cm"] <= body["samples"][1]["depth_start_cm"] \
        and body["samples"][1]["depth_end_cm"] <= body["samples"][1]["report_end_cm"]
    # 持久化可复查
    got = client.get("/depth-check/sheets/CK-BOTH-V2")
    assert got.status_code == 200
    assert got.json()["gap_lengths_cm"] == [30, 20, 30]


# ---------- 复查旧单：按当前生效范围 ----------

def test_recheck_old_sheet_uses_current_range_and_new_allocation(client):
    _create_round(client)
    saved = _sheet(client, "CK-OLD", [S1])
    assert saved.status_code == 201
    assert saved.json()["range_version"] == 1
    assert saved.json()["gap_lengths_cm"] == [30, 30, 20]

    client.post("/depth-check/rounds/R1/corrections", json=_round_payload(gaps=V2_GAPS))

    rr = client.get("/depth-check/sheets/CK-OLD/recheck")
    assert rr.status_code == 200, rr.text
    rc = rr.json()
    assert rc["usable"] is True
    assert rc["range_changed"] is True
    assert (rc["saved_range_version"], rc["current_range_version"]) == (1, 2)
    # 同一份当前范围下给出当前可行分配（与开单快照不同）
    assert rc["gap_lengths_cm"] == [30, 0, 50]
    assert (rc["samples"][0]["depth_start_cm"],
            rc["samples"][0]["depth_end_cm"]) == (1130, 1140)
    for g in rc["gaps"]:
        assert g["low_cm"] <= g["length_cm"] <= g["high_cm"]

    # 旧单本身的快照不变
    old = client.get("/depth-check/sheets/CK-OLD").json()
    assert old["range_version"] == 1
    assert old["gap_lengths_cm"] == [30, 30, 20]

    # 复查留痕
    conn = sqlite3.connect(client.db_path)
    try:
        rows = conn.execute(
            "SELECT current_version, usable FROM depth_check_rechecks WHERE sheet_no=?",
            ("CK-OLD",)).fetchall()
    finally:
        conn.close()
    assert rows == [(2, 1)]


def test_recheck_old_sheet_unusable_after_tightening(client):
    _create_round(client)
    saved = _sheet(client, "CK-TIGHT", [S2])
    assert saved.status_code == 201
    assert saved.json()["gap_lengths_cm"] == [0, 50, 30]

    client.post("/depth-check/rounds/R1/corrections", json=_round_payload(gaps=V3_GAPS))

    rr = client.get("/depth-check/sheets/CK-TIGHT/recheck")
    assert rr.status_code == 200
    body = rr.json()
    assert body["usable"] is False
    assert body["current_range_version"] == 2  # v1 之后的第一次更正
    assert body["conflict_item"] == 1
    assert body["conflict"]["status"] == "conflict"
    assert "不能同时" in body["reason"] or "冲突" in body["reason"]
    # 旧单快照仍可查看
    assert client.get("/depth-check/sheets/CK-TIGHT").status_code == 200


def test_recheck_unknown_sheet_404(client):
    assert client.get("/depth-check/sheets/NOPE/recheck").status_code == 404


# ---------- 引用已确认取样单项 ----------

def test_reference_mode_items_from_confirmed_orders(client):
    for i in range(1, 5):
        box = f"K-0{i}"
        assert client.post("/boxes/register", json={
            "box_no": box, "old_box_no": box, "length_cm": 100}).status_code == 201
    r = client.post("/orders/confirm", json={
        "order_no": "O-REF",
        "items": [
            {"old_box_no": "K-02", "start_cm": 0, "end_cm": 10},
            {"old_box_no": "K-03", "start_cm": 0, "end_cm": 10},
        ]})
    assert r.status_code == 200, r.text

    # 范围长度全部由台账汇总（含已耗用的两项）
    _create_round(client, boxes=BOXES_4)

    ref_items = [
        {"order_no": "O-REF", "item_seq": 1,
         "report_start_cm": 1130, "report_end_cm": 1150},
        {"order_no": "O-REF", "item_seq": 2,
         "report_start_cm": 1250, "report_end_cm": 1265},
    ]
    # v1 下引用项同样整单冲突
    rc = _sheet(client, "CK-REF-BAD", ref_items)
    assert rc.status_code == 400
    assert rc.json()["conflict_item"] == 2

    # 更正 v2 后引用模式开单成功，深度取自耗用流水的旧坐标
    assert client.post("/depth-check/rounds/R1/corrections",
                       json=_round_payload(gaps=V2_GAPS)).status_code == 201
    ok = _sheet(client, "CK-REF-OK", ref_items)
    assert ok.status_code == 201, ok.text
    body = ok.json()
    assert body["gap_lengths_cm"] == [30, 20, 30]
    assert body["samples"][0]["order_no"] == "O-REF"
    assert body["samples"][0]["order_item_seq"] == 1
    assert body["samples"][0]["old_box_no"] == "K-02"
    assert body["samples"][1]["order_item_seq"] == 2


def test_reference_mode_bad_order_and_rejected_order(client):
    _create_round(client)
    # 不存在的单号 -> 404
    r = _sheet(client, "CK-X1", [
        {"order_no": "O-GHOST", "item_seq": 1,
         "report_start_cm": 1130, "report_end_cm": 1150}])
    assert r.status_code == 404
    # 已登记箱并制造一张被退回的单（重叠项）
    client.post("/boxes/register", json={"box_no": "K-01", "old_box_no": "K-01",
                                         "length_cm": 100})
    rj = client.post("/orders/confirm", json={
        "order_no": "O-REJ",
        "items": [
            {"old_box_no": "K-01", "start_cm": 0, "end_cm": 20},
            {"old_box_no": "K-01", "start_cm": 15, "end_cm": 30}]})
    assert rj.status_code == 400
    # 引用被退回单的项 -> 400（无耗用流水）
    r = _sheet(client, "CK-X2", [
        {"order_no": "O-REJ", "item_seq": 1,
         "report_start_cm": 1000, "report_end_cm": 1020}])
    assert r.status_code == 400
    # 引用已确认单但 item_seq 越界 -> 400
    client.post("/orders/confirm", json={
        "order_no": "O-OK",
        "items": [{"old_box_no": "K-01", "start_cm": 40, "end_cm": 50}]})
    r = _sheet(client, "CK-X3", [
        {"order_no": "O-OK", "item_seq": 9,
         "report_start_cm": 1040, "report_end_cm": 1060}])
    assert r.status_code == 400


# ---------- 单号 / 回次 / 入参校验 ----------

def test_duplicate_sheet_no_conflict(client):
    _create_round(client)
    assert _sheet(client, "CK-DUP", [S1]).status_code == 201
    r = _sheet(client, "CK-DUP", [S1])
    assert r.status_code == 409


def test_sheet_unknown_round_404(client):
    r = _sheet(client, "CK-NOPE", [S1], round_no="R-OTHER")
    assert r.status_code == 404


def test_request_validation_422(client):
    # 间隙数量与箱数不符
    r = client.post("/depth-check/rounds", json=_round_payload(
        gaps=[{"low_cm": 0, "high_cm": 5}]))
    assert r.status_code == 422
    # 上下限反向
    r = client.post("/depth-check/rounds", json=_round_payload(
        gaps=[{"low_cm": 50, "high_cm": 10},
              {"low_cm": 0, "high_cm": 50}, {"low_cm": 0, "high_cm": 80}]))
    assert r.status_code == 422
    # 非整数厘米
    r = client.post("/depth-check/rounds", json=_round_payload(
        start=1000.5))
    assert r.status_code == 422
    _create_round(client)
    # 拟报段反向
    r = _sheet(client, "CK-V1", [{**S1, "report_start_cm": 1150,
                                  "report_end_cm": 1130}])
    assert r.status_code == 422
    # 样品既无引用也无直填
    r = _sheet(client, "CK-V2", [{
        "report_start_cm": 1130, "report_end_cm": 1150}])
    assert r.status_code == 422
    # 两种定位方式同时给
    r = _sheet(client, "CK-V3", [{
        "order_no": "O1", "item_seq": 1,
        "old_box_no": "K-02", "old_start_cm": 0, "old_end_cm": 10,
        "report_start_cm": 1130, "report_end_cm": 1150}])
    assert r.status_code == 422
    # 重复旧箱号
    r = client.post("/depth-check/rounds", json=_round_payload(
        round_no="R-DUPBOX",
        boxes=[{"old_box_no": "A", "length_cm": 10},
               {"old_box_no": "A", "length_cm": 10}],
        gaps=[{"low_cm": 0, "high_cm": 5}]))
    assert r.status_code == 422


# ---------- 半开区间 / 边界 / 长度不足 ----------

def test_half_open_touching_endpoints_and_n2_closure(client):
    """两箱各 100、进尺 250 -> 唯一间隙恒为 50；样品区间与拟报段端点相接也算落入。"""
    payload = _round_payload(
        round_no="R-HO", start=0, end=250,
        boxes=[{"old_box_no": "A", "length_cm": 100},
               {"old_box_no": "B", "length_cm": 100}],
        gaps=[{"low_cm": 0, "high_cm": 100}])
    assert client.post("/depth-check/rounds", json=payload).status_code == 201
    items = [
        {"old_box_no": "A", "old_start_cm": 0, "old_end_cm": 10,
         "report_start_cm": 0, "report_end_cm": 10},       # 与实际完全重合
        {"old_box_no": "B", "old_start_cm": 0, "old_end_cm": 10,
         "report_start_cm": 150, "report_end_cm": 160},     # B 箱首 = 100+50
    ]
    r = _sheet(client, "CK-HO", items, round_no="R-HO")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["gap_lengths_cm"] == [50]
    assert [(s["depth_start_cm"], s["depth_end_cm"]) for s in body["samples"]] == [
        (0, 10), (150, 160)]


def test_report_segment_shorter_than_sample_conflicts(client):
    _create_round(client)
    # 样品长 10，拟报段仅 5cm -> 任何分配都无法容纳
    r = _sheet(client, "CK-SHORT", [{
        "old_box_no": "K-02", "old_start_cm": 0, "old_end_cm": 10,
        "report_start_cm": 1130, "report_end_cm": 1135}])
    assert r.status_code == 400
    assert "大于拟报深度段长度" in r.json()["reason"]
    assert client.get("/depth-check/sheets/CK-SHORT").status_code == 404


def test_sample_box_not_in_round_conflicts(client):
    _create_round(client)
    r = _sheet(client, "CK-WRONGBOX", [{
        "old_box_no": "K-99", "old_start_cm": 0, "old_end_cm": 5,
        "report_start_cm": 1000, "report_end_cm": 1010}])
    assert r.status_code == 400
    assert "不在回次" in r.json()["reason"]
    assert r.json()["conflict_item"] == 1
