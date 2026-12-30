"""涨停研究。保留原榜，另行计算 V2 观察结果，成交机会为信号后的分时估计。"""
import os
import sys
import json
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import yaml
import pandas as pd

from src import zt_fetcher as zf
from src import zt_factors, zt_v2
from src.report_history import following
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
        except (ValueError, OSError) as exc:
            raise RuntimeError("账本读取失败，停止写入以保留原记录") from exc
    return []


def save_picks(picks: list):
    zt_v2.atomic_save(PICKS_FILE, picks)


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


def settle_picks(picks):
    """Only complete minutes strictly after the published signal qualify."""
    newly = []
    for rec in picks:
        if rec.get("settled"):
            continue
        run = rec.get("run_id", "")
        if not zt_v2.eligible(run, str(rec.get("date"))):
            continue
        day = following(run[:10])
        now = datetime.now()
        if not day or now.strftime("%Y-%m-%d_%H%M") < day + "_0935":
            continue
        if (now - datetime.strptime(day, "%Y-%m-%d")).days > 35:
            continue  # Expired five-minute data remains unknown. Use offline replay to backfill.
        bars = fetcher.get_intraday_5min(rec["code"], datalen=800)
        buy = float(rec["prev_close"])
        info = zt_v2.simulate(run, buy, bars)
        if not info:
            continue
        lp = zt_factors.limit_price(buy, float(rec["limit_pct"]))
        rec.update(info)
        rec["win_open_limit"] = int(zt_factors.round2(info["sell_open"]) >= lp - 1e-6)
        rec["win_seal"] = int(zt_factors.round2(info["next_first_close"]) >= lp - 1e-6)
        rec["settled"] = True
        newly.append(rec)
    return newly


def track_summary(picks: list) -> dict:
    """原榜旧口径单独保留，不与新版估算相混。"""
    st = [p for p in picks if p.get("settled") and p.get("version") != zt_v2.VERSION]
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
    parts.append("> 原榜仅供对照，V2 为独立模拟观察。涨停价破板不能证明排队成交。")
    parts.append("> 仅使用信号产生后开始的完整五分钟线，次一交易日开盘估算退出。")
    if meta["is_tail"]:
        parts.append("## V2 风险筛选")
        for r in zt_v2.classify(_json_rows(top3), run_id):
            parts.append("- {} {}　{}".format(r["代码"], r["名称"], "、".join(r["v2_reasons"]) or "保留观察"))
    else:
        parts.append("> 预览或重复运行，不计入正式模拟。")
    parts.append("## 原榜 TOP3")
    cols3 = ["排名", "代码", "名称", "最新价", "成交概率", "综合分", "溢价分",
             "封单额", "封成比", "最后封板时间", "炸板次数", "换手率", "连板数", "板块"]
    heads3 = ["排名", "代码", "名称", "现价", "排队参考分", "综合分", "溢价分",
              "封单亿", "封成比%", "末封时间", "炸板", "换手%", "连板", "板块"]
    parts.append(_md_table(top3, cols3, heads3) + "\n")
    if len(top3) == 0:
        parts.append("> 本批无候选。")
    parts.append("## 备选 TOP10（同一主榜池，按综合分顺延）\n")
    cols10 = ["排名", "代码", "名称", "最新价", "成交概率", "综合分", "溢价分",
              "封单额", "封成比", "首次封板时间", "最后封板时间", "炸板次数",
              "换手率", "流通市值", "连板数", "板块"]
    heads10 = ["排名", "代码", "名称", "现价", "排队参考分", "综合分", "溢价分",
               "封单亿", "封成比%", "首封", "末封", "炸板",
               "换手%", "流通市值亿", "连板", "板块"]
    parts.append(_md_table(alt, cols10, heads10) + "\n")

    if not obs.empty:
        parts.append("## 炸板观察区")
        oc = ["代码", "名称", "涨跌幅", "距板%", "炸板次数", "换手率",
              "流通市值", "板块", "溢价分"]
        oh = ["代码", "名称", "涨跌幅%", "距板%", "炸板", "换手%",
              "流通市值亿", "板块", "溢价分"]
        parts.append(_md_table(obs.head(5), oc, oh) + "\n")

    parts.append("> 原成交概率字段为旧模型的相对参考分，未按当前窗口重新校准。")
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
        "target": "尾盘信号后完整分时模拟 → 次一交易日开盘",
        "version": zt_v2.VERSION,
        "v2_candidates": zt_v2.classify(_json_rows(top3), run_id) if meta["is_tail"] else [],
        "pool_day": meta["pool_day"],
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
    zt_v2.atomic_save(json_path, payload)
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
    print("  本地时间 {} {}（正式批次 14:50 至 14:55 前）".format(wall_day, wall_hm))

    print("\n[步骤1] 结算历史预测...")
    picks = dedupe_picks(load_picks())   # 先去掉历史重复记录，免得战绩被重复计数
    newly = settle_picks(picks)
    if newly:
        save_picks(picks)
    stats = track_summary(picks)
    if stats["total"]:
        print("  已结算 {} 次；旧模拟触发率 {}%；旧均值 {}%".format(
            stats["total"], stats.get("fill_rate"), stats.get("expectancy")))
    else:
        print("  暂无已结算记录")

    print("\n[步骤2] 抓取当日涨停池 / 炸板池...")
    zt_pool, today = _fetch_with_fallback("zt", today)
    zb_pool = zf.fetch_zb_pool(today)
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
    run_id = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    snap = os.path.join(ZT_POOL_DIR, "{}.json".format(today))
    # First eligible snapshot only, including a day with no signals. Never overwrite during reruns.
    is_tail_run = (zt_v2.eligible(run_id, today) and today == wall_day
                   and "1450" <= wall_hm < "1455"
                   and not os.path.exists(snap)
                   and not any(str(p.get("date")) == today for p in picks))
    if is_tail_run:
        try:
            with open(snap, "x", encoding="utf-8") as f:
                f.write(scored_all.to_json(orient="records", force_ascii=False))
        except FileExistsError:
            is_tail_run = False
    print("[V2] {}".format("保存首次有效快照" if is_tail_run else "仅预览，不入账、不推送"))
    if not is_tail_run and os.path.exists(os.path.join(NOTES_DIR, "zt_{}.json".format(run_id))):
        print("同一秒已有快照，保留原报告")
        return
    meta = {"涨停": len(zt_pool), "炸板": len(zb_pool),
            "一字剔除": n_yizi, "排不到剔除": n_cut,
            "run_clock": wall_hm,
            "is_tail": is_tail_run, "pool_day": today,
            "order_budget": float(cfg.get("zt_order_budget_per_stock", 10000))}
    md_path, json_path = generate_report(main, main.head(10), obs, run_id,
                                        stats, newly, meta, alpha, min_prob)
    print("  {}".format(md_path))
    print("  {}".format(json_path))

    print("\n[步骤6] 记录本次预测（下次运行结算）...")
    if is_tail_run:
        if len(top3) == 0:
            print("  原榜无符合条件的候选→ 记为空仓，不写入选股记录")
        else:
            for _, r in top3.iterrows():
                picks.append({
                    "date": today,
                    "run_id": run_id,
                    "version": zt_v2.VERSION,
                    "v2_selected": not zt_v2.gate(r, run_id),
                    "v2_reasons": zt_v2.gate(r, run_id),
                    "pick_time": run_id[11:15],              # 这次挂单口径实际的取数时间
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
                                        budget=budget, stats=None)
        else:
            print("\n[步骤7] 未配置 SERVERCHAN_KEY，跳过挂单清单推送")

    print("\n" + "=" * 62)
    print("=== 完成 ===")
    print("=" * 62)


if __name__ == "__main__":
    main()
