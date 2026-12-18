# -*- coding: utf-8 -*-
"""iFinD 养老金产品(.YLJ)净值日更任务

自包含 iFinD 客户端（不依赖项目 scripts/，便于容器化）：
- POST https://quantapi.51ifind.com/api/v1/history_data
  指标: adjustment_nv / unit_nv / accum_unit_nv，请求体包一层 reqBody
- 凭证: IFIND_REFRESH_TOKEN 环境变量 → 换 access_token
- 滚动窗口近 NAV_LOOKBACK_DAYS 天，全量 upsert（幂等）

产品代码 = 基础清单（受托季报覆盖 + 份额代码）∪ product 表 kind='pension' 全部
"""
import datetime
import json
import logging
import urllib.request

from .. import config
from ..db import get_db

log = logging.getLogger("nav_sync")

API = "https://quantapi.51ifind.com/api/v1"

# 招行受托持仓养老金产品代码全集（2026Q2 季报覆盖 + 补充份额代码）
_BASE_CODES = (
    "00A001.YLJ,00A002.YLJ,00A003.YLJ,00A004.YLJ,00A005.YLJ,00A006.YLJ,00A007.YLJ,"
    "00A008.YLJ,00A009.YLJ,00A010.YLJ,00A011.YLJ,00A012.YLJ,00A013.YLJ,00A014.YLJ,"
    "00A015.YLJ,00A016.YLJ,00A017.YLJ,00A018.YLJ,00A019.YLJ,00A020.YLJ,00Ad01.YLJ,"
    "02A001.YLJ,02A002.YLJ,02A003.YLJ,02A004.YLJ,02Ab01.YLJ,02Ac01.YLJ,05A001.YLJ,"
    "05A002.YLJ,05A003.YLJ,05A004.YLJ,05A005.YLJ,05A006.YLJ,05A007.YLJ,05A008.YLJ,"
    "05A009.YLJ,05Ad01.YLJ,07A003.YLJ,07A004.YLJ,07A005.YLJ,07A007.YLJ,07A008.YLJ,"
    "07A009.YLJ,07Ab01.YLJ,07Ac01.YLJ,10A001.YLJ,10A002.YLJ,10A003.YLJ,10A004.YLJ,"
    "10A005.YLJ,10A006.YLJ,10A007.YLJ,10A008.YLJ,10A010.YLJ,10Cg0101.YLJ,10Y003.YLJ,"
    "10Y003_1.YLJ,10Y008.YLJ,10Y009.YLJ,11A001.YLJ,11A002.YLJ,11A003.YLJ,11A004.YLJ,"
    "11A005.YLJ,11A006.YLJ,11A007.YLJ,11A008.YLJ,11Ac01.YLJ,11Ad01.YLJ,15A001.YLJ,"
    "15A002.YLJ,15A003.YLJ,15A004.YLJ,15A005.YLJ,15A006.YLJ,15A007.YLJ,15A008.YLJ,"
    "15A009.YLJ,15A010.YLJ,18A001.YLJ,18A002.YLJ,18A002_1.YLJ,18A003.YLJ,18A004.YLJ,"
    "18Ca04.YLJ,20A001.YLJ,20A002.YLJ,20A003.YLJ,20A004.YLJ,20A005.YLJ,20Ad01.YLJ,"
    "20Ca06.YLJ,48A001.YLJ,48Ac01.YLJ,48Ac02.YLJ,48C015.YLJ,48C031.YLJ,48C045.YLJ,"
    "48C056.YLJ,48C060.YLJ,48C062.YLJ,51A001.YLJ,51A002.YLJ,51A003.YLJ,51A003_1.YLJ,"
    "51A004.YLJ,51A005.YLJ,51A006.YLJ,CJA001.YLJ,CJA002.YLJ,CJA002_1.YLJ,CJA003.YLJ,"
    "CJA004.YLJ,CJA005.YLJ,CJAa01.YLJ,CJAb01.YLJ,CL0001.YLJ,CL0021.YLJ,CL0022.YLJ,"
    "CL0036.YLJ,CL0037.YLJ,CL0038.YLJ,CL0039.YLJ,CL0062.YLJ,CL0068.YLJ,CL0069.YLJ,"
    "CL0070.YLJ,CL0071.YLJ,CL0072.YLJ,CL0161.YLJ,CLAb0101.YLJ,HTA001.YLJ,HTA002.YLJ,"
    "HTA003.YLJ,HTA004.YLJ,HTA005.YLJ,HTA006.YLJ,HTA007.YLJ,HTA008.YLJ,HTA009.YLJ,"
    "HTA010.YLJ,HTAc01.YLJ,JXA001.YLJ,JXA002.YLJ,LC03009.YLJ,LC03010.YLJ,LC03019.YLJ,"
    "LC03172.YLJ,LC03319.YLJ,PAA001.YLJ,PAA002.YLJ,PAA005.YLJ,PAA006.YLJ,PAA007.YLJ,"
    "PAA008.YLJ,PAA009.YLJ,PAA010.YLJ,PAA011.YLJ,PAA012.YLJ,PAA013.YLJ,PAA014.YLJ,"
    "PAAc01.YLJ,RB0012.YLJ,RB0039.YLJ,RB0051.YLJ,RB0053.YLJ,RB0057.YLJ,RB0058.YLJ,"
    "RB0061.YLJ,RBA002.YLJ,RBAb01.YLJ,TP1019.YLJ,TP1081.YLJ,TPA001.YLJ,TPA002.YLJ,"
    "TZ0051.YLJ,TZ0053.YLJ,TZA001.YLJ,TZA002.YLJ,TZA003.YLJ,TZA004.YLJ,TZA005.YLJ,"
    "TZA006.YLJ,TZA007.YLJ,TZA008.YLJ,TZA009.YLJ,TZA010.YLJ,TZA011.YLJ,TZA012.YLJ,"
    "TZA013.YLJ,TZA014.YLJ,TZAc01.YLJ,TZAc02.YLJ,XHA001.YLJ,XHA002.YLJ,ZJA001.YLJ,"
    "ZJA002.YLJ,ZJA003.YLJ,ZJA005.YLJ,ZJA006.YLJ,ZJA007.YLJ,ZJA008.YLJ,ZJA009.YLJ,"
    "ZJA010.YLJ,ZJA011.YLJ,ZJAc01.YLJ,ZJAd01.YLJ,ZXA001.YLJ,ZXA002.YLJ,ZXA003.YLJ,"
    "ZXA004.YLJ,ZXA005.YLJ,ZXA006.YLJ,ZXA007.YLJ,ZXA008.YLJ,ZXA010.YLJ,ZXAb01.YLJ,"
    "00B001.YLJ,00B002.YLJ,00B003.YLJ,00B004.YLJ,00B005.YLJ,00B006.YLJ,00B007.YLJ,"
    "00B008.YLJ,02B001.YLJ,02B002.YLJ,02B003.YLJ,05B001.YLJ,05B002.YLJ,05B003.YLJ,"
    "05B004.YLJ,05B005.YLJ,05B006.YLJ,07B002.YLJ,07B003.YLJ,07B004.YLJ,10B001.YLJ,"
    "10B002.YLJ,10B003.YLJ,10B004.YLJ,10B005.YLJ,10B006.YLJ,10B007.YLJ,10Y007.YLJ,"
    "10Y007_1.YLJ,10Y010.YLJ,11B001.YLJ,11B002.YLJ,11B003.YLJ,11B004.YLJ,11B005.YLJ,"
    "11B006.YLJ,11B007.YLJ,11B008.YLJ,11B009.YLJ,11B010.YLJ,15B001.YLJ,15B002.YLJ,"
    "15B003.YLJ,15B004.YLJ,15B005.YLJ,15B006.YLJ,15B007.YLJ,15B008.YLJ,15B009.YLJ,"
    "18B001.YLJ,18B002.YLJ,20B001.YLJ,20B002.YLJ,20B003.YLJ,20B004.YLJ,20B005.YLJ,"
    "20B006.YLJ,48B001.YLJ,48B002.YLJ,48B003.YLJ,48B004.YLJ,48B005.YLJ,48B006.YLJ,"
    "48B007.YLJ,48B008.YLJ,48B009.YLJ,48B010.YLJ,48B011.YLJ,48B013.YLJ,48C058.YLJ,"
    "48C065.YLJ,51B001.YLJ,51B002.YLJ,CJB001.YLJ,CJB002.YLJ,CJB003.YLJ,CJB004.YLJ,"
    "CJB005.YLJ,CJB006.YLJ,CL0003.YLJ,CL0004.YLJ,CL0020.YLJ,CL0033.YLJ,CL0034.YLJ,"
    "CL0035.YLJ,CL0047.YLJ,CL0048.YLJ,CL0080.YLJ,CL0081.YLJ,CL0082.YLJ,CL0083.YLJ,"
    "CL0084.YLJ,CL0146.YLJ,CL0157.YLJ,CL0158.YLJ,CL0159.YLJ,CL0160.YLJ,CLB012.YLJ,"
    "HTB001.YLJ,HTB002.YLJ,HTB003.YLJ,HTB004.YLJ,HTB005.YLJ,JXB001.YLJ,JXB002.YLJ,"
    "JXB003.YLJ,JXB004.YLJ,LC03347.YLJ,LC45422.YLJ,LC45423.YLJ,PAB001.YLJ,PAB003.YLJ,"
    "PAB004.YLJ,PAB00501.YLJ,PAB006.YLJ,PAB007.YLJ,PAB008.YLJ,PAB009.YLJ,PAB010.YLJ,"
    "PAB011.YLJ,RB0002.YLJ,RB0022.YLJ,RB0045.YLJ,RB0056.YLJ,RB0060.YLJ,TP1005.YLJ,"
    "TP1042.YLJ,TP1069.YLJ,TPB002.YLJ,TPB003.YLJ,TPB004.YLJ,TZ0050.YLJ,TZB001.YLJ,"
    "TZB002.YLJ,TZB003.YLJ,TZB004.YLJ,TZB005.YLJ,TZB006.YLJ,TZB007.YLJ,TZB008.YLJ,"
    "TZB009.YLJ,TZB010.YLJ,XHB001.YLJ,XHB002.YLJ,XHB003.YLJ,ZJB001.YLJ,ZJB002.YLJ,"
    "ZJB003.YLJ,ZJB004.YLJ,ZXB001.YLJ,ZXB002.YLJ,ZXB003.YLJ,ZXB004.YLJ"
)


def _build_codes() -> list[str]:
    """基础清单 ∪ DB product 表 pension 代码"""
    codes = set(_BASE_CODES.split(","))
    with get_db() as conn:
        rows = conn.execute(
            "SELECT code FROM product WHERE kind='pension'"
        ).fetchall()
    codes |= {r["code"].strip().upper() + ".YLJ" for r in rows if r["code"] and r["code"].strip()}
    return sorted(c for c in codes if c.strip())


def _post(path: str, body: dict, token_key: str, token_val: str) -> dict:
    req = urllib.request.Request(
        API + path,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", token_key: token_val},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def get_access_token() -> str:
    d = _post("/get_access_token", {}, "refresh_token", config.IFIND_REFRESH_TOKEN)
    if d.get("errorcode") != 0:
        raise RuntimeError(f"get_access_token 失败: {d}")
    return d["data"]["access_token"]


def _upsert_nav(rows: list[tuple]) -> int:
    with get_db() as conn:
        conn.executemany(
            """INSERT INTO nav (kind, code, date, unit_nv, acc_nv, adj_nv)
               VALUES ('pension', ?, ?, ?, ?, ?)
               ON CONFLICT (kind, code, date) DO UPDATE SET
                 unit_nv=excluded.unit_nv,
                 acc_nv=excluded.acc_nv,
                 adj_nv=excluded.adj_nv""",
            rows,
        )
    return len(rows)


def run() -> dict:
    """执行日更，返回写入统计（供 job_log 记录）"""
    if not config.IFIND_REFRESH_TOKEN:
        raise RuntimeError("IFIND_REFRESH_TOKEN 未配置")
    end = datetime.date.today()
    start = end - datetime.timedelta(days=config.NAV_LOOKBACK_DAYS)
    codes = _build_codes()
    log.info("拉取区间 %s ~ %s，共 %d 个代码", start, end, len(codes))

    token = config.IFIND_ACCESS_TOKEN or get_access_token()
    total = 0
    n_ok = 0
    batch = 50
    for i in range(0, len(codes), batch):
        chunk = ",".join(codes[i:i + batch])
        d = _post("/history_data", {"reqBody": {
            "codes": chunk,
            "startdate": start.isoformat(),
            "enddate": end.isoformat(),
            "indicators": "adjustment_nv,unit_nv,accum_unit_nv",
        }}, "access_token", token)
        if d.get("errorcode") != 0:
            log.warning("批次 %d 失败: %s", i // batch + 1, d.get("errmsg"))
            continue
        rows = []
        for t in d["tables"]:
            code = t["thscode"].removesuffix(".YLJ").upper()
            times, tab = t["time"], t["table"]
            unit = tab.get("unit_nv") or []
            acc = tab.get("accum_unit_nv") or []
            adj = tab.get("adjustment_nv") or []
            for j, day in enumerate(times):
                # iFinD 空值以 10101.0 之类哨兵出现的情况仅限部分指标，这里统一过滤非有限数
                rows.append((
                    code,
                    day,
                    unit[j] if j < len(unit) and unit[j] is not None else None,
                    acc[j] if j < len(acc) and acc[j] is not None else None,
                    adj[j] if j < len(adj) and adj[j] is not None else None,
                ))
            if times:
                n_ok += 1
        total += _upsert_nav(rows)
        log.info("批次 %d: %d 只, 写入 %d 行", i // batch + 1, len(d.get("tables", [])), len(rows))
    return {"codes": len(codes), "codes_with_data": n_ok, "rows_upserted": total}
