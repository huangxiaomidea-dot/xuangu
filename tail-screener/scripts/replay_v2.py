"""离线复盘。读取本地 notes，或用 --url 指向已有服务，只读同步原榜报告。"""
import argparse
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.report_history import read_reports
from src.selection_v2 import evaluate, summarize, TEST_FROM, TEST_THROUGH
from src.v2_console import RUN, from_notes, render_dashboard


def download(url, cache):
    base = url.rstrip("/")
    if urlsplit(base).scheme not in ("http", "https"):
        raise ValueError("只允许 HTTP 或 HTTPS 站点")

    def get(path):
        with urlopen(base + path, timeout=20) as res:
            return json.load(res)

    runs = sorted({r for r in get("/api/status")["reports"] if RUN.fullmatch(r)})
    if not runs:
        raise ValueError("原站暂无可读取的报告")
    cache.mkdir(parents=True, exist_ok=True)
    origin = cache / ".origin"
    if origin.exists() and origin.read_text(encoding="utf-8") != base:
        raise ValueError("缓存目录对应另一数据源，请使用新的 --cache 路径")
    if not origin.exists() and any(cache.glob("*.json")):
        raise ValueError("请使用空目录作为新数据源的缓存")
    origin.write_text(base, encoding="utf-8")
    reports = []
    for run in runs:
        path = cache / f"{run}.json"
        if path.exists():
            report = json.loads(path.read_text(encoding="utf-8"))
        else:
            response = get("/api/report/" + run)
            report = response["data"]
            if not response.get("ok") or report["date"] != run:
                raise ValueError("报告标识不符 " + run)
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
            os.replace(temp, path)
            time.sleep(.25)
        if report["date"] != run:
            raise ValueError("缓存与报告标识不符 " + run)
        reports.append(report)
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--url", help="已有选股器站点地址")
    source.add_argument("--json-dir", type=Path, help="展开的原站 data 字段，每份报告一个 JSON")
    source.add_argument("--notes", type=Path, default=ROOT / "notes")
    parser.add_argument("--cache", type=Path, default=ROOT / "notes" / "v2_cache")
    parser.add_argument("--output", type=Path, default=ROOT / "notes" / "replay_v2.html")
    args = parser.parse_args()
    if args.url:
        data = evaluate(download(args.url, args.cache))
    elif args.json_dir:
        data = evaluate(read_reports(args.json_dir))
    else:
        from src.report_parser import parse_report_md
        data = from_notes(args.notes, parse_report_md)
    if not data["days"]:
        raise SystemExit("没有可用的 14:50 批次，未覆盖上次复盘。")
    for title, subset in [
        ("开发", {k:v for k,v in data["days"].items() if k < TEST_FROM}),
        ("留出", {k:v for k,v in data["days"].items() if TEST_FROM <= k <= TEST_THROUGH}),
        ("后续", {k:v for k,v in data["days"].items() if k > TEST_THROUGH}),
    ]:
        if not subset:
            continue
        for key in ("original", "v2", "strict"):
            stats = summarize(subset, key)
            print(title, key, {k:round(v, 4) if isinstance(v, float) else v for k,v in stats.items()})
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(render_dashboard(data), encoding="utf-8")
    print(args.output.resolve())


if __name__ == "__main__":
    main()
