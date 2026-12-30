"""Replay point-in-time snapshots only. Never train on the closing limit-up pool."""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src import zt_v2


def replay(reports, bars, through):
    seen = set()
    output = []
    skipped = []
    for report in sorted(reports, key=lambda h: h["run_id"]):
        run = report["run_id"]
        day = run[:10]
        if day in seen or not zt_v2.eligible(run) or day > through:
            continue
        if not zt_v2.valid_report(report, run):
            continue
        seen.add(day)
        rows = report.get("baseline_top3", report.get("top3"))
        if rows is None or len(rows) > 3 or len(set(r["代码"] for r in rows)) != len(rows):
            skipped.append(day)
            continue
        decisions = zt_v2.classify(rows, run)
        signals = []
        for s in decisions:
            code = s["代码"]
            try:
                price = float(s["最新价"])
            except (KeyError, TypeError, ValueError):
                break
            outcome = zt_v2.simulate(run, price, bars(code))
            if outcome is None:
                break
            signals.append(dict(outcome, code=code, name=s["名称"], run_id=run,
                                price=s["最新价"], settled=True, reasons=s["v2_reasons"],
                                v2_selected=not s["v2_reasons"]))
        if len(signals) == len(rows):
            output.append(dict(day=day, records=signals))
        else:
            skipped.append(day)
    return output, skipped


def summary(days, use_filter):
    wealth = peak = 1.0
    drawdown = 0
    count = active = 0
    returns = []
    for d in days:
        rows = [r for r in d["records"] if not use_filter or r["v2_selected"]]
        count += len(rows)
        nets = [s["net"] for s in rows if s["filled"]]
        active += bool(nets)
        returns.extend(nets)
        wealth *= 1 + sum(nets) / 300
        peak = max(wealth, peak)
        drawdown = min(drawdown, (wealth / peak - 1) * 100)
    n = len(returns)
    wins = sum(v > 0 for v in returns)
    return dict(days=len(days), picks=count, filled=n, active=active, wins=wins,
                win_rate=round(100*wins/n, 2) if n else None,
                avg_net=round(sum(returns)/n, 3) if n else None,
                cumulative=round(100*(wealth-1), 3) if days else None,
                max_drawdown=round(drawdown, 3) if days else None)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--reports", type=Path, default=ROOT / "notes")
    p.add_argument("--bars", type=Path, required=True, help="每个代码一个 CSV，时间按北京时间的 5 分钟结束时间")
    p.add_argument("--through", required=True, help="最后一个已可结算的信号日 YYYY-MM-DD")
    p.add_argument("--output", type=Path, default=ROOT / "notes" / "zt_v2_replay.json")
    args = p.parse_args()
    datetime.strptime(args.through, "%Y-%m-%d")
    reports = [json.loads(f.read_text(encoding="utf-8")) for f in args.reports.glob("*20??-??-??_??????.json")
               if f.name.startswith(("zt_20", "20"))]

    def load(code):
        if not isinstance(code, str) or not code.isdigit() or len(code) != 6:
            return None
        path = args.bars / (code + ".csv")
        return pd.read_csv(path, parse_dates=["时间"]) if path.exists() else None

    days, missing = replay(reports, load, args.through)
    if not days:
        raise SystemExit("没有完整匹配的交易日，原结果保持不变")
    result = dict(version=zt_v2.VERSION, through=args.through, split=zt_v2.SPLIT, cost=zt_v2.COST, skipped=missing)
    for key, test in [("development", False), ("holdout", True)]:
        subset = [d for d in days if (d["day"] >= zt_v2.SPLIT) == test]
        result[key] = {"base": summary(subset, False), "v2": summary(subset, True)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    result["days"] = days
    zt_v2.atomic_save(str(args.output), result)


if __name__ == "__main__":
    main()
