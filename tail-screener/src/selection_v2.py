"""V2 只过滤第一份有效尾盘 TOP3，不重新计算原始排名。金额收益均以百分点计。"""
from statistics import mean, median

DEFAULT_COST = 0.15
TEST_FROM = "2026-11-01"
TEST_THROUGH = "2026-12-29"


def screen(row):
    """只读信号。量比是报告中的累计量比；缺历史时不假定五日涨幅达标。"""
    reasons = []
    if not 2 <= row["pct"] <= 5:
        reasons.append("涨幅不在 2% 至 5%")
    if not 2 <= row["vol"] <= 2.8:
        reasons.append("量比不在 2 至 2.8")
    if not .30 <= row["turn"] <= 3:
        reasons.append("换手不在 0.3% 至 3%")
    if not 0 < row["amp"] <= 8:
        reasons.append("振幅异常或超过 8%")
    if not row["calm"]:
        reasons.append("缺少五日未追高标记")
    if row["delta"] is not None and row["delta"] > .50:
        reasons.append("尾盘涨幅扩大超过 0.5 个百分点")
    strict = list(reasons)
    if row["pct"] > 3 and row["ma20"]:
        strict.append("已站上 MA20 且涨幅超过 3%")
    return {"reasons": reasons, "strict_reasons": strict,
            "v2": not reasons, "strict": not strict}


def summarize(days, mode="v2", cost=DEFAULT_COST):
    """一个仓位占初始日资金的 1/3，未选部分留现金；不在缺数据日视作空仓。"""
    if not 0 <= cost <= 5:
        raise ValueError("往返成本需在 0 至 5 个百分点内")
    results, daily = [], []
    wealth = peak = 1.0
    drawdown = 0
    active = touched = 0
    for d in sorted(days):
        batch = days[d]
        if len(batch) != 3 or any(s.get("gross") is None for s in batch):
            continue
        chosen = [s for s in batch if mode == "original" or s[mode]]
        nets = [round(s["gross"] - cost, 8) for s in chosen]
        active += bool(nets)
        touched += sum(s["touch"] for s in chosen)
        results.extend(nets)
        ret = sum(nets) / 3
        daily.append(ret)
        wealth *= 1 + ret / 100
        peak = max(peak, wealth)
        drawdown = min(drawdown, 100 * (wealth / peak - 1))
    n = len(results)
    wins = sum(r > 0 for r in results)
    return dict(total=n, days=len(daily), active=active, wins=wins, touches=touched,
                win_rate=100*wins/n if n else None,
                touch_rate=100*touched/n if n else None,
                avg_net=mean(results) if n else None,
                median_net=median(results) if n else None,
                avg_day=mean(daily) if daily else None,
                cumulative=(wealth-1)*100 if daily else None,
                drawdown=drawdown if daily else None)


def evaluate(reports):
    from .report_history import group, observations, settled, trading

    grouped = group(reports)
    obs = observations(grouped)
    # 先做决策，再匹配结算，保证次日的任何数据均不参与筛选。
    daily = {d: [dict(x, **screen(x)) for x in rows] for d, rows in obs.items()}
    labels, incomplete = settled(grouped, obs)
    for day, outcomes in labels.items():
        for row, label in zip(daily[day], outcomes):
            assert row["code"] == label["code"]
            row.update(label)
    return dict(days=daily, excluded=sorted(set(grouped)-set(obs)),
                unmatched=incomplete, count=len(reports),
                closed=sum(not trading(r["date"][:10]) for r in reports),
                last_report=max((r["date"] for r in reports), default=None),
                cost=DEFAULT_COST, test_from=TEST_FROM, test_through=TEST_THROUGH)
