"""Read-only import of original snapshots. All returns use percentage points."""
import json
import math
import re
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

# SSE notices linked in V2.md. Fail closed outside the verified period.
CLOSED = set()
for start, end in [
    ("2026-09-25", "2026-09-27"), ("2026-10-01", "2026-10-07"),
    ("2027-01-01", "2027-01-03"), ("2027-02-05", "2027-02-13"),
    ("2027-04-03", "2027-04-05"), ("2027-05-01", "2027-05-05"),
    ("2027-06-09", "2027-06-09"), ("2027-09-15", "2027-09-15"),
    ("2027-10-01", "2027-10-07"),
]:
    dt = datetime.strptime(start, "%Y-%m-%d").date()
    while dt.isoformat() <= end:
        CLOSED.add(dt.isoformat())
        dt += timedelta(days=1)


def trading(day):
    try:
        return ("2026-07-01" <= day <= "2027-12-31"
                and datetime.strptime(day, "%Y-%m-%d").date().weekday() < 5 and day not in CLOSED)
    except ValueError:
        return False


def following(day):
    d = datetime.strptime(day, "%Y-%m-%d").date()
    while d.isoformat() < "2027-12-31":
        d += timedelta(days=1)
        if trading(d.isoformat()):
            return d.isoformat()
    return None


def num(x):
    f = float(x)
    if not math.isfinite(f):
        raise ValueError("非有限值")
    return f


def read_reports(folder):
    files = sorted(Path(folder).glob("*.json"))
    return [json.loads(p.read_text(encoding="utf-8")) for p in files]


def group(reports):
    days = defaultdict(list)
    for r in sorted(reports, key=lambda r: r["date"]):
        run = r["date"]
        if re.fullmatch(r"\d{4}-\d\d-\d\d_(?:[01]\d|2[0-3])[0-5]\d[0-5]\d", run) and trading(run[:10]):
            days[run[:10]].append(r)
    return days


def _batch(day, early, late):
    before = {s["code"]: s for s in early["top10"]} if early else {}
    pool = {s["code"]: s for s in late["top10"]}
    if len(pool) != len(late["top10"]):
        return []
    rows = []
    for s in sorted(late["top3"], key=lambda s: int(s["rank"])):
        code = s["code"]
        if not re.fullmatch(r"\d{6}", code) or code not in pool:
            return []
        data = pool[code]
        prev = before.get(code)
        desc = s["factors"]
        if (num(s["price"]) <= 0 or int(data["rank"]) != int(s["rank"])
                or num(data["pct"]) != num(s["pct"]) or num(data["amp"]) != num(s["amp"])):
            return []
        rows.append(dict(
            day=day, run=late["date"], early=early["date"] if early else None,
            code=code, name=s["name"], rank=int(s["rank"]), price=num(s["price"]),
            pct=num(s["pct"]), amp=num(s["amp"]), vol=num(data["vol_ratio"]),
            turn=num(data["turnover"]), first=int(prev["rank"]) if prev else None,
            delta=round(num(s["pct"]) - num(prev["pct"]), 3) if prev else None,
            ma20="站上MA20" in desc, calm="未追高" in desc,
        ))
    return rows


def observations(grouped):
    """Use the first run in each window. Never replace a bad batch with a later rerun."""
    out = {}
    for day, runs in grouped.items():
        early = next((r for r in runs if "144000" <= r["date"][11:] < "145000"), None)
        late = next((r for r in runs if "145000" <= r["date"][11:] < "145700"), None)
        if not late:
            continue
        try:
            rows = _batch(day, early, late)
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
        if [s["rank"] for s in rows] == [1, 2, 3] and len({s["code"] for s in rows}) == 3:
            out[day] = rows
    return out


def settlement_rows(raw):
    if "最新结算" not in raw or "9:30-9:35" not in raw:
        return
    for line in raw.split("最新结算", 1)[1].split("## TOP3")[0].splitlines():
        cells = [t.strip() for t in line.strip().strip("|").split("|")]
        if len(cells) != 7 or cells[0] not in ("首选", "1", "2", "3") or not re.fullmatch(r"\d{6}", cells[1]):
            continue
        rank = 1 if cells[0] == "首选" else int(cells[0])
        try:
            price, exit_price = num(cells[3]), num(cells[4])
            recorded = num(cells[5].strip("%"))
        except ValueError:
            continue
        if price <= 0 or exit_price <= 0 or abs(100 * (exit_price / price - 1) - recorded) > .015:
            continue
        if cells[6] not in ("✅胜", "❌负", "已触价", "未触价"):
            continue
        yield (rank, cells[1], price), (exit_price, cells[6] in ("✅胜", "已触价"))


def settled(grouped, obs):
    """Match on next session, original rank, code and entry. Drop ambiguous batches."""
    outcomes, rejected = {}, {}
    for day, rows in obs.items():
        when = following(day)
        matches = defaultdict(set)
        for report in grouped.get(when, []):
            for key, value in settlement_rows(report.get("raw") or ""):
                matches[key].add(value)
        results = []
        for x in rows:
            choices = matches[x["rank"], x["code"], x["price"]]
            if len(choices) != 1:
                continue
            close, touch = next(iter(choices))
            results.append(dict(day=day, code=x["code"], settle_day=when, close=close,
                                gross=round(100 * (close / x["price"] - 1), 8), touch=touch))
        if len(results) == 3:
            outcomes[day] = results
        else:
            rejected[day] = len(results)
    return outcomes, rejected
