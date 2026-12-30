"""
涨停预测 — 打分体系验证

做两件事：
  1. 用回测产出的样本明细（notes/zt_samples.csv），按「每日独立归一化」的方式
     复算概率分，检验 TOP1/TOP3/TOP5/TOP10 的实际命中率是否显著高于当日基准。
  2. 横向比较几套权重方案，挑出实际表现最好的一套。

⚠️ 诚实说明：因子方向与权重是从这批样本里归因出来的，因此这里是**样本内**结果，
   存在过拟合风险（13 天、1084 个样本）。真实战绩要看 /zt 页面的滚动命中复盘
   （notes/zt_picks.json），它只统计上线后的真实预测，样本会随天数累积。

用法：cd tail-screener && python scripts/run_zt_validate.py
必须保持 Python 3.6 兼容。
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pandas as pd

from src import zt_factors

SAMPLES = os.path.join(ROOT, "notes", "zt_samples.csv")

VARIANTS = {
    "A_回测归因权重(当前)": {
        "f_非炸板": 0.20, "f_封成比": 0.18, "f_连板": 0.16,
        "f_末封早": 0.12, "f_首封早": 0.10, "f_小市值": 0.08,
        "f_低换手": 0.08, "f_炸板少": 0.05, "f_涨停活跃": 0.03,
        "f_板块热度": 0.00,
    },
    "B_连板主导": {
        "f_非炸板": 0.20, "f_连板": 0.40, "f_封成比": 0.20,
        "f_首封早": 0.10, "f_末封早": 0.10,
    },
    "C_封成比主导": {
        "f_非炸板": 0.20, "f_封成比": 0.45, "f_连板": 0.15,
        "f_末封早": 0.10, "f_首封早": 0.10,
    },
    "D_只留最强三项": {
        "f_非炸板": 0.34, "f_封成比": 0.33, "f_连板": 0.33,
    },
    "E_等权": {
        "f_非炸板": 0.11, "f_封成比": 0.11, "f_连板": 0.11,
        "f_末封早": 0.11, "f_首封早": 0.11, "f_小市值": 0.11,
        "f_低换手": 0.11, "f_炸板少": 0.11, "f_涨停活跃": 0.11,
    },
    "F_不打分只按连板": {
        "f_连板": 1.0,
    },
    "G_三项+末封早": {
        "f_非炸板": 0.30, "f_封成比": 0.28, "f_连板": 0.25, "f_末封早": 0.17,
    },
    "H_四项+小市值+低换手": {
        "f_非炸板": 0.24, "f_封成比": 0.22, "f_连板": 0.20, "f_末封早": 0.14,
        "f_小市值": 0.10, "f_低换手": 0.10,
    },
}


def score_group(g: pd.DataFrame, weights: dict) -> pd.DataFrame:
    """对一天内的候选池算分（归一化在池内进行，与线上一致）"""
    d = zt_factors.build_features(g)
    total = sum(float(weights.get(c, 0.0)) for c, _n, _dr in zt_factors.FEATURES)
    if total <= 0:
        d["概率分"] = 50.0
        return d
    s = pd.Series(0.0, index=d.index)
    for col, _n, _dr in zt_factors.FEATURES:
        w = float(weights.get(col, 0.0))
        if w == 0 or col not in d.columns:
            continue
        s = s + d[col].fillna(0.5) * w
    d["概率分"] = (s / total * 100).round(3)
    return d


def evaluate(df: pd.DataFrame, weights: dict, label="命中_封板"):
    rows = []
    for D, g in df.groupby("D"):
        g = g.dropna(subset=[label])
        if len(g) < 3:
            continue
        sc = score_group(g, weights).sort_values("概率分", ascending=False)
        base = sc[label].mean()
        rec = {"D": D, "池量": len(sc), "基准": base,
               "基准均收益": float(pd.to_numeric(sc["开盘到935收益"], errors="coerce").mean()),
               "基准均收益_收盘": float(pd.to_numeric(sc["开盘到收盘收益"], errors="coerce").mean()),
               "基准均收益_T2": float(pd.to_numeric(sc["持有到T2收盘收益"], errors="coerce").mean())}
        for n in [1, 3, 5, 10]:
            top = sc.head(n)
            rec["TOP{}命中率".format(n)] = top[label].mean()
            rec["TOP{}命中数".format(n)] = int(top[label].sum())
            rec["TOP{}均收益".format(n)] = float(
                pd.to_numeric(top["开盘到935收益"], errors="coerce").mean())
            rec["TOP{}均收益_收盘".format(n)] = float(
                pd.to_numeric(top["开盘到收盘收益"], errors="coerce").mean())
            rec["TOP{}均收益_T2".format(n)] = float(
                pd.to_numeric(top["持有到T2收盘收益"], errors="coerce").mean())
        rows.append(rec)
    return pd.DataFrame(rows)


def summarize(ev: pd.DataFrame):
    n_days = len(ev)
    out = {"天数": n_days, "基准": round(float(ev["基准"].mean()) * 100, 1)}
    for n in [1, 3, 5, 10]:
        hits = int(ev["TOP{}命中数".format(n)].sum())
        picks = n * n_days
        out["TOP{}".format(n)] = "{:.1f}% ({}/{})".format(
            hits / picks * 100 if picks else 0, hits, picks)
    # 真实可操作指标：以次日开盘价买入，三种持有方式的平均收益
    for key, col in [("9:35", "TOP3均收益"),
                     ("收盘", "TOP3均收益_收盘"),
                     ("T2", "TOP3均收益_T2")]:
        out[key] = round(float(ev[col].mean()), 3) if col in ev.columns else None
    return out


def add_return(df: pd.DataFrame) -> pd.DataFrame:
    """
    真实收益口径：次日 9:30 开盘买入 → 9:35 收盘卖出。
    比「封板命中率」更贴近实际操作：一字板开盘买不进，其收益在这里会明显不同。
    """
    d = df.copy()
    o = pd.to_numeric(d.get("次日开盘"), errors="coerce")
    c = pd.to_numeric(d.get("次日首bar收"), errors="coerce")
    d["开盘到935收益"] = (c - o) / o * 100
    # 开盘到收盘 / 持有到第三日 这两列在回测里已经算好，这里只做数值化
    for col in ["开盘到收盘收益", "持有到T2收盘收益"]:
        if col in d.columns:
            d[col] = pd.to_numeric(d[col], errors="coerce")
    return d


def main():
    if not os.path.exists(SAMPLES):
        print("[validate] 找不到 {}，请先运行 scripts/run_zt_backtest.py".format(SAMPLES))
        sys.exit(1)

    df = pd.read_csv(SAMPLES)
    df = add_return(df)
    print("=" * 78)
    print("样本明细：{} 行，{} 天（{} → {}）".format(
        len(df), df["D"].nunique(), df["D"].min(), df["D"].max()))
    lab = df.dropna(subset=["命中_封板"])
    print("有标签样本 {} 条，整体基准命中率 {:.1%}".format(
        len(lab), lab["命中_封板"].mean()))
    print("对照口径：触及 {:.1%} | 开盘一字 {:.1%}".format(
        lab["命中_触及"].mean(), lab["命中_一字"].mean()))
    r = pd.to_numeric(lab["开盘到935收益"], errors="coerce").dropna()
    print("池内平均「开盘→9:35」收益：{:+.3f}%  （正收益占比 {:.1%}）".format(
        r.mean(), (r > 0).mean()))
    print("=" * 78)

    # 剔掉样本量太小的天数（<10只），避免单日噪声主导结论
    day_size = lab.groupby("D").size()
    keep = day_size[day_size >= 10].index.tolist()
    lab = lab[lab["D"].isin(keep)]
    print("剔除候选<10只的天后：{} 天 / {} 样本".format(len(keep), len(lab)))
    print("=" * 78)

    print("\n【各权重方案对比】")
    print("命中率口径 = 次日9:35封板 ；均收益 = 次日开盘买入持到9:35\n")
    print("{:<22} {:>7} {:>16} {:>16} {:>9} {:>9} {:>9}".format(
        "方案", "基准", "TOP3命中率", "TOP5", "TOP3收益", "持到收盘", "持到T2"))
    summary_rows = []
    for name, w in VARIANTS.items():
        ev = evaluate(lab, w)
        s = summarize(ev)
        s["方案"] = name
        summary_rows.append(s)
        print("{:<22} {:>6}% {:>16} {:>16} {:>+8.2f}% {:>+8.2f}% {:>+8.2f}%".format(
            name, s["基准"], s["TOP3"], s["TOP5"],
            s["9:35"] or 0, s["收盘"] or 0, s["T2"] or 0))

    print("\n池内基准均收益：9:35 {:+.3f}% | 收盘 {:+.3f}% | T2 {:+.3f}%".format(
        lab["开盘到935收益"].mean(),
        lab["开盘到收盘收益"].mean(),
        lab["持有到T2收盘收益"].mean()))
    print("=" * 78)
    best = max(summary_rows, key=lambda x: x["T2"] or -99)
    print("按「持到第三日收盘」最优方案：{}  →  {:+.3f}%".format(
        best["方案"], best["T2"] or 0))
    best3 = max(summary_rows, key=lambda x: float(x["TOP3"].split("%")[0]))
    print("按 TOP3 命中率最优方案：{}  →  {}".format(best3["方案"], best3["TOP3"]))

    print("\n【逐日明细（当前方案）】")
    ev = evaluate(lab, VARIANTS["A_回测归因权重(当前)"])
    ev2 = ev[["D", "池量", "基准", "TOP3命中率", "TOP3命中数",
              "TOP3均收益", "基准均收益",
              "TOP3均收益_收盘", "基准均收益_收盘"]].copy()
    ev2["基准"] = (ev2["基准"] * 100).round(1).astype(str) + "%"
    ev2["TOP3命中率"] = (ev2["TOP3命中率"] * 100).round(1).astype(str) + "%"
    ev2["TOP3均收益"] = ev2["TOP3均收益"].round(2)
    ev2["基准均收益"] = ev2["基准均收益"].round(2)
    print(ev2.to_string(index=False))

    good = ev[ev["TOP3命中率"] > ev["基准"]].shape[0]
    print("\nTOP3 命中率跑赢当日基准的天数：{}/{}".format(good, len(ev)))
    win_ret = (ev["TOP3均收益"] > ev["基准均收益"]).sum()
    print("TOP3 均收益跑赢池内基准的天数：{}/{}".format(win_ret, len(ev)))


if __name__ == "__main__":
    main()
