"""SQLite 连接、建表与事务管理。

并发策略：
- WAL 模式允许一个写事务与多个读事务并发；
- 所有写操作都在 ``BEGIN IMMEDIATE`` 事务内执行，写事务串行化，
  配合 busy_timeout 让后到的写请求等待而不是立刻报锁；
- 每个请求使用独立连接（FastAPI 依赖注入），请求结束即关闭；
- 连接以 autocommit 模式（isolation_level=None）打开，事务边界完全显式。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

from .config import get_db_path

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
PRAGMA busy_timeout=10000;

CREATE TABLE IF NOT EXISTS boxes (
    box_no      TEXT PRIMARY KEY,             -- 现箱号（箱首编号，全局唯一）
    old_box_no  TEXT NOT NULL,                -- 该箱首所属旧箱标签
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 完整在位的岩芯段。耗用后由原段拆为 0..2 个剩余段，原段删除；
-- 耗用事实另在 consumptions 留账。
CREATE TABLE IF NOT EXISTS segments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    box_no          TEXT NOT NULL REFERENCES boxes(box_no),
    cur_start_cm    INTEGER NOT NULL,         -- 现箱坐标，半开区间 [start, end)
    cur_end_cm      INTEGER NOT NULL,
    old_box_no      TEXT NOT NULL,            -- 实物来源的旧箱标签
    old_start_cm    INTEGER NOT NULL,         -- 旧箱坐标（半开区间）
    old_end_cm      INTEGER NOT NULL,
    orientation     TEXT NOT NULL CHECK (orientation IN ('forward','reverse')),
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (cur_end_cm > cur_start_cm),
    CHECK (old_end_cm > old_start_cm)
);

CREATE INDEX IF NOT EXISTS idx_segments_old
    ON segments(old_box_no, old_start_cm, old_end_cm);
CREATE INDEX IF NOT EXISTS idx_segments_box
    ON segments(box_no, cur_start_cm, cur_end_cm);

-- 耗用流水（一箱整段区间为一条）
CREATE TABLE IF NOT EXISTS consumptions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no        TEXT NOT NULL,
    item_seq        INTEGER NOT NULL,         -- 取样单内序号（从 1 起）
    old_box_no      TEXT NOT NULL,
    old_start_cm    INTEGER NOT NULL,
    old_end_cm      INTEGER NOT NULL,
    box_no          TEXT NOT NULL,
    cur_start_cm    INTEGER NOT NULL,
    cur_end_cm      INTEGER NOT NULL,
    orientation     TEXT NOT NULL,
    length_cm       INTEGER NOT NULL,
    consumed_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_cons_order ON consumptions(order_no);
CREATE INDEX IF NOT EXISTS idx_cons_old
    ON consumptions(old_box_no, old_start_cm);

-- 取样单台账：确认成功 / 整单退回均留痕
CREATE TABLE IF NOT EXISTS orders (
    order_no    TEXT PRIMARY KEY,
    status      TEXT NOT NULL CHECK (status IN ('confirmed','rejected')),
    item_count  INTEGER NOT NULL,
    reason      TEXT,                          -- 退回原因
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ---------- 回次井深核对 ----------
-- 回次缺失范围的版本族：同一 round_no 每次更正插入新版本，
-- 当前生效范围 = 同 round_no 下 version 最大的一行；旧版本保留供旧单快照复查。
CREATE TABLE IF NOT EXISTS depth_ranges (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    round_no              TEXT NOT NULL,        -- 回次号
    version               INTEGER NOT NULL,     -- 版本号，同回次从 1 递增
    start_cm              INTEGER NOT NULL,     -- 回次起始深度（厘米，含）
    end_cm                INTEGER NOT NULL,    -- 回次终止深度（厘米，不含）
    advance_cm            INTEGER NOT NULL,     -- 进尺 = end - start
    total_box_length_cm   INTEGER NOT NULL,    -- 本版各旧箱原长之和
    required_gap_cm       INTEGER NOT NULL,     -- 闭合所需缺失总长 = advance - 箱长和
    created_at            TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (round_no, version),
    CHECK (end_cm > start_cm)
);

-- 某版本范围内依出芯顺序排列的旧箱（pos 从 0 起）
CREATE TABLE IF NOT EXISTS depth_range_boxes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    range_id      INTEGER NOT NULL REFERENCES depth_ranges(id) ON DELETE CASCADE,
    pos           INTEGER NOT NULL,
    old_box_no    TEXT NOT NULL,
    length_cm     INTEGER NOT NULL CHECK (length_cm > 0),  -- 旧箱原长（含已取走岩芯）
    length_source TEXT NOT NULL DEFAULT 'input' CHECK (length_source IN ('input','ledger')),
    UNIQUE (range_id, pos),
    UNIQUE (range_id, old_box_no)
);

-- 某版本范围内相邻箱间缺失长度上下限（gap_index=i 位于第 i 与第 i+1 箱之间）
CREATE TABLE IF NOT EXISTS depth_range_gaps (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    range_id    INTEGER NOT NULL REFERENCES depth_ranges(id) ON DELETE CASCADE,
    gap_index   INTEGER NOT NULL,
    low_cm      INTEGER NOT NULL CHECK (low_cm >= 0),   -- 含端点
    high_cm     INTEGER NOT NULL CHECK (high_cm >= low_cm),
    UNIQUE (range_id, gap_index)
);

CREATE INDEX IF NOT EXISTS idx_drange_round ON depth_ranges(round_no, version);

-- 井深核对单：仅当存在同一套缺失分配使全部样品落入拟报段时写入
CREATE TABLE IF NOT EXISTS depth_check_sheets (
    sheet_no            TEXT PRIMARY KEY,      -- 核对单号
    round_no            TEXT NOT NULL,
    range_id            INTEGER NOT NULL REFERENCES depth_ranges(id),  -- 开单时快照的生效版本
    range_version       INTEGER NOT NULL,
    start_cm            INTEGER NOT NULL,
    end_cm              INTEGER NOT NULL,
    status              TEXT NOT NULL DEFAULT 'saved' CHECK (status IN ('saved')),
    gap_lengths_json    TEXT NOT NULL,         -- 本次保存的各箱间缺失长度 JSON 数组
    prefix_gaps_json    TEXT,                  -- 各箱前缺失累计（诊断/复查用）
    created_at          TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_dsheet_round ON depth_check_sheets(round_no);
CREATE INDEX IF NOT EXISTS idx_dsheet_range ON depth_check_sheets(range_id);

-- 核对单内各样品的定位、拟报段与保存时求得的实际深度
CREATE TABLE IF NOT EXISTS depth_check_sheet_items (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_no            TEXT NOT NULL REFERENCES depth_check_sheets(sheet_no) ON DELETE CASCADE,
    item_seq            INTEGER NOT NULL,      -- 核对单内序号（从 1 起）
    order_no            TEXT,                 -- 引用的已确认取样单号（直填模式可空）
    order_item_seq      INTEGER,               -- 引用的取样单项序号
    old_box_no          TEXT NOT NULL,
    box_pos             INTEGER NOT NULL,
    old_start_cm        INTEGER NOT NULL,
    old_end_cm          INTEGER NOT NULL,
    report_start_cm     INTEGER NOT NULL,
    report_end_cm       INTEGER NOT NULL,
    depth_start_cm      INTEGER NOT NULL,      -- 可行分配下的实际深度区间
    depth_end_cm        INTEGER NOT NULL,
    UNIQUE (sheet_no, item_seq)
);

-- 旧单按当前生效范围复查的留痕
CREATE TABLE IF NOT EXISTS depth_check_rechecks (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_no            TEXT NOT NULL REFERENCES depth_check_sheets(sheet_no) ON DELETE CASCADE,
    current_range_id    INTEGER NOT NULL,
    current_version     INTEGER NOT NULL,
    usable              INTEGER NOT NULL,      -- 1=当前范围下仍可采用
    reason              TEXT,
    gap_lengths_json    TEXT,
    checked_at          TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_drecheck_sheet ON depth_check_rechecks(sheet_no);
"""


def connect(db_path=None) -> sqlite3.Connection:
    if db_path is None:
        db_path = get_db_path()
    conn = sqlite3.connect(
        str(db_path),
        isolation_level=None,           # autocommit：事务由我们显式管理
        timeout=10.0,                   # 与 busy_timeout 呼应
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_db(db_path=None) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def get_conn() -> Iterator[sqlite3.Connection]:
    """FastAPI 依赖：每请求一个连接。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_tx(conn: sqlite3.Connection):
    """显式写事务：BEGIN IMMEDIATE 立即获取写锁，写事务整体串行。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
