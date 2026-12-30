"""Share one calculation between the Flask console and the offline HTML report."""
import json
import os
import tempfile
import re
from pathlib import Path

from .selection_v2 import evaluate

RUN = re.compile(r"\d{4}-\d\d-\d\d(?:_\d{6})?")


def from_notes(notes_dir, parse, prefix=""):
    reports = []
    for p in sorted(Path(notes_dir).glob(f"{prefix}*.md")):
        if RUN.fullmatch(p.stem):
            r = parse(str(p))
            if r:
                reports.append(r)
    return evaluate(reports)


def annotate(report, notes_dir, parse):
    """Attach decisions only to the selected snapshot, never the preview or a rerun."""
    if not report or not RUN.fullmatch(report.get("date", "")):
        return report
    run = report["date"]
    if not "145000" <= run[11:] < "145700":
        return report
    day = run[:10]
    batch = from_notes(notes_dir, parse, day)["days"].get(day)
    if batch and batch[0]["run"] == run:
        report["selection_v2"] = [
            {"code": s["code"], "v2": s["v2"], "reasons": s["reasons"]} for s in batch
        ]
    return report


def record_signal(report_path):
    """Save a separate machine-readable research signal, leaving V1 and its alerts intact."""
    from .report_parser import parse_report_md

    path = Path(report_path)
    day = path.stem[:10]
    if not RUN.fullmatch(path.stem) or not "145000" <= path.stem[11:] < "145700":
        return None
    rows = from_notes(path.parent, parse_report_md, day)["days"].get(day)
    if not rows or rows[0]["run"] != path.stem:
        return None
    payload = {"run": path.stem, "version": "v2",
               "selected": [s["code"] for s in rows if s["v2"]], "candidates": rows}
    directory = path.parent / "v2"
    directory.mkdir(exist_ok=True)
    target = directory / (day + ".json")
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False) as tmp:
        json.dump(payload, tmp, ensure_ascii=False, allow_nan=False, indent=2)
    os.replace(tmp.name, target)
    return payload


def render_dashboard(data, online=False):
    template = Path(__file__).resolve().parents[1] / "templates" / "v2.html"
    payload = json.dumps(dict(data, online=online), ensure_ascii=False,
                         allow_nan=False, separators=(",", ":"))
    # User-controlled report names must never terminate the JSON script element.
    return template.read_text(encoding="utf-8").replace("__REPLAY_DATA__", payload.replace("<", r"\u003c"))


def register_v2(app, notes_dir, parse):
    from flask import Response, jsonify

    @app.route("/api/v2")
    def api_v2():
        return jsonify(from_notes(notes_dir, parse))

    @app.route("/v2")
    def dashboard_v2():
        page = render_dashboard(from_notes(notes_dir, parse), online=True)
        return Response(page, headers={"Cache-Control": "no-store"}, mimetype="text/html")
