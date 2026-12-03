"""岩芯取样 API。

端点一览
========
- POST /boxes/register              登记整箱岩芯
- POST /moves                       完整段换箱（可调头），原箱余段位置照旧
- GET  /query                       按旧箱号 + 区间查现箱位、朝向与耗用标记
- POST /orders/confirm              整单确认（任一不过则整单退回，原记录照旧）
- POST /batch                       取样确认与换箱等同时提交，逐笔办理
- GET  /boxes                       箱位台账浏览
- GET  /healthz                     健康检查

井深核对（回次缺失分配）
------------------------
- POST /depth-check/rounds                       录入回次范围（v1：起止深度、
                                                 出芯有序旧箱、箱间缺失上下限）
- POST /depth-check/rounds/{round_no}/corrections 更正缺失范围（新版本；
                                                 不能闭合则 400 且原范围沿用）
- GET  /depth-check/rounds                        回次列表（各当前生效版本）
- GET  /depth-check/rounds/{round_no}             回次当前生效范围
- GET  /depth-check/rounds/{round_no}/versions/{version}  指定版本快照
- POST /depth-check/trial                        试算（不落库）
- POST /depth-check/sheets                       提交核对单（可行才保存）
- GET  /depth-check/sheets/{sheet_no}            查看已保存核对单（开单快照）
- GET  /depth-check/sheets/{sheet_no}/recheck    按当前生效范围复查旧单

交互演示见 /docs（Swagger UI）。
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager, contextmanager
from typing import List

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from .core import schemas, services, depth_service
from .core.db import get_conn, init_db


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="岩芯取样与箱位管理 API",
    description=(
        "按旧箱标签开岩芯取样单，SQLite 记录箱位与耗用。"
        "箱内位置为整数厘米半开区间 [start, end)；"
        "orientation=forward 同向、reverse 调头。\n\n"
        "井深核对：按回次录入起止深度、出芯有序旧箱（按原长计，已取走岩芯也算）"
        "与相邻箱间缺失长度上下限（含端点），求同一套缺失分配使全部已确认取样项"
        "完整落入各自拟报深度段；可行才保存核对单，并返回各箱间缺失长度与各样品深度。"
        "范围可更正并版本化，旧单按当前生效范围复查。"
    ),
    version="1.1.0",
    lifespan=lifespan,
)


@app.exception_handler(services.DomainError)
async def _domain_error(_: Request, exc: services.DomainError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(services.NotFound)
async def _not_found(_: Request, exc: services.NotFound):
    return JSONResponse(status_code=404, content={"detail": str(exc)})


@app.exception_handler(services.Conflict)
async def _conflict(_: Request, exc: services.Conflict):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.exception_handler(depth_service.DepthCheckConflict)
async def _depth_check_conflict(_: Request, exc: depth_service.DepthCheckConflict):
    # 整单井深冲突：400 + 结构化诊断（含逐项单独试算），核对单不保存
    return JSONResponse(status_code=400, content=exc.payload)


@app.exception_handler(services.OrderRejected)
async def _order_rejected(_: Request, exc: services.OrderRejected):
    # 业务退回而非请求格式错误：400 + 结构化原因，台账留 rejected 记录
    return JSONResponse(
        status_code=400,
        content={
            "order_no": getattr(exc, "_order_no", None),
            "status": "rejected",
            "reason": exc.reason,
            "conflict_item": exc.conflict_item,
        },
    )


@app.get("/healthz", tags=["系统"])
def healthz():
    return {"status": "ok"}


@app.post("/boxes/register", response_model=schemas.RegisterOut,
          status_code=201, tags=["箱位管理"])
def register_box(payload: schemas.BoxRegisterIn,
                 conn: sqlite3.Connection = Depends(get_conn)):
    """登记整箱岩芯：一整根按旧标签原样入库，现箱坐标 [0, length)。"""
    with _tx(conn):
        return services.register_box(conn, payload)


@app.post("/moves", response_model=schemas.MoveOut,
          status_code=201, tags=["箱位管理"])
def move_segment(payload: schemas.MoveIn,
                 conn: sqlite3.Connection = Depends(get_conn)):
    """把现箱中仍完整在位的一段搬到新编号箱首，可以调头；原箱余段位置照旧。"""
    with _tx(conn):
        return services.move_segment(conn, payload)


@app.get("/query", response_model=schemas.QueryOut, tags=["查询"])
def query(old_box_no: str, start_cm: int, end_cm: int,
          conn: sqlite3.Connection = Depends(get_conn)):
    """按旧箱号和区间查找，依原顺序列出现箱号、坐标、相对朝向，标出已耗用区段。"""
    return services.query_old_box(conn, old_box_no, start_cm, end_cm)


@app.post("/orders/confirm",
          response_model=schemas.OrderConfirmOut,
          responses={400: {"model": schemas.OrderRejectOut}},
          tags=["取样单"])
def confirm_order(payload: schemas.OrderConfirmIn,
                  conn: sqlite3.Connection = Depends(get_conn)):
    """整单确认：一项不能同箱连续切取、或两项实物重叠，即整单退回、原记录照旧。"""
    try:
        with _tx(conn):
            return services.confirm_order(conn, payload)
    except services.OrderRejected as exc:
        # 退回也要在台账留痕（独立事务；前面的写事务已回滚）
        try:
            with _tx(conn):
                conn.execute(
                    "INSERT INTO orders(order_no, status, item_count, reason) "
                    "VALUES(?, 'rejected', ?, ?)",
                    (payload.order_no, len(payload.items), exc.reason),
                )
        except sqlite3.Error:
            pass  # 留痕失败不掩盖退回结论
        exc._order_no = payload.order_no  # type: ignore[attr-defined]
        raise


@app.post("/batch", response_model=schemas.BatchOut, tags=["批处理"])
def batch(payload: schemas.BatchIn,
          conn: sqlite3.Connection = Depends(get_conn)):
    """多笔操作同时提交，结果与逐笔调用单端点完全一致。

    一个外层写事务内为每笔操作开 SAVEPOINT：成功笔依次提交生效；
    某笔失败时回滚该笔、停止后续执行，已成功笔保留——
    与按顺序逐笔单独办理的库内状态完全一致。
    """
    results: List[schemas.BatchResultOut] = []
    failed_at = None

    # 外层 BEGIN IMMEDIATE：整批排队取写锁，避免批内交错
    conn.execute("BEGIN IMMEDIATE")
    try:
        for index, op in enumerate(payload.operations):
            sp = f"sp_{index}"
            try:
                conn.execute(f"SAVEPOINT {sp}")
                if op.type == "register":
                    result = services.register_box(conn, op.register)
                elif op.type == "move":
                    result = services.move_segment(conn, op.move)
                else:
                    result = services.confirm_order(conn, op.confirm_order)
                conn.execute(f"RELEASE SAVEPOINT {sp}")
                results.append(schemas.BatchResultOut(
                    index=index, type=op.type, ok=True, result=result))
            except services.DomainError as exc:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                conn.execute(f"RELEASE SAVEPOINT {sp}")
                failed_at = index
                results.append(schemas.BatchResultOut(
                    index=index, type=op.type, ok=False, error=str(exc)))
                break
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return schemas.BatchOut(
        executed=len(results), failed_at=failed_at, results=results)


@app.get("/boxes", response_model=List[schemas.BoxOut], tags=["箱位管理"])
def boxes(conn: sqlite3.Connection = Depends(get_conn)):
    """箱位台账：所有现箱及其完整在位段（按现箱坐标排序）。"""
    return services.list_boxes(conn)


# ==================== 回次井深核对 ====================

@app.post("/depth-check/rounds",
          response_model=schemas.RoundRangeOut,
          status_code=201, tags=["井深核对"])
def create_round_range(payload: schemas.RoundCreateIn,
                       conn: sqlite3.Connection = Depends(get_conn)):
    """录入回次井深范围（第 1 版生效范围）。

    提交起止深度、依出芯顺序排列的旧箱号（可带原长；省略则按台账汇总，
    已取走岩芯计入）与相邻箱间缺失长度上下限（含端点）。
    范围自身不能闭合（各箱原长 + 缺失总长 ≠ 进尺且界内无整数解）→ 400。
    """
    with _tx(conn):
        return depth_service.create_round_range(conn, payload)


@app.post("/depth-check/rounds/{round_no}/corrections",
          response_model=schemas.RoundRangeOut,
          status_code=201, tags=["井深核对"])
def correct_round_range(round_no: str,
                        payload: schemas.RoundRangeSpecIn,
                        conn: sqlite3.Connection = Depends(get_conn)):
    """更正缺失范围：校验通过则新增版本并成为当前生效范围。

    若更正后的范围使整回次无法对齐，返回 400 且**不写入新版本**，
    原生效范围继续沿用；旧核对单复查时统一按最新生效版本判断。
    """
    with _tx(conn):
        return depth_service.correct_round_range(conn, round_no, payload)


@app.get("/depth-check/rounds",
         response_model=schemas.RoundListOut, tags=["井深核对"])
def list_rounds(conn: sqlite3.Connection = Depends(get_conn)):
    """回次列表：每个回次返回当前生效版本的完整范围。"""
    return {"rounds": depth_service.list_rounds(conn)}


@app.get("/depth-check/rounds/{round_no}",
         response_model=schemas.RoundRangeOut, tags=["井深核对"])
def get_round_range(round_no: str,
                    conn: sqlite3.Connection = Depends(get_conn)):
    """取回次当前生效范围（含版本号、有序旧箱原长与各间隙上下限）。"""
    return depth_service.get_current_range(conn, round_no)


@app.get("/depth-check/rounds/{round_no}/versions/{version}",
         response_model=schemas.RoundRangeOut, tags=["井深核对"])
def get_round_range_version(round_no: str, version: int,
                            conn: sqlite3.Connection = Depends(get_conn)):
    """取回次指定版本的范围快照（开单时冻结的那份范围）。"""
    return depth_service.get_range_version(conn, round_no, version)


@app.post("/depth-check/trial",
          response_model=schemas.DepthCheckTrialOut, tags=["井深核对"])
def trial_depth_check(payload: schemas.DepthCheckSheetIn,
                       conn: sqlite3.Connection = Depends(get_conn)):
    """试算核对单但不落库：返回是否存在同一套缺失分配及分配结果/冲突诊断。"""
    return depth_service.trial_check(conn, payload)


@app.post("/depth-check/sheets",
          response_model=schemas.DepthCheckSheetOut,
          responses={400: {"model": schemas.DepthCheckConflictOut}},
          status_code=201, tags=["井深核对"])
def create_depth_check_sheet(payload: schemas.DepthCheckSheetIn,
                             conn: sqlite3.Connection = Depends(get_conn)):
    """提交本回次已确认取样单项及各自拟报深度段。

    同一套缺失分配能让全部样品完整落入各自深度段时才保存核对单，
    返回各箱间缺失长度与各样品实际深度；否则 400 结构化冲突
    （含逐项单独试算），核对单不保存、不耗用任何既有数据。
    """
    with _tx(conn):
        return depth_service.create_check_sheet(conn, payload)


@app.get("/depth-check/sheets/{sheet_no}",
         response_model=schemas.DepthCheckSheetOut, tags=["井深核对"])
def get_depth_check_sheet(sheet_no: str,
                           conn: sqlite3.Connection = Depends(get_conn)):
    """查看已保存核对单：返回开单时快照的范围版本、缺失分配与各样品深度。"""
    return depth_service.get_check_sheet(conn, sheet_no)


@app.get("/depth-check/sheets/{sheet_no}/recheck",
         response_model=schemas.RecheckOut, tags=["井深核对"])
def recheck_depth_check_sheet(sheet_no: str,
                              conn: sqlite3.Connection = Depends(get_conn)):
    """复查旧单：按该回次**当前生效的同一份范围**重新求解。

    仍能对齐则 ``usable=true`` 并给出当前可行的缺失分配与样品深度
    （可能与开单快照中的分配不同）；不能对齐则 ``usable=false``
    并附冲突诊断。每次复查在 ``depth_check_rechecks`` 留痕。
    """
    with _tx(conn):
        return depth_service.recheck_sheet(conn, sheet_no)


@contextmanager
def _tx(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
