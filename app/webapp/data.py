# -*- coding: utf-8 -*-
"""Web 静态站数据层（自 web/app.py 机械移植）。

目录约定（WEB_DATA_DIR 环境变量，默认 /data/web，服务器上只读挂载）：
  WEB_DATA_DIR/products_enriched.json        富化产品主档
  WEB_DATA_DIR/ext/*.json                    派生数据包
  WEB_DATA_DIR/ext/product_long/<code>.json  产品 10 年回归时序（按需懒加载）

内存策略：轻量派生（METRICS/RANKS/行业结构等）随模块导入急加载；
重文件（净值 4 源约 90MB、产品回归时序 23MB、投管人聚合 5.7MB、
市场长序列等）通过 functools.lru_cache 惰性加载，2G 内存单进程兜底。
"""
import functools
import json
import os
from collections import defaultdict

from .. import config

DATA_DIR = config.WEB_DATA_DIR
EXT = os.path.join(DATA_DIR, "ext")


def _load_ext(name):
    path = os.path.join(EXT, name)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {}


with open(os.path.join(DATA_DIR, "products_enriched.json"), encoding="utf-8") as f:
    DATA = json.load(f)
# 无产品代码的（如新华扫描件）以名称为键
for p in DATA["products"]:
    p["pkey"] = p.get("product_code") or p.get("name")
PRODUCTS = [p for p in DATA["products"] if p.get("pkey")]
BY_CODE = {p["pkey"]: p for p in PRODUCTS}


def _top10_ind_structure(prods):
    """每只产品前十大重仓行业权重归一化至 100%（重仓组合内占比）后等权平均"""
    per = []
    for p in prods:
        dist = p.get("top10_industry_dist") or []
        s = sum(d["weight"] for d in dist)
        if s <= 0:
            continue
        per.append({d["industry"]: d["weight"] / s * 100 for d in dist})
    if not per:
        return None, 0
    agg = defaultdict(float)
    for d in per:
        for k, v in d.items():
            agg[k] += v
    return {k: v / len(per) for k, v in agg.items()}, len(per)


# iFinD 收益风险指标（轻量，急加载）
METRICS = _load_ext("product_metrics.json")
for p in PRODUCTS:
    code = p.get("pkey")
    if code and code in METRICS:
        p["metrics"] = METRICS[code]

# 登记码（托管/人社口径）映射：季报码 → 登记库码（如泰康 TZB001 / TZ0001 双体系）
REG_CODE = _load_ext("reg_code_map.json") or {}
for p in PRODUCTS:
    rc = REG_CODE.get(p.get("pkey"))
    if rc:
        p["reg_code"] = rc

# 仓位/行业分布测算（信达持仓行业回归 + 天相行业指数回归）
POS_EST = _load_ext("position_est.json")
for p in PRODUCTS:
    code = p.get("product_code")
    if code and code in POS_EST:
        p["pos_est"] = POS_EST[code]

# 各类型产品日收益中位数（净值图同类基准线）
TYPE_MED = _load_ext("type_median_ret.json")

# 总览页统计：区间/自然年收益（单产品口径）+ 中证800 同期收益
OVSTATS = _load_ext("overview_stats.json")

# 中证800 行业权重（申万一级，最新月末，用于投管人行业超低配基准）
_csi800_ind_raw = _load_ext("csi800_industry_weight.json") or {}
CSI800_IND = _csi800_ind_raw.get("weights") or {}
_d8 = _csi800_ind_raw.get("date") or ""
CSI800_IND_DATE = f"{_d8[:4]}-{_d8[4:6]}" if len(_d8) == 8 else _d8

# 投资经理：基础值=人社部登记（季报 ETL 写入），Wind 映射覆盖 + 招行产品池标签
MGR_POOL = _load_ext("manager_pool_map.json")
for p in PRODUCTS:
    rec = MGR_POOL.get(p["pkey"]) or {}
    if rec.get("fund_manager"):
        p["fund_manager"] = rec["fund_manager"]
    elif not p.get("fund_manager"):
        p["fund_manager"] = None
    if rec.get("pool"):
        p["pool_label"] = rec["pool"]

# 板块偏好标签（衍生）：近 2 年周频板块占比持续 ≥40% 的板块
SECTOR_PREF = _load_ext("sector_pref.json")
for p in PRODUCTS:
    sp = SECTOR_PREF.get(p["pkey"])
    if sp:
        p["sector_pref"] = sp

# 中证800 估值（2026-06-30，总市值/总盈利口径）+ 同类型前十大加权PE均值
CSI800_VAL = _load_ext("csi800_valuation.json")
TYPE_PE_AVG = {}
for p in PRODUCTS:
    tm = p.get("top10_metrics") or {}
    if tm.get("weighted_pe") and not p.get("is_liquidated"):
        TYPE_PE_AVG.setdefault(p.get("product_type") or "其他",
                               []).append(tm["weighted_pe"])
TYPE_PE_AVG = {t: round(sum(v) / len(v), 1) for t, v in TYPE_PE_AVG.items()}

# 各投管人前十大重仓行业结构（每只产品归一化至100%后等权平均）
# + 全体投管人平均结构（超低配基准之一）
MGR_IND_RAW = defaultdict(list)
for p in PRODUCTS:
    if p.get("is_liquidated") or not p.get("top10_industry_dist"):
        continue
    if p.get("manager_company"):
        MGR_IND_RAW[p["manager_company"]].append(p)
MGR_IND_STRUCT = {k: _top10_ind_structure(v) for k, v in MGR_IND_RAW.items()}
_peer_acc, _peer_n = defaultdict(float), 0
for _st, _sn in MGR_IND_STRUCT.values():
    if _st:
        _peer_n += 1
        for k, v in _st.items():
            _peer_acc[k] += v
PEER_IND_AVG = {k: v / _peer_n for k, v in _peer_acc.items()} if _peer_n else {}


# 同类排名：各周期收益率在同产品类型内的名次（非清算口径，1=最好）
def _type_ranks(period):
    groups = defaultdict(list)
    for p in PRODUCTS:
        if p.get("is_liquidated"):
            continue
        v = ((p.get("metrics") or {}).get(period) or {}).get("ret_pct")
        if v is not None:
            groups[p.get("product_type") or "其他"].append((p["pkey"], v))
    out = {}
    for t, arr in groups.items():
        arr.sort(key=lambda x: -x[1])
        n = len(arr)
        for i, (k, v) in enumerate(arr):
            out[k] = (i + 1, n)
    return out


RANKS = {per: _type_ranks(per) for per in ("ytd", "y1", "y3")}
for p in PRODUCTS:
    p["ranks"] = {per: RANKS[per].get(p["pkey"]) for per in RANKS}

SECTOR_MAP = _load_ext("sector_map.json")

# 代码别名：enriched 代码/名称 → iFinD 代码（国寿/人保/新华等代码体系不一致）
CODE_ALIAS = _load_ext("code_alias.json")

PERIOD = DATA.get("meta", {}).get("period", "2026Q3")
GENERATED = DATA.get("meta", {}).get("generated_at", "")


# ---------- 重文件：惰性加载 ----------
@functools.lru_cache(maxsize=1)
def nav_series():
    """iFinD 复权净值序列。优先级：eqhy(10年权益) > fi(10年固收)
    > pension_nav(1年兜底) > user(清单增量)；≥20 点且更长才收录。"""
    out = {}
    for name in ("ifind_nav_eqhy_3y.json", "ifind_nav_fi.json",
                 "ifind_pension_nav.json", "ifind_nav_user.json"):
        raw = _load_ext(name)
        if "data" in raw and "meta" in raw:
            raw = raw["data"]
        for code, v in raw.items():
            times = v.get("time") or []
            adj = (v.get("table") or v).get("adjustment_nv") or []
            pairs = [(t, x) for t, x in zip(times, adj) if x and x > 0]
            c = code.replace(".YLJ", "")
            if len(pairs) >= 20 and (c not in out
                                     or len(pairs) > len(out[c])):
                out[c] = pairs
    for pkey, ic in CODE_ALIAS.items():
        if pkey not in out and ic in out:
            out[pkey] = out[ic]
    return out


@functools.lru_cache(maxsize=1)
def prod_ts():
    """滚动回归时序：单产品仓位/行业/风格（周频）"""
    return _load_ext("product_timeseries.json")


@functools.lru_cache(maxsize=1)
def _mgr_ana_doc():
    return _load_ext("manager_analytics.json")


def mgr_ana():
    """投管人维度聚合（行业分布/混合仓位/风格分布/分类型曲线）"""
    return _mgr_ana_doc().get("managers") or {}


def roll_ts():
    """滚动 1 年收益中位数分位数时序"""
    return _mgr_ana_doc().get("roll1y_ts") or {}


@functools.lru_cache(maxsize=1)
def market_ts():
    """市场整体配置变迁（滚动回归聚合，周频）"""
    return _load_ext("market_timeseries.json")


@functools.lru_cache(maxsize=1)
def market_long():
    """市场配置长周期序列（10 年，31 个申万一级行业指数多因子回归口径）"""
    return _load_ext("market_long_series.json")


@functools.lru_cache(maxsize=1)
def market_long_ind():
    """市场行业/板块 10 年长序列（申万一级行业指数回归口径）"""
    return _load_ext("market_long_ind.json")


@functools.lru_cache(maxsize=1)
def msnap():
    """投管人最新配置快照（最新网格期仓位对比 + 板块配置）"""
    return _load_ext("manager_snapshot.json")


@functools.lru_cache(maxsize=1)
def curves():
    """产品页对比曲线（全市场平均/投管人平均/中证800，统一日频网格）"""
    return _load_ext("product_curves.json")


@functools.lru_cache(maxsize=1)
def style_pct():
    """成长占比同类分位数时序"""
    return _load_ext("style_pctile.json")


# 产品级 10 年回归时序（近3年/近5年/成立以来区间），按需懒加载
_PROD_LONG_DIR = os.path.join(EXT, "product_long")
_PROD_LONG_CACHE = {}


def load_product_long(code):
    if code not in _PROD_LONG_CACHE:
        fp = os.path.join(_PROD_LONG_DIR, f"{code}.json")
        doc = None
        if os.path.exists(fp):
            with open(fp, encoding="utf-8") as f:
                doc = json.load(f)
        _PROD_LONG_CACHE[code] = doc
    return _PROD_LONG_CACHE[code]


def aggregate_sectors(ind_dict, ndates):
    """行业时序 {ind: [值...]} → 板块时序 [(板块, [值...]), ...] 按最新值降序"""
    sec_acc = {}
    for ind, vals in ind_dict.items():
        sec = SECTOR_MAP.get(ind, "其他")
        acc = sec_acc.setdefault(sec, [0.0] * ndates)
        for i, v in enumerate(vals):
            acc[i] += v or 0
    return sorted(sec_acc.items(), key=lambda x: -x[1][-1])


def topk_with_other(ind_dict, k):
    """行业时序 {ind: [值...]} → topk 系列 + 其他合并"""
    if not ind_dict:
        return []
    top = sorted(ind_dict.items(), key=lambda x: -(x[1][-1] or 0))[:k]
    top_keys = {kk for kk, _ in top}
    n = len(next(iter(ind_dict.values())))
    other = [round(sum((v[i] or 0) for kk, v in ind_dict.items()
                       if kk not in top_keys), 2) for i in range(n)]
    series = list(top)
    if any(v > 0.5 for v in other):
        series.append(("其他", other))
    return series
