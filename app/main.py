# -*- coding: utf-8 -*-
"""FastAPI 入口：/health、产品与净值查询、手动任务触发、APScheduler 日更"""
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.staticfiles import StaticFiles

from . import config, db
from .jobs import fund_rank, nav_sync
from .webapp import routes as web_routes

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    # 定时任务：每日 18:30 (Asia/Shanghai) 拉取 iFinD 净值
    from apscheduler.schedulers.background import BackgroundScheduler

    sched = BackgroundScheduler(timezone=config.TZ)
    sched.add_job(
        _run_nav_sync,
        "cron",
        hour=config.NAV_SYNC_CRON_HOUR,
        minute=config.NAV_SYNC_CRON_MINUTE,
        id="nav_sync_daily",
        replace_existing=True,
        max_instances=1,
    )
    # 每周六凌晨增量更新全市场基金排名（首次全量约 105 分钟）
    sched.add_job(
        _run_fund_rank,
        "cron",
        day_of_week="sat",
        hour=config.FUND_RANK_CRON_HOUR,
        minute=config.FUND_RANK_CRON_MINUTE,
        id="fund_rank_weekly",
        replace_existing=True,
        max_instances=1,
    )
    sched.start()
    log.info("scheduler started: nav_sync_daily @ %02d:%02d, fund_rank_weekly @ sat %02d:%02d %s",
             config.NAV_SYNC_CRON_HOUR, config.NAV_SYNC_CRON_MINUTE,
             config.FUND_RANK_CRON_HOUR, config.FUND_RANK_CRON_MINUTE, config.TZ)
    yield
    sched.shutdown(wait=False)


def _run_nav_sync():
    import json
    import traceback
    import datetime

    with db.get_db() as conn:
        cur = conn.execute(
            "INSERT INTO job_log (job, started_at, status) VALUES ('nav_sync', ?, 'running')",
            (datetime.datetime.now().isoformat(timespec="seconds"),),
        )
        job_id = cur.lastrowid
    try:
        detail = nav_sync.run()
        status = "ok"
    except Exception:
        detail = {"error": traceback.format_exc(limit=5)}
        status = "fail"
        log.error("nav_sync 失败: %s", detail["error"])
    with db.get_db() as conn:
        conn.execute(
            "UPDATE job_log SET finished_at=?, status=?, detail=? WHERE id=?",
            (
                datetime.datetime.now().isoformat(timespec="seconds"),
                status,
                json.dumps(detail, ensure_ascii=False),
                job_id,
            ),
        )


import threading

_fund_rank_lock = threading.Lock()


def _run_fund_rank(full: bool = False):
    """全市场基金排名（job_log 记录，供调度与手动触发共用）"""
    import json
    import traceback
    import datetime

    if not _fund_rank_lock.acquire(blocking=False):
        log.warning("fund_rank 已在运行，跳过本次触发")
        return
    try:
        with db.get_db() as conn:
            cur = conn.execute(
                "INSERT INTO job_log (job, started_at, status) VALUES ('fund_rank', ?, 'running')",
                (datetime.datetime.now().isoformat(timespec="seconds"),),
            )
            job_id = cur.lastrowid
        try:
            detail = fund_rank.run(full=full)
            status = "ok"
        except Exception:
            detail = {"error": traceback.format_exc(limit=5)}
            status = "fail"
            log.error("fund_rank 失败: %s", detail["error"])
        with db.get_db() as conn:
            conn.execute(
                "UPDATE job_log SET finished_at=?, status=?, detail=? WHERE id=?",
                (
                    datetime.datetime.now().isoformat(timespec="seconds"),
                    status,
                    json.dumps(detail, ensure_ascii=False),
                    job_id,
                ),
            )
    finally:
        _fund_rank_lock.release()


app = FastAPI(title="Pension Analytics", lifespan=lifespan)

# Web 静态站（页面 + API）移植：数据层/路由挂载在根路径，保留本文件的 /api/v1/* 与 /health
app.include_router(web_routes.router)
_static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")


@app.get("/health")
def health():
    with db.get_db() as conn:
        row = conn.execute(
            "SELECT * FROM job_log WHERE job='nav_sync' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        row_fr = conn.execute(
            "SELECT * FROM job_log WHERE job='fund_rank' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        n_nav = conn.execute("SELECT COUNT(*) c FROM nav").fetchone()["c"]
    return {
        "status": "ok",
        "db": config.DB_PATH,
        "nav_rows": n_nav,
        "last_nav_sync": dict(row) if row else None,
        "last_fund_rank": dict(row_fr) if row_fr else None,
    }


@app.get("/api/v1/products")
def list_products():
    with db.get_db() as conn:
        rows = conn.execute(
            "SELECT code, name, kind, manager, meta FROM product ORDER BY code"
        ).fetchall()
    return {"products": [dict(r) for r in rows]}


@app.get("/api/v1/products/{code}/nav")
def product_nav(
    code: str,
    kind: str = "pension",
    start: str | None = Query(None, description="YYYY-MM-DD"),
    end: str | None = Query(None, description="YYYY-MM-DD"),
):
    q = "SELECT date, unit_nv, acc_nv, adj_nv FROM nav WHERE kind=? AND code=?"
    args: list = [kind, code.upper()]
    if start:
        q += " AND date >= ?"
        args.append(start)
    if end:
        q += " AND date <= ?"
        args.append(end)
    q += " ORDER BY date"
    with db.get_db() as conn:
        rows = conn.execute(q, args).fetchall()
    if not rows:
        raise HTTPException(404, "no nav data for this code/range")
    return {"code": code.upper(), "kind": kind, "count": len(rows),
            "nav": [dict(r) for r in rows]}


@app.get("/api/v1/jobs/last")
def jobs_last():
    with db.get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM job_log ORDER BY id DESC LIMIT 20"
        ).fetchall()
    return {"jobs": [dict(r) for r in rows]}


@app.post("/api/v1/jobs/nav-sync/run")
def trigger_nav_sync():
    """手动触发一次净值拉取（测试/补数用）"""
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(_run_nav_sync)
        fut.result(timeout=1800)
    return {"message": "nav_sync finished, see /api/v1/jobs/last"}


@app.post("/api/v1/jobs/fund-rank/run")
def trigger_fund_rank(full: bool = False):
    """手动触发全市场基金排名（异步；首次全量约 105 分钟，进度见容器日志/job_log）"""
    if _fund_rank_lock.locked():
        return {"started": False, "message": "fund_rank already running"}
    threading.Thread(target=_run_fund_rank, kwargs={"full": full}, daemon=True).start()
    return {"started": True, "full": full, "message": "see /api/v1/jobs/last"}
