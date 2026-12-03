"""回次井深核对：箱间缺失分配的整数可行性求解（纯逻辑，不依赖数据库）。

坐标约定
========
- 所有深度 / 长度均为整数厘米；深度段一律半开区间 ``[start, end)``。
- 一个回次深度轴为 ``[start_cm, end_cm)``，进尺 ``D = end_cm - start_cm``。
- ``n`` 个旧箱按出芯顺序排列，各箱**原长** ``L[k]``（已取走的岩芯仍计入）。
- 缺失只发生在相邻箱之间：``n-1`` 个缺失长度 ``g[i]`` 为整数，且
  ``low[i] <= g[i] <= high[i]``（上下限含端点），``low >= 0``。
- 闭合约束：``sum(L) + sum(g) = D``。

位置映射
========
令 ``SL[k] = sum_{p<k} L[p]``（箱 k 之前各箱原长之和），
令 ``P[k] = sum_{i<k} g[i]``（箱 k 之前各箱间缺失之和），
则 ``P[0] = 0``，且闭合约束给出 ``P[n-1] = G = D - sum(L)``。

样品 j 属于箱 ``k_j``，在旧箱原坐标内占 ``[a_j, b_j)``
（``0 <= a_j < b_j <= L[k_j]``），它在回次深度轴上的实际区间为::

    [ start + SL[k] + P[k] + a,  start + SL[k] + P[k] + b )

拟报深度段 ``[r0, r1)`` 要求样品**完整落入**（端点相接允许）::

    r0 <= start + SL[k] + P[k] + a
    start + SL[k] + P[k] + b <= r1

即对每个被样品占用的前缀变量 ``P[k]`` 给出整数区间约束。

求解方法
========
约束图是一条链：变量 ``P[0..n-1]``，相邻变量之间是缺失长度的差值区间
``lo <= P[k+1]-P[k] <= hi``，端点 ``P[0]=0``、``P[n-1]=G`` 固定，
另有各箱样品聚合成的一元区间。前向区间传播得到每个 ``P[k]`` 的精确可达
区间，再从固定末端回溯构造一组确定的整数分配。区间均为整数区间，
非空即存在整数解。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

# 仅用于把“无样品约束”的一元区间表示成足够宽的整数边界
_INF = 10**30


@dataclass(frozen=True)
class SamplePlace:
    """一条待核对样品在回次布局中的已知位置与拟报深度段。"""

    seq: int
    box_index: int          # 在回次有序旧箱列表中的下标（0 起）
    old_start_cm: int       # 样品在旧箱原坐标内的起点（含）
    old_end_cm: int         # 终点（不含）
    report_start_cm: int    # 拟报深度段起点（含）
    report_end_cm: int      # 拟报深度段终点（不含）
    order_no: Optional[str] = None
    order_item_seq: Optional[int] = None


@dataclass
class SolveOutcome:
    """求解结果。``feasible=False`` 时携带结构化诊断。"""

    feasible: bool
    gap_lengths_cm: List[int] = field(default_factory=list)
    prefix_gap_cm: List[int] = field(default_factory=list)
    sample_depths_cm: List[Tuple[int, int]] = field(default_factory=list)
    reason: Optional[str] = None
    conflict_item: Optional[int] = None
    failed_box_index: Optional[int] = None
    required_gap_cm: Optional[int] = None
    gap_sum_bounds: Optional[Tuple[int, int]] = None
    closure_ok: Optional[bool] = None


def closure_gap_total(start_cm: int, end_cm: int,
                      box_lengths: Sequence[int]) -> int:
    """闭合所要求的箱间缺失总长 G = 进尺 - 各箱原长之和。"""
    return (end_cm - start_cm) - sum(box_lengths)


def closure_feasible(start_cm: int, end_cm: int, box_lengths: Sequence[int],
                     gap_bounds: Sequence[Tuple[int, int]]) -> Tuple[bool, int, Tuple[int, int]]:
    """只校验范围自身能否闭合：``sum(low) <= G <= sum(high)``。

    返回 ``(是否可闭合, 所需缺失总长 G, (下限之和, 上限之和))``。
    """
    g_required = closure_gap_total(start_cm, end_cm, box_lengths)
    lo_sum = sum(lo for lo, _ in gap_bounds)
    hi_sum = sum(hi for _, hi in gap_bounds)
    return lo_sum <= g_required <= hi_sum, g_required, (lo_sum, hi_sum)


def _sample_unary_interval(s: SamplePlace, start_cm: int,
                          prefix_box_length: int) -> Tuple[int, int]:
    """把单条样品的落入约束换算为对 ``P[k]`` 的 ``[ulo, uhi]`` 整数区间。"""
    ulo = s.report_start_cm - start_cm - prefix_box_length - s.old_start_cm
    uhi = s.report_end_cm - start_cm - prefix_box_length - s.old_end_cm
    return ulo, uhi


def solve_allocation(
    *,
    start_cm: int,
    end_cm: int,
    box_lengths: Sequence[int],
    gap_bounds: Sequence[Tuple[int, int]],
    samples: Sequence[SamplePlace],
) -> SolveOutcome:
    """求同一套箱间缺失分配，使全部样品完整落入各自拟报深度段。

    成功时返回的 ``gap_lengths_cm`` 长度为 ``n-1``（按箱间顺序），
    ``sample_depths_cm`` 与入参 ``samples`` 同序，为各样品实际深度区间。
    """
    n = len(box_lengths)
    if n == 0:
        return SolveOutcome(False, reason="回次至少需要一个旧箱")
    if len(gap_bounds) != n - 1:
        return SolveOutcome(
            False,
            reason=f"缺失上下限数量 {len(gap_bounds)} 与相邻箱间数 {n - 1} 不一致",
        )
    for i, (lo, hi) in enumerate(gap_bounds):
        if lo < 0 or hi < lo:
            return SolveOutcome(False, reason=f"第 {i + 1} 个箱间缺失范围非法：[{lo}, {hi}]")
    if end_cm <= start_cm:
        return SolveOutcome(False, reason="回次深度段必须满足 end_cm > start_cm")

    lo = [int(b[0]) for b in gap_bounds]
    hi = [int(b[1]) for b in gap_bounds]
    g_required = closure_gap_total(start_cm, end_cm, box_lengths)
    lo_sum, hi_sum = sum(lo), sum(hi)
    closure_ok = lo_sum <= g_required <= hi_sum

    # 箱 k 之前各箱原长之和 SL[k]
    sl = [0] * n
    for k in range(1, n):
        sl[k] = sl[k - 1] + box_lengths[k - 1]

    # 每个前缀变量 P[k] 的一元允许区间 U[k]（样品约束聚合）
    u_lo = [-_INF] * n
    u_hi = [_INF] * n
    box_samples: List[List[SamplePlace]] = [[] for _ in range(n)]
    for s in samples:
        if not (0 <= s.box_index < n):
            return SolveOutcome(
                False, reason=f"样品第 {s.seq} 项指向不在本回次箱序中的箱下标 {s.box_index}",
                conflict_item=s.seq, closure_ok=closure_ok,
                required_gap_cm=g_required, gap_sum_bounds=(lo_sum, hi_sum),
            )
        if not (0 <= s.old_start_cm < s.old_end_cm <= box_lengths[s.box_index]):
            return SolveOutcome(
                False,
                reason=(f"样品第 {s.seq} 项旧箱区间 [{s.old_start_cm}, {s.old_end_cm}) "
                        f"超出该箱原长 {box_lengths[s.box_index]}"),
                conflict_item=s.seq, failed_box_index=s.box_index,
                closure_ok=closure_ok, required_gap_cm=g_required,
                gap_sum_bounds=(lo_sum, hi_sum),
            )
        ulo, uhi = _sample_unary_interval(s, start_cm, sl[s.box_index])
        box_samples[s.box_index].append(s)
        if ulo > uhi:
            # 拟报段比样品本身还短：任何分配都无法完整容纳
            return SolveOutcome(
                False,
                reason=(f"第 {s.seq} 项样品长度 {s.old_end_cm - s.old_start_cm}cm "
                        f"大于拟报深度段长度 {s.report_end_cm - s.report_start_cm}cm，"
                        "不可能完整落入"),
                conflict_item=s.seq, failed_box_index=s.box_index,
                closure_ok=closure_ok, required_gap_cm=g_required,
                gap_sum_bounds=(lo_sum, hi_sum),
            )
        u_lo[s.box_index] = max(u_lo[s.box_index], ulo)
        u_hi[s.box_index] = min(u_hi[s.box_index], uhi)

    # 端点固定：P[0]=0；P[n-1]=G（闭合）
    u_lo[0] = max(u_lo[0], 0)
    u_hi[0] = min(u_hi[0], 0)
    u_lo[n - 1] = max(u_lo[n - 1], g_required)
    u_hi[n - 1] = min(u_hi[n - 1], g_required)

    if u_lo[0] > u_hi[0]:
        bad = box_samples[0]
        return SolveOutcome(
            False,
            reason=_conflict_reason(0, box_samples[0], u_lo[0], u_hi[0],
                                    g_required, (lo_sum, hi_sum), closure_ok),
            conflict_item=bad[-1].seq if bad else None,
            failed_box_index=0, closure_ok=closure_ok,
            required_gap_cm=g_required, gap_sum_bounds=(lo_sum, hi_sum),
        )
    if u_lo[n - 1] > u_hi[n - 1]:
        bad = box_samples[n - 1]
        return SolveOutcome(
            False,
            reason=_conflict_reason(n - 1, box_samples[n - 1], u_lo[n - 1], u_hi[n - 1],
                                    g_required, (lo_sum, hi_sum), closure_ok),
            conflict_item=bad[-1].seq if bad else None,
            failed_box_index=n - 1, closure_ok=closure_ok,
            required_gap_cm=g_required, gap_sum_bounds=(lo_sum, hi_sum),
        )

    # 前向传播：F[k] = U[k] ∩ (F[k-1] + [lo[k-1], hi[k-1]])
    f_lo = [0] * n
    f_hi = [0] * n
    f_lo[0], f_hi[0] = u_lo[0], u_hi[0]
    for k in range(1, n):
        reach_lo = f_lo[k - 1] + lo[k - 1]
        reach_hi = f_hi[k - 1] + hi[k - 1]
        flo = max(u_lo[k], reach_lo)
        fhi = min(u_hi[k], reach_hi)
        f_lo[k], f_hi[k] = flo, fhi
        if flo > fhi:
            bad = box_samples[k]
            if bad:
                reason = _conflict_reason(k, bad, u_lo[k], u_hi[k],
                                           g_required, (lo_sum, hi_sum), closure_ok,
                                           stage="prefix")
                conflict_item = bad[-1].seq
            elif not closure_ok:
                reason = (f"回次范围无法闭合：各箱原长之和 {sum(box_lengths)}cm，"
                          f"进尺 {end_cm - start_cm}cm，所需箱间缺失总长 {g_required}cm，"
                          f"但各间隙上下限之和仅覆盖 [{lo_sum}, {hi_sum}]cm")
                conflict_item = None
            else:
                reason = f"第 {k + 1} 个箱位之前的缺失前缀在给定范围内无可行整数取值"
                conflict_item = None
            return SolveOutcome(
                False, reason=reason, conflict_item=conflict_item,
                failed_box_index=k, closure_ok=closure_ok,
                required_gap_cm=g_required, gap_sum_bounds=(lo_sum, hi_sum),
            )

    # 从固定末端 P[n-1]=G 回溯构造（每步取最小可行值，结果确定）
    prefix = [0] * n
    prefix[n - 1] = g_required
    for k in range(n - 1, 0, -1):
        p_k = prefix[k]
        cand_lo = max(f_lo[k - 1], p_k - hi[k - 1])
        cand_hi = min(f_hi[k - 1], p_k - lo[k - 1])
        if cand_lo > cand_hi:  # 理论上不可达：传播已保证
            return SolveOutcome(
                False, reason="求解器内部错误：回溯构造失败",
                failed_box_index=k - 1, closure_ok=closure_ok,
                required_gap_cm=g_required, gap_sum_bounds=(lo_sum, hi_sum),
            )
        prefix[k - 1] = cand_lo

    gaps_out = [prefix[i + 1] - prefix[i] for i in range(n - 1)]

    # 防御性复核：构造结果必须满足全部约束
    if sum(gaps_out) != g_required or any(
        not (lo[i] <= gaps_out[i] <= hi[i]) for i in range(n - 1)
    ):
        return SolveOutcome(False, reason="求解器内部错误：分配未满足范围/闭合约束")
    depths: List[Tuple[int, int]] = []
    for s in samples:
        base = start_cm + sl[s.box_index] + prefix[s.box_index]
        d0, d1 = base + s.old_start_cm, base + s.old_end_cm
        if not (s.report_start_cm <= d0 and d1 <= s.report_end_cm):
            return SolveOutcome(
                False,
                reason=f"求解器内部错误：样品第 {s.seq} 项未落入拟报段",
                conflict_item=s.seq,
            )
        depths.append((d0, d1))

    return SolveOutcome(
        feasible=True,
        gap_lengths_cm=gaps_out,
        prefix_gap_cm=prefix,
        sample_depths_cm=depths,
        closure_ok=True,
        required_gap_cm=g_required,
        gap_sum_bounds=(lo_sum, hi_sum),
    )


def _conflict_reason(k: int, bad: Sequence[SamplePlace], u_lo: int, u_hi: int,
                     g_required: int, sum_bounds: Tuple[int, int],
                     closure_ok: bool, stage: str = "unary") -> str:
    seqs = "、".join(str(s.seq) for s in bad)
    if not closure_ok:
        return (
            f"整回次无法对齐：各箱原长与箱间缺失之和不等于进尺；"
            f"所需缺失总长 {g_required}cm 超出间隙上下限之和 "
            f"[{sum_bounds[0]}, {sum_bounds[1]}]cm"
        )
    return (
        f"同一套缺失分配无法同时容纳全部样品：第 {seqs} 项所在的第 {k + 1} 个旧箱"
        f"（出芯顺序）要求其前缺失累计落在 [{u_lo}, {u_hi}]cm，"
        "与相邻箱间缺失上下限及闭合条件冲突（单项或许可行，整单无公共分配）"
    )


def solo_check(
    *,
    start_cm: int,
    end_cm: int,
    box_lengths: Sequence[int],
    gap_bounds: Sequence[Tuple[int, int]],
    sample: SamplePlace,
) -> SolveOutcome:
    """只放一条样品时的可行性（用于“单项可行但整单冲突”诊断）。"""
    return solve_allocation(
        start_cm=start_cm, end_cm=end_cm, box_lengths=box_lengths,
        gap_bounds=gap_bounds, samples=[sample],
    )
