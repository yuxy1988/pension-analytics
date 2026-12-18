# -*- coding: utf-8 -*-
"""SQLite 连接与建表

设计要点（docs/云服务器搭建方案.md §3）：
- 单文件库 + WAL 模式，衍生指标不落库、查询时实时计算
- nav 表 (kind, code, date) 唯一：kind ∈ pension(YLJ) / yh(银行理财) / fund(公募)
- job_log 记录每次定时/手动任务的运行结果
"""
import sqlite3
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS product (
    code          TEXT PRIMARY KEY,        -- 如 05A001（不带 .YLJ 后缀）
    name          TEXT,
    kind          TEXT,                    -- pension / yh / fund
    manager       TEXT,                    -- 投管人
    meta          TEXT                     -- JSON 杂项（成立日、费率等）
);

CREATE TABLE IF NOT EXISTS nav (
    kind          TEXT NOT NULL,
    code          TEXT NOT NULL,
    date          TEXT NOT NULL,           -- YYYY-MM-DD
    unit_nv       REAL,
    acc_nv        REAL,
    adj_nv        REAL,
    PRIMARY KEY (kind, code, date)
);

CREATE TABLE IF NOT EXISTS fund (
    code          TEXT PRIMARY KEY,        -- 公募基金代码
    name          TEXT,
    type          TEXT
);

CREATE TABLE IF NOT EXISTS holding (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    product_code  TEXT NOT NULL,
    report_date   TEXT NOT NULL,           -- 季报报告期 YYYY-09-30
    rank          INTEGER,
    stock_code    TEXT,
    stock_name    TEXT,
    weight        REAL,
    UNIQUE (product_code, report_date, stock_code)
);

CREATE TABLE IF NOT EXISTS stock_daily (
    ts_code       TEXT NOT NULL,
    date          TEXT NOT NULL,
    close         REAL,
    total_mv      REAL,                    -- 总市值（万元，tushare 口径）
    pe_ttm        REAL,
    pb            REAL,
    PRIMARY KEY (ts_code, date)
);

CREATE TABLE IF NOT EXISTS index_daily (
    index_code    TEXT NOT NULL,
    date          TEXT NOT NULL,
    close         REAL,
    PRIMARY KEY (index_code, date)
);

CREATE TABLE IF NOT EXISTS portfolio (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    note          TEXT
);

CREATE TABLE IF NOT EXISTS portfolio_item (
    portfolio_id  INTEGER NOT NULL REFERENCES portfolio(id) ON DELETE CASCADE,
    code          TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'pension',
    weight        REAL NOT NULL,
    PRIMARY KEY (portfolio_id, code, kind)
);

CREATE TABLE IF NOT EXISTS job_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job           TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT,                    -- running / ok / fail
    detail        TEXT                     -- JSON：行数、错误信息等
);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def get_db():
    conn = connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with get_db() as conn:
        conn.executescript(SCHEMA)
