"""API 请求与响应模型。

坐标一律为整数厘米、半开区间 ``[start, end)``；
orientation 仅取 ``forward``（同向）/ ``reverse``（调头）。
"""
from __future__ import annotations

from typing import Annotated, List, Literal, Optional, Union

from pydantic import BaseModel, Field, model_validator

# 严格整数：1.5 或 "10" 之类的输入直接 422
IntCm = Annotated[int, Field(strict=True, ge=0)]


class BoxRegisterIn(BaseModel):
    """登记整箱岩芯：一整根按旧标签原样入库。"""
    box_no: str = Field(..., min_length=1, description="现箱号；首登通常与旧箱号相同")
    old_box_no: str = Field(..., min_length=1, description="旧箱标签号")
    length_cm: IntCm = Field(..., gt=0, description="整箱岩芯长度（厘米）")


class MoveIn(BaseModel):
    """把现箱中仍完整在位的一段搬到新编号箱首，可调头；原箱余段位置照旧。"""
    src_box_no: str = Field(..., min_length=1, description="源现箱号")
    start_cm: IntCm = Field(..., description="源箱内区间起点（厘米，含）")
    end_cm: IntCm = Field(..., description="源箱内区间终点（厘米，不含）")
    new_box_no: str = Field(..., min_length=1, description="新箱编号（须不存在）")
    reverse: bool = Field(False, description="是否调头后入新箱首")

    @model_validator(mode="after")
    def _check_interval(self):
        if self.end_cm <= self.start_cm:
            raise ValueError("区间必须满足 end_cm > start_cm（半开区间）")
        return self


class OrderItemIn(BaseModel):
    """取样单项：按旧箱号 + 旧箱坐标区间开单。"""
    old_box_no: str = Field(..., min_length=1)
    start_cm: IntCm = Field(..., description="旧箱区间起点（厘米，含）")
    end_cm: IntCm = Field(..., description="旧箱区间终点（厘米，不含）")

    @model_validator(mode="after")
    def _check_interval(self):
        if self.end_cm <= self.start_cm:
            raise ValueError("区间必须满足 end_cm > start_cm（半开区间）")
        return self


class OrderConfirmIn(BaseModel):
    order_no: str = Field(..., min_length=1, description="取样单号（唯一）")
    items: List[OrderItemIn] = Field(..., min_length=1)


class BatchOpIn(BaseModel):
    """批处理单笔操作，type 决定具体类型；字段名与 type 同名对应。"""
    type: Literal["register", "move", "confirm_order"]
    # 注：register 与 BaseModel 的内部方法同名，Pydantic 仅发 UserWarning，
    # 经实测序列化/校验/OpenAPI 均正常，为保持 API 直观予以保留。
    register: Optional[BoxRegisterIn] = None
    move: Optional[MoveIn] = None
    confirm_order: Optional[OrderConfirmIn] = None

    @model_validator(mode="after")
    def _check_payload(self):
        payload = getattr(self, self.type)
        if payload is None:
            raise ValueError(f"type={self.type} 时必须提供对应字段")
        return self


class BatchIn(BaseModel):
    operations: List[BatchOpIn] = Field(..., min_length=1)


# ---------- 响应模型 ----------

class SegmentOut(BaseModel):
    box_no: str
    cur_start_cm: int
    cur_end_cm: int
    old_box_no: str
    old_start_cm: int
    old_end_cm: int
    orientation: Literal["forward", "reverse"]
    length_cm: int


class BoxOut(BaseModel):
    box_no: str
    old_box_no: str
    created_at: str
    segments: List[SegmentOut]


class RegisterOut(BaseModel):
    box_no: str
    old_box_no: str
    length_cm: int
    segment: SegmentOut


class MoveOut(BaseModel):
    new_box_no: str
    src_box_no: str
    moved: SegmentOut
    remainders: List[SegmentOut]
    reversed: bool


class ConfirmedItemOut(BaseModel):
    item_seq: int
    old_box_no: str
    old_start_cm: int
    old_end_cm: int
    box_no: str
    cur_start_cm: int
    cur_end_cm: int
    orientation: Literal["forward", "reverse"]
    length_cm: int


class OrderConfirmOut(BaseModel):
    order_no: str
    status: Literal["confirmed"]
    items: List[ConfirmedItemOut]


class OrderRejectOut(BaseModel):
    order_no: str
    status: Literal["rejected"]
    reason: str
    conflict_item: Optional[int] = None


class ConsumedSpanOut(BaseModel):
    """查询结果中已耗用区段的标记（旧箱坐标）。"""
    old_box_no: str
    old_start_cm: int
    old_end_cm: int
    box_no: Optional[str] = None
    cur_start_cm: Optional[int] = None
    cur_end_cm: Optional[int] = None
    orientation: Optional[Literal["forward", "reverse"]] = None
    order_no: str


class QueryRowOut(BaseModel):
    """查询结果的一行：完整在位段或耗用段，按旧箱坐标顺序排列。"""
    kind: Literal["intact", "consumed"]
    old_box_no: str
    old_start_cm: int
    old_end_cm: int
    box_no: Optional[str] = None
    cur_start_cm: Optional[int] = None
    cur_end_cm: Optional[int] = None
    orientation: Optional[Literal["forward", "reverse"]] = None
    order_no: Optional[str] = None
    length_cm: int


class QueryOut(BaseModel):
    old_box_no: str
    query_start_cm: int
    query_end_cm: int
    rows: List[QueryRowOut]


class BatchResultOut(BaseModel):
    index: int
    type: str
    ok: bool
    result: Optional[dict] = None
    error: Optional[str] = None


class BatchOut(BaseModel):
    """逐笔办理：失败笔之前的成功笔照常生效，失败笔及其后不再执行。"""
    executed: int
    failed_at: Optional[int] = None
    results: List[BatchResultOut]


class ErrorOut(BaseModel):
    detail: str


# ---------- 回次井深核对 ----------
#
# 坐标沿用全项目约定：整数厘米、半开区间 [start, end)。
# 箱间缺失长度的上下限为**闭区间**（端点含），字段名 low_cm/high_cm。

class RoundBoxIn(BaseModel):
    """回次中按出芯顺序排列的一个旧箱。

    ``length_cm`` 可省略：省略时由台账按该旧箱标签汇总
    （在位段原长 + 已耗用流水长度，已取走的岩芯仍计入原长）。
    """

    old_box_no: str = Field(..., min_length=1, description="旧箱标签（出芯顺序中的实物标签）")
    length_cm: Optional[Annotated[int, Field(strict=True, gt=0)]] = Field(
        None, description="旧箱原长（厘米）；省略则按台账汇总，含已取走岩芯")


class GapBoundIn(BaseModel):
    """相邻两个旧箱之间缺失长度的上下限（整数厘米，含端点）。"""

    low_cm: IntCm = Field(..., description="缺失长度下限（厘米，含）")
    high_cm: IntCm = Field(..., description="缺失长度上限（厘米，含）")

    @model_validator(mode="after")
    def _check_bounds(self):
        if self.high_cm < self.low_cm:
            raise ValueError("缺失长度上限 high_cm 不得小于下限 low_cm（端点含）")
        return self


class RoundRangeSpecIn(BaseModel):
    """回次范围规格（不含回次号；更正时回次号取自路径）。"""

    start_cm: IntCm = Field(..., description="回次起始深度（厘米，含）")
    end_cm: IntCm = Field(..., description="回次终止深度（厘米，不含）")
    boxes: List[RoundBoxIn] = Field(..., min_length=1,
                                    description="依出芯顺序排列的旧箱（至少一个）")
    gaps: List[GapBoundIn] = Field(
        default_factory=list,
        description="相邻箱间缺失上下限，顺序与箱间顺序一致；数量须为 boxes 数 - 1")

    @model_validator(mode="after")
    def _check_round(self):
        if self.end_cm <= self.start_cm:
            raise ValueError("回次深度段必须满足 end_cm > start_cm（半开区间）")
        if len(self.gaps) != len(self.boxes) - 1:
            raise ValueError(
                f"gaps 数量({len(self.gaps)})必须等于箱数-1({len(self.boxes) - 1})："
                "缺失只在相邻箱之间")
        labels = [b.old_box_no for b in self.boxes]
        if len(set(labels)) != len(labels):
            raise ValueError("同一回次的出芯箱序中旧箱号不得重复")
        return self

    model_config = {"json_schema_extra": {
        "example": {
            "start_cm": 1000, "end_cm": 1480,
            "boxes": [
                {"old_box_no": "K-01", "length_cm": 100},
                {"old_box_no": "K-02", "length_cm": 100},
                {"old_box_no": "K-03", "length_cm": 100},
                {"old_box_no": "K-04", "length_cm": 100},
            ],
            "gaps": [
                {"low_cm": 0, "high_cm": 30},
                {"low_cm": 30, "high_cm": 50},
                {"low_cm": 0, "high_cm": 80},
            ],
        }}}


class RoundCreateIn(RoundRangeSpecIn):
    """录入回次范围（创建第 1 版生效范围）。"""

    round_no: str = Field(..., min_length=1, description="回次号（同一回次的更正共享该号）")

    model_config = {"json_schema_extra": {
        "example": {
            "round_no": "R-2026-017",
            "start_cm": 1000, "end_cm": 1480,
            "boxes": [
                {"old_box_no": "K-01", "length_cm": 100},
                {"old_box_no": "K-02", "length_cm": 100},
                {"old_box_no": "K-03", "length_cm": 100},
                {"old_box_no": "K-04", "length_cm": 100},
            ],
            "gaps": [
                {"low_cm": 0, "high_cm": 30},
                {"low_cm": 30, "high_cm": 50},
                {"low_cm": 0, "high_cm": 80},
            ],
        }}}


class DepthCheckItemIn(BaseModel):
    """核对单中的一条已确认取样单项 + 其拟报深度段。

    两种定位方式二选一：
    - 引用已确认取样单流水：``order_no`` + ``item_seq``（对应
      ``/orders/confirm`` 成功返回的 item_seq），旧箱与箱内坐标取自耗用流水；
    - 直接给出旧箱坐标：``old_box_no`` + ``old_start_cm`` + ``old_end_cm``。
    两种方式都必须给 ``report_start_cm/report_end_cm``（拟报深度段）。
    """

    order_no: Optional[str] = Field(None, min_length=1, description="已确认取样单号（引用模式）")
    item_seq: Optional[Annotated[int, Field(strict=True, ge=1)]] = Field(
        None, description="该取样单内的项序号（从 1 起，引用模式）")
    old_box_no: Optional[str] = Field(None, min_length=1, description="旧箱号（直填模式）")
    old_start_cm: Optional[IntCm] = Field(None, description="样品在旧箱内起点（含，直填模式）")
    old_end_cm: Optional[IntCm] = Field(None, description="样品在旧箱内终点（不含，直填模式）")
    report_start_cm: IntCm = Field(..., description="拟报钻孔深度段起点（厘米，含）")
    report_end_cm: IntCm = Field(..., description="拟报钻孔深度段终点（厘米，不含）")

    @model_validator(mode="after")
    def _check_item(self):
        if self.report_end_cm <= self.report_start_cm:
            raise ValueError("拟报深度段必须满足 report_end_cm > report_start_cm（半开区间）")
        ref = self.order_no is not None or self.item_seq is not None
        direct = self.old_box_no is not None or self.old_start_cm is not None \
            or self.old_end_cm is not None
        if ref and direct:
            raise ValueError("引用模式(order_no+item_seq)与直填模式(old_box_no+旧区间)只能二选一")
        if ref:
            if self.order_no is None or self.item_seq is None:
                raise ValueError("引用模式必须同时提供 order_no 与 item_seq")
        elif direct:
            if not (self.old_box_no is not None and self.old_start_cm is not None
                    and self.old_end_cm is not None):
                raise ValueError("直填模式必须同时提供 old_box_no、old_start_cm、old_end_cm")
            if self.old_end_cm <= self.old_start_cm:
                raise ValueError("旧箱区间必须满足 old_end_cm > old_start_cm（半开区间）")
        else:
            raise ValueError("每条样品必须提供引用(order_no+item_seq)或直填(old_box_no+旧区间)定位")
        return self

    model_config = {"json_schema_extra": {
        "examples": [
            {"order_no": "O-2026-001", "item_seq": 1,
             "report_start_cm": 1130, "report_end_cm": 1150},
            {"old_box_no": "K-02", "old_start_cm": 0, "old_end_cm": 10,
             "report_start_cm": 1130, "report_end_cm": 1150},
        ]}}


class DepthCheckSheetIn(BaseModel):
    """提交本回次的核对单：同一套缺失分配能容纳全部样品才保存。"""

    sheet_no: str = Field(..., min_length=1, description="核对单号（全局唯一）")
    round_no: str = Field(..., min_length=1, description="所属回次号（按其当前生效范围核对）")
    items: List[DepthCheckItemIn] = Field(..., min_length=1, description="已确认取样单项及拟报深度段")

    model_config = {"json_schema_extra": {
        "example": {
            "sheet_no": "CK-2026-017-01",
            "round_no": "R-2026-017",
            "items": [
                {"old_box_no": "K-02", "old_start_cm": 0, "old_end_cm": 10,
                 "report_start_cm": 1130, "report_end_cm": 1150},
                {"old_box_no": "K-03", "old_start_cm": 0, "old_end_cm": 10,
                 "report_start_cm": 1250, "report_end_cm": 1265},
            ],
        }}}


# ---------- 井深核对响应模型 ----------

class RoundBoxOut(BaseModel):
    pos: int
    old_box_no: str
    length_cm: int
    length_source: Literal["input", "ledger"] = "input"


class GapBoundOut(BaseModel):
    gap_index: int
    between: List[str] = Field(..., description="该间隙两侧的旧箱号 [左箱, 右箱]")
    low_cm: int
    high_cm: int


class RoundRangeOut(BaseModel):
    round_no: str
    range_id: int
    version: int
    start_cm: int
    end_cm: int
    advance_cm: int
    total_box_length_cm: int
    required_gap_cm: int
    boxes: List[RoundBoxOut]
    gaps: List[GapBoundOut]
    version_count: int = 1
    created_at: Optional[str] = None


class RoundListOut(BaseModel):
    rounds: List[RoundRangeOut]


class DepthCheckSampleOut(BaseModel):
    item_seq: int
    old_box_no: str
    box_pos: int
    old_start_cm: int
    old_end_cm: int
    length_cm: int
    report_start_cm: int
    report_end_cm: int
    depth_start_cm: int = Field(..., description="该样品在当前分配下的实际深度起点（含）")
    depth_end_cm: int = Field(..., description="实际深度终点（不含）")
    order_no: Optional[str] = None
    order_item_seq: Optional[int] = None


class GapAllocationOut(BaseModel):
    gap_index: int
    between: List[str]
    low_cm: int
    high_cm: int
    length_cm: int


class DepthCheckSheetOut(BaseModel):
    sheet_no: str
    round_no: str
    status: Literal["saved"]
    range_id: int
    range_version: int
    start_cm: int
    end_cm: int
    advance_cm: int
    box_count: int
    box_lengths_cm: List[int]
    gap_lengths_cm: List[int] = Field(..., description="各箱间缺失长度，按箱间顺序")
    gaps: List[GapAllocationOut]
    samples: List[DepthCheckSampleOut]
    created_at: Optional[str] = None


class DepthCheckConflictOut(BaseModel):
    """整单冲突的结构化退回体（HTTP 400）。"""

    sheet_no: Optional[str] = None
    round_no: str
    status: Literal["conflict"] = "conflict"
    reason: str
    conflict_item: Optional[int] = None
    range_id: Optional[int] = None
    range_version: Optional[int] = None
    closure_ok: Optional[bool] = None
    required_gap_cm: Optional[int] = None
    gap_sum_bounds: Optional[List[int]] = None
    solo: List[dict] = Field(default_factory=list,
                              description="逐项单独试算结果：单项可行而整单冲突时用于定位")


class DepthCheckTrialOut(BaseModel):
    """试算不落库结果。"""

    feasible: bool
    round_no: str
    range_id: int
    range_version: int
    result: Optional[DepthCheckSheetOut] = None
    conflict: Optional[DepthCheckConflictOut] = None


class RecheckOut(BaseModel):
    """旧单按当前生效范围复查的结果。"""

    sheet_no: str
    round_no: str
    saved_range_id: int
    saved_range_version: int
    current_range_id: int
    current_range_version: int
    range_changed: bool
    usable: bool
    reason: Optional[str] = None
    conflict_item: Optional[int] = None
    gap_lengths_cm: List[int] = Field(default_factory=list)
    gaps: List[GapAllocationOut] = Field(default_factory=list)
    samples: List[DepthCheckSampleOut] = Field(default_factory=list)
    conflict: Optional[DepthCheckConflictOut] = None


class RecheckLogOut(BaseModel):
    sheet_no: str
    current_range_version: int
    usable: bool
    reason: Optional[str] = None
    checked_at: Optional[str] = None
