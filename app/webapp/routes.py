# -*- coding: utf-8 -*-
"""Web 静态站页面与 API 路由（自 web/app.py 机械移植到 FastAPI）。

移植映射：
  Flask request.args.get("q")  →  FastAPI Query 参数
  render_template              →  自定义 Jinja2 Environment（ChainableUndefined）
  abort(404)                   →  HTTPException(404)
  jsonify(dict)                →  JSONResponse(json.dumps(ensure_ascii=False))（序列一致）
  send_file                    →  FileResponse
  @app.template_filter/global  →  env.filters / env.globals
  /manager/<path:name>         →  /manager/{name:path}
"""
import json
import os
import re
from collections import Counter, defaultdict

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from jinja2 import ChainableUndefined, Environment, FileSystemLoader
from markupsafe import Markup

from . import data as d
from .svg import (
    _rebase100, _slice_years, fl_fmt_ret, fl_num, fl_pct,
    sparkline_svg, split_sentences, stacked_bars_svg, tsline_svg,
)

BASE = os.path.dirname(os.path.abspath(__file__))

router = APIRouter()

# ---------- Jinja2 环境（替代 Flask 默认环境） ----------
_env = Environment(
    loader=FileSystemLoader(os.path.join(BASE, "..", "templates")),
    undefined=ChainableUndefined,
    autoescape=True,
)
_env.filters["num"] = fl_num
_env.filters["pct"] = fl_pct
# Flask context_processor / template_global 注入
_env.globals.update({
    "period": d.PERIOD,
    "generated": d.GENERATED,
    "fmt_ret": fl_fmt_ret,
    "split_sentences": split_sentences,
    "sparkline_svg": sparkline_svg,
    "stacked_bars_svg": stacked_bars_svg,
    "tsline_svg": tsline_svg,
})


def _render(_tpl, **ctx):
    """渲染模板，SVG/HTML 字符串以 Markup 标记跳过转义（模板内 |safe 等价）"""
    for k, v in list(ctx.items()):
        if isinstance(v, str) and (v.startswith("<svg") or v.startswith("<div class=\"ichart\"")):
            ctx[k] = Markup(v)
    tmpl = _env.get_template(_tpl)
    return HTMLResponse(tmpl.render(**ctx))


def _json(obj, status=200):
    """jsonify 等价：中文不转义、紧凑序列化"""
    return JSONResponse(json.loads(json.dumps(obj, ensure_ascii=False)),
                        status_code=status)


# ---------- 聚合 ----------
def manager_stats():
    stats = defaultdict(lambda: {
        "name": "", "products": 0, "nav_total": 0.0, "equity_products": 0,
        "styles": defaultdict(int), "sim_rets": [], "equity_weights": [], "pes": [],
    })
    for p in d.PRODUCTS:
        m = stats[p["manager_company"]]
        m["name"] = p["manager_company"]
        m["products"] += 1
        # net_value_end 单位为元，转万元
        nav = (p.get("nav") or {}).get("net_value_end")
        m["nav_total"] += (nav or 0) / 10000
        if p.get("top10_stocks"):
            m["equity_products"] += 1
            if p.get("style_label"):
                m["styles"][p["style_label"]] += 1
            tm = p.get("top10_metrics") or {}
            if tm.get("sim_return_since") is not None:
                m["sim_rets"].append(tm["sim_return_since"])
            if tm.get("weighted_pe"):
                m["pes"].append(tm["weighted_pe"])
        alloc = p.get("allocation") or {}
        m["equity_weights"].append(alloc.get("equity") or 0)
    out = []
    for m in stats.values():
        n = len(m["sim_rets"]) or 1
        out.append({
            "name": m["name"], "products": m["products"],
            "nav_total": round(m["nav_total"], 2),
            "equity_products": m["equity_products"],
            "avg_equity_pct": round(sum(m["equity_weights"]) / len(m["equity_weights"]), 2) if m["equity_weights"] else None,
            "style_mix": dict(m["styles"]),
            "avg_sim_ret": round(sum(m["sim_rets"]) / n, 2) if m["sim_rets"] else None,
            "avg_pe": round(sum(m["pes"]) / len(m["pes"]), 2) if m["pes"] else None,
        })
    return sorted(out, key=lambda x: -x["nav_total"])


def _manager_matrix():
    """投管人 × 类型 数量矩阵（合计 = 股票+固收+混合 三列之和），非清算产品口径"""
    live = [p for p in d.PRODUCTS if not p.get("is_liquidated")]
    ov_mgrs = sorted({p["manager_company"] for p in live
                      if p.get("manager_company")})
    POOLS = ("优选池", "常规池", "限投池", "禁投池")
    mx = defaultdict(lambda: {"eq": 0, "fi": 0, "mix": 0, "total_all": 0,
                              "pools": {k: 0 for k in POOLS}})
    for p in live:
        m = p.get("manager_company")
        if not m:
            continue
        dd = mx[m]
        dd["total_all"] += 1
        t = p.get("product_type")
        if t == "股票型":
            dd["eq"] += 1
        elif t == "固定收益型":
            dd["fi"] += 1
        elif t == "混合型":
            dd["mix"] += 1
        pl = p.get("pool_label")
        if pl in dd["pools"]:
            dd["pools"][pl] += 1
    for dd in mx.values():
        dd["other"] = dd["total_all"] - dd["eq"] - dd["fi"] - dd["mix"]
        dd["total"] = dd["eq"] + dd["fi"] + dd["mix"] + dd["other"]
    matrix_rows = [{"name": m, **mx[m]} for m in ov_mgrs]
    matrix_rows.sort(key=lambda r: (-r["total"], r["name"]))
    return matrix_rows


def _nav_as_of():
    """净值衍生指标统一截止日（各产品最新净值日的最大值）"""
    return max(((v.get("ytd") or {}).get("as_of") or "")
               for v in d.METRICS.values()) or None


def _market_overview_data():
    """市场全景公共数据：KPI / 配置变迁 / 行业板块长序列"""
    live = [p for p in d.PRODUCTS if not p.get("is_liquidated")]
    TYPE3 = ("股票型", "固定收益型", "混合型")
    type_cnt = {t: sum(1 for p in live if p.get("product_type") == t)
                for t in TYPE3}
    ov_mgrs = sorted({p["manager_company"] for p in live
                      if p.get("manager_company")})
    overview_kpi = {"n_mgr": len(ov_mgrs), "n_total": len(live),
                    "n_eq": type_cnt["股票型"], "n_fi": type_cnt["固定收益型"],
                    "n_mix": type_cnt["混合型"]}
    # 市场整体配置变迁（股票型+混合型滚动回归聚合）
    market_cfg = None
    mt = d.market_ts()
    if mt and mt.get("dates"):
        bt = mt.get("by_type") or {}
        eq_series = []
        for typ in ("股票型", "混合型"):
            if typ in bt:
                eq_series.append((f"{typ}({bt[typ]['n'][-1]}只)",
                                  bt[typ]["equity_avg"]))
        # 成长/价值直方图（股票型口径，成长+价值=100%）
        gs = mt.get("growth_share_avg") or []
        val_share = [round(100 - g, 1) if g is not None else None for g in gs]
        # 全部 31 个行业（按最新值降序）
        inds = mt.get("industries_avg") or {}
        ind_series = sorted(inds.items(), key=lambda x: -(x[1][-1] or 0))
        # 板块视角：申万一级 → 8 大板块（行业板块映射表）
        sector_series = d.aggregate_sectors(inds, len(mt["dates"]))
        market_cfg = {
            "dates": mt["dates"],
            "eq_series": eq_series,
            "growth": gs, "value": val_share,
            "ind_series": ind_series,
            "sector_series": sector_series,
            "n": mt["n"],
        }
    # 行业/板块长序列：近3/5/10年三档预渲染 SVG，前端切换
    mkind = None
    ml = d.market_long_ind()
    if ml and ml.get("dates"):
        n_end = ml["dates"][-1]
        mkind = {}
        for yrs in (3, 5, 10):
            cut = f"{int(n_end[:4]) - yrs}{n_end[4:]}"
            i0 = next((i for i, dd in enumerate(ml["dates"]) if dd >= cut), 0)
            dates = ml["dates"][i0:]
            ind_series = sorted(ml["ind"].items(), key=lambda x: -(x[1][-1] or 0))
            ind_series = [(k, v[i0:]) for k, v in ind_series]
            sec_series = sorted(ml["sector"].items(),
                                key=lambda x: -(x[1][-1] or 0))
            sec_series = [(k, v[i0:]) for k, v in sec_series]
            mkind[yrs] = {
                "sector": stacked_bars_svg(dates, sec_series, height=240,
                                           normalize=True, max_bars=560),
                "ind": stacked_bars_svg(dates, ind_series, height=280,
                                        normalize=True, max_bars=560),
            }
    return overview_kpi, market_cfg, mkind


# 通达信二级行业 → 申万一级行业 映射（自 scripts/position_estimate.py IND2L1 复制，
# scripts/ 不上服务器，webapp 自包含）
IND2L1 = {
    "IT设备": "计算机", "软件服务": "计算机", "互联网": "传媒", "广告包装": "轻工制造",
    "专用机械": "机械设备", "机械基件": "机械设备", "工程机械": "机械设备", "轻工机械": "机械设备",
    "运输设备": "机械设备", "电器仪表": "电力设备", "电气设备": "电力设备",
    "中成药": "医药生物", "化学制药": "医药生物", "生物制药": "医药生物",
    "医疗保健": "医药生物", "医药商业": "医药生物",
    "乳制品": "食品饮料", "白酒": "食品饮料", "食品": "食品饮料",
    "仓储物流": "交通运输", "机场": "交通运输", "水运": "交通运输", "港口": "交通运输",
    "空运": "交通运输", "路桥": "交通运输", "铁路": "交通运输",
    "供气供热": "公用事业", "新型电力": "公用事业", "水力发电": "公用事业",
    "保险": "非银金融", "证券": "非银金融", "多元金融": "非银金融", "银行": "银行",
    "元器件": "电子", "半导体": "电子",
    "全国地产": "房地产", "区域地产": "房地产",
    "其他建材": "建筑材料", "水泥": "建筑材料", "玻璃": "建筑材料", "陶瓷": "建筑材料",
    "农业综合": "农林牧渔", "饲料": "农林牧渔",
    "农药化肥": "基础化工", "化工原料": "基础化工", "化工机械": "基础化工", "塑料": "基础化工",
    "化纤": "石油石化", "石油加工": "石油石化", "石油开采": "石油石化",
    "家居用品": "轻工制造", "造纸": "轻工制造",
    "家用电器": "家用电器",
    "小金属": "有色金属", "矿物制品": "有色金属", "铅锌": "有色金属", "铜": "有色金属", "铝": "有色金属",
    "建筑工程": "建筑装饰", "装修装饰": "建筑装饰",
    "摩托车": "汽车", "汽车整车": "汽车", "汽车配件": "汽车",
    "煤炭开采": "煤炭", "特种钢": "钢铁",
    "环境保护": "环保", "电信运营": "通信", "通信设备": "通信",
    "航空": "国防军工", "船舶": "国防军工",
}


def _hold_sector_q3():
    """口径对照：2026Q3 季报持仓口径（股票型十大重仓市值聚合，申万→8板块）
    vs 回归口径最新期（MARKET_LONG_IND）。"""
    ind_mv = defaultdict(float)
    tot = 0.0
    for p in d.PRODUCTS:
        if p.get("product_type") != "股票型" or p.get("is_liquidated"):
            continue
        for s in p.get("top10_stocks") or []:
            tdx = s.get("industry") or ""
            sw = IND2L1.get(tdx, tdx if tdx in d.SECTOR_MAP else None)
            if not sw:
                continue
            mv = s.get("mv") or 0
            ind_mv[sw] += mv
            tot += mv
    if not tot:
        return None
    sec_mv = defaultdict(float)
    for ind, mv in ind_mv.items():
        sec_mv[d.SECTOR_MAP.get(ind, "综合")] += mv
    # 回归口径最新期
    reg = {}
    ml = d.market_long_ind()
    if ml and ml.get("sector"):
        reg = {k: v[-1] for k, v in ml["sector"].items()
               if v and v[-1] is not None}
    rows = sorted(({"sector": k, "weight": round(v / tot * 100, 1),
                    "reg": reg.get(k)} for k, v in sec_mv.items()),
                  key=lambda x: -x["weight"])
    rows = [r for r in rows if r["weight"] >= 0.5]
    return rows


@router.get("/", response_class=HTMLResponse)
def index():
    """市场全景：规模 KPI · 收益分布 · 配置变迁 · 配置环比 · 持仓概览"""
    overview_kpi, market_cfg, mkind = _market_overview_data()
    cfg = _config_changes()
    ml = d.market_long()
    return _render("index.html",
                   overview_kpi=overview_kpi,
                   ovstats_json=json.dumps(d.OVSTATS, ensure_ascii=False)
                   if d.OVSTATS else None,
                   market_cfg=market_cfg,
                   market_long_json=json.dumps(ml, ensure_ascii=False)
                   if ml else None,
                   mkind=mkind, nav_as_of=_nav_as_of(),
                   hold_sec=_hold_sector_q3(),
                   cfg_market=cfg["cfg_market"], cfg_asof=cfg["cfg_asof"],
                   cfg_n=cfg["cfg_n"])


@router.get("/managers", response_class=HTMLResponse)
def managers_page():
    """投管人栏目：数量矩阵 · 历年收益中枢 · 投管人PK · 最新配置对比 · 配置变化环比"""
    cfg = _config_changes()
    msnap = d.msnap()
    return _render("managers.html",
                   matrix_rows=_manager_matrix(),
                   ovstats_json=json.dumps(d.OVSTATS, ensure_ascii=False)
                   if d.OVSTATS else None,
                   pk_json=json.dumps(_pk_payload(), ensure_ascii=False),
                   msnap_json=json.dumps(msnap, ensure_ascii=False)
                   if msnap else None,
                   nav_as_of=_nav_as_of(),
                   cfg_mgrs=cfg["cfg_mgrs"],
                   cfg_sec_rows=cfg["cfg_sec_rows"],
                   cfg_secs=cfg["cfg_secs"],
                   cfg_asof=cfg["cfg_asof"])


def _pk_payload():
    """投管人 PK 散点数据：全部股/混/固收产品各窗口 [收益%, 最大回撤%]"""
    out = []
    for p in d.PRODUCTS:
        if p.get("is_liquidated"):
            continue
        t = p.get("product_type")
        if t not in ("股票型", "混合型", "固定收益型"):
            continue
        m = p.get("metrics") or {}
        dd = {}
        for w in ("m6", "y1", "y2", "y3"):
            v = m.get(w) or {}
            r, dd2 = v.get("ret_pct"), v.get("max_dd_pct")
            if r is not None and dd2 is not None:
                dd[w] = [round(r, 2), round(dd2, 2)]
        if dd:
            out.append({"c": p["pkey"], "n": p["name"],
                        "m": p.get("manager_company") or "", "t": t, "d": dd})
    return out


def _pool_reasons():
    """限投池入池原因（build_pool_reason.py 产出），键统一大写"""
    fp = os.path.join(d.EXT, "pool_reason.json")
    if os.path.exists(fp):
        with open(fp, encoding="utf-8") as f:
            return {k.upper(): v for k, v in json.load(f).items()}
    return {}


@router.get("/products", response_class=HTMLResponse)
def products_page(q: str = Query(""), manager: str = Query(""),
                  type: str = Query(""), style: str = Query(""),
                  pool: str = Query("")):
    """产品库：全量产品明细大表（筛选/排序）"""
    q = (q or "").strip()
    rows = []
    for p in d.PRODUCTS:
        if p.get("is_liquidated"):
            continue
        if q and q not in (p.get("name") or "") and q not in (p.get("product_code") or "") \
                and q not in (p.get("fund_manager") or ""):
            continue
        if manager and p.get("manager_company") != manager:
            continue
        if type and p.get("product_type") != type:
            continue
        if style and p.get("style_label") != style:
            continue
        if pool and p.get("pool_label") != pool:
            continue
        rows.append(p)
    # 默认排序：股票型 → 混合型 → 固收型 → 其余类型，组内按规模降序
    _TYPE_ORDER = {"股票型": 0, "混合型": 1, "固定收益型": 2}
    rows.sort(key=lambda p: (_TYPE_ORDER.get(p.get("product_type"), 9),
                             -((p.get("nav") or {}).get("net_value_end") or 0)))

    managers = sorted({p["manager_company"] for p in d.PRODUCTS})
    types = sorted({p["product_type"] for p in d.PRODUCTS if p.get("product_type")})
    styles = ["成长倾向", "均衡", "价值倾向"]
    return _render("products.html", rows=rows, managers=managers,
                   types=types, styles=styles, q=q, cur_mgr=manager,
                   cur_type=type, cur_style=style,
                   pools=["优选池", "常规池", "限投池", "禁投池"],
                   cur_pool=pool, total=len(d.PRODUCTS), matched=len(rows),
                   nav_as_of=_nav_as_of(),
                   report_period=(d.DATA.get("meta") or {}).get("report_period", ""),
                   pool_reason=_pool_reasons())


# ---------- 产品评价（自动生成，≤650 字） ----------

VIEW_POS_W = ("看好", "乐观", "积极", "增持", "景气", "机会", "配置价值",
              "受益", "升级", "改善", "优势")
VIEW_NEG_W = ("看空", "谨慎", "回避", "规避", "风险", "压力", "下行",
              "回落", "下调", "减持", "承压", "拖累")


def extract_view_industries(text):
    """从投资展望文本抽取看好/谨慎行业：句子含申万一级行业名 + 情感词。"""
    if not text:
        return [], []
    pos_i, neg_i = [], []
    for sent in re.split(r"[。；;！？\n]", text):
        s = sent
        for term in ("银行间", "银行贷款"):
            s = s.replace(term, "□")     # 中性化，避免误触发"银行"行业
        inds = [i for i in d.SECTOR_MAP if i and i in s]
        if not inds:
            continue
        if any(w in s for w in VIEW_POS_W):
            pos_i.extend(inds)
        if any(w in s for w in VIEW_NEG_W):
            neg_i.extend(inds)
    both = set(pos_i) & set(neg_i)
    dedup = lambda arr: [i for i in dict.fromkeys(arr) if i not in both][:3]
    return dedup(pos_i), dedup(neg_i)


def holding_sectors(p):
    """当期前十大持仓（申万一级）聚合到板块，返回 top3"""
    acc = defaultdict(float)
    for dd in p.get("top10_industry_dist") or []:
        sec = d.SECTOR_MAP.get(dd.get("industry"))
        if sec and sec != "综合":
            acc[sec] += dd.get("weight") or 0
    return [s for s, _ in sorted(acc.items(), key=lambda x: -x[1])[:3]]


def build_review(p, prod_ts):
    """产品评价：定位 / 业绩同类排名 / 赛道内超额 / 持仓板块 / 经理观点"""
    pm = p.get("metrics") or {}
    parts = []
    pos = (prod_ts or {}).get("positioning")
    if pos:
        reg_desc = ""
        if pos.get("growth_mean") is not None:
            reg_desc = (f"风格回归成长占比均值 {pos['growth_mean']}%"
                        f"（>55%窗口占比 {pos.get('p_growth')}%、"
                        f"<45%窗口占比 {pos.get('p_value')}%）")
        hold_desc = f"持仓风格票为{pos.get('hold_label') or '—'}（前十大重仓估值分位）"
        if pos["label"] in ("成长型", "价值型"):
            reason = "两票同向"
        else:
            reg_stable = ((pos.get("p_growth") or 0) >= 70
                          or (pos.get("p_value") or 0) >= 70)
            hold_stable = pos.get("hold_label") in ("成长倾向", "价值倾向")
            if reg_stable and hold_stable:
                reason = "两票不一致"
            elif not reg_stable and hold_stable:
                reason = "风格回归无稳定倾向"
            elif reg_stable and not hold_stable:
                reason = "持仓风格无明确倾向"
            else:
                reason = "两票均无稳定倾向"
        parts.append(f"产品定位：{pos['label']}——{reg_desc}；{hold_desc}；"
                     f"{reason}，判定为{pos['label']}，"
                     f"Alpha 比较基准取 {pos['bench']}。")
    y1, y3 = pm.get("y1") or {}, pm.get("y3") or {}
    perf = []
    if y1.get("ann_ret_pct") is not None:
        s = f"近 1 年年化收益 {y1['ann_ret_pct']}%"
        rk = (y1.get("rank") or {}).get("ann_ret_pct")
        if rk and rk[0]:
            pct = rk[0] / max(rk[1], 1) * 100
            s += f"，同类 {rk[1]} 只中排第 {rk[0]} 名（前 {pct:.0f}%）"
        perf.append(s + "；")
    if y3.get("ann_ret_pct") is not None:
        s = f"近 3 年年化 {y3['ann_ret_pct']}%"
        if y3.get("excess_ann_pct") is not None:
            s += f"，较同类均值超额 {y3['excess_ann_pct']}%"
        perf.append(s)
    if perf:
        parts.append("业绩：" + "".join(perf).rstrip("；") + "。")
    ab = (prod_ts or {}).get("alpha_bench_stats")
    if ab:
        verdict = ("具备持续的赛道内超额" if ab["mean"] > 0 and ab["pos_share"] >= 60
                   else "超额一般" if ab["mean"] > -3 else "持续跑输基准、超额缺乏")
        parts.append(f"超额：相对 {pos['bench']} 的滚动年化 Alpha 均值 "
                     f"{ab['mean']}%，正超额窗口占比 {ab['pos_share']}%，{verdict}。")
    secs = holding_sectors(p)
    if secs:
        parts.append("持仓：当前前十大重仓集中于 " + "、".join(secs) + " 板块。")
    views = p.get("investment_views") or {}
    pos_i, neg_i = extract_view_industries((views.get("outlook") or "")[:2500])
    if pos_i or neg_i:
        s = "经理展望："
        if pos_i:
            s += "相对看好 " + "、".join(pos_i)
        if neg_i:
            s += ("；" if pos_i else "") + "对 " + "、".join(neg_i) + " 相对谨慎"
        parts.append(s + "。")
    text = "\n".join(parts)
    return text[:650]


@router.get("/product/{code}", response_class=HTMLResponse)
def product(code: str):
    p = d.BY_CODE.get(code)
    if not p:
        raise HTTPException(404)
    # 同投管人其他产品
    siblings = [x for x in d.PRODUCTS if x["manager_company"] == p["manager_company"]
                and x["pkey"] != code][:8]
    nav_pairs = d.nav_series().get(p.get("pkey") or "")
    # 净值对比曲线：本产品 vs 全市场平均 vs 同投管人平均 vs 中证800
    CURVES = d.curves()
    nav_cmp = None
    if nav_pairs and CURVES.get("dates"):
        grid = CURVES["dates"]
        vmap = dict(nav_pairs)
        t0, t1 = nav_pairs[0][0], nav_pairs[-1][0]
        vals, last = [], None
        for dd in grid:
            if dd < t0 or dd > t1:
                vals.append(None)
                continue
            v = vmap.get(dd)
            if v is not None:
                last = v
            vals.append(last)
        series = [{"name": "本产品", "data": vals, "color": "#0b4fa8"},
                  {"name": "全市场产品平均", "data": CURVES["market"],
                   "color": "#d97706"}]
        mc = (CURVES.get("manager") or {}).get(p["manager_company"])
        if mc:
            series.append({"name": "同投管人平均", "data": mc, "color": "#059669"})
        # 基准：混合型用 25%中证800+75%中证1-3年国债；固定收益型用 1-3年国债指数；其余用中证800
        if p.get("product_type") == "混合型" and CURVES.get("mixbench"):
            series.append({"name": "基准（25%中证800+75%1-3年国债）",
                           "data": CURVES["mixbench"], "color": "#94a3b8"})
        elif p.get("product_type") == "固定收益型":
            if CURVES.get("bondbench"):
                series.append({"name": "基准（中证1-3年国债指数）",
                               "data": CURVES["bondbench"], "color": "#94a3b8"})
        else:
            series.append({"name": "中证800", "data": CURVES["csi800"],
                           "color": "#94a3b8"})
        nav_cmp = {"dates": grid, "series": series, "start": t0, "end": t1}
    cmp_nav = None
    sn = p.get("sim_nav")
    if nav_pairs and sn and sn.get("dates"):
        import bisect
        ndates = [t for t, _ in nav_pairs]
        nvals = [v for _, v in nav_pairs]
        real = []
        for dd in sn["dates"]:
            i = bisect.bisect_right(ndates, dd) - 1  # 当日或之前最近交易日
            real.append(nvals[i] if i >= 0 else None)
        base = next((v for v in real if v), None)
        if base:
            cmp_nav = [v / base if v else None for v in real]
    # 历史配置时序：优先 10 年长序列，无长序列时回退公募重仓 PIT 口径
    PROD_TS = d.prod_ts()
    prod_ts = None
    ts = PROD_TS.get(code)
    lg = d.load_product_long(code)
    if lg and lg.get("dates"):
        old = ts or {}
        pos_old = old.get("positioning")
        prod_ts = {
            "source": "long",
            "dates": lg["dates"],
            # 全部 31 个申万一级行业（按最新权重降序），与总览/投管人页同口径
            "ind_series": sorted((lg.get("ind") or {}).items(),
                                 key=lambda x: -(x[1][-1] or 0)),
            "sector_series": d.aggregate_sectors(lg.get("ind") or {},
                                                 len(lg["dates"])),
            "equity": lg.get("equity"),
            "cap_pct": lg.get("cap_pct"),
            "alpha": lg.get("alpha"),
            "positioning": pos_old or {"label": lg.get("bench"),
                                       "bench": lg.get("bench")},
            "alpha_bench": lg.get("alpha_bench"),
            "alpha_bench_stats": old.get("alpha_bench_stats")
            if pos_old else None,
            "style_share": lg.get("growth"),
            "style_pctile": lg.get("pctile"),
        }
    elif ts and ts.get("dates"):
        import statistics as _st
        s2r2 = [r for r in ts["style"].get("r2") or [] if r is not None]
        prod_ts = {
            "source": "pit",
            "dates": ts["dates"],
            "ind_series": sorted((ts.get("industries") or {}).items(),
                                 key=lambda x: -(x[1][-1] or 0)),
            "sector_series": d.aggregate_sectors(ts.get("industries") or {},
                                                 len(ts["dates"])),
            "equity": ts["equity"],
            "cap_pct": round((ts.get("cap") or 0) * 100),
            "scale": ts.get("scale", 1.0),
            "alpha": ts.get("alpha"),
            "alpha_stats": ts.get("alpha_stats"),
            "positioning": ts.get("positioning"),
            "alpha_bench": ts.get("alpha_bench"),
            "alpha_bench_stats": ts.get("alpha_bench_stats"),
            "style_alpha": (ts.get("style") or {}).get("alpha"),
            "style_alpha_stats": (ts.get("style") or {}).get("alpha_stats"),
            "r2_med": round(_st.median(ts["r2"]), 2) if ts.get("r2") else None,
            "style_share": ts["style"].get("growth_share"),
            "style_pctile": (d.style_pct().get(code) or {}).get("pctile"),
            "style_method": ts["style"].get("method"),
            "style_r2_med": round(_st.median(s2r2), 2) if s2r2 else None,
        }
    # 时序图区间预渲染，前端切换（长序列：近3年/近5年/成立以来）
    ts_svgs = None
    ts_ranges = None
    if prod_ts:
        is_long = prod_ts.get("source") == "long"
        y0 = prod_ts["dates"][0][:4]
        if is_long:
            spans = ((3, "y3", "近3年"), (5, "y5", "近5年"),
                     (0, "all", f"成立以来（{y0} 起）"))
        else:
            spans = ((1, "y1", "近1年"), (2, "y2", "近2年"),
                     (0, "all", f"全部（{y0} 起）"))
        ts_ranges = [(k, lb) for _y, k, lb in spans]

        def _cut(yrs):
            if not yrs:
                return 0
            end = prod_ts["dates"][-1]
            tgt = f"{int(end[:4]) - yrs}{end[4:]}"
            return next((i for i, dd in enumerate(prod_ts["dates"]) if dd >= tgt), 0)

        def _sl(arr, i0):
            return arr[i0:] if arr else arr

        ts_svgs = {}
        for yrs, key, _lb in spans:
            i0 = _cut(yrs)
            ds = prod_ts["dates"][i0:]
            dd = {"equity": tsline_svg(ds, [("估计权益仓位", _sl(prod_ts["equity"], i0))],
                                       ref=prod_ts["cap_pct"])}
            if prod_ts.get("style_share"):
                dd["style"] = tsline_svg(ds, [("成长占比", _sl(prod_ts["style_share"], i0))],
                                         ref=50, ymin=0, ymax=100)
            if prod_ts.get("style_pctile"):
                dd["pctile"] = tsline_svg(ds, [("同类分位数", _sl(prod_ts["style_pctile"], i0))],
                                          ref=50, ymin=0, ymax=100)
            dd["sector"] = stacked_bars_svg(ds, [(k, _sl(v, i0)) for k, v in prod_ts["sector_series"]],
                                            normalize=True, height=220, max_bars=560)
            dd["ind"] = stacked_bars_svg(ds, [(k, _sl(v, i0)) for k, v in prod_ts["ind_series"]],
                                         normalize=True, height=260, max_bars=560)
            if prod_ts.get("alpha_bench"):
                dd["alpha"] = tsline_svg(ds, [(prod_ts["positioning"]["bench"] + "基准",
                                               _sl(prod_ts["alpha_bench"], i0))], ref=0)
            ts_svgs[key] = dd
    return _render("product.html", p=p, siblings=siblings,
                   nav_cmp_json=json.dumps(nav_cmp, ensure_ascii=False)
                   if nav_cmp else None,
                   cmp_nav=cmp_nav, prod_ts=prod_ts, ts_svgs=ts_svgs,
                   ts_ranges=ts_ranges,
                   csi800_val=d.CSI800_VAL, type_pe_avg=d.TYPE_PE_AVG,
                   prod_review=build_review(p, prod_ts))


@router.get("/manager/{name:path}", response_class=HTMLResponse)
def manager(name: str):
    prods = [p for p in d.PRODUCTS if p["manager_company"] == name]
    if not prods:
        raise HTTPException(404)
    prods.sort(key=lambda p: -((p.get("nav") or {}).get("net_value_end") or 0))
    stats = manager_stats()
    ms = next((m for m in stats if m["name"] == name), None)
    mg = d.mgr_ana().get(name) or {}
    # 预渲染：分类型累计收益曲线（近3年/近5年/全部 三档区间，起点均归一为 100）
    curve_svgs = {}
    for g, c in (mg.get("curves") or {}).items():

        def _mk(dates, mgr, med, bench, _c=c):
            mgr, med, bench = _rebase100(mgr, med, bench)
            return tsline_svg(
                dates, [("本投管人平均", mgr), (_c["bench_name"], bench),
                        ("全市场同类中位数", med)], ref=100, height=220)

        variants = {"all": _mk(c["dates"], c["mgr"], c["med"], c["bench"])}
        for key, yr in (("y3", 3), ("y5", 5)):
            sl = _slice_years(c["dates"], c["mgr"], c["med"], c["bench"], years=yr)
            if sl:
                variants[key] = _mk(sl[0], sl[1], sl[2], sl[3])
        curve_svgs[g] = variants
    # 滚动 1 年收益中位数分位数的历史时序
    roll_ts_svgs = {}
    for g, ts in d.roll_ts().items():
        mine = (ts.get("pct") or {}).get(name)
        if not mine or not any(v is not None for v in mine):
            continue
        roll_ts_svgs[g] = tsline_svg(ts["dates"], [("本投管人分位", mine)],
                                     ref=50, ymin=0, ymax=100, height=170)
    # 前十大重仓行业结构（归一化）+ 行业超低配（vs 中证800 / 投管人平均）
    ind_struct, ind_n = d.MGR_IND_STRUCT.get(name) or (None, 0)
    dev_rows, dev_max = [], 0.0
    if ind_struct:
        union = set(ind_struct) | set(d.CSI800_IND) | set(d.PEER_IND_AVG)
        rows = []
        for k in union:
            w = ind_struct.get(k, 0.0)
            b8 = d.CSI800_IND.get(k, 0.0)
            bp = d.PEER_IND_AVG.get(k, 0.0)
            if w < 0.05 and b8 < 0.05 and bp < 0.05:
                continue
            rows.append({"ind": k, "w": w, "b800": b8, "bpeer": bp,
                         "d800": w - b8, "dpeer": w - bp})
        rows.sort(key=lambda r: -abs(r["d800"]))
        dev_rows = rows[:18]
        dev_max = max((max(abs(r["d800"]), abs(r["dpeer"]))
                       for r in dev_rows), default=0.0) or 1.0
    # 股票型历史行业分布 + 板块分布 + 混合型平均仓位（长序列回归口径）
    eq_ind_svg = eq_sec_svg = None
    if mg.get("eq_ind"):
        ei = mg["eq_ind"]
        srt = sorted(ei["ind"].items(),
                     key=lambda kv: -(next((v for v in reversed(kv[1])
                                            if v is not None), 0)))
        eq_ind_svg = stacked_bars_svg(
            ei["dates"], srt, normalize=True, height=280, max_bars=560)
        sec_series = d.aggregate_sectors(ei["ind"], len(ei["dates"]))
        eq_sec_svg = stacked_bars_svg(
            ei["dates"], sec_series, normalize=True, height=220, max_bars=560)
    mix_pos_svg = None
    if mg.get("mix_pos"):
        mp = mg["mix_pos"]
        mix_pos_svg = tsline_svg(mp["dates"], [("混合型平均仓位", mp["avg"])],
                                 ref=40, ymin=0, height=180)
    return _render("manager.html", name=name, prods=prods,
                   ms=ms, mg=mg, curve_svgs=curve_svgs,
                   eq_ind_svg=eq_ind_svg, eq_sec_svg=eq_sec_svg,
                   mix_pos_svg=mix_pos_svg,
                   roll_ts_svgs=roll_ts_svgs, dev_rows=dev_rows,
                   dev_n=ind_n, dev_max=dev_max,
                   csi800_ind_date=d.CSI800_IND_DATE[:7],
                   msim=(d.DATA.get("manager_sim") or {}).get(name))


def _config_changes():
    """配置变化（衍生回归，周频网格）：市场行 + 投管人仓位环比 + 板块环比矩阵"""
    def _chg(vals, back):
        """环比变化（pp）：back 期前（周=1，月≈4，季≈12）"""
        if not vals or len(vals) <= back:
            return None
        a, b = vals[-1], vals[-1 - back]
        if a is None or b is None:
            return None
        return round(a - b, 2)

    cfg_market, cfg_asof, cfg_n = {}, "", {}
    MARKET_LONG = d.market_long()
    MARKET_LONG_IND = d.market_long_ind()
    MGR_ANA = d.mgr_ana()
    # 混合型：平均权益仓位 + 板块占比
    rows_mix = []
    if MARKET_LONG and MARKET_LONG.get("eq_mix"):
        eq = MARKET_LONG["eq_mix"]
        cfg_asof = MARKET_LONG["dates"][-1]
        cfg_n["混合型"] = (MARKET_LONG.get("n_mix") or [None])[-1]
        rows_mix.append({"name": "平均权益仓位", "cur": eq[-1],
                         "w": _chg(eq, 1), "m": _chg(eq, 4),
                         "q": _chg(eq, 12), "is_pos": True})
    if MARKET_LONG_IND and MARKET_LONG_IND.get("sector_mix"):
        if not cfg_asof:
            cfg_asof = MARKET_LONG_IND["dates"][-1]
        secs = sorted(MARKET_LONG_IND["sector_mix"].items(),
                      key=lambda kv: -(kv[1][-1] or 0))
        for sec, vals in secs:
            rows_mix.append({"name": f"{sec}（板块占比）",
                             "cur": vals[-1], "w": _chg(vals, 1),
                             "m": _chg(vals, 4), "q": _chg(vals, 12),
                             "is_pos": False})
    if rows_mix:
        cfg_market["混合型"] = rows_mix
    # 股票型：平均权益仓位 + 板块占比
    rows_stock = []
    if MARKET_LONG and MARKET_LONG.get("eq_stock"):
        eqs = MARKET_LONG["eq_stock"]
        if not cfg_asof:
            cfg_asof = MARKET_LONG["dates"][-1]
        cfg_n["股票型"] = (MARKET_LONG.get("n_stock") or [None])[-1]
        rows_stock.append({"name": "平均权益仓位", "cur": eqs[-1],
                           "w": _chg(eqs, 1), "m": _chg(eqs, 4),
                           "q": _chg(eqs, 12), "is_pos": True})
    if MARKET_LONG_IND and MARKET_LONG_IND.get("sector"):
        if not cfg_asof:
            cfg_asof = MARKET_LONG_IND["dates"][-1]
        secs = sorted(MARKET_LONG_IND["sector"].items(),
                      key=lambda kv: -(kv[1][-1] or 0))
        for sec, vals in secs:
            rows_stock.append({"name": f"{sec}（板块占比）",
                               "cur": vals[-1], "w": _chg(vals, 1),
                               "m": _chg(vals, 4), "q": _chg(vals, 12),
                               "is_pos": False})
    if rows_stock:
        cfg_market["股票型"] = rows_stock
    # 投管人层面：混合型仓位环比 + 板块环比矩阵（混合型口径）
    cfg_mgrs, cfg_sec_rows = [], []
    cfg_secs = []
    if MARKET_LONG_IND and MARKET_LONG_IND.get("sector_mix"):
        cfg_secs = [s for s, _ in sorted(
            MARKET_LONG_IND["sector_mix"].items(),
            key=lambda kv: -(kv[1][-1] or 0))]
    for name in sorted(MGR_ANA):
        doc = MGR_ANA[name]
        row = {"name": name, "pos": None, "w": None, "m": None,
               "q": None}
        mp = doc.get("mix_pos") or {}
        if mp.get("avg"):
            av = mp["avg"]
            row.update(pos=av[-1], w=_chg(av, 1), m=_chg(av, 4),
                       q=_chg(av, 12))
        ei = doc.get("mix_ind") or {}   # 混合型行业结构（板块口径）
        sec_chg = None
        if ei.get("ind") and ei.get("dates"):
            nd = len(ei["dates"])
            sec_acc = {}
            for ind, vals in ei["ind"].items():
                sec = d.SECTOR_MAP.get(ind, "其他")
                acc = sec_acc.setdefault(sec, [0.0] * nd)
                for i, v in enumerate(vals):
                    acc[i] += v or 0
            # 每期归一化为 100% 后算周/月/季环比
            tots = [sum(v[i] for v in sec_acc.values())
                    for i in range(nd)]
            sh = {sec: [v[i] / tots[i] * 100 if tots[i] > 0 else None
                        for i in range(nd)]
                  for sec, v in sec_acc.items()}
            sec_chg = {sec: {"w": _chg(sv, 1), "m": _chg(sv, 4),
                             "q": _chg(sv, 12)}
                       for sec, sv in sh.items()}
        if row["pos"] is not None:
            cfg_mgrs.append(row)
        if sec_chg:
            cfg_sec_rows.append({"name": name, "secs": sec_chg})
    cfg_mgrs.sort(key=lambda r: -(r["q"] if r["q"] is not None else -99))
    _order = {r["name"]: i for i, r in enumerate(cfg_mgrs)}
    cfg_sec_rows.sort(key=lambda r: _order.get(r["name"], 99))
    return {"cfg_market": cfg_market, "cfg_asof": cfg_asof, "cfg_n": cfg_n,
            "cfg_mgrs": cfg_mgrs, "cfg_sec_rows": cfg_sec_rows,
            "cfg_secs": cfg_secs}


@router.get("/views", response_class=HTMLResponse)
def views(manager: str = Query(""), stance: str = Query(""),
          theme: str = Query("")):
    """观点聚合页：判断分布 + 主题热度 + 产品观点摘要列表"""
    rows = [p for p in d.PRODUCTS
            if p.get("view_summary") and not p.get("is_liquidated")]
    if manager:
        rows = [p for p in rows if p["manager_company"] == manager]
    if stance:
        rows = [p for p in rows if p["view_summary"]["stance"] == stance]
    if theme:
        rows = [p for p in rows
                if theme in [t["name"] if isinstance(t, dict) else t
                             for t in p["view_summary"]["themes"]]]
    rows.sort(key=lambda p: -((p.get("nav") or {}).get("net_value_end") or 0))

    # 统计（基于全集，不受筛选影响）
    all_v = [p for p in d.PRODUCTS if p.get("view_summary")]
    stance_cnt = Counter(p["view_summary"]["stance"] for p in all_v)
    theme_cnt = Counter()
    theme_pos = Counter()
    theme_neg = Counter()
    for p in all_v:
        for t in p["view_summary"]["themes"]:
            nm = t["name"] if isinstance(t, dict) else t
            dr = t.get("dir") if isinstance(t, dict) else None
            theme_cnt[nm] += 1
            if dr == "偏多":
                theme_pos[nm] += 1
            elif dr == "偏空":
                theme_neg[nm] += 1
    # 多空主题榜：按（偏多+偏空）数量排序
    theme_all = [nm for nm, _ in theme_cnt.most_common()]
    theme_ls = sorted(theme_all,
                      key=lambda nm: -(theme_pos[nm] + theme_neg[nm]))[:14]
    themes = [(nm, theme_pos[nm], theme_neg[nm]) for nm in theme_ls]
    managers = sorted({p["manager_company"] for p in all_v})

    return _render("views.html", rows=rows, stance_cnt=dict(stance_cnt),
                   themes=themes, theme_names=theme_all,
                   managers=managers, cur_mgr=manager, cur_stance=stance,
                   cur_theme=theme, total=len(all_v), matched=len(rows))


# ---------- 持仓聚合分析（仿公募基金持仓分析口径） ----------
# 细分行业 → 大类板块映射（通达信细分行业口径）
TDX_SECTOR_MAP = {
    "半导体": "科技", "通信设备": "科技", "元器件": "科技", "软件服务": "科技",
    "IT设备": "科技", "互联网": "科技", "电信运营": "科技", "通信工程": "科技",
    "银行": "金融", "保险": "金融", "证券": "金融", "多元金融": "金融",
    "白酒": "消费", "食品": "消费", "乳制品": "消费", "家用电器": "消费",
    "汽车整车": "消费", "汽车配件": "消费", "商贸代理": "消费", "零售": "消费",
    "化学制药": "医药", "生物制药": "医药", "医疗保健": "医药", "中成药": "医药",
    "医药商业": "医药",
    "电气设备": "制造", "专用机械": "制造", "工程机械": "制造", "电器仪表": "制造",
    "机械基件": "制造", "船舶": "制造", "航空": "制造", "通用机械": "制造",
    "化工原料": "周期", "农药化肥": "周期", "煤炭开采": "周期", "铜": "周期",
    "小金属": "周期", "玻璃": "周期", "水泥": "周期", "石油开采": "周期",
    "化纤": "周期", "钢铁": "周期", "有色金属": "周期", "铝": "周期",
    "建筑工程": "地产基建", "水泥制品": "地产基建", "房地产": "地产基建",
    "水力发电": "公用", "新型电力": "公用", "环境保护": "公用", "仓储物流": "公用",
}
# 抱团阈值：持有产品数 ≥ 该值视为拥挤股（样本池远小于公募全市场，取 10）
CROWD_THRESHOLD = 10


def holdings_agg():
    """将全部含股票持仓产品的十大重仓股按聚合市值归一化为一个大组合。"""
    stocks = {}  # code -> agg
    total_mv = 0.0
    equity_products = []
    for p in d.PRODUCTS:
        if p.get("is_liquidated") or not p.get("top10_stocks"):
            continue
        equity_products.append(p)
        for s in p["top10_stocks"]:
            code = s.get("code") or s.get("name")
            a = stocks.setdefault(code, {
                "code": s.get("code") or "", "name": s.get("stock_name") or s.get("name"),
                "industry": s.get("industry") or "其他", "mv": 0.0, "holders": 0,
            })
            mv = s.get("mv") or 0
            a["mv"] += mv
            a["holders"] += 1
            total_mv += mv
    if not total_mv:
        return None

    rows = []
    for a in stocks.values():
        w = a["mv"] / total_mv * 100
        rows.append({
            "code": a["code"], "name": a["name"], "industry": a["industry"],
            "mv": a["mv"], "weight": round(w, 4), "holders": a["holders"],
        })
    rows.sort(key=lambda x: -x["mv"])

    # HHI 与集中度
    hhi = sum((r["weight"] / 100) ** 2 for r in rows) * 10000
    top10_w = sum(r["weight"] for r in rows[:10])
    top30_w = sum(r["weight"] for r in rows[:30])

    # 行业分布 + 各行业重仓股
    ind_mv = defaultdict(float)
    ind_n = defaultdict(int)
    ind_stocks = defaultdict(list)
    for r in rows:
        ind_mv[r["industry"]] += r["mv"]
        ind_n[r["industry"]] += 1
        ind_stocks[r["industry"]].append(r)
    inds = []
    for ind, mv in sorted(ind_mv.items(), key=lambda x: -x[1]):
        tops = sorted(ind_stocks[ind], key=lambda x: -x["mv"])[:10]
        inds.append({
            "industry": ind, "weight": round(mv / total_mv * 100, 2),
            "n": ind_n[ind],
            "top": [{"name": t["name"], "weight": round(t["mv"] / total_mv * 100, 2)}
                    for t in tops],
        })

    # 大类板块分布
    sec_mv = defaultdict(float)
    for r in rows:
        sec_mv[TDX_SECTOR_MAP.get(r["industry"], "其他")] += r["mv"]
    sectors = sorted(({"sector": k, "weight": round(v / total_mv * 100, 2)}
                      for k, v in sec_mv.items()), key=lambda x: -x["weight"])

    # 拥挤股（按持有产品数）
    crowded = sorted(rows, key=lambda x: (-x["holders"], -x["mv"]))[:20]

    # 组合加权 PE/PB（按聚合市值加权）
    pe_w = pe_pv = pb_w = pb_pv = 0.0
    for p in equity_products:
        for s in p["top10_stocks"]:
            mv = s.get("mv") or 0
            if s.get("pe") and s["pe"] > 0:
                pe_pv += s["pe"] * mv; pe_w += mv
            if s.get("pb") and s["pb"] > 0:
                pb_pv += s["pb"] * mv; pb_w += mv
    wpe = round(pe_pv / pe_w, 2) if pe_w else None
    wpb = round(pb_pv / pb_w, 2) if pb_w else None

    # 分产品类型统计
    type_stat = defaultdict(lambda: {"n": 0, "mv": 0.0, "nav": 0.0})
    for p in equity_products:
        t = p.get("product_type") or "其他"
        type_stat[t]["n"] += 1
        type_stat[t]["mv"] += sum(s.get("mv") or 0 for s in p["top10_stocks"])
        type_stat[t]["nav"] += (p.get("nav") or {}).get("net_value_end") or 0
    types = sorted(({"type": k, **v} for k, v in type_stat.items()),
                   key=lambda x: -x["mv"])

    return {
        "n_products": len(equity_products),
        "n_stocks": len(rows),
        "total_mv": total_mv,
        "hhi": round(hhi, 1),
        "top10_w": round(top10_w, 2),
        "top30_w": round(top30_w, 2),
        "wpe": wpe, "wpb": wpb,
        "inds": inds, "sectors": sectors,
        "top_rows": rows[:30],
        "crowded": crowded,
        "crowd_threshold": CROWD_THRESHOLD,
        "types": types,
    }


@router.get("/holdings", response_class=HTMLResponse)
def holdings():
    return _render("holdings.html", agg=holdings_agg())


@router.get("/combos", response_class=HTMLResponse)
def combos_page():
    """我负责的组合：穿透权益仓位 · 板块分布 · 相对中证800超低配"""
    doc = d._load_ext("combo_profile.json") or {}
    plans = doc.get("plans") or []
    bench = doc.get("benchmark") or {}
    n_plans = len({c["plan"] for c in plans})
    eqs = [c["eq_total"] for c in plans]
    kpi = {
        "n_combos": len(plans), "n_plans": n_plans,
        "eq_avg": round(sum(eqs) / len(eqs), 1) if eqs else 0,
        "eq_min": min(eqs) if eqs else 0, "eq_max": max(eqs) if eqs else 0,
    }
    return _render("combos.html", plans=plans, bench=bench, ckpi=kpi)


@router.get("/combo/{slug}", response_class=HTMLResponse)
def combo_detail(slug: str):
    """单组合详情：整体穿透 + 逐产品（收益/同类排名/行业）"""
    doc = d._load_ext("combo_profile.json") or {}
    plans = doc.get("plans") or []
    c = next((x for x in plans if x.get("slug") == slug), None)
    if not c:
        raise HTTPException(404)
    return _render("combo_detail.html", c=c,
                   bench=doc.get("benchmark") or {})


@router.get("/monitor", response_class=HTMLResponse)
def monitor():
    fields = ["name", "product_code", "manager_company", "nav", "allocation", "top10_stocks",
              "top10_bonds", "top10_funds", "investment_views"]
    issues = []
    for p in d.PRODUCTS:
        for f in fields:
            if not p.get(f):
                issues.append({"code": p.get("pkey"), "name": p.get("name"),
                               "field": f, "level": "warn", "msg": "字段缺失"})
        alloc = p.get("allocation") or {}
        total = alloc.get("total")
        if total is not None and abs(total - 100) > 5 and not p.get("is_liquidated"):
            issues.append({"code": p.get("pkey"), "name": p.get("name"),
                           "field": "allocation", "level": "error",
                           "msg": f"仓位加总 {total}% ≠ 100%"})
        if p.get("is_liquidated"):
            issues.append({"code": p.get("pkey"), "name": p.get("name"),
                           "field": "status", "level": "info", "msg": "已终止清算（全部科目为空）"})
    # 统计
    cov = defaultdict(int)
    for p in d.PRODUCTS:
        for f in fields:
            if p.get(f):
                cov[f] += 1
    return _render("monitor.html", issues=issues, cov=dict(cov), n=len(d.PRODUCTS))


# ---------- 产品对比（2-4 只，历史业绩/风格/行业/持仓） ----------
_CMP_CACHE = {}


def _cmp_thin(pairs, step=7):
    """净值序列抽稀为约每周 1 点，保留首尾"""
    if len(pairs) > step * 2:
        keep = pairs[::step]
        if keep[-1][0] != pairs[-1][0]:
            keep.append(pairs[-1])
        pairs = keep
    return pairs


def _cmp_last(arr):
    return next((v for v in reversed(arr or []) if v is not None), None)


def compare_data():
    """全产品对比数据包（轻量清单）。重数据拆分至 /api/cmp/<code>.json 按需加载。"""
    if _CMP_CACHE.get("doc") is not None:
        return _CMP_CACHE["doc"]
    NAV_SERIES = d.nav_series()
    PROD_TS = d.prod_ts()
    STYLE_PCT = d.style_pct()
    POSITION_EST = d.POS_EST
    items = {}
    heavy = {}
    bench_acc = {}   # date -> {industry: 累计值}
    bench_n = {}     # date -> 参与产品数
    for p in d.PRODUCTS:
        if p.get("is_liquidated"):
            continue
        code = p["pkey"]
        m = p.get("metrics") or {}
        per = {}
        for k in ("ytd", "m6", "y1", "y2", "y3"):
            dd = m.get(k)
            if dd:
                per[k] = {"ret": dd.get("ret_pct"), "ann": dd.get("ann_ret_pct"),
                          "vol": dd.get("vol_pct"), "mdd": dd.get("max_dd_pct"),
                          "sharpe": dd.get("sharpe"), "calmar": dd.get("calmar"),
                          "excess": dd.get("excess_ann_pct")}
        ts = PROD_TS.get(code) or {}
        pos = ts.get("positioning") or {}
        growth = (ts.get("style") or {}).get("growth_share") or []
        pctile = (STYLE_PCT.get(code) or {}).get("pctile") or []
        stocks = [{"code": s.get("code") or s.get("name"),
                   "n": s.get("stock_name") or s.get("name"),
                   "ind": s.get("industry") or "其他", "w": s.get("weight")}
                  for s in (p.get("top10_stocks") or [])]
        ind = {dd["industry"]: round(dd["weight"], 2)
               for dd in (p.get("top10_industry_dist") or [])}
        tm = p.get("top10_metrics") or {}
        nav = NAV_SERIES.get(code)
        item = {
            "code": code, "name": p.get("name"), "mgr": p.get("manager_company"),
            "type": p.get("product_type"), "style": p.get("style_label"),
            "pool": p.get("pool_label"),
            "sizeYi": round(((p.get("nav") or {}).get("net_value_end") or 0) / 10000, 2) or None,
            "metrics": per,
            "ranks": {k: list(v) for k, v in (p.get("ranks") or {}).items() if v},
            "reg": {"pos": pos.get("label"), "growth": _cmp_last(growth),
                    "pctile": _cmp_last(pctile), "equity": _cmp_last(ts.get("equity"))},
            "ind": ind, "stocks": stocks,
            "pe": tm.get("weighted_pe"), "pb": tm.get("weighted_pb"),
            "conc": tm.get("concentration"),
            "eqRep": (p.get("allocation") or {}).get("equity"),
        }
        # 回归板块暴露（占净值%，穿透组合用）
        pe_lib = POSITION_EST.get(code) or {}
        psec = defaultdict(float)
        for _ind, _w in (pe_lib.get("industries") or {}).items():
            psec[d.SECTOR_MAP.get(_ind, "综合")] += _w
        if psec:
            item["psec"] = {k: round(v, 1)
                            for k, v in sorted(psec.items(), key=lambda x: -x[1])}
        # ---- 重数据（按需加载） ----
        h = {}
        if nav:
            th = _cmp_thin(nav)
            h["nav"] = {"d": [t for t, _ in th], "v": [v for _, v in th]}
        if code in PROD_TS:
            ts = PROD_TS[code]
            eq = ts.get("equity") or []
            gr = (ts.get("style") or {}).get("growth_share") or []
            if ts.get("dates") and (eq or gr):
                h["ts"] = {"d": ts["dates"], "eq": eq, "gr": gr}
            # 回归行业暴露时序：月度抽稀（每 4 个周频点），供组合穿透与超低配计算
            indts = ts.get("industries")
            if isinstance(indts, dict) and indts and ts.get("dates"):
                n = len(ts["dates"])
                idxs = list(range(0, n, 4))
                if idxs[-1] != n - 1:
                    idxs.append(n - 1)
                names = sorted(indts.keys())
                h["indts"] = {
                    "d": [ts["dates"][i] for i in idxs],
                    "names": names,
                    "m": [[round(float(indts.get(nm, [])[i] or 0), 3) for nm in names]
                          for i in idxs],
                }
        heavy[code] = h
        # 市场基准累积：仅股票型（与前端 TYPE_OK 口径一致）
        if p.get("product_type") == "股票型" and h.get("indts"):
            for _i, _d in enumerate(h["indts"]["d"]):
                acc = bench_acc.setdefault(_d, defaultdict(float))
                row = h["indts"]["m"][_i]
                for _j, _nm in enumerate(h["indts"]["names"]):
                    v = row[_j]
                    if v:
                        acc[_nm] += v
                bench_n[_d] = bench_n.get(_d, 0) + 1
        items[code] = item
    as_of = max(((m.get("ytd") or {}).get("as_of") or "")
                for m in d.METRICS.values()) or None
    # 市场基准序列（各日期上参与产品行业系数的等权均值）
    bnames = sorted({nm for acc in bench_acc.values() for nm in acc})
    bdates = sorted(bench_acc)
    bench = {"d": bdates, "names": bnames,
             "m": [[round((bench_acc[dd].get(nm, 0.0) or 0.0) / bench_n[dd], 3)
                    for nm in bnames] for dd in bdates]}
    doc = {"as_of": as_of, "sector_map": d.SECTOR_MAP, "products": items,
           "alias": d.CODE_ALIAS, "bench_ind": bench}
    _CMP_CACHE["doc"] = doc
    _CMP_CACHE["heavy"] = heavy
    return doc


def compare_heavy():
    """单产品重数据字典（nav/ts/indts），供 /api/cmp/<code>.json 与静态构建"""
    compare_data()
    return _CMP_CACHE.get("heavy") or {}


@router.get("/compare", response_class=HTMLResponse)
def compare():
    return _render("compare.html")


@router.get("/compare-data.json")
def compare_data_json():
    return _json(compare_data())


@router.get("/api/cmp/{code}.json")
def cmp_heavy_json(code: str):
    """单产品重数据（净值序列/回归时序/行业暴露），按需加载"""
    h = compare_heavy().get(code)
    if h is None:
        return _json({"error": "not found"}, 404)
    return _json(h)


@router.get("/fund-universe.json")
def fund_universe_json():
    """公募基金宇宙数据包（构建组合混合持仓穿透用，与静态产物同名）"""
    path = os.path.join(d.EXT, "fund_universe.json")
    if os.path.exists(path):
        return FileResponse(path, media_type="application/json")
    return _json({})


@router.get("/fund-rank-market.json")
def fund_rank_market_json():
    """全市场基金（股票型+混合型）区间收益排名数据包（fund_rank 任务产出）"""
    path = os.path.join(d.EXT, "fund_rank_market.json")
    if os.path.exists(path):
        return FileResponse(path, media_type="application/json")
    return _json({})


# ---------- API ----------
@router.get("/api/products")
def api_products():
    return _json({"count": len(d.PRODUCTS),
                  "products": [{"code": p.get("pkey"), "name": p["name"],
                                "manager": p["manager_company"],
                                "type": p.get("product_type"),
                                "nav": (p.get("nav") or {}).get("net_value_end"),
                                "style": p.get("style_label")}
                               for p in d.PRODUCTS]})


@router.get("/api/product/{code}")
def api_product(code: str):
    p = d.BY_CODE.get(code)
    if not p:
        return _json({"error": "not found"}, 404)
    return _json(p)


@router.get("/api/managers")
def api_managers():
    return _json(manager_stats())


@router.get("/api/monitor")
def api_monitor():
    return _json({"count": len(d.PRODUCTS),
                  "fields": ["name", "product_code", "manager_company",
                             "nav", "allocation", "top10_stocks", "top10_bonds",
                             "top10_funds", "investment_views"]})
