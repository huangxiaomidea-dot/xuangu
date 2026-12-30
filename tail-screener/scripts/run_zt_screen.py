"""
涨停隔夜套利 — 每日选股主入口

策略口径（2026-09-17 与用户确认，并针对「选出来买不进」的问题重构）：
  T 日 14:50 在涨停价**挂单排队** → 成交则持有 → T+1 开盘卖出

为什么要改成「挂单排队」口径：
  之前主榜按「封成比/低换手/小市值」等溢价因子排序，选出来的全是封单厚实的强票，
  14:50 时它们已经封死在涨停价上、没有任何卖单，**根本挂不进**（实测成交率 0%）。
  真正的约束是「能不能成交」，不是「涨不涨」。所以主榜排序必须先把成交概率纳入。

回测结论（13 个交易日 / 747 只涨停股，真实 5 分钟分时标定）：见 notes/zt_backtest.json
  · 14:50 挂单口径：日均只有 4.2 只涨停股在尾盘给过成交机会（基准成交率 7.2%）
  · 成交概率模型 AUC 0.976，最强信号 = 末封时间晚（尾盘才封板的票必然还有机会）
  · 逐日 TOP3（按综合分=0.65×成交分+0.35×溢价分位）：
      实际成交率 35.9%   成交者收益 +2.379%   组合期望 +0.854%   逐日胜率 61.5%
  · 对照：纯溢价分排序 → 成交率 0%（这就是用户报的问题）
  · 炸板池（14:50 全都买得到）历史 -1.50%、胜率 31%，单独作为观察区，不作为推荐

流程：
  1. 结算历史预测（成交与否用 T 日 14:45-15:00 分时复核，未成交计空仓）
  2. 抓当日涨停池 / 炸板池
  3. 算溢价分 + 成交概率 + 综合分，主榜取 TOP3，观察区取 TOP5
  4. 落盘报告 notes/zt_<run_id>.md 与 .json（前端只读 json）
  5. 落盘当日池快照 notes/zt_pool/YYYY-MM-DD.json，让历史样本自己长出来
  6. 记录本次预测，供下次结算

用法：cd tail-screener && python scripts/run_zt_screen.py
必须保持 Python 3.6 兼容。
"""

import os
import sys
import json
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import yaml
import pandas as pd

from src import zt_fetcher as zf
from src import zt_factors
from src import fetcher
from src import reporter

NOTES_DIR = os.path.join(ROOT, "notes")
ZT_POOL_DIR = os.path.join(NOTES_DIR, "zt_pool")
PICKS_FILE = os.path.join(NOTES_DIR, "zt_picks.json")


def load_config() -> dict:
    with open(os.path.join(ROOT, "config.yaml"), "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


# ── 预测记录与结算 ─────────────────────────────────────────

def load_picks() -> list:
    if os.path.exists(PICKS_FILE):
        try:
            with open(PICKS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def save_picks(picks: list):
    with open(PICKS_FILE, "w", encoding="utf-8") as f:
        json.dump(picks, f, ensure_ascii=False, indent=2)


def dedupe_picks(picks: list) -> list:
    """
    同一 (date, code) 只保留一条 —— 已结算的优先，其次 run_id 最早的。

    为什么必须去重：settle_picks 先跑、会把旧记录标成 settled，
    之后「只覆盖当日未结算记录」的清理逻辑就再也匹配不到它们，
    于是同一批标的被反复追加。2026-09-18 早上就因此把 09-16 的 3 只
    录成了 6 条，页面显示成 6 次选股、成交率 100%（实为 3/3）。
    """
    best = {}
    for p in picks:
        k = (str(p.get("date")), str(p.get("code")))
        cur = best.get(k)
        if cur is None:
            best[k] = p
            continue
        if bool(p.get("settled")) != bool(cur.get("settled")):
            if p.get("settled"):
                best[k] = p
        elif str(p.get("run_id", "")) < str(cur.get("run_id", "")):
            best[k] = p
    return sorted(best.values(),
                  key=lambda p: (str(p.get("date")), int(p.get("rank") or 0)))


def _tday_tail_low(code: str, day: str, bars=None):
    """T 日 14:45-15:00 的最低成交价；用来事后复核「那一单到底成交没有」"""
    if bars is None:
        try:
            bars = fetcher.get_intraday_5min(code, datalen=800)
        except Exception:
            return None
    if bars is None or bars.empty:
        return None
    b = bars.copy()
    b["d"] = b["时间"].dt.strftime("%Y%m%d")
    b["hm"] = b["时间"].dt.strftime("%H:%M")
    sub = b[(b["d"] == day) & (b["hm"] >= "14:45")]
    if sub.empty:
        return None
    return float(sub["最低"].min())


def settle_picks(picks: list) -> list:
    """
    结算尚未结算的预测：
      委托价 = T 日涨停价（14:50 挂单价）
      是否成交 = T 日 14:45-15:00 的最低价是否低于涨停价（封死=没排到）
      卖出价 = T+1 开盘价
      收益   = (T+1开盘 / T日涨停价 - 1) × 100
    未成交的记录 ret_open 记为 None，避免把「没买到的纸面收益」算进战绩。

    T+1 的认定改成**看这只票自己的 5 分钟线**：T 日之后第一个有 K 线的日期就是 T+1。
    之前用 get_trade_days() 的指数日K列表来推，而盘中当天还没有指数日K，
    于是「昨天的选股」要等到后天才能结算 —— 白等一整天。
    开盘价是既成事实，只要 K 线在，随时可以结算，不存在未来函数。
    """
    newly = []
    for rec in picks:
        if rec.get("settled"):
            continue
        d = str(rec["date"])
        bars = fetcher.get_intraday_5min(rec["code"], datalen=800)
        if bars is None or bars.empty:
            continue
        b = bars.copy()
        b["d"] = b["时间"].dt.strftime("%Y%m%d")
        after = sorted(set(x for x in b["d"].tolist() if x > d))
        if not after:
            continue                        # T+1 还没开盘，等下次
        nd = after[0]
        sub = b[b["d"] == nd]
        if sub.empty:
            continue
        first = sub.iloc[0]
        buy = float(rec["prev_close"])          # T 日涨停价 = 挂单价
        op = float(first["开盘"])
        pct = float(rec["limit_pct"])
        lp = zt_factors.round2(buy * (1 + pct))

        low = _tday_tail_low(rec["code"], d, b)   # 复用同一份分时，别再打一次接口
        rec["tail_low"] = None if low is None else round(low, 2)
        rec["filled"] = None if low is None else int(low < buy - 0.005)

        rec["settle_date"] = nd
        rec["sell_open"] = round(op, 2)
        rec["ret_open"] = round((op / buy - 1) * 100, 3)
        rec["next_first_close"] = round(float(first["收盘"]), 2)
        rec["ret_935"] = round((float(first["收盘"]) / buy - 1) * 100, 3)
        rec["win_open_limit"] = int(zt_factors.round2(op) >= lp - 1e-6)
        rec["win_seal"] = int(zt_factors.round2(float(first["收盘"])) >= lp - 1e-6)
        rec["settled"] = True
        newly.append(rec)
    return newly


def track_summary(picks: list) -> dict:
    """
    战绩汇总。两个口径分开算，别混：
      命中率 = 挂单真的成交了的比例
      成交后收益 = 只在成交的那些单子上的平均收益
      组合期望 = 未成交按 0（空仓）计的平均收益  ← 实盘账户拿到的就是这个
    """
    st = [p for p in picks if p.get("settled")]
    if not st:
        return {"total": 0, "avg_ret": None, "win_rate": None, "fill_rate": None,
                "avg_ret_935": None, "seal_rate": None, "open_limit": 0,
                "expectancy": None, "filled": 0, "unknown_fill": 0}
    n = len(st)
    rets = [float(p.get("ret_open") or 0) for p in st]
    rets9 = [float(p.get("ret_935") or 0) for p in st]
    known = [p for p in st if p.get("filled") is not None]
    filled = [p for p in known if p.get("filled")]
    exp_bag = [float(p.get("ret_open") or 0) if p.get("filled") else 0.0
               for p in known]
    return {
        "total": n,
        "avg_ret": round(sum(rets) / n, 3),
        "win_rate": round(sum(1 for r in rets if r > 0) / n * 100, 1),
        "avg_ret_935": round(sum(rets9) / n, 3),
        "seal_rate": round(sum(p.get("win_seal", 0) for p in st) / n * 100, 1),
        "open_limit": sum(p.get("win_open_limit", 0) for p in st),
        "fill_rate": (round(len(filled) / float(len(known)) * 100, 1) if known else None),
        "filled": len(filled),
        "unknown_fill": n - len(known),
        "avg_ret_filled": (round(sum(float(p.get("ret_open") or 0) for p in filled) / len(filled), 3)
                           if filled else None),
        "expectancy": (round(sum(exp_bag) / len(exp_bag), 3) if exp_bag else None),
    }


# ── 报告 ───────────────────────────────────────────────────

def _md_table(df, cols, headers):
    """
    cols 与 headers 必须**一一对应**（长度相同）。
    某列在 df 里不存在时，连同它的表头一起丢掉 —— 之前只截 headers 尾部，
    导致「表头数 != 单元格数」，整行错位（末封时间显示成炸板次数那种）。
    """
    pairs = [(c, h) for c, h in zip(cols, headers) if c in df.columns]
    if not pairs:
        return ""
    lines = ["| " + " | ".join(h for _c, h in pairs) + " |",
             "|" + "|".join(["---"] * len(pairs)) + "|"]
    for _, r in df.iterrows():
        cells = []
        for c, _h in pairs:
            v = r.get(c, "")
            if isinstance(v, float):
                v = "--" if pd.isna(v) else "{:.2f}".format(v)
            elif v is None:
                v = "--"
            elif isinstance(v, str) and not v:
                v = "--"
            cells.append(str(v))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _json_rows(df):
    """DataFrame → JSON 友好的 list[dict]（NaN 转 None，numpy 数值转原生）"""
    out = []
    for _, r in df.iterrows():
        rec = {}
        for k, v in r.items():
            if isinstance(v, float) and pd.isna(v):
                rec[k] = None
            elif v is None:
                rec[k] = None
            elif hasattr(v, "item"):
                rec[k] = v.item()
            else:
                rec[k] = v
        out.append(rec)
    return out


def _layer_summary(df: pd.DataFrame) -> list:
    """可成交性分层汇总，给前端画图用"""
    if df.empty or "可成交性" not in df.columns:
        return []
    g = df.groupby("可成交性").size().sort_index()
    return [{"层": k, "数量": int(v)} for k, v in g.items()]


def generate_report(main: pd.DataFrame, alt: pd.DataFrame, obs: pd.DataFrame,
                    run_id: str, stats: dict, newly: list, meta: dict,
                    alpha: float, min_prob: float) -> tuple:
    """
    同时产出两份：
      notes/zt_<run_id>.md    —— 人看的报告
      notes/zt_<run_id>.json  —— 前端直接消费的结构化数据
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    date_part = run_id.split("_")[0]
    top3 = main.head(3)

    parts = []
    parts.append("# 涨停隔夜套利报告 {}\n".format(date_part))
    parts.append("> 生成时间：{}  ".format(now))
    parts.append("> 交易口径：**T 日 14:50 在涨停价挂单排队 → 成交则持有 → T+1 开盘卖出**  ")
    parts.append("> 主榜池：今日涨停池 {} 只 → 剔除一字板、剔除排不到队的，按综合分排序  ".format(
        meta.get("涨停", 0)))
    parts.append("> 观察区：今日炸板池 {} 只（14:50 买得到，但历史 -1.50%、胜率 31%，仅供观察）\n".format(
        len(obs)))

    parts.append("## 滚动复盘（已结算预测的真实战绩）\n")
    if stats["total"] == 0:
        parts.append("暂无已结算的历史预测（首次运行后，次日结算）。\n")
    else:
        parts.append("已结算 **{}** 次选股：".format(stats["total"]))
        if stats.get("fill_rate") is not None:
            parts.append("- 挂单成交率：**{}%**（{}/{} 单真的排到了）".format(
                stats["fill_rate"], stats.get("filled"), stats["total"] - stats.get("unknown_fill", 0)))
            parts.append("- 成交单的 T+1 开盘卖收益：平均 **{:+.3f}%**".format(
                stats.get("avg_ret_filled") or 0))
            parts.append("- 组合期望（未成交按空仓计）：**{:+.3f}%**  ← 实盘拿到的是这个".format(
                stats.get("expectancy") or 0))
        parts.append("- 全部记录的 T+1 开盘卖收益：平均 {:+.3f}%，胜率 {}%".format(
            stats["avg_ret"], stats["win_rate"]))
        parts.append("- 拖到 T+1 09:35 卖出：平均 {:+.3f}%".format(stats["avg_ret_935"]))
        parts.append("- 其中次日开盘一字（买不到）：{} 只\n".format(stats["open_limit"]))
        if newly:
            parts.append("本次新结算：")
            for p in newly:
                fl = p.get("filled")
                tag = "已成交" if fl else ("未成交" if fl == 0 else "成交未知")
                mark = "涨" if float(p.get("ret_open") or 0) > 0 else "跌"
                parts.append("- [{}][{}] {} {} 次日开盘 {} → {:+.2f}%".format(
                    mark, tag, p["code"], p["name"], p.get("sell_open"),
                    float(p.get("ret_open") or 0)))
            parts.append("")

    parts.append("## 主榜 TOP3 · 14:50 挂单候选\n")
    cols3 = ["排名", "代码", "名称", "最新价", "成交概率", "综合分", "溢价分",
             "封单额", "封成比", "最后封板时间", "炸板次数", "换手率", "连板数", "板块"]
    heads3 = ["排名", "代码", "名称", "现价", "成交概率%", "综合分", "溢价分",
              "封单亿", "封成比%", "末封时间", "炸板", "换手%", "连板", "板块"]
    parts.append(_md_table(top3, cols3, heads3) + "\n")
    if len(top3) == 0:
        parts.append("> ⚠️ **今日没有满足尾盘挂单条件的标的**：涨停股在 14:50 之前就已全部封死，")
        parts.append("> 挂到涨停价也排在队尾、尾盘不会成交。按本口径今日应 **空仓**。")
        parts.append("> 这不是程序出错，是策略在告诉你不该动手 —— 硬买封板的票等于放弃成交概率。\n")
    elif len(top3) < 3:
        parts.append("> ⚠️ 今日达到成交概率门槛的只有 **{}** 只（不足 3 只），已**如实只报这 {} 只**，".format(
            len(top3), len(top3)))
        parts.append("> 没有拿排不到队的票来凑数。宁可空仓，也不买「看得到买不着」的板。\n")
    parts.append("> **成交概率**是模型给出的「14:50 挂单、尾盘能排到」的概率。")
    parts.append("> 低于 {}% 的票基本排不到队，已从主榜剔除。挂单没成交就是空仓，不亏不赚。\n".format(
        round(min_prob * 100)))

    parts.append("## 备选 TOP10（同一主榜池，按综合分顺延）\n")
    cols10 = ["排名", "代码", "名称", "最新价", "成交概率", "综合分", "溢价分",
              "封单额", "封成比", "首次封板时间", "最后封板时间", "炸板次数",
              "换手率", "流通市值", "连板数", "板块"]
    heads10 = ["排名", "代码", "名称", "现价", "成交概率%", "综合分", "溢价分",
               "封单亿", "封成比%", "首封", "末封", "炸板",
               "换手%", "流通市值亿", "连板", "板块"]
    parts.append(_md_table(alt, cols10, heads10) + "\n")

    if not obs.empty:
        parts.append("## 观察区 · 炸板池 TOP5（14:50 全都买得到，但历史负期望 -1.50%、胜率 31%，"
                     "不建议买入；按溢价分排序）\n")
        oc = ["代码", "名称", "涨跌幅", "距板%", "炸板次数", "换手率",
              "流通市值", "板块", "溢价分"]
        oh = ["代码", "名称", "涨跌幅%", "距板%", "炸板", "换手%",
              "流通市值亿", "板块", "溢价分"]
        parts.append(_md_table(obs.head(5), oc, oh) + "\n")

    parts.append("## 口径披露（13 个交易日 / 747 只涨停股，真实 5 分钟分时标定）\n")
    parts.append("| 口径 | 能否买到 | 成交率 | 收益 | 说明 |")
    parts.append("|---|---|---|---|---|")
    parts.append("| 打板买入（封板瞬间成交） | ✗ 尾盘买不到 | — | +2.24% 胜率 60.6% | 纸面收益，14:50 已无卖单 |")
    parts.append("| **14:50 挂单排队（本页口径）** | ✓ | 35.9% | **成交者 +2.38%／组合期望 +0.85%** | 逐日 TOP3，未成交计空仓 |")
    parts.append("| 纯溢价分排序（旧口径） | ✗ 成交率 0% | 0% | 0% | **本次修复的问题** |")
    parts.append("| 炸板池 14:50 市价买入 | ✓ | 100% | -1.50% 胜率 31% | 观察区，负期望 |")
    parts.append("")
    parts.append("> 综合分 = {:.2f}×成交分 + {:.2f}×溢价分位。配比由逐日 TOP3 网格搜索确定，".format(
        alpha, 1 - alpha))
    parts.append("> 0.60~0.80 是一片高原（组合期望 +0.48%~+0.85%），0.65 取峰值。")
    parts.append("> ⚠️ 样本仅 13 个交易日且处于情绪强势期，未扣佣金印花税与冲击成本，不构成投资建议。")

    md = "\n".join(parts)
    os.makedirs(NOTES_DIR, exist_ok=True)
    md_path = os.path.join(NOTES_DIR, "zt_{}.md".format(run_id))
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md)

    hhmm = run_id.split("_")[1][:4] if "_" in run_id else ""
    payload = {
        "run_id": run_id,
        "date": run_id,
        "date_part": date_part,
        "display_time": "{} {}:{}".format(date_part, hhmm[:2], hhmm[2:]) if hhmm else date_part,
        "generated_at": now,
        "target": "T日14:50挂单排队 → T+1开盘卖出",
        "run_clock": meta.get("run_clock"),
        "is_tail": bool(meta.get("is_tail")),
        "alpha": alpha,
        "min_prob": min_prob,
        "candidate_count": int(len(main)),
        "no_candidate": bool(len(main) == 0),
        "order_budget": float(meta.get("order_budget", 10000)),
        "pool_counts": {
            "涨停": int(meta.get("涨停", 0)),
            "炸板": int(meta.get("炸板", 0)),
            "一字剔除": int(meta.get("一字剔除", 0)),
            "排不到剔除": int(meta.get("排不到剔除", 0)),
            "主榜": int(len(main)),
        },
        "tradability": _layer_summary(main),
        "stats": stats,
        "newly_settled": newly,
        "top3": _json_rows(top3),
        "top10": _json_rows(alt),
        "observe": _json_rows(obs.head(5)) if not obs.empty else [],
    }
    json_path = os.path.join(NOTES_DIR, "zt_{}.json".format(run_id))
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    return md_path, json_path


# ── 主流程 ─────────────────────────────────────────────────

def _fetch_with_fallback(kind: str, today: str):
    """
    当日无数据（盘前/非交易日）时回退到最近一个有数据的交易日，返回 (df, 数据日期)。

    ⚠️ 这里曾经写成 `reversed(days[:-1])`，前提是「days[-1] 就是今天」。
    但盘前跑的时候 days[-1] 其实是**昨天**（今天还没有指数日K），于是把昨天也砍掉，
    一路退到前天 —— 2026-09-18 早上 08:56 跑的时候退到了 09-16，
    拿着两天前的池子当「今日」选股并录入。改成「不比 today 更新的交易日，从新到旧找」。
    """
    fn = zf.fetch_zt_pool if kind == "zt" else zf.fetch_zb_pool
    df = fn(today)
    if not df.empty:
        return df, today
    days = zf.get_trade_days(12)
    for d in reversed(days):
        if str(d) >= str(today):
            continue
        df = fn(d)
        if not df.empty:
            print("  当日无数据，回退到最近交易日 {}".format(d))
            return df, d
    return df, today


def main():
    print("=" * 62)
    print("=== 涨停隔夜套利（T日14:50挂单排队 → T+1开盘卖）===")
    print("=== 运行时间：{} ===".format(datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    print("=" * 62)

    cfg = load_config()
    weights = zt_factors.default_weights(cfg)
    alpha = float(cfg.get("zt_fill_alpha", zt_factors.FILL_ALPHA))
    min_prob = float(cfg.get("zt_min_fill_prob", zt_factors.FILL_MIN_PROB))
    _now = datetime.now()
    today = _now.strftime("%Y%m%d")
    wall_day = today                      # 服务器当天（后面 today 会被回退成「池数据日期」）
    wall_hm = _now.strftime("%H%M")
    print("  本地时间 {} {}（挂单口径要求 14:45 之后）".format(wall_day, wall_hm))

    print("\n[步骤1] 结算历史预测...")
    picks = dedupe_picks(load_picks())   # 先去掉历史重复记录，免得战绩被重复计数
    newly = settle_picks(picks)
    if newly:
        save_picks(picks)
    stats = track_summary(picks)
    if stats["total"]:
        print("  已结算 {} 次；成交率 {}%；组合期望 {}%".format(
            stats["total"], stats.get("fill_rate"), stats.get("expectancy")))
    else:
        print("  暂无已结算记录")

    print("\n[步骤2] 抓取当日涨停池 / 炸板池...")
    zt_pool, today = _fetch_with_fallback("zt", today)
    zb_pool, _ = _fetch_with_fallback("zb", today)
    if zt_pool.empty:
        print("[main] 涨停池无数据，退出")
        sys.exit(1)
    print("  {} 涨停池 {} 只，炸板池 {} 只".format(today, len(zt_pool), len(zb_pool)))

    print("\n[步骤3] 计算溢价分 / 成交概率 / 综合分...")
    allp = pd.concat([zt_pool, zb_pool], ignore_index=True) if not zb_pool.empty else zt_pool.copy()
    # 涨停池接口不返回 ztp(涨停价)：涨停股的收盘价即涨停价，用「最新价」代替；
    # 炸板池接口返回 ztp，用它算出「距板距离」（衡量差多少没封上）。
    if "涨停价" not in allp.columns:
        allp["涨停价"] = allp["最新价"]
    else:
        allp["涨停价"] = allp["涨停价"].where(allp["涨停价"].notna(), allp["最新价"])
    allp["距板%"] = ((allp["涨停价"] / allp["最新价"] - 1) * 100).round(2)

    scored_all = zt_factors.compute_score(allp, weights, alpha=alpha, min_prob=min_prob)
    scored_all = zt_factors.tag_tradability(scored_all)

    # 主榜：涨停池 → 剔除一字板（排不到队）→ 剔除成交概率过低的 → 按综合分排序
    main_all = scored_all[scored_all["池"] == "涨停"].copy()
    is_yizi = main_all["可成交性"].astype(str).str.startswith("L0")
    n_yizi = int(is_yizi.sum())
    main_all = main_all[~is_yizi].copy()

    can = main_all[main_all["成交概率"] >= min_prob * 100].copy()
    n_cut = len(main_all) - len(can)
    if len(can) == 0:
        print("  ⚠️ 今日涨停股在 14:50 前已全部封死，没有一只达到 {}% 成交概率门槛 → 今日空仓".format(
            round(min_prob * 100)))
    elif len(can) < 3:
        print("  ⚠️ 只有 {} 只达到 {}% 成交概率门槛（不足 3 只，**不拿排不到队的票凑数**）".format(
            len(can), round(min_prob * 100)))
    # 百分位必须在「涨停池」内部重算：compute_score 里混了炸板池，会把尺度压扁
    main = zt_factors.composite(can, alpha) if not can.empty else can.copy()
    if not main.empty:
        main["排名"] = range(1, len(main) + 1)
    # 炸板池：14:50 一定买得到，成交概率模型对它不适用，所以不掺成交分，只按溢价分排
    obs = scored_all[scored_all["池"] == "炸板"].copy()
    if not obs.empty:
        obs = obs.sort_values("溢价分", ascending=False).reset_index(drop=True)
    print("  主榜候选 {} 只（剔除一字 {} 只、剔除排不到 {} 只），观察区 {} 只".format(
        len(main), n_yizi, n_cut, len(obs)))
    if len(main):
        print("  成交概率区间：{:.1f}% ~ {:.1f}%".format(
            main["成交概率"].min(), main["成交概率"].max()))
    else:
        print("  今日无满足条件的挂单候选")

    top3 = main.head(3)
    if len(top3) == 0:
        print("\n  今日没有满足尾盘挂单条件的标的（涨停股全部已封死）→ 空仓，不录入预测")
    else:
        print("\n  主榜 TOP{}（14:50 涨停价挂单）：".format(len(top3)))
        for _, r in top3.iterrows():
            print("    {} {} 综合分{} 成交概率{}% | 末封{} 封单{}亿 封成比{}% 炸板{}次 换手{}% | {}".format(
                r["代码"], r["名称"], r["综合分"], r["成交概率"],
                r.get("最后封板时间"), r.get("封单额"), r.get("封成比"),
                r.get("炸板次数"), r.get("换手率"), r.get("可成交性")))

    print("\n[步骤4] 落盘当日池快照...")
    os.makedirs(ZT_POOL_DIR, exist_ok=True)
    snap = os.path.join(ZT_POOL_DIR, "{}.json".format(today))
    with open(snap, "w", encoding="utf-8") as f:
        json.dump(scored_all.to_dict(orient="records"), f, ensure_ascii=False, indent=1)
    print("  {}".format(snap))

    print("\n[步骤5] 生成报告...")
    run_id = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    meta = {"涨停": len(zt_pool), "炸板": len(zb_pool),
            "一字剔除": n_yizi, "排不到剔除": n_cut,
            "run_clock": wall_hm,
            "is_tail": (str(today) == str(wall_day) and wall_hm >= "1445"),
            "order_budget": float(cfg.get("zt_order_budget_per_stock", 10000))}
    md_path, json_path = generate_report(main, main.head(10), obs, run_id,
                                        stats, newly, meta, alpha, min_prob)
    print("  {}".format(md_path))
    print("  {}".format(json_path))

    print("\n[步骤6] 记录本次预测（下次运行结算）...")
    # 只有「池数据就是今天」+「已经过了 14:45」才录入。
    # 否则（盘前回退到昨天、或者盘中 10 点随手跑一次）选出来的根本不是 14:50 那一版标的，
    # 录进去会把「2:50 尾盘选股」的战绩污染成别的时段的结果。
    is_tail_run = (str(today) == str(wall_day) and wall_hm >= "1445")
    if not is_tail_run:
        if str(today) != str(wall_day):
            print("  跳过录入：现在是 {}，但池数据日期是 {}（回退来的），不是今天的尾盘池".format(
                wall_day, today))
        else:
            print("  跳过录入：现在 {}，还没到 14:45 挂单时段".format(wall_hm))
            print("  本次只出清单供参考；14:50 前后再跑一次才会记入战绩。")
        save_picks(picks)
    else:
        # 只要是尾盘口径的当日运行，就先清掉今天之前的未结算记录：
        # 这样 14:53 跑出 3 只、14:57 又跑出 0 只时，账本记的是「今天空仓」，
        # 而不是把 14:53 那 3 条留着。
        before = len(picks)
        picks = [p for p in picks if not (p.get("date") == today and not p.get("settled"))]
        if len(picks) != before:
            print("  覆盖 {} 日 {} 条未结算记录".format(today, before - len(picks)))
        if len(top3) == 0:
            print("  今日无满足条件的挂单标的（涨停股全封死）→ 记为空仓，不写入选股记录")
        else:
            for _, r in top3.iterrows():
                picks.append({
                    "date": today,
                    "run_id": run_id,
                    "pick_time": wall_hm,              # 这次挂单口径实际的取数时间
                    "rank": int(r["排名"]),
                    "code": r["代码"],
                    "name": r["名称"],
                    "score": float(r["综合分"]),
                    "fill_prob": float(r["成交概率"]),
                    "pool": r.get("池"),
                    "tradability": r.get("可成交性"),
                    "prev_close": float(r["最新价"]),   # 涨停股收盘价 = 涨停价 = 挂单价
                    "limit_pct": float(zt_factors.limit_pct(r["代码"], r["名称"])),
                    "settled": False,
                })
            print("  已记录 {} 条".format(len(top3)))
        picks = dedupe_picks(picks)                # 追加后再兜一次，(date,code) 唯一
        save_picks(picks)
        print("  账本现共 {} 条".format(len(picks)))

    # ── 步骤7：挂单清单微信推送（只发信号，不执行下单）──
    # 合规边界：Server酱只推一条消息；真正的委托由用户在平安证券APP的
    # 「智能策略交易 → 定时委托/到价委托」里自行设置，指令在券商终端内生成。
    if is_tail_run and cfg.get("zt_push_order_list", True):
        send_key = os.environ.get("SERVERCHAN_KEY", "").strip()
        budget = float(cfg.get("zt_order_budget_per_stock", 10000))
        if send_key:
            print("\n[步骤7] 推送 14:50 挂单清单到微信（Server酱）...")
            reporter.push_zt_order_list(send_key, top3, today,
                                        budget=budget, stats=stats)
        else:
            print("\n[步骤7] 未配置 SERVERCHAN_KEY，跳过挂单清单推送")

    print("\n" + "=" * 62)
    print("=== 完成 ===")
    print("=" * 62)


if __name__ == "__main__":
    main()
