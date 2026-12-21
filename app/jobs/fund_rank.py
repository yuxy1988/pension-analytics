# -*- coding: utf-8 -*-
"""全市场公募基金（股票型+混合型）区间收益排名任务（tushare）

- fund_basic 分页拉清单（market=O 场外、status=L 存续、股票型/混合型）
- fund_nav 逐只拉复权净值，取锚点日期端点净值算 ytd/y1/y2/y3
- 增量缓存 ext/fund_rank_cache.json：仅存锚点日期净值，断点续跑
- 输出 ext/fund_rank_market.json 供前端排名表使用

自包含 tushare 客户端（urllib，不依赖 tushare 包），凭证取 config.TUSHARE_TOKEN
"""
import datetime
import json
import logging
import os
import time
import urllib.error
import urllib.request

from .. import config

log = logging.getLogger("fund_rank")

API = "https://api.tushare.pro"
FUND_TYPES = ("股票型", "混合型")
WINDOWS = ("ytd", "y1", "y2", "y3")
FLUSH_EVERY = 500  # 每拉多少只落盘一次缓存（断点续跑）
MAX_GAP_DAYS = 45  # 起点净值日期与目标日期允许的最大偏差


def _paths():
    ext = os.path.join(config.WEB_DATA_DIR, "ext")
    return (os.path.join(ext, "fund_rank_market.json"),
            os.path.join(ext, "fund_rank_cache.json"))


def _call(api_name: str, params: dict, fields: str = "", retry: int = 4) -> list[dict]:
    """调 tushare，返回 [{col: val}, ...]；限频/网络错误指数退避重试"""
    body = json.dumps({
        "api_name": api_name, "token": config.TUSHARE_TOKEN,
        "params": params, "fields": fields,
    }).encode()
    for attempt in range(retry):
        try:
            req = urllib.request.Request(
                API, data=body, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                d = json.loads(r.read())
            if d.get("code") == 0:
                cols = d["data"]["fields"]
                return [dict(zip(cols, row)) for row in d["data"]["items"]]
            msg = str(d.get("msg"))
            if attempt == retry - 1:
                raise RuntimeError(f"{api_name} {params}: {msg[:120]}")
            wait = 2 ** attempt * 5
            log.warning("%s %s 返回错误(%s)，%ds 后重试", api_name, params.get("ts_code", ""), msg[:60], wait)
            time.sleep(wait)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            if attempt == retry - 1:
                raise
            time.sleep(2 ** attempt * 5)
    return []


def fetch_universe() -> dict[str, dict]:
    """全市场 股票型+混合型（场外、存续）清单：{code: {n, t}}"""
    out: dict[str, dict] = {}
    offset, limit = 0, 4000
    while True:
        rows = _call("fund_basic",
                     {"market": "O", "status": "L", "limit": limit, "offset": offset},
                     "ts_code,name,fund_type")
        for r in rows:
            if r.get("fund_type") in FUND_TYPES:
                out[r["ts_code"]] = {"n": r.get("name") or "", "t": r["fund_type"]}
        if len(rows) < limit:
            break
        offset += limit
    return out


def _anchors(today: datetime.date) -> dict[str, str]:
    """各窗口起点目标日期 yyyymmdd（取 <= 该日的最近净值日作为起点）"""
    return {
        "ytd": datetime.date(today.year - 1, 12, 31).strftime("%Y%m%d"),
        "y1": (today - datetime.timedelta(days=365)).strftime("%Y%m%d"),
        "y2": (today - datetime.timedelta(days=730)).strftime("%Y%m%d"),
        "y3": (today - datetime.timedelta(days=1095)).strftime("%Y%m%d"),
    }


def _pick(dates: list[str], target: str) -> str | None:
    """dates 升序，取 <= target 的最近日期；偏差超 MAX_GAP_DAYS 视为缺失"""
    import bisect
    i = bisect.bisect_right(dates, target) - 1
    if i < 0:
        return None
    d = dates[i]
    dt = (datetime.datetime.strptime(target, "%Y%m%d").date()
          - datetime.datetime.strptime(d, "%Y%m%d").date()).days
    return d if dt <= MAX_GAP_DAYS else None


def _load_cache(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _atomic_write(path: str, obj: dict):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def run(full: bool = False) -> dict:
    """执行排名构建。full=True 忽略缓存强制全量重拉。返回统计信息。"""
    if not config.TUSHARE_TOKEN:
        raise RuntimeError("TUSHARE_TOKEN 未配置")
    out_path, cache_path = _paths()
    os.makedirs(os.path.dirname(out_path), exist_ok=True)

    universe = fetch_universe()
    log.info("宇宙清单 %d 只（股票型+混合型）", len(universe))
    if not universe:
        raise RuntimeError("fund_basic 返回空清单")

    # 探测最新净值日期（用一只老基金）
    probe = _call("fund_nav", {"ts_code": "000001.OF"}, "ts_code,nav_date,adj_nav")
    latest = max(r["nav_date"] for r in probe) if probe else None
    if not latest:
        raise RuntimeError("无法探测最新净值日期")
    today = datetime.datetime.strptime(latest, "%Y%m%d").date()
    anchors = _anchors(today)
    pull_start = (today - datetime.timedelta(days=1095 + 60)).strftime("%Y%m%d")
    log.info("最新净值日 %s，锚点 %s", latest, anchors)

    cache = {} if full else _load_cache(cache_path)

    codes = sorted(universe)
    n_ok, n_skip, n_fail = 0, 0, 0
    t0 = time.time()
    for idx, code in enumerate(codes, 1):
        ent = cache.get(code)
        if ent and ent.get("last") == latest:
            n_skip += 1
            continue
        # 增量：有缓存则从缓存最后日期次日拉；否则从 y3 锚点前 60 天拉
        if ent and ent.get("last"):
            start = (datetime.datetime.strptime(ent["last"], "%Y%m%d").date()
                     + datetime.timedelta(days=1)).strftime("%Y%m%d")
        else:
            start = pull_start
        try:
            rows = _call("fund_nav", {"ts_code": code, "start_date": start},
                         "ts_code,nav_date,adj_nav")
        except Exception as e:
            n_fail += 1
            log.warning("拉取失败 %s: %s", code, str(e)[:100])
            continue
        nav = dict(ent.get("nav", {})) if ent else {}
        for r in rows:
            v = r.get("adj_nav")
            if v is not None:
                nav[r["nav_date"]] = v
        if nav:
            last = max(nav)
            # 只保留锚点日期 + 最新日期，控制缓存体积
            keep = {last}
            ds = sorted(nav)
            for tgt in anchors.values():
                p = _pick(ds, tgt)
                if p:
                    keep.add(p)
            cache[code] = {"n": universe[code]["n"], "t": universe[code]["t"],
                           "nav": {d: nav[d] for d in keep}, "last": last}
            n_ok += 1
        else:
            n_fail += 1
        if idx % FLUSH_EVERY == 0:
            _atomic_write(cache_path, cache)
            log.info("进度 %d/%d 成功%d 跳过%d 失败%d 耗时%.0fs",
                     idx, len(codes), n_ok, n_skip, n_fail, time.time() - t0)
    _atomic_write(cache_path, cache)

    # 计算区间收益
    funds: dict[str, dict] = {}
    for code in codes:
        ent = cache.get(code)
        if not ent or not ent.get("nav"):
            continue
        nav, ds = ent["nav"], sorted(ent["nav"])
        t_date = ds[-1]
        t_nav = nav[t_date]
        if not t_nav:
            continue
        rets = {}
        for w in WINDOWS:
            p = _pick(ds, anchors[w])
            if p and p < t_date and nav.get(p):
                rets[w] = round(t_nav / nav[p] - 1, 6)
        funds[code] = {"n": ent["n"], "t": ent["t"], "r": rets, "rk": {}}

    # 组内排名（同类型、同窗口、按收益降序）
    for w in WINDOWS:
        by_type: dict[str, list[tuple[str, float]]] = {}
        for code, f in funds.items():
            if w in f["r"]:
                by_type.setdefault(f["t"], []).append((code, f["r"][w]))
        for t, lst in by_type.items():
            lst.sort(key=lambda x: -x[1])
            n = len(lst)
            for rank, (code, _) in enumerate(lst, 1):
                funds[code]["rk"][w] = [rank, n]

    result = {
        "updated": datetime.datetime.now().isoformat(timespec="seconds"),
        "trade_date": latest,
        "types": {t: sum(1 for f in funds.values() if f["t"] == t) for t in FUND_TYPES},
        "funds": funds,
    }
    _atomic_write(out_path, result)
    log.info("完成: %d 只入榜，输出 %s，总耗时 %.0fs",
             len(funds), out_path, time.time() - t0)
    return {"universe": len(universe), "fetched": n_ok, "skipped": n_skip,
            "failed": n_fail, "ranked": len(funds), "trade_date": latest,
            "seconds": round(time.time() - t0, 1)}
