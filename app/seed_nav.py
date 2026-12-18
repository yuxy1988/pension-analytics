# -*- coding: utf-8 -*-
"""种子导入：把本地存量净值快照灌入 SQLite

数据源（项目根相对路径）：
- data/ext/ifind_pension_nav.json  养老金产品净值（iFinD 全量快照）
  格式: {thscode: {"time": [...], "table": {"unit_nv": [...], "accum_unit_nv": [...], "adjustment_nv": [...]}}}

用法（server/ 目录下）:
    DB_PATH=data_local/pension.db .venv/bin/python seed_nav.py
迁移服务器时同库复用：先 rsync data/ext/ 到服务器，再执行本脚本。
"""
import json
import os
import sqlite3
import sys

DB_PATH = os.environ.get("DB_PATH", "data_local/pension.db")
SRC = os.environ.get("SEED_SRC", "../data/ext/ifind_pension_nav.json")


def main() -> None:
    with open(SRC, encoding="utf-8") as f:
        data = json.load(f)

    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    rows = []
    for thscode, payload in data.items():
        code = thscode.removesuffix(".YLJ").upper()
        times = payload.get("time") or []
        tab = payload.get("table") or {}
        unit = tab.get("unit_nv") or []
        acc = tab.get("accum_unit_nv") or []
        adj = tab.get("adjustment_nv") or []
        for j, day in enumerate(times):
            rows.append((
                "pension", code, day,
                unit[j] if j < len(unit) else None,
                acc[j] if j < len(acc) else None,
                adj[j] if j < len(adj) else None,
            ))

    conn.executemany(
        """INSERT INTO nav (kind, code, date, unit_nv, acc_nv, adj_nv)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT (kind, code, date) DO UPDATE SET
             unit_nv=excluded.unit_nv, acc_nv=excluded.acc_nv, adj_nv=excluded.adj_nv""",
        rows,
    )
    conn.commit()
    n_codes = conn.execute(
        "SELECT COUNT(DISTINCT code) c FROM nav WHERE kind='pension'"
    ).fetchone()[0]
    n_rows = conn.execute("SELECT COUNT(*) c FROM nav WHERE kind='pension'").fetchone()[0]
    conn.close()
    print(f"seed done: {n_codes} codes, {n_rows} rows -> {DB_PATH}")


if __name__ == "__main__":
    sys.exit(main())
