"""
涨停隔夜套利 — 回测与口径披露

产出 notes/zt_backtest.json，前端 /zt 页面直接渲染这份披露。

核心口径（重构原因）：T 日 14:50 时涨停股已封死在涨停价上、没有卖单，
  想买入只能在涨停价挂单排队，成交条件 = 14:50~15:00 之间该股破板。
  ⇒ 「能不能成交」是第一约束，「涨得多」是第二约束。

标定方式（无未来函数）：
  · 池子 = 东财涨停池 + 炸板池（历史约 15 个交易日）
  · 可买判据 = 真实 5 分钟分时里，14:45-15:00 三根 bar 的最低价 < 涨停价 - 0.005
  · 收益口径 = (T+1 开盘 / 14:50 真实价 - 1)，即按你真能拿到的价格算
  · 逐日 TOP3 的「组合期望」= 成交的按收益计、未成交的按 0 计（空仓）
    这才是实盘账户的真实回报，纯看「成交者收益」会高估。

用法：cd tail-screener && python scripts/run_zt_backtest.py
必须保持 Python 3.6 兼容。
"""

import json
import math
import os
import sys
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import numpy as np
import pandas as pd
import yaml

from src import zt_fetcher as zf
from src import zt_factors
from src import fetcher

NOTES_DIR = os.path.join(ROOT, "notes")
CACHE_DIR = os.path.join(NOTES_DIR, "zt_cache")
POOL_CACHE = os.path.join(CACHE_DIR, "bt_pools.json")
MIN_CACHE = os.path.join(CACHE_DIR, "bt_min5.json")

# 成交概率模型用的特征（与 zt_factors.FILL_FEATURES 保持一致）
FEATS = list(zt_factors.FILL_FEATURES)


def _std_series(s, mu, sd):
    v = pd.to_numeric(s, errors="coerce")
    v = v.where(v.notna(), mu)
    return (v - mu) / (sd if sd else 1.0)


def fit_fill_model(df: pd.DataFrame):
    """逻辑回归（梯度下降，无第三方依赖）拟合「14:50 挂单能否成交」"""
    mu, sd = [], []
    for c in FEATS:
        v = pd.to_numeric(df[c], errors="coerce")
        mu.append(float(v.mean()))
        sd.append(float(v.std() if v.std() else 1.0))
    X = np.column_stack([np.ones(len(df))] +
                        [_std_series(df[c], m, s).values for c, m, s in zip(FEATS, mu, sd)])
    y = df["成交"].values.astype(float)
    w = np.zeros(X.shape[1])
    for _ in range(4000):
        p = 1.0 / (1.0 + np.exp(-np.clip(X.dot(w), -30, 30)))
        w -= 0.5 * (X.T.dot(p - y) / len(y))
    prob = 1.0 / (1.0 + np.exp(-np.clip(X.dot(w), -30, 30)))

    o = np.argsort(prob)
    r = np.empty(len(prob))
    r[o] = np.arange(1, len(prob) + 1)
    n1 = y.sum()
    n0 = len(y) - n1
    auc = ((r[y == 1].sum() - n1 * (n1 + 1) / 2.0) / (n1 * n0)) if (n1 and n0) else float("nan")

    df = df.copy()
    df["成交概率"] = prob
    df["成交分"] = df.groupby("D")["成交概率"].rank(pct=True) * 100
    df["溢价分位"] = df.groupby("D")["溢价分"].rank(pct=True) * 100
    return df, {"coef": [round(x, 6) for x in w[1:]], "intercept": round(w[0], 6),
                "mean": [round(x, 4) for x in mu], "std": [round(x, 4) for x in sd],
                "auc": round(float(auc), 4), "features": FEATS,
                "base_rate": round(float(y.mean()), 4),
                "n": int(len(df)), "positives": int(n1)}


def build_samples(days_back: int = 30) -> pd.DataFrame:
    """抓池子 + 真实分时，拼出「可买性 + 真实收益」样本表"""
    os.makedirs(CACHE_DIR, exist_ok=True)
    days = zf.get_trade_days(days_back)
    pools = json.load(open(POOL_CACHE, encoding="utf-8")) if os.path.exists(POOL_CACHE) else {}
    for d in days:
        if d in pools:
            continue
        zt = zf.fetch_zt_pool(d)
        zb = zf.fetch_zb_pool(d)
        if zt.empty and zb.empty:
            continue
        pools[d] = {"涨停": zt.to_dict(orient="records"),
                    "炸板": zb.to_dict(orient="records")}
        time.sleep(0.15)
    with open(POOL_CACHE, "w", encoding="utf-8") as f:
        json.dump(pools, f, ensure_ascii=False, default=str)

    pd_days = sorted(pools.keys())
    pairs = [(d, days[days.index(d) + 1]) for d in pd_days
             if days.index(d) + 1 < len(days)]

    # 合并已有分时缓存（daily5min 有 fo/开盘，tail1450 有尾盘三根 bar）
    minc = {}
    for name in ("daily5min.json", "v15min.json"):
        p = os.path.join(CACHE_DIR, name)
        if not os.path.exists(p):
            continue
        for code, dd in json.load(open(p, encoding="utf-8")).items():
            for d, v in dd.items():
                minc.setdefault(code, {}).setdefault(d, {}).update(v)
    t4 = os.path.join(CACHE_DIR, "tail1450.json")
    if os.path.exists(t4):
        for code, dd in json.load(open(t4, encoding="utf-8")).items():
            for d, v in dd.items():
                rec = minc.setdefault(code, {}).setdefault(d, {})
                for k in ("t1450_low", "t1450_close", "t1450_high"):
                    if v.get(k) is not None:
                        rec[k] = v[k]

    need = set()
    for D, ND in pairs:
        for pool in ("涨停", "炸板"):
            for r in pools[D][pool]:
                need.add(str(r.get("代码")).zfill(6))
    todo = [c for c in sorted(need)
            if not minc.get(c) or any("t1450_close" not in v or "fo" not in v
                                      for v in minc.get(c, {}).values())]
    print("  涉及 {} 只票，需补抓分时 {} 只".format(len(need), len(todo)))
    for i, code in enumerate(todo):
        try:
            bars = fetcher.get_intraday_5min(code, datalen=800)
        except Exception as e:
            print("    {} 失败 {}".format(code, e))
            bars = None
        rec = {}
        if bars is not None and not bars.empty:
            b = bars.copy()
            b["d"] = b["时间"].dt.strftime("%Y%m%d")
            b["hm"] = b["时间"].dt.strftime("%H:%M")
            for day, g in b.groupby("d"):
                g = g.sort_values("时间")
                intr = g[g["hm"] >= "09:30"]
                if intr.empty:
                    continue
                tl = g[g["hm"] >= "14:45"]
                rec[day] = {
                    "fo": float(intr.iloc[0]["开盘"]),
                    "dh": float(intr["最高"].max()), "dl": float(intr["最低"].min()),
                    "dc": float(intr.iloc[-1]["收盘"]),
                    "t1450_low": float(tl["最低"].min()) if not tl.empty else None,
                    "t1450_close": float(tl.iloc[0]["收盘"]) if not tl.empty else None,
                }
        minc[code] = rec
        time.sleep(0.05)
        if (i + 1) % 50 == 0:
            print("    ...{}/{}".format(i + 1, len(todo)))
    with open(MIN_CACHE, "w", encoding="utf-8") as f:
        json.dump(minc, f, ensure_ascii=False)

    rows = []
    for D, ND in pairs:
        for pool in ("涨停", "炸板"):
            for r in pools[D][pool]:
                code = str(r.get("代码")).zfill(6)
                m = minc.get(code, {}).get(D)
                n = minc.get(code, {}).get(ND)
                if not m or not n:
                    continue
                p1450 = m.get("t1450_close")
                if p1450 is None or p1450 <= 0:
                    continue
                try:
                    ztp = float(r.get("涨停价"))
                except (TypeError, ValueError):
                    ztp = 0.0
                if ztp <= 0:      # 涨停池接口不给 ztp：涨停股收盘价即涨停价
                    try:
                        ztp = float(r.get("最新价"))
                    except (TypeError, ValueError):
                        continue
                if ztp <= 0:
                    continue
                rows.append({
                    "D": D, "次日": ND, "代码": code, "名称": r.get("名称"), "池": pool,
                    "涨停价": ztp, "价1450": float(p1450),
                    "尾盘最低": float(m.get("t1450_low") or 0),
                    "T1开盘": float(n["fo"]),
                    "封单额": r.get("封单额"), "封成比": r.get("封成比"),
                    "连板数": r.get("连板数"), "炸板次数": r.get("炸板次数"),
                    "换手率": r.get("换手率"), "流通市值": r.get("流通市值"),
                    "成交额": r.get("成交额"), "首封分钟": r.get("首封分钟"),
                    "末封分钟": r.get("末封分钟"), "板块": r.get("板块"),
                })
    df = pd.DataFrame(rows)
    for c in ["封单额", "封成比", "连板数", "炸板次数", "换手率", "流通市值",
              "成交额", "首封分钟", "末封分钟"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    # 距板% 理论上不会超过涨停幅度；超出说明该股当日数据异常（停牌/复牌/单位错），剔除
    df["距板%"] = (df["涨停价"] / df["价1450"] - 1) * 100
    df = df[(df["距板%"] >= -1.5) & (df["距板%"] <= 20.5)].copy()
    df["可买"] = df["尾盘最低"] < df["涨停价"] - 0.005
    df["成交"] = df["可买"].astype(int)
    df["r1450"] = (df["T1开盘"] / df["价1450"] - 1) * 100
    df["r打板"] = (df["T1开盘"] / df["涨停价"] - 1) * 100
    return df


def _stat(s):
    if s is None or len(s) == 0:
        return None
    s = pd.Series(s).astype(float)
    return {"n": int(len(s)), "mean": round(s.mean(), 3), "median": round(s.median(), 3),
            "win": round(float((s > 0).mean()), 4)}


def topn_eval(df, sort_col, topn=3, thresh=None):
    """逐日取 TOPn，返回成交率 / 成交者收益 / 组合期望（未成交计空仓）"""
    bags, rets, fills, n = [], [], 0, 0
    for D, g in df.groupby("D"):
        sub = g.sort_values(sort_col, ascending=False)
        if thresh is not None:
            sub = sub[sub["成交概率"] >= thresh]
        sub = sub.head(topn)
        if sub.empty:
            continue
        n += len(sub)
        fills += int(sub["成交"].sum())
        for _, r in sub.iterrows():
            bags.append(float(r["r1450"]) if r["成交"] else 0.0)
            if r["成交"]:
                rets.append(float(r["r1450"]))
    if not bags:
        return None
    return {"n": n, "per_day": round(n / float(df["D"].nunique()), 2),
            "fill": round(fills / float(n), 4),
            "ret_filled": round(float(np.mean(rets)), 3) if rets else None,
            "expectancy": round(float(np.mean(bags)), 3),
            "day_win": round(float(np.mean([1.0 if x > 0 else 0.0 for x in bags])), 4)}


def main():
    print("=" * 62)
    print("=== 涨停隔夜套利 回测（14:50 挂单排队口径）===")
    print("=== 运行时间：{} ===".format(datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    print("=" * 62)

    cfg = yaml.safe_load(open(os.path.join(ROOT, "config.yaml"), encoding="utf-8"))
    weights = zt_factors.default_weights(cfg)
    alpha_fix = float(cfg.get("zt_fill_alpha", zt_factors.FILL_ALPHA))

    print("\n[1/6] 构建样本（涨停池 + 炸板池 + 真实 5 分钟分时）...")
    df = build_samples()
    zt = df[df["池"] == "涨停"].copy()
    zb = df[df["池"] == "炸板"].copy()
    days = sorted(df["D"].unique())
    print("  涨停池 {} 条 / 炸板池 {} 条 / {} 个交易日".format(len(zt), len(zb), len(days)))

    print("\n[2/6] 拟合成交概率模型...")
    sc = zt_factors.compute_score(zt.copy(), weights, alpha=alpha_fix)
    mp = {(str(a), str(b)): (p, z) for a, b, p, z in
          zip(sc["代码"], sc["D"], sc["溢价分"], sc["成交概率"])}
    zt["溢价分"] = [mp.get((str(a), str(b)), (50.0, 0.0))[0] for a, b in zip(zt["代码"], zt["D"])]
    zt, fill_model = fit_fill_model(zt)
    print("  AUC = {}  基准成交率 = {:.2%}  n = {}  正例 = {}".format(
        fill_model["auc"], fill_model["base_rate"], fill_model["n"], fill_model["positives"]))

    print("\n[3/6] 校准检查（模型分档 vs 实际成交率）...")
    q = pd.qcut(zt["成交概率"], 5, labels=False, duplicates="drop")
    calib = []
    for k, g in zt.groupby(q):
        calib.append({"档": "Q{}".format(int(k) + 1), "n": int(len(g)),
                      "预测成交率": round(float(g["成交概率"].mean()), 4),
                      "实际成交率": round(float(g["成交"].mean()), 4)})
        print("  {}  n={:<4} 预测 {:.1%}  实际 {:.1%}".format(
            calib[-1]["档"], calib[-1]["n"], calib[-1]["预测成交率"], calib[-1]["实际成交率"]))

    print("\n[4/6] 各口径表现对照...")
    entry_modes = []
    # (a) 打板口径：封板瞬间按涨停价成交（尾盘封死时买不到，纸面收益）
    sealed = zt[~zt["可买"]]
    entry_modes.append({
        "name": "打板买入（封板瞬间按涨停价成交）",
        "note": "纸面收益。14:50 已经封死、盘口无卖单，尾盘实际排不到",
        "stat": _stat(sealed["r打板"])})
    # (b) 本页口径：14:50 挂单排队，成交才持有
    entry_modes.append({
        "name": "14:50 挂单排队（本页口径）",
        "note": "成交才持有；未成交＝空仓。这是实盘账户真实拿得到的",
        "stat": _stat(zt[zt["可买"]]["r1450"])})
    # (c) 炸板池：14:50 市价买得到
    if not zb.empty:
        entry_modes.append({
            "name": "炸板池 14:50 市价买入",
            "note": "一定买得到，但当天没封住＝弱势，负期望",
            "stat": _stat(zb["r1450"])})
    for m in entry_modes:
        print("  {:<34} {}".format(m["name"], m["stat"]))

    print("\n[5/6] 综合分配比网格（逐日 TOP3，未成交计空仓）...")
    grid = []
    best = None
    for i in range(21):
        a = i / 20.0
        zt["_s"] = a * zt["成交分"] + (1 - a) * zt["溢价分位"]
        r = topn_eval(zt, "_s", topn=3)
        if r is None:
            continue
        grid.append(dict({"a": a}, **r))
        if best is None or r["expectancy"] > best[1]["expectancy"]:
            best = (a, r)
    print("  最优 a = {:.2f}  成交率 {:.1%}  成交者 {:+.3f}%  组合期望 {:+.3f}%".format(
        best[0], best[1]["fill"], best[1]["ret_filled"] or 0, best[1]["expectancy"]))

    # 旧口径对照：纯溢价分排序
    zt["_p"] = zt["溢价分"]
    old = topn_eval(zt, "_p", topn=3)
    print("  对照·纯溢价分排序  成交率 {:.1%}  组合期望 {:+.3f}%".format(
        old["fill"], old["expectancy"]))

    print("\n[6/6] 成交率决定因素（涨停池内）...")
    fill_rules = []
    for col, bins in [("末封分钟", [0, 600, 780, 840, 870, 1000]),
                      ("封单额", [0, 0.3, 1.0, 3.0, 1e9]),
                      ("封成比", [0, 0.5, 1.0, 2.0, 1e9]),
                      ("炸板次数", [-1, 0, 1, 2, 99]),
                      ("换手率", [0, 3, 8, 15, 1e9])]:
        s = pd.cut(zt[col], bins)
        for k, g in zt.groupby(s):
            if len(g) < 8:
                continue
            sub = g[g["可买"]]
            fill_rules.append({
                "维度": col, "档": str(k), "n": int(len(g)),
                "成交率": round(float(g["成交"].mean()), 4),
                "成交后收益": (round(float(sub["r1450"].mean()), 3) if len(sub) else None)})

    # 可成交性分层（用末封时间代理，供前端展示「封得越早越买不到」）
    layers = []

    def _layer(m):
        mm = float(m)
        if mm <= zt_factors.MIN_OPEN:
            return "L1 开盘即封"
        if mm <= zt_factors.MIN_1000:
            return "L2 早盘封"
        if mm <= zt_factors.MIN_1130:
            return "L3 上午封"
        if mm <= zt_factors.MIN_1330:
            return "L4 午后封"
        if mm <= zt_factors.MIN_1430:
            return "L5 下午封"
        return "L6 尾盘封"
    zt["_layer"] = zt["末封分钟"].apply(_layer)
    for k, g in zt.groupby("_layer"):
        layers.append({"层": k, "n": int(len(g)),
                       "成交率": round(float(g["成交"].mean()), 4),
                       "T+1开盘卖_打板口径": round(float(g["r打板"].mean()), 3),
                       "胜率": round(float((g["r打板"] > 0).mean()), 4)})
        print("  {:<10} n={:<4} 成交率 {:>6.1%}  打板口径 {:+.3f}%".format(
            k, layers[-1]["n"], layers[-1]["成交率"], layers[-1]["T+1开盘卖_打板口径"]))

    caveats = [
        "样本仅 {} 个交易日，且处于情绪强势期（每日涨停 32~92 只），不能代表弱势/退潮期。".format(len(days)),
        "成交概率模型与因子权重都是在**同一批数据**上拟合的，存在 in-sample 高估；"
        "每日运行会把当日涨停池落盘到 notes/zt_pool/，样本自然累积，需持续复验。",
        "收益未扣佣金、印花税（卖出 0.05%，2023-08 起）与冲击成本；"
        "涨停价挂单若成交，通常成交在涨停价，滑点小但排队失败率高。",
        "「可买」是用 14:45-15:00 分时最低价判定的：只说明那段区间有低于涨停价的成交，"
        "不代表你的买单一定能排到（队列位置、单量、瞬时速度都会影响），实际成交率会低于回测值。",
        "T+1 开盘卖出假设你能在开盘价成交；若开盘一字涨停则卖不掉，只能继续持有。",
        "每日只有约 {:.1f} 只票给出成交机会，多数日子挂单会失败＝空仓，这不等于策略失效。".format(
            len(zt[zt["可买"]]) / float(len(days))),
    ]

    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "target": "T日14:50挂单排队 → T+1开盘卖出",
        "sample_size": int(len(df)),
        "days": days,
        "alpha": best[0],
        "alpha_config": alpha_fix,
        "min_prob": float(cfg.get("zt_min_fill_prob", zt_factors.FILL_MIN_PROB)),
        "fill_model": fill_model,
        "calibration": calib,
        "entry_modes": entry_modes,
        "alpha_grid": grid,
        "old_rule": dict(old, note="纯溢价分排序 = 用户报的「选出来买不进」"),
        "fill_rules": fill_rules,
        "tradability_layers": layers,
        "pool_counts": {"涨停": int(len(zt)), "炸板": int(len(zb))},
        "caveats": caveats,
    }
    os.makedirs(NOTES_DIR, exist_ok=True)
    out = os.path.join(NOTES_DIR, "zt_backtest.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    df.to_csv(os.path.join(NOTES_DIR, "zt_samples.csv"), index=False)
    print("\n已写 {}（样本 {} 条）".format(out, len(df)))
    print("=" * 62)


if __name__ == "__main__":
    main()
