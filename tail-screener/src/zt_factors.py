"""
涨停预测 — 特征工程与打分

策略口径（2026-09-17 与用户确认）：
  T 日尾盘买入涨停股 → T+1 早盘卖出（开盘卖）的「隔夜套利」
  —— 不是「次日开盘买入」，而是「当日买、次日开盘卖」

为什么打分因子和第一版不一样：
  第一版的目标是「次日 9:30-9:35 封板率」，选出的是封板概率最高的票；
  但那是「买入在次日开盘」，实盘是负期望（高开吞噬溢价）。
  改成隔夜套利口径后，目标变成「T+1 开盘相对 T 日收盘的溢价」，
  因子归因结果随之改变，且第一版的几个强因子与「可买性」冲突，必须剔除：
    末封早 / 首封早 —— 封得越早越买不到（全天封死），纸面收益虚高
    非炸板         —— 候选池已限定为涨停池，该因子恒定，无区分度
    炸板少         —— 与竞价一字高度相关，同样买不到

必须保持 Python 3.6 兼容。
"""

import math

import pandas as pd
import numpy as np

# ── 涨停幅度与涨停价（回测/选股共用，避免两处实现漂移）──────

def limit_pct(code, name: str = "") -> float:
    """按板块返回涨停幅度：ST 5%，创业板/科创板 20%，北交所 30%，其余 10%"""
    code = str(code).zfill(6)
    nm = (name or "").upper()
    if "ST" in nm:
        return 0.05
    if code.startswith("688") or code.startswith(("300", "301")):
        return 0.20
    if code.startswith(("4", "8", "920")):
        return 0.30
    return 0.10


def round2(x: float) -> float:
    """A股价格取整：四舍五入到分（不能用 Python 默认的银行家舍入）"""
    return math.floor(float(x) * 100 + 0.5) / 100.0


def limit_price(prev_close: float, pct: float) -> float:
    """次日涨停价 = 昨收 × (1+幅度)，四舍五入到分"""
    return round2(float(prev_close) * (1 + pct))


# ── 时间刻度 ───────────────────────────────────────────────
# 东财的「首次/最后封板时间」编码是 hhmmss（如 92500=09:25:00），
# zt_fetcher 已换算成「距零点的分钟数」，这里统一用分钟数比较。
# ⚠️ 历史教训：早期版本把 780 当成 14:30（实际是 13:00），
#    导致「尾盘可买」被高估。所有时间判断一律引用下面的常量，不要再写字面量。
MIN_AUC   = 565   # 09:25 集合竞价
MIN_OPEN  = 570   # 09:30
MIN_1000  = 600   # 10:00
MIN_1130  = 690   # 11:30（午休开始）
MIN_1300  = 780   # 13:00（午休结束）
MIN_1330  = 810   # 13:30
MIN_1400  = 840   # 14:00
MIN_1430  = 870   # 14:30（尾盘起点）
MIN_1450  = 890   # 14:50
MIN_1500  = 900   # 15:00 收盘


def minute_to_hm(m) -> str:
    """分钟数 -> 'HH:MM'，用于报告展示"""
    if m is None or (isinstance(m, float) and pd.isna(m)):
        return "-"
    m = int(round(float(m)))
    return "{:02d}:{:02d}".format(m // 60, m % 60)


# ── 可成交性分层 ───────────────────────────────────────────
# 「T 日买入」能否成交，取决于买入时点该股是否已经封死在涨停价上。
# 末封时间是最后一次封上板的时刻，之后到收盘都没再打开，
# 所以：末封 >= X  ==>  在 X 之前仍可买入。
TRADABILITY_LEVELS = [
    # (层级, 中文标签, 尾盘(14:50)可买, 说明)
    ("L0", "一字板",   False, "竞价即封死且全天未打开，排不到队"),
    ("L1", "开盘即封", False, "9:30 前已封死"),
    ("L2", "早盘封",   False, "9:30-10:00 封死，只有早盘可买"),
    ("L3", "上午封",   False, "10:00-11:30 封死，只有上午可买"),
    ("L4", "午后封",   False, "13:00-13:30 封死，只有午后头半小时可买"),
    ("L5", "下午封",   True,  "13:30-14:30 封死，14:30 前可买"),
    ("L6", "尾盘封",   True,  "14:30 后才封上，尾盘可买"),
]


def tradability(first_min, last_min, day_low=None, close=None):
    """
    返回 (层级, 标签, 尾盘可买, 说明)

    first_min/last_min 为分钟数（东财首封/末封时间）。
    day_low/close 可选：有 T 日分时最低价与收盘（=涨停价）时，
    用「全天最低 >= 涨停价」直接判定一字板，比时间推断更可靠。
    """
    # 一字板：优先用分时最低价直接判定
    if day_low is not None and close is not None:
        try:
            if float(day_low) >= float(close) - 0.005:
                return ("L0",) + TRADABILITY_LEVELS[0][1:]
        except (TypeError, ValueError):
            pass

    if first_min is None or last_min is None or pd.isna(last_min):
        return ("LX", "未知", None, "接口未给封板时间")
    try:
        last_min = float(last_min)
        first_min = float(first_min)
    except (TypeError, ValueError):
        return ("LX", "未知", None, "封板时间格式异常")

    if first_min <= MIN_AUC and last_min <= MIN_AUC:
        return ("L0",) + TRADABILITY_LEVELS[0][1:]
    if last_min <= MIN_OPEN:
        return ("L1",) + TRADABILITY_LEVELS[1][1:]
    if last_min <= MIN_1000:
        return ("L2",) + TRADABILITY_LEVELS[2][1:]
    if last_min <= MIN_1130:
        return ("L3",) + TRADABILITY_LEVELS[3][1:]
    if last_min <= MIN_1330:
        return ("L4",) + TRADABILITY_LEVELS[4][1:]
    if last_min <= MIN_1430:
        return ("L5",) + TRADABILITY_LEVELS[5][1:]
    return ("L6",) + TRADABILITY_LEVELS[6][1:]


def tag_tradability(df: pd.DataFrame) -> pd.DataFrame:
    """给 DataFrame 补上「可成交性」/「尾盘可买」两列"""
    if df.empty:
        return df
    d = df.copy()
    if "末封分钟" not in d.columns:
        d["可成交性"] = "未知"
        d["尾盘可买"] = None
        return d
    lv, lb, tb, nt = [], [], [], []
    lows = d["T日最低"] if "T日最低" in d.columns else [None] * len(d)
    closes = d["当日收盘"] if "当日收盘" in d.columns else [None] * len(d)
    for fm, lm, dl, cl in zip(d["首封分钟"] if "首封分钟" in d.columns else [None] * len(d),
                              d["末封分钟"], lows, closes):
        r = tradability(fm, lm, dl, cl)
        lv.append(r[0]); lb.append(r[1]); tb.append(r[2]); nt.append(r[3])
    d["可成交性"] = ["{} {}".format(a, b) if a != "LX" else b for a, b in zip(lv, lb)]
    d["尾盘可买"] = tb
    d["可成交性说明"] = nt
    return d


# ── 尾盘「能不能买进去」——成交概率模型 ──────────────────────
#
# 实盘约束（2026-09-17 用户指出并复核确认）：
#   T 日 14:50 时，涨停股的现价就是涨停价（已封死），想买入只能在涨停价**挂单排队**，
#   成交条件 = 14:50~15:00 之间该股出现过破板（有低于涨停价的成交）。
#   所以「选出来的票买不买得进」不是小事，而是这个策略成立与否的前提。
#
# 用 13 个交易日 / 747 只涨停股 + 真实 5 分钟分时标定「14:50 挂单是否成交」：
#   基准成交率 7.2%（平均每天只有 4.2 只涨停股在尾盘给过机会）
#   能成交的票有极强画像：末封时间晚 / 封单额薄 / 封成比低 / 炸板次数多
#   逻辑回归 AUC = 0.976，最高分位预测 34.9% vs 实际 34.7%（校准良好）
#
# ⚠️ 系数由上面的样本拟合得出并**固化**在此处（线上无法重训）。
#    「末封分钟」标准化系数 +4.50 是压倒性主导项——尾盘才封板的票，尾盘必然还有机会。
FILL_FEATURES = [
    "末封分钟", "封单额", "封成比", "炸板次数",
    "换手率", "流通市值", "成交额", "首封分钟",
]

FILL_MODEL = {
    "intercept": -8.735534,
    "coef": [4.498687, -1.122439, -0.326569, 0.289085,
             0.068427, -0.018940, 0.180095, 0.085372],
    "mean": [688.164659, 0.882817, 1.433307, 1.749665,
             9.799129, 103.681526, 8.282815, 642.827309],
    "std":  [118.811624, 0.869239, 1.693141, 3.583958,
             7.470827, 182.053285, 11.032447, 95.270313],
}

# 综合分里「买得进」与「涨得多」的配比。
# 网格搜索（逐日 TOP3，未成交按空仓计）：
#   a=0.00(纯溢价) 成交率  0.0%  组合期望 +0.000%   ← 旧口径，用户抱怨的正是这个
#   a=0.65(采用)   成交率 35.9%  组合期望 +0.854%   ← 最优
#   a=1.00(纯成交) 成交率 76.9%  组合期望 +0.160%   ← 只买得进但涨不动
# 0.60~0.80 是一片高原（+0.48%~+0.85%），0.65 取峰值且不贴边。
FILL_ALPHA = 0.65

# 成交概率下限：低于此值基本排队排不到，直接不入选。
# 实测（a=0.65）：门槛 0.25 时成交率升到 66.7%、组合期望 +0.924%，优于无门槛。
FILL_MIN_PROB = 0.25


def _num(v, default=0.0):
    """安全取数；None/NaN/非数值一律回落默认值"""
    if v is None:
        return default
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f:      # NaN
        return default
    return f


def fill_probability(df: pd.DataFrame) -> pd.Series:
    """
    返回每只票「14:50 在涨停价挂单、尾盘能成交」的概率（0~1）。

    缺特征时用样本均值补齐（标准化后为 0），不放大也不缩小概率。
    非涨停池的票（如炸板池）本来就买得到，不适用该模型。
    """
    if df.empty:
        return pd.Series(dtype=float)
    z = pd.Series(float(FILL_MODEL["intercept"]), index=df.index)
    for col, coef, mu, sd in zip(FILL_FEATURES, FILL_MODEL["coef"],
                                 FILL_MODEL["mean"], FILL_MODEL["std"]):
        if col not in df.columns:
            continue
        v = pd.to_numeric(df[col], errors="coerce")
        v = v.where(v.notna(), mu)
        z = z + ((v - mu) / sd) * coef
    z = z.clip(-30, 30)
    return z.map(lambda v: 1.0 / (1.0 + math.exp(-v)))


def fill_score(df: pd.DataFrame) -> pd.Series:
    """成交分：把概率在同日候选池内排成 0~100 的百分位，便于与溢价分线性混合"""
    p = fill_probability(df)
    if p.empty:
        return p
    if "D" in df.columns and df["D"].nunique() > 1:
        r = p.groupby(df["D"]).rank(pct=True)
    else:
        r = p.rank(pct=True)
    return (r.fillna(0.5) * 100).round(1)


# ── 打分因子 ───────────────────────────────────────────────
# 因子定义：(特征列, 中文名, 方向)   direction=1 越大越好，-1 越小越好
#
# 方向与权重由 2026-09-17 的回测归因确定（13 个交易日 / 749 只涨停股，
# 目标 = T+1 开盘卖出收益），不要凭直觉改。
# 剔除的三个因子见文件头说明（与可成交性冲突）。
FEATURES = [
    ("f_封成比",   "封单强度",      1),   # 分桶 +0.96% → +1.27% → +1.74% → +2.84%（单调）
    ("f_低换手",   "换手低(惜售)",  -1),   # +2.75% → +1.70% → +1.37% → +0.97%（单调）
    ("f_成交额小", "成交清淡",      -1),   # +3.05% → +0.79%（单调，冷门票溢价高）
    ("f_小市值",   "流通盘小",      -1),   # +2.27% → +1.30%
    ("f_连板",     "连板数",         1),   # 2-3 板略优，样本少
    ("f_板块热度", "板块效应",       1),   # 弱正
    # 以下因子权重为 0，仅保留定义供报告展示与复验，不参与打分
    ("f_末封早",   "最后封板早",    -1),
    ("f_首封早",   "封板时间早",    -1),
    ("f_炸板少",   "无炸板",        -1),
    ("f_非炸板",   "收盘涨停",       1),
    ("f_涨停活跃", "近期涨停活跃",   1),
]


def _pct(s) -> pd.Series:
    """百分位归一化到 0~1；全同值时返回 0.5，避免除零"""
    v = pd.to_numeric(s, errors="coerce")
    if v is None or v.notna().sum() == 0:
        return pd.Series(0.5, index=s.index)
    r = v.rank(pct=True, na_option="keep")
    return r.fillna(0.5)


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    """在候选池 DataFrame 上补齐派生特征列（0~1 归一化，方向已统一为「越大越好」）"""
    if df.empty:
        return df
    d = df.copy()

    # 板块热度：当日同板块进池的家数（板块效应）
    if "板块" in d.columns:
        d["板块涨停家数"] = d["板块"].map(d["板块"].value_counts()).fillna(1)
    else:
        d["板块涨停家数"] = 1

    d["近期涨停活跃"] = d.get("涨停天数", pd.Series(1, index=d.index)).fillna(1)

    # ── 归一化：全部用秩百分位（对异常值稳健）──
    d["f_封成比"] = _pct(d.get("封成比"))
    d["f_低换手"] = 1.0 - _pct(d.get("换手率"))
    d["f_成交额小"] = 1.0 - _pct(d.get("成交额"))
    d["f_小市值"] = 1.0 - _pct(d.get("流通市值"))
    d["f_连板"] = _pct(d.get("连板数"))
    d["f_板块热度"] = _pct(d.get("板块涨停家数"))
    # 权重为 0 的因子也照算，方便报告与复验
    d["f_末封早"] = 1.0 - _pct(d.get("末封分钟"))
    d["f_首封早"] = 1.0 - _pct(d.get("首封分钟"))
    d["f_炸板少"] = 1.0 - _pct(d.get("炸板次数"))
    d["f_涨停活跃"] = _pct(d["近期涨停活跃"])
    if "池" in d.columns:
        d["f_非炸板"] = (d["池"] == "涨停").astype(float)
    else:
        d["f_非炸板"] = 1.0

    return d


def _pct_rank(s, ref=None) -> pd.Series:
    """同池百分位（0~100）；给了 ref（当日分组）则按日分别排名，避免跨日尺度漂移"""
    s = pd.to_numeric(s, errors="coerce")
    if not isinstance(s, pd.Series):          # 传进来的是标量 -> 无法排名，给中性值
        return pd.Series([50.0])
    if ref is not None:
        ref = pd.Series(ref, index=s.index)
        if len(ref) == len(s) and ref.nunique() > 1:
            s = s.groupby(ref.values).rank(pct=True)
        else:
            s = s.rank(pct=True)
    else:
        s = s.rank(pct=True)
    return (s.fillna(0.5) * 100).round(1)


def composite(df: pd.DataFrame, alpha: float = None) -> pd.DataFrame:
    """
    在**给定候选池内**重算 成交分 / 溢价分位 / 综合分（池内百分位）。

    为什么要单独抽出来：百分位是相对概念。炸板池混进来会把涨停池的百分位压扁，
    导致配比失真。所以主榜必须在「涨停池」这个池子里独立重算一次。
    """
    if df.empty:
        return df
    d = df.copy()
    a = float(FILL_ALPHA if alpha is None else alpha)
    grp = d["D"].values if "D" in d.columns else None
    prob = d["成交概率"] if "成交概率" in d.columns else pd.Series(50.0, index=d.index)
    prem = d["溢价分"] if "溢价分" in d.columns else pd.Series(50.0, index=d.index)
    d["成交分"] = _pct_rank(pd.to_numeric(prob, errors="coerce") / 100.0, grp)
    d["溢价分位"] = _pct_rank(prem, grp)
    d["综合分"] = (a * d["成交分"] + (1 - a) * d["溢价分位"]).round(1)
    d["排名"] = d["综合分"].rank(ascending=False, method="first").astype(int)
    return d.sort_values("综合分", ascending=False).reset_index(drop=True)


def compute_score(df: pd.DataFrame, weights: dict,
                  alpha: float = None, min_prob: float = None) -> pd.DataFrame:
    """
    产出四个分数列（全部 0~100，越大越好）：
      溢价分     —— 隔夜溢价（T+1 开盘相对 T 日收盘），沿用 W4 六因子，衡量「涨得多」
      成交概率   —— 14:50 挂单能成交的概率（%），衡量「买得进」
      成交分     —— 成交概率的池内百分位
      综合分     —— FILL_ALPHA×成交分 + (1-FILL_ALPHA)×溢价分位  ← 主榜排序依据

    为什么要合成：单看溢价分会选出封单厚实的强票（根本买不进，成交率 0%）；
    单看成交概率会选出 14:57 才破板一秒的票（买得进但次日涨不动）。
    两者按 0.65/0.35 混合后逐日 TOP3 的组合期望（未成交计空仓）最高。
    """
    if df.empty:
        return df
    d = build_features(df)
    mp = float(FILL_MIN_PROB if min_prob is None else min_prob)

    total_w = 0.0
    for col, _name, _direction in FEATURES:
        total_w += float(weights.get(col, 0.0))

    score = pd.Series(0.0, index=d.index)
    for col, _name, _direction in FEATURES:
        w = float(weights.get(col, 0.0))
        if w == 0:
            continue
        score += d[col].fillna(0.5) * w

    d["溢价分"] = (score / total_w * 100).round(1) if total_w > 0 else 50.0
    d["概率分"] = d["溢价分"]          # 兼容旧字段名（历史报告/回测脚本仍在读）

    d["成交概率"] = (fill_probability(d) * 100).round(1)
    d["能否排队"] = ["可挂单" if p >= mp * 100 else "排不到" for p in d["成交概率"]]
    d = composite(d, alpha)
    # 命中因子：该因子归一化得分 >= 0.6 且权重排前 4 的，作为这只票的亮点标签
    name_map = {c: n for c, n, _ in FEATURES}
    active = [(c, name_map[c], float(weights.get(c, 0.0)))
              for c, _n, _d in FEATURES if float(weights.get(c, 0.0)) > 0]
    active.sort(key=lambda x: -x[2])
    top_cols = [c for c, _n, _w in active[:4]]
    tags = []
    for i in d.index:
        picked = [name_map[c] for c in top_cols
                  if c in d.columns and not pd.isna(d.at[i, c]) and float(d.at[i, c]) >= 0.6]
        tags.append("、".join(picked) if picked else "-")
    d["命中因子"] = tags

    d["排名"] = d["综合分"].rank(ascending=False, method="first").astype(int)
    return d.sort_values("综合分", ascending=False).reset_index(drop=True)


def default_weights(cfg: dict = None) -> dict:
    """
    从 config.yaml 的 zt_weights 读取；缺省用回测横评选出的 W4 六因子等权：
      封成比 0.17 / 换手低 0.17 / 成交额小 0.17 / 小市值 0.17 / 板块热度 0.16 / 连板 0.16

    选法说明（scripts/run_zt_validate.py，13 天 749 只涨停股，目标 T+1 开盘卖）：
      口径 ① 非一字（全天可打板，日均 53 只）
         W4六因子 TOP3 日均 +4.45% 胜率 79.5%   池基准 +1.70%
      口径 ② 末封>=13:00（午后可买，日均 21 只）
         W4六因子 TOP3 日均 +2.31% 胜率 64.1%   池基准 +0.93%
      口径 ⑤ 末封>=14:50（严格 14:50 买入，日均 3 只）
         TOP3 日均 -0.80%，样本仅 30 条 —— 无 edge，不作为默认口径
    W4 在三个有效口径上都是最优或接近最优，故采用。
    """
    fallback = {
        "f_封成比": 0.17, "f_低换手": 0.17, "f_成交额小": 0.17,
        "f_小市值": 0.17, "f_板块热度": 0.16, "f_连板": 0.16,
        "f_末封早": 0.00, "f_首封早": 0.00, "f_炸板少": 0.00,
        "f_非炸板": 0.00, "f_涨停活跃": 0.00,
    }
    if cfg and isinstance(cfg.get("zt_weights"), dict):
        w = dict(fallback)
        w.update({k: float(v) for k, v in cfg["zt_weights"].items()})
        return w
    return fallback
