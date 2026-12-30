"""
涨停板数据源：东方财富「涨停板行情」接口

比新浪快照强的地方：直接给出连板数、首次/最后封板时间、封单额、炸板次数、所属板块。
局限：历史只能回溯约 15 个交易日，更早的日期返回空池（所以要每天落盘累积）。

接口（push2ex.eastmoney.com）：
  getTopicZTPool      涨停池
  getTopicZBPool      炸板池（盘中涨停后开板）
  getYesterdayZTPool  昨日涨停池（附带这些票「今日」的表现，天然是回测材料）

必须保持 Python 3.6 兼容（服务器 /usr/bin/python3 = 3.6.8）。
"""

import time
import json
import requests
import pandas as pd

_UT = "7eea3edcaed734bea9cbfc24409ed989"
_BASE = "https://push2ex.eastmoney.com"

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://quote.eastmoney.com/",
}

# 东财接口字段 → 中文列名
_RENAME = {
    "c": "代码", "n": "名称", "m": "市场",
    "p": "最新价", "zdp": "涨跌幅",
    "amount": "成交额", "ltsz": "流通市值", "tshare": "总市值",
    "hs": "换手率",
    "lbc": "连板数", "fbt": "首次封板时间", "lbt": "最后封板时间",
    "fund": "封单额", "zbc": "炸板次数",
    "hybk": "板块",
    "ztp": "涨停价", "zf": "振幅", "zs": "涨速",
    "yfbt": "昨日首封时间", "ylbc": "昨日连板数",
}


def _get_json(url: str, params: dict, retries: int = 3):
    """带重试的 GET，返回解析后的 JSON；彻底失败返回 None"""
    for attempt in range(retries):
        try:
            resp = requests.get(url, params=params, headers=_HEADERS, timeout=20)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            print("[zt_fetcher] 请求失败({}/{}): {}".format(attempt + 1, retries, e))
            if attempt < retries - 1:
                time.sleep(2)
    return None


def _fetch_pool(pool: str, date: str = None, page_size: int = 500) -> list:
    """
    抓取某个池的全量数据。pool 取值：ZT / ZB / YesterdayZT
    注意：东财单页上限比 pagesize 大，但为稳妥仍翻页直到空。
    """
    url = "{}/getTopic{}Pool".format(_BASE, pool)
    all_rows = []
    page = 0
    while True:
        params = {
            "ut": _UT, "dpt": "wz.ztzt",
            "Pageindex": page, "pagesize": page_size,
            "sort": "fbt:asc",
        }
        if date:
            params["date"] = date
        j = _get_json(url, params)
        if j is None:
            print("[zt_fetcher] {} 第{}页彻底失败，终止翻页".format(pool, page))
            break
        data = j.get("data") or {}
        rows = data.get("pool") or []
        if not rows:
            break
        all_rows.extend(rows)
        if len(rows) < page_size:
            break
        page += 1
        time.sleep(0.2)
        if page > 20:
            break
    return all_rows


def _fmt_time(v):
    """92500 → 09:25:00；None → ''"""
    if v is None or v == "":
        return ""
    try:
        s = str(int(v)).zfill(6)
    except (TypeError, ValueError):
        return ""
    return "{}:{}:{}".format(s[0:2], s[2:4], s[4:6])


def _time_to_min(v):
    """封板时间转成「距 00:00 的分钟数」，便于数值比较；无效返回 None"""
    if v is None or v == "":
        return None
    try:
        s = str(int(v)).zfill(6)
        return int(s[0:2]) * 60 + int(s[2:4])
    except (TypeError, ValueError):
        return None


def _normalize(rows: list, pool_name: str) -> pd.DataFrame:
    """原始行 → 规整 DataFrame"""
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df = df.rename(columns={k: v for k, v in _RENAME.items() if k in df.columns})

    # 价格类字段东财是「元 × 1000」
    for col in ["最新价", "涨停价"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce") / 1000.0

    for col in ["涨跌幅", "成交额", "流通市值", "总市值", "换手率",
                "封单额", "炸板次数", "连板数", "振幅", "涨速", "昨日连板数"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    # 市值统一成「亿」
    for col in ["流通市值", "总市值"]:
        if col in df.columns:
            df[col] = (df[col] / 1e8).round(2)
    if "封单额" in df.columns:
        df["封单额"] = (df["封单额"] / 1e8).round(4)   # 亿
    if "成交额" in df.columns:
        df["成交额"] = (df["成交额"] / 1e8).round(4)   # 亿

    # 封板时间：保留原始 HHMMSS 文本 + 分钟数（数值比较用）
    for src, dst in [("首次封板时间", "首封分钟"), ("最后封板时间", "末封分钟"),
                     ("昨日首封时间", "昨日首封分钟")]:
        if src in df.columns:
            df[dst] = df[src].apply(_time_to_min)
    for col in ["首次封板时间", "最后封板时间", "昨日首封时间"]:
        if col in df.columns:
            df[col] = df[col].apply(_fmt_time)

    # 涨停统计 {days, ct} 拆开
    if "zttj" in df.columns:
        df["涨停天数"] = df["zttj"].apply(
            lambda d: d.get("days") if isinstance(d, dict) else None)
        df["涨停次数"] = df["zttj"].apply(
            lambda d: d.get("ct") if isinstance(d, dict) else None)
        df = df.drop(columns=["zttj"])

    if "代码" in df.columns:
        df["代码"] = df["代码"].astype(str).str.zfill(6)
    if "名称" in df.columns:
        df["名称"] = df["名称"].astype(str)

    # 封单额 / 流通市值 —— 封板强度的核心指标
    if "封单额" in df.columns and "流通市值" in df.columns:
        df["封成比"] = (df["封单额"] / df["流通市值"] * 100).round(2)   # 单位 %

    df["池"] = pool_name
    df["连板数"] = df["连板数"].fillna(1) if "连板数" in df.columns else 1
    return df.reset_index(drop=True)


def fetch_zt_pool(date: str = None) -> pd.DataFrame:
    """涨停池。date 格式 YYYYMMDD；不传则取当日"""
    return _normalize(_fetch_pool("ZT", date), "涨停")


def fetch_zb_pool(date: str = None) -> pd.DataFrame:
    """炸板池（盘中触及涨停但未封住）"""
    return _normalize(_fetch_pool("ZB", date), "炸板")


def fetch_yesterday_zt_pool(date: str = None) -> pd.DataFrame:
    """昨日涨停池（附这些票「今日」的表现，回测可直接用）"""
    return _normalize(_fetch_pool("YesterdayZT", date), "昨日涨停")


def fetch_candidates(date: str = None) -> pd.DataFrame:
    """
    候选池 = 今日涨停池 ∪ 今日炸板池。
    同一只票同时出现在两池时，以涨停池为准（说明它最终封住了）。
    """
    zt = fetch_zt_pool(date)
    zb = fetch_zb_pool(date)
    parts = [d for d in (zt, zb) if not d.empty]
    if not parts:
        return pd.DataFrame()
    df = pd.concat(parts, ignore_index=True, sort=False)
    if "代码" in df.columns:
        # 涨停池优先：池为「炸板」且代码已在涨停池出现的，丢掉
        if not zt.empty and "代码" in zt.columns:
            zt_codes = set(zt["代码"].tolist())
            is_zb = df["池"] == "炸板"
            df = df[~(is_zb & df["代码"].isin(zt_codes))]
        df = df.drop_duplicates(subset=["代码"], keep="first")
    return df.reset_index(drop=True)


# ── 交易日历 ────────────────────────────────────────────────

_INDEX_KLINES = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php"
                 "/CN_MarketData.getKLineData")


def get_trade_days(datalen: int = 40) -> list:
    """
    用上证指数日K拿到最近的交易日列表（YYYYMMDD，升序）。
    比按自然日推算可靠，自动跳过节假日。
    """
    try:
        resp = requests.get(
            _INDEX_KLINES,
            params={"symbol": "sh000001", "scale": 240, "ma": "no", "datalen": datalen},
            headers={"User-Agent": _HEADERS["User-Agent"],
                     "Referer": "https://finance.sina.com.cn/"},
            timeout=20,
        )
        data = json.loads(resp.text.strip())
        days = [str(r["day"])[:10].replace("-", "") for r in data]
        return sorted(days)
    except Exception as e:
        print("[zt_fetcher] 交易日历获取失败：{}".format(e))
        return []
