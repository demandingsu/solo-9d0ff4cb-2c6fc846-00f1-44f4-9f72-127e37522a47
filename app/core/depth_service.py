"""回次井深核对的数据库编排：范围版本、核对单保存与旧单复查。

事务约定与 ``services.py`` 一致：所有写函数假定调用方已开启
``BEGIN IMMEDIATE`` 写事务（路由层 ``main._tx``）。更正与开单都在
单个写事务内“读当前生效版本 → 求解 → 落库”，写事务串行化保证
**每张核对单只引用一份完整生效的范围版本**，不会读到更正的中间态。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from . import schemas
from .depth_check import (
    SamplePlace,
    SolveOutcome,
    closure_feasible,
    solo_check,
    solve_allocation,
)
from .services import Conflict, DomainError, NotFound


class DepthCheckConflict(DomainError):
    """整单井深核对冲突（HTTP 400 + 结构化 body，由路由层映射）。"""

    def __init__(self, payload: Dict[str, Any]):
        super().__init__(payload.get("reason", "井深核对冲突"))
        self.payload = payload


# ---------- 旧箱原长：台账汇总（已取走岩芯仍计入） ----------

def ledger_original_length(conn: sqlite3.Connection, old_box_no: str) -> Optional[int]:
    """按旧箱标签汇总原长 = 在位段旧坐标长度 + 已耗用流水长度。

    换箱/调头/拆分都不改变旧坐标区间；耗用只把旧区间移入
    ``consumptions``。因此两部分之和即该旧箱的原始岩芯长度，
    已取走的岩芯自然仍被计入。无任何记录时返回 None。
    """
    seg_len = conn.execute(
        "SELECT COALESCE(SUM(old_end_cm - old_start_cm), 0) FROM segments "
        "WHERE old_box_no=?",
        (old_box_no,),
    ).fetchone()[0]
    cons_len = conn.execute(
        "SELECT COALESCE(SUM(length_cm), 0) FROM consumptions WHERE old_box_no=?",
        (old_box_no,),
    ).fetchone()[0]
    total = int(seg_len) + int(cons_len)
    return total if total > 0 else None


# ---------- 范围规格的读取与组装 ----------

def _range_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    """把 depth_ranges 行及其箱/间隙子表组装成响应与内部共用的规格 dict。"""
    range_id = row["id"]
    box_rows = conn.execute(
        "SELECT * FROM depth_range_boxes WHERE range_id=? ORDER BY pos",
        (range_id,),
    ).fetchall()
    gap_rows = conn.execute(
        "SELECT * FROM depth_range_gaps WHERE range_id=? ORDER BY gap_index",
        (range_id,),
    ).fetchall()
    labels = [b["old_box_no"] for b in box_rows]
    boxes = [
        {
            "pos": b["pos"],
            "old_box_no": b["old_box_no"],
            "length_cm": b["length_cm"],
            "length_source": b["length_source"],
        }
        for b in box_rows
    ]
    gaps = [
        {
            "gap_index": g["gap_index"],
            "between": [labels[g["gap_index"]], labels[g["gap_index"] + 1]],
            "low_cm": g["low_cm"],
            "high_cm": g["high_cm"],
        }
        for g in gap_rows
    ]
    version_count = conn.execute(
        "SELECT COUNT(*) AS c FROM depth_ranges WHERE round_no=?",
        (row["round_no"],),
    ).fetchone()["c"]
    return {
        "range_id": range_id,
        "round_no": row["round_no"],
        "version": row["version"],
        "start_cm": row["start_cm"],
        "end_cm": row["end_cm"],
        "advance_cm": row["advance_cm"],
        "total_box_length_cm": row["total_box_length_cm"],
        "required_gap_cm": row["required_gap_cm"],
        "boxes": boxes,
        "gaps": gaps,
        "box_lengths": [b["length_cm"] for b in boxes],
        "box_index": {b["old_box_no"]: b["pos"] for b in boxes},
        "gap_bounds": [(g["low_cm"], g["high_cm"]) for g in gap_rows],
        "version_count": version_count,
        "created_at": row["created_at"],
    }


def get_current_range(conn: sqlite3.Connection, round_no: str) -> Dict[str, Any]:
    """取回次当前生效范围（version 最大者）；不存在抛 404。"""
    row = conn.execute(
        "SELECT * FROM depth_ranges WHERE round_no=? ORDER BY version DESC LIMIT 1",
        (round_no,),
    ).fetchone()
    if row is None:
        raise NotFound(f"回次 {round_no} 尚未录入井深范围，请先创建范围")
    return _range_dict(conn, row)


def get_range_version(conn: sqlite3.Connection, round_no: str,
                      version: int) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM depth_ranges WHERE round_no=? AND version=?",
        (round_no, version),
    ).fetchone()
    if row is None:
        raise NotFound(f"回次 {round_no} 不存在版本 v{version}")
    return _range_dict(conn, row)


def list_rounds(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """SELECT r.* FROM depth_ranges r
           WHERE r.version = (SELECT MAX(version) FROM depth_ranges x
                              WHERE x.round_no = r.round_no)
           ORDER BY r.round_no"""
    ).fetchall()
    return [_range_dict(conn, r) for r in rows]


# ---------- 范围创建 / 更正 ----------

def _prepare_spec(conn: sqlite3.Connection, spec: schemas.RoundRangeSpecIn,
                  action: str) -> Dict[str, Any]:
    """解析各箱原长并做整回次闭合校验；不通过即业务错误（不写任何数据）。"""
    resolved_boxes: List[Tuple[str, int, str]] = []
    for box in spec.boxes:
        if box.length_cm is not None:
            length, source = int(box.length_cm), "input"
        else:
            ledger_len = ledger_original_length(conn, box.old_box_no)
            if ledger_len is None:
                raise DomainError(
                    f"旧箱 {box.old_box_no} 在箱位台账中无登记记录，"
                    "且本次未提供 length_cm，无法按原长参与井深核对"
                )
            length, source = ledger_len, "ledger"
        resolved_boxes.append((box.old_box_no, length, source))

    lengths = [length for _, length, _ in resolved_boxes]
    bounds = [(g.low_cm, g.high_cm) for g in spec.gaps]
    ok, g_required, (lo_sum, hi_sum) = closure_feasible(
        spec.start_cm, spec.end_cm, lengths, bounds)
    if not ok:
        hint = ("更正被退回，原生效范围继续沿用" if action == "更正"
                else "范围未保存，请修正后重新录入")
        raise DomainError(
            f"{action}后的缺失范围无法与整回次对齐：进尺 {spec.end_cm - spec.start_cm}cm，"
            f"各箱原长合计 {sum(lengths)}cm，闭合所需箱间缺失总长 {g_required}cm，"
            f"但各间隙上下限之和仅覆盖 [{lo_sum}, {hi_sum}]cm（上下限含端点）。{hint}"
        )
    return {
        "start_cm": spec.start_cm,
        "end_cm": spec.end_cm,
        "advance_cm": spec.end_cm - spec.start_cm,
        "boxes": resolved_boxes,
        "gaps": bounds,
        "total_box_length_cm": sum(lengths),
        "required_gap_cm": g_required,
    }


def _insert_range_version(conn: sqlite3.Connection, round_no: str, version: int,
                          prepared: Dict[str, Any]) -> int:
    cur = conn.execute(
        """INSERT INTO depth_ranges(round_no, version, start_cm, end_cm, advance_cm,
                                    total_box_length_cm, required_gap_cm)
           VALUES(?, ?, ?, ?, ?, ?, ?)""",
        (round_no, version, prepared["start_cm"], prepared["end_cm"],
         prepared["advance_cm"], prepared["total_box_length_cm"],
         prepared["required_gap_cm"]),
    )
    range_id = int(cur.lastrowid)
    for pos, (old_box_no, length, source) in enumerate(prepared["boxes"]):
        conn.execute(
            """INSERT INTO depth_range_boxes(range_id, pos, old_box_no, length_cm, length_source)
               VALUES(?, ?, ?, ?, ?)""",
            (range_id, pos, old_box_no, length, source),
        )
    for gap_index, (low, high) in enumerate(prepared["gaps"]):
        conn.execute(
            """INSERT INTO depth_range_gaps(range_id, gap_index, low_cm, high_cm)
               VALUES(?, ?, ?, ?)""",
            (range_id, gap_index, low, high),
        )
    return range_id


def create_round_range(conn: sqlite3.Connection,
                        payload: schemas.RoundCreateIn) -> Dict[str, Any]:
    if conn.execute("SELECT 1 FROM depth_ranges WHERE round_no=?",
                    (payload.round_no,)).fetchone() is not None:
        raise Conflict(
            f"回次 {payload.round_no} 的范围已存在（v1）；"
            "更正缺失范围请调用 POST /depth-check/rounds/{round_no}/corrections"
        )
    prepared = _prepare_spec(conn, payload, action="录入")
    range_id = _insert_range_version(conn, payload.round_no, 1, prepared)
    row = conn.execute("SELECT * FROM depth_ranges WHERE id=?", (range_id,)).fetchone()
    return _range_dict(conn, row)


def correct_round_range(conn: sqlite3.Connection, round_no: str,
                        payload: schemas.RoundRangeSpecIn) -> Dict[str, Any]:
    current = get_current_range(conn, round_no)  # 回次不存在 -> 404
    prepared = _prepare_spec(conn, payload, action="更正")
    new_version = int(current["version"]) + 1
    range_id = _insert_range_version(conn, round_no, new_version, prepared)
    row = conn.execute("SELECT * FROM depth_ranges WHERE id=?", (range_id,)).fetchone()
    out = _range_dict(conn, row)
    out["supersedes_version"] = current["version"]
    return out


# ---------- 核对单：样品解析、求解、冲突体 ----------

def _conflict_payload(*, sheet_no: Optional[str], round_no: str,
                     spec: Dict[str, Any], outcome: SolveOutcome,
                     records: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    solo: List[Dict[str, Any]] = []
    if records:
        for rec in records:
            so = solo_check(
                start_cm=spec["start_cm"], end_cm=spec["end_cm"],
                box_lengths=spec["box_lengths"], gap_bounds=spec["gap_bounds"],
                sample=rec["place"],
            )
            depth = so.sample_depths_cm[0] if so.feasible and so.sample_depths_cm else None
            solo.append({
                "item_seq": rec["seq"],
                "old_box_no": rec["old_box_no"],
                "feasible_alone": so.feasible,
                "gap_lengths_cm": so.gap_lengths_cm,
                "depth_start_cm": depth[0] if depth else None,
                "depth_end_cm": depth[1] if depth else None,
                "reason": so.reason,
            })
    return {
        "sheet_no": sheet_no,
        "round_no": round_no,
        "status": "conflict",
        "reason": outcome.reason or "整单无公共缺失分配",
        "conflict_item": outcome.conflict_item,
        "range_id": spec["range_id"],
        "range_version": spec["version"],
        "closure_ok": outcome.closure_ok,
        "required_gap_cm": outcome.required_gap_cm,
        "gap_sum_bounds": list(outcome.gap_sum_bounds) if outcome.gap_sum_bounds else None,
        "solo": solo,
    }


def _resolve_api_items(conn: sqlite3.Connection,
                       items: List[schemas.DepthCheckItemIn],
                       spec: Dict[str, Any],
                       sheet_no: Optional[str], round_no: str) -> List[Dict[str, Any]]:
    """把 API 入参逐项解析为带箱下标的 SamplePlace；引用模式查耗用流水。"""
    records: List[Dict[str, Any]] = []
    for seq, item in enumerate(items, start=1):
        ref_order: Optional[str] = None
        ref_item_seq: Optional[int] = None
        if item.order_no is not None:
            order = conn.execute(
                "SELECT status FROM orders WHERE order_no=?", (item.order_no,)
            ).fetchone()
            if order is None:
                raise NotFound(f"引用的已确认取样单 {item.order_no} 不存在")
            consumption = conn.execute(
                "SELECT * FROM consumptions WHERE order_no=? AND item_seq=?",
                (item.order_no, item.item_seq),
            ).fetchone()
            if consumption is None:
                raise DomainError(
                    f"取样单 {item.order_no} 中不存在第 {item.item_seq} 项耗用记录"
                    "（该单可能被整单退回，未产生已确认取样项）"
                )
            old_box_no = consumption["old_box_no"]
            old_start = int(consumption["old_start_cm"])
            old_end = int(consumption["old_end_cm"])
            ref_order, ref_item_seq = item.order_no, item.item_seq
        else:
            old_box_no = item.old_box_no  # type: ignore[assignment]
            old_start = int(item.old_start_cm)  # type: ignore[arg-type]
            old_end = int(item.old_end_cm)  # type: ignore[arg-type]

        box_pos = spec["box_index"].get(old_box_no)
        if box_pos is None:
            outcome = SolveOutcome(
                False,
                reason=(f"第 {seq} 项样品所在旧箱 {old_box_no} 不在回次 {round_no} "
                        f"当前生效范围 v{spec['version']} 的出芯箱序中"),
                conflict_item=seq,
                closure_ok=closure_feasible(
                    spec["start_cm"], spec["end_cm"], spec["box_lengths"],
                    spec["gap_bounds"])[0],
                required_gap_cm=spec["required_gap_cm"],
                gap_sum_bounds=(
                    sum(lo for lo, _ in spec["gap_bounds"]),
                    sum(hi for _, hi in spec["gap_bounds"]),
                ),
            )
            raise DepthCheckConflict(_conflict_payload(
                sheet_no=sheet_no, round_no=round_no, spec=spec, outcome=outcome))

        place = SamplePlace(
            seq=seq, box_index=box_pos,
            old_start_cm=old_start, old_end_cm=old_end,
            report_start_cm=item.report_start_cm, report_end_cm=item.report_end_cm,
            order_no=ref_order, order_item_seq=ref_item_seq,
        )
        records.append({
            "seq": seq,
            "place": place,
            "old_box_no": old_box_no,
            "old_start_cm": old_start,
            "old_end_cm": old_end,
            "report_start_cm": item.report_start_cm,
            "report_end_cm": item.report_end_cm,
            "order_no": ref_order,
            "order_item_seq": ref_item_seq,
        })
    return records


def _gaps_out(spec: Dict[str, Any], gap_lengths: Sequence[int]) -> List[Dict[str, Any]]:
    return [
        {
            "gap_index": i,
            "between": spec["gaps"][i]["between"],
            "low_cm": spec["gaps"][i]["low_cm"],
            "high_cm": spec["gaps"][i]["high_cm"],
            "length_cm": int(gap_lengths[i]),
        }
        for i in range(len(gap_lengths))
    ]


def _samples_out(records: List[Dict[str, Any]],
                 depths: Sequence[Tuple[int, int]]) -> List[Dict[str, Any]]:
    out = []
    for rec, (d0, d1) in zip(records, depths):
        out.append({
            "item_seq": rec["seq"],
            "old_box_no": rec["old_box_no"],
            "box_pos": rec["place"].box_index,
            "old_start_cm": rec["old_start_cm"],
            "old_end_cm": rec["old_end_cm"],
            "length_cm": rec["old_end_cm"] - rec["old_start_cm"],
            "report_start_cm": rec["report_start_cm"],
            "report_end_cm": rec["report_end_cm"],
            "depth_start_cm": d0,
            "depth_end_cm": d1,
            "order_no": rec["order_no"],
            "order_item_seq": rec["order_item_seq"],
        })
    return out


def _sheet_body(sheet_no: str, spec: Dict[str, Any], outcome: SolveOutcome,
                records: List[Dict[str, Any]],
                created_at: Optional[str] = None) -> Dict[str, Any]:
    return {
        "sheet_no": sheet_no,
        "round_no": spec["round_no"],
        "status": "saved",
        "range_id": spec["range_id"],
        "range_version": spec["version"],
        "start_cm": spec["start_cm"],
        "end_cm": spec["end_cm"],
        "advance_cm": spec["advance_cm"],
        "box_count": len(spec["boxes"]),
        "box_lengths_cm": list(spec["box_lengths"]),
        "gap_lengths_cm": list(outcome.gap_lengths_cm),
        "gaps": _gaps_out(spec, outcome.gap_lengths_cm),
        "samples": _samples_out(records, outcome.sample_depths_cm),
        "created_at": created_at,
    }


def _solve_records(spec: Dict[str, Any],
                   records: List[Dict[str, Any]]) -> SolveOutcome:
    return solve_allocation(
        start_cm=spec["start_cm"], end_cm=spec["end_cm"],
        box_lengths=spec["box_lengths"], gap_bounds=spec["gap_bounds"],
        samples=[r["place"] for r in records],
    )


# ---------- 提交核对单（可行才保存） ----------

def create_check_sheet(conn: sqlite3.Connection,
                       payload: schemas.DepthCheckSheetIn) -> Dict[str, Any]:
    if conn.execute("SELECT 1 FROM depth_check_sheets WHERE sheet_no=?",
                    (payload.sheet_no,)).fetchone() is not None:
        raise Conflict(f"核对单号 {payload.sheet_no} 已存在")

    spec = get_current_range(conn, payload.round_no)
    records = _resolve_api_items(conn, payload.items, spec,
                                 payload.sheet_no, payload.round_no)
    outcome = _solve_records(spec, records)
    if not outcome.feasible:
        raise DepthCheckConflict(_conflict_payload(
            sheet_no=payload.sheet_no, round_no=payload.round_no,
            spec=spec, outcome=outcome, records=records))

    conn.execute(
        """INSERT INTO depth_check_sheets(sheet_no, round_no, range_id, range_version,
                                          start_cm, end_cm, status,
                                          gap_lengths_json, prefix_gaps_json)
           VALUES(?, ?, ?, ?, ?, ?, 'saved', ?, ?)""",
        (payload.sheet_no, payload.round_no, spec["range_id"], spec["version"],
         spec["start_cm"], spec["end_cm"],
         json.dumps(outcome.gap_lengths_cm),
         json.dumps(outcome.prefix_gap_cm)),
    )
    for rec, (d0, d1) in zip(records, outcome.sample_depths_cm):
        conn.execute(
            """INSERT INTO depth_check_sheet_items(sheet_no, item_seq, order_no,
                    order_item_seq, old_box_no, box_pos, old_start_cm, old_end_cm,
                    report_start_cm, report_end_cm, depth_start_cm, depth_end_cm)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (payload.sheet_no, rec["seq"], rec["order_no"], rec["order_item_seq"],
             rec["old_box_no"], rec["place"].box_index,
             rec["old_start_cm"], rec["old_end_cm"],
             rec["report_start_cm"], rec["report_end_cm"], d0, d1),
        )
    return get_check_sheet(conn, payload.sheet_no)


def trial_check(conn: sqlite3.Connection,
                payload: schemas.DepthCheckSheetIn) -> Dict[str, Any]:
    """试算：与开单同一套解析/求解，但绝不落库；冲突以 200 + feasible=false 返回。"""
    spec = get_current_range(conn, payload.round_no)
    try:
        records = _resolve_api_items(conn, payload.items, spec,
                                     payload.sheet_no, payload.round_no)
    except DepthCheckConflict as exc:
        return {
            "feasible": False,
            "round_no": payload.round_no,
            "range_id": spec["range_id"],
            "range_version": spec["version"],
            "result": None,
            "conflict": exc.payload,
        }
    outcome = _solve_records(spec, records)
    if not outcome.feasible:
        return {
            "feasible": False,
            "round_no": payload.round_no,
            "range_id": spec["range_id"],
            "range_version": spec["version"],
            "result": None,
            "conflict": _conflict_payload(
                sheet_no=payload.sheet_no, round_no=payload.round_no,
                spec=spec, outcome=outcome, records=records),
        }
    body = _sheet_body(payload.sheet_no, spec, outcome, records)
    return {
        "feasible": True,
        "round_no": payload.round_no,
        "range_id": spec["range_id"],
        "range_version": spec["version"],
        "result": body,
        "conflict": None,
    }


# ---------- 查看已保存核对单（开单快照） ----------

def get_check_sheet(conn: sqlite3.Connection, sheet_no: str) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM depth_check_sheets WHERE sheet_no=?", (sheet_no,)
    ).fetchone()
    if row is None:
        raise NotFound(f"核对单 {sheet_no} 不存在")
    spec = _range_dict(
        conn, conn.execute("SELECT * FROM depth_ranges WHERE id=?",
                           (row["range_id"],)).fetchone()
    )
    item_rows = conn.execute(
        "SELECT * FROM depth_check_sheet_items WHERE sheet_no=? ORDER BY item_seq",
        (sheet_no,),
    ).fetchall()
    gap_lengths = json.loads(row["gap_lengths_json"])
    samples = [
        {
            "item_seq": r["item_seq"],
            "old_box_no": r["old_box_no"],
            "box_pos": r["box_pos"],
            "old_start_cm": r["old_start_cm"],
            "old_end_cm": r["old_end_cm"],
            "length_cm": r["old_end_cm"] - r["old_start_cm"],
            "report_start_cm": r["report_start_cm"],
            "report_end_cm": r["report_end_cm"],
            "depth_start_cm": r["depth_start_cm"],
            "depth_end_cm": r["depth_end_cm"],
            "order_no": r["order_no"],
            "order_item_seq": r["order_item_seq"],
        }
        for r in item_rows
    ]
    return {
        "sheet_no": row["sheet_no"],
        "round_no": row["round_no"],
        "status": "saved",
        "range_id": row["range_id"],
        "range_version": row["range_version"],
        "start_cm": row["start_cm"],
        "end_cm": row["end_cm"],
        "advance_cm": row["end_cm"] - row["start_cm"],
        "box_count": len(spec["boxes"]),
        "box_lengths_cm": list(spec["box_lengths"]),
        "gap_lengths_cm": gap_lengths,
        "gaps": _gaps_out(spec, gap_lengths),
        "samples": samples,
        "created_at": row["created_at"],
    }


# ---------- 旧单按当前生效范围复查 ----------

def recheck_sheet(conn: sqlite3.Connection, sheet_no: str) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM depth_check_sheets WHERE sheet_no=?", (sheet_no,)
    ).fetchone()
    if row is None:
        raise NotFound(f"核对单 {sheet_no} 不存在")

    saved_spec = _range_dict(
        conn, conn.execute("SELECT * FROM depth_ranges WHERE id=?",
                           (row["range_id"],)).fetchone()
    )
    current = get_current_range(conn, row["round_no"])
    stored = conn.execute(
        "SELECT * FROM depth_check_sheet_items WHERE sheet_no=? ORDER BY item_seq",
        (sheet_no,),
    ).fetchall()

    records: List[Dict[str, Any]] = []
    resolution_error: Optional[SolveOutcome] = None
    for r in stored:
        box_pos = current["box_index"].get(r["old_box_no"])
        if box_pos is None:
            resolution_error = SolveOutcome(
                False,
                reason=(f"旧单第 {r['item_seq']} 项样品所在旧箱 {r['old_box_no']} "
                        f"不在当前生效范围 v{current['version']} 的出芯箱序中，"
                        "该旧单不能继续采用"),
                conflict_item=r["item_seq"],
                closure_ok=closure_feasible(
                    current["start_cm"], current["end_cm"], current["box_lengths"],
                    current["gap_bounds"])[0],
                required_gap_cm=current["required_gap_cm"],
                gap_sum_bounds=(sum(lo for lo, _ in current["gap_bounds"]),
                                sum(hi for _, hi in current["gap_bounds"])),
            )
            break
        place = SamplePlace(
            seq=r["item_seq"], box_index=box_pos,
            old_start_cm=r["old_start_cm"], old_end_cm=r["old_end_cm"],
            report_start_cm=r["report_start_cm"], report_end_cm=r["report_end_cm"],
            order_no=r["order_no"], order_item_seq=r["order_item_seq"],
        )
        records.append({
            "seq": r["item_seq"], "place": place, "old_box_no": r["old_box_no"],
            "old_start_cm": r["old_start_cm"], "old_end_cm": r["old_end_cm"],
            "report_start_cm": r["report_start_cm"], "report_end_cm": r["report_end_cm"],
            "order_no": r["order_no"], "order_item_seq": r["order_item_seq"],
        })

    if resolution_error is not None:
        outcome = resolution_error
    else:
        outcome = _solve_records(current, records)

    range_changed = current["range_id"] != saved_spec["range_id"]
    base = {
        "sheet_no": sheet_no,
        "round_no": row["round_no"],
        "saved_range_id": saved_spec["range_id"],
        "saved_range_version": saved_spec["version"],
        "current_range_id": current["range_id"],
        "current_range_version": current["version"],
        "range_changed": range_changed,
    }

    if outcome.feasible:
        body_samples = _samples_out(records, outcome.sample_depths_cm)
        gaps = _gaps_out(current, outcome.gap_lengths_cm)
        conn.execute(
            """INSERT INTO depth_check_rechecks(sheet_no, current_range_id, current_version,
                                                usable, reason, gap_lengths_json)
               VALUES(?, ?, ?, 1, NULL, ?)""",
            (sheet_no, current["range_id"], current["version"],
             json.dumps(outcome.gap_lengths_cm)),
        )
        return {
            **base,
            "usable": True,
            "reason": None,
            "conflict_item": None,
            "gap_lengths_cm": list(outcome.gap_lengths_cm),
            "gaps": gaps,
            "samples": body_samples,
            "conflict": None,
        }

    conflict = _conflict_payload(
        sheet_no=sheet_no, round_no=row["round_no"], spec=current,
        outcome=outcome, records=records if resolution_error is None else None,
    )
    conn.execute(
        """INSERT INTO depth_check_rechecks(sheet_no, current_range_id, current_version,
                                            usable, reason, gap_lengths_json)
           VALUES(?, ?, ?, 0, ?, NULL)""",
        (sheet_no, current["range_id"], current["version"], outcome.reason),
    )
    return {
        **base,
        "usable": False,
        "reason": outcome.reason,
        "conflict_item": outcome.conflict_item,
        "gap_lengths_cm": [],
        "gaps": [],
        "samples": [],
        "conflict": conflict,
    }
