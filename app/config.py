# -*- coding: utf-8 -*-
"""应用配置：全部来自环境变量（.env / docker-compose 注入）"""
import os

# 数据库文件路径（容器内挂载卷）
DB_PATH = os.environ.get("DB_PATH", "/data/pension.db")

# Web 静态站数据目录（products_enriched.json + ext/，容器内只读挂载）
WEB_DATA_DIR = os.environ.get("WEB_DATA_DIR", "/data/web")

# iFinD 凭证
IFIND_REFRESH_TOKEN = os.environ.get("IFIND_REFRESH_TOKEN", "")
IFIND_ACCESS_TOKEN = os.environ.get("IFIND_ACCESS_TOKEN", "")

# 定时任务：每日 18:30（Asia/Shanghai）拉取净值
NAV_SYNC_CRON_HOUR = int(os.environ.get("NAV_SYNC_CRON_HOUR", "18"))
NAV_SYNC_CRON_MINUTE = int(os.environ.get("NAV_SYNC_CRON_MINUTE", "30"))

# 时区
TZ = os.environ.get("APP_TZ", "Asia/Shanghai")

# 拉取窗口（自然日，滚动）
NAV_LOOKBACK_DAYS = int(os.environ.get("NAV_LOOKBACK_DAYS", "370"))

# tushare 凭证（全市场基金排名任务）
TUSHARE_TOKEN = os.environ.get("TUSHARE_TOKEN", "")

# 全市场基金排名：每周六 02:00 增量更新
FUND_RANK_CRON_HOUR = int(os.environ.get("FUND_RANK_CRON_HOUR", "2"))
FUND_RANK_CRON_MINUTE = int(os.environ.get("FUND_RANK_CRON_MINUTE", "0"))
