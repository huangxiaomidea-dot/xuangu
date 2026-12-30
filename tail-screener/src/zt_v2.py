"""Time-consistent research rules for archived and live limit-up snapshots."""
import json
import math
import os
import re
from numbers import Real
import tempfile
from datetime import datetime, timedelta

from .report_history import following, trading

COST = .15
VERSION = "zt-v2"
SPLIT = "2026-12-01"


def eligible(run, pool_day=None):
    if not re.fullmatch(r"\d{4}-\d\d-\d\d_145[0-4][0-5]\d", run or ""):
        return False
    return trading(run[:10]) and (pool_day is None or run[:10].replace("-", "") == pool_day)


def valid_report(data, run):
    clock = str(data.get("run_clock") or run[11:15])
    return (data.get("run_id") == run and eligible(run, data.get("pool_day"))
            and data.get("is_tail") is not False and "1450" <= clock <= run[11:15])


def gate(row, run):
    """Use only information observable at decision time. Preserve the old top-three order."""
    reasons = []
    try:
        turn, boards, score, price = [float(row[k]) for k in ("换手率", "连板数", "成交概率", "最新价")]
        last = datetime.strptime(row["最后封板时间"], "%H:%M:%S")
        if not all(math.isfinite(x) for x in (turn, boards, score, price)) or price <= 0:
            raise ValueError()
    except (TypeError, KeyError, ValueError):
        return ["快照数据不完整"]
    if not eligible(run):
        reasons.append("非有效批次")
    if row.get("池") != "涨停" or not re.match(r"^L[1-6]\b", str(row.get("可成交性", ""))):
        reasons.append("非有效涨停候选")
    if last.strftime("%H%M%S") > run[11:]:
        reasons.append("封板时间晚于信号")
    elif last.strftime("%H%M") >= "1445":
        reasons.append("14:45 后近期回封")
    if not 0 < turn <= 12:
        reasons.append("换手不在 0 至 12%")
    if boards not in (1, 2):
        reasons.append("仅观察首板和二板")
    if not 25 <= score <= 65:
        reasons.append("原排队分不在 25 至 65")
    return reasons


def classify(rows, run):
    return [dict(s, v2_reasons=gate(s, run)) for s in rows]


def simulate(run, price, bars):
    """Earliest eligible bar must start at or after report completion.
    A five-minute bar is stamped at its END. Unknown is not a losing or unfilled order.
    """
    if not eligible(run) or bars is None or bars.empty:
        return None
    t = datetime.strptime(run, "%Y-%m-%d_%H%M%S")
    nd = following(run[:10])
    if not nd or not isinstance(price, Real) or not math.isfinite(price) or price <= 0:
        return None
    cutoff = t.replace(hour=15, minute=0, second=0)
    ends = [cutoff - timedelta(minutes=5), cutoff]
    ends = [e for e in ends if e - timedelta(minutes=5) >= t]
    opening = datetime.strptime(nd + " 09:35", "%Y-%m-%d %H:%M")
    if not ends or not {"时间", "最低", "开盘", "收盘", "成交量"}.issubset(bars.columns):
        return None
    relevant = bars[bars["时间"].isin(ends + [opening])].set_index("时间")
    if len(relevant) != len(ends) + 1 or not relevant.index.is_unique:
        return None
    try:
        lows = [float(relevant.at[e, "最低"]) for e in ends]
        op = float(relevant.at[opening, "开盘"])
        close = float(relevant.at[opening, "收盘"])
        volumes = [float(relevant.at[e, "成交量"]) for e in ends + [opening]]
    except (TypeError, ValueError, KeyError):
        return None
    if not all(math.isfinite(v) and v > 0 for v in lows + [op, close] + volumes):
        return None
    low = min(lows)
    filled = int(low < price - .005)
    gross = round((op / price - 1) * 100, 6)
    return dict(settle_date=nd.replace("-", ""), tail_low=low, filled=filled,
                sell_open=op, next_first_close=close, ret_open=gross,
                ret_935=round((close / price - 1) * 100, 6),
                net=round(gross-COST, 6) if filled else None, version=VERSION,
                window_start=(ends[0]-timedelta(minutes=5)).strftime("%H:%M"))


def stats(rows, filtered=True):
    """Compare only new simulations with complete post-decision data."""
    known = [r for r in rows if r.get("version") == VERSION and "v2_selected" in r and r.get("settled")
             and r.get("filled") in (0, 1) and (not r["filled"] or r.get("net") is not None)]
    used = [r for r in known if not filtered or r.get("v2_selected") is True]
    filled = [r["net"] for r in used if r["filled"]]
    wins = sum(x > 0 for x in filled)
    return dict(total=len(known), selected=len(used), filled=len(filled), wins=wins,
                win_rate=round(100 * wins / len(filled), 1) if filled else None,
                mean_net=round(sum(filled)/len(filled), 3) if filled else None,
                cost=COST)


def atomic_save(path, value):
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=folder, delete=False) as f:
        try:
            json.dump(value, f, ensure_ascii=False, allow_nan=False, indent=1)
        except Exception:
            f.close()
            os.unlink(f.name)
            raise
    os.replace(f.name, path)
