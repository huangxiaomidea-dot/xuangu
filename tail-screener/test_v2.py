"""Synthetic fixtures only. Run with python -m unittest -v test_v2."""
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from src.report_history import following, trading
from src.selection_v2 import evaluate, screen, summarize
from src.v2_console import record_signal, render_dashboard

DAY = "2026-11-06"
NEXT = "2026-11-09"


def snapshot(run=DAY + "_145100"):
    rows = [
        dict(rank=i, code=f"{i:06d}", name="模拟股", price="10.00", pct="2.50",
             vol_ratio="2.40", turnover="2.0", amp="5.0", factors="未追高")
        for i in (1, 2, 3)
    ]
    return dict(date=run, top3=deepcopy(rows), top10=rows, raw="")


def results():
    report = snapshot(NEXT + "_144100")
    report["raw"] = """9:30-9:35
**最新结算：**
| 首选 | 000001 | 模拟股 | 10.00 | 9.90 | -1.00% | ✅胜 |
| 2 | 000002 | 模拟股 | 10.00 | 10.01 | +0.10% | 已触价 |
| 3 | 000003 | 模拟股 | 10.00 | 10.20 | +2.00% | ✅胜 |
"""
    return report


def report_md():
    rows = snapshot()["top3"]
    top3 = [f"| {s['rank']} | {s['code']} | 模拟股 | 10 | 2.50 | 5 | 70 | 未追高 |" for s in rows]
    top10 = [f"| {s['rank']} | {s['code']} | 模拟股 | 2.50 | 2.40 | 2 | 5 | 70 |" for s in rows]
    return "\n".join(["## TOP3 原榜", *top3, "## TOP10 完整列表", *top10])


class ReplayTests(unittest.TestCase):
    def test_touch_and_net_are_independent(self):
        data = evaluate([snapshot(), results()])
        stats = summarize(data["days"])
        self.assertEqual((stats["touches"], stats["wins"], stats["total"]), (3, 1, 3))
        self.assertAlmostEqual(stats["avg_net"], (1.10 / 3) - .15)
        self.assertEqual(summarize(data["days"], cost=.10)["wins"], 1)
        self.assertEqual(summarize(data["days"], cost=0)["wins"], 2)
        with self.assertRaises(ValueError):
            summarize(data["days"], cost=-.1)

    def test_clock_and_calendar(self):
        self.assertFalse(trading("2026-10-05"))
        self.assertFalse(trading("2026-09-25"))
        self.assertFalse(trading("2028-01-04"))
        self.assertEqual(following("2026-09-30"), "2026-10-08")
        self.assertEqual(following("2027-02-04"), "2027-02-15")
        for run in ["2026-10-01_145001", DAY+"_144959", DAY+"_145700", DAY+"_170000"]:
            self.assertFalse(evaluate([snapshot(run)])["days"])

    def test_cutoff_and_future_invariance(self):
        later = snapshot(DAY + "_145200")
        later["top10"][0]["turnover"] = "7"
        before = evaluate([snapshot()])["days"][DAY]
        after = evaluate([results(), later, snapshot()])["days"][DAY]
        self.assertEqual([s["v2"] for s in before], [s["v2"] for s in after])
        self.assertEqual(len(after), 3)
        self.assertNotIn("gross", before[0])

    def test_early_snapshot_has_only_prior_information(self):
        early = snapshot(DAY + "_144002")
        early["top10"][0]["pct"] = "1.90"
        rows = evaluate([early, snapshot()])["days"][DAY]
        self.assertEqual([s["v2"] for s in rows], [False, True, True])
        self.assertAlmostEqual(rows[0]["delta"], .6)

    def test_ambiguous_or_missing_outcomes_do_not_count(self):
        r = results()
        r["raw"] += "| 3 | 000003 | 模拟股 | 10.00 | 10.10 | +1% | ✅胜 |\n"
        data = evaluate([snapshot(), r])
        self.assertEqual(data["unmatched"][DAY], 2)
        self.assertEqual(summarize(data["days"])["days"], 0)
        r = results()
        r["date"] = "2026-11-10_144030"
        self.assertEqual(evaluate([snapshot(), r])["unmatched"][DAY], 0)

    def test_invalid_first_batch_cannot_be_backfilled(self):
        bad = snapshot()
        bad["top10"][1]["turnover"] = "nan"
        self.assertFalse(evaluate([bad, snapshot(DAY+"_145225")])["days"])
        bad = snapshot()
        bad["top3"][0]["code"] = "000002"
        self.assertFalse(evaluate([bad])["days"])

    def test_no_forced_signals_and_cash_weight(self):
        r = snapshot()
        for s in r["top10"]:
            s["turnover"] = "12"
        stats = summarize(evaluate([r, results()])["days"])
        self.assertEqual((stats["total"], stats["active"], stats["days"]), (0, 0, 1))
        self.assertIsNone(stats["win_rate"])
        self.assertEqual(stats["cumulative"], 0)
        r["top10"][2]["turnover"] = "3"
        self.assertAlmostEqual(summarize(evaluate([r, results()])["days"])["cumulative"], 1.85/3)

    def test_boundaries(self):
        row = dict(pct=3, vol=2.8, turn=.3, amp=8, delta=.5, ma20=True, calm=True)
        self.assertTrue(screen(row)["strict"])
        self.assertFalse(screen(dict(row, pct=3.01))["strict"])
        for update in [dict(calm=False), dict(vol=1.99), dict(vol=2.81),
                       dict(turn=3.01), dict(amp=8.01), dict(pct=5.01), dict(delta=.51)]:
            self.assertFalse(screen(dict(row, **update))["v2"])

    def test_embedded_json(self):
        payload = render_dashboard({"name": "</script><img src=x>"})
        self.assertNotIn("</script><img", payload)

    def test_cli_snapshot_and_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            report = folder / (DAY+"_145100.md")
            report.write_text(report_md(), encoding="utf-8")
            self.assertEqual(len(record_signal(report)["selected"]), 3)
            second = folder / (DAY+"_145200.md")
            second.write_text(report_md(), encoding="utf-8")
            self.assertIsNone(record_signal(second))
            payload = json.loads((folder/"v2"/(DAY+".json")).read_text(encoding="utf-8"))
            self.assertEqual(payload["run"], report.stem)
            self.assertNotIn("gross", payload["candidates"][0])

    def test_web_routes(self):
        from flask import Flask
        from src.report_parser import parse_report_md
        from src.v2_console import register_v2, annotate
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)/(DAY + "_145100.md")
            p.write_text(report_md(), encoding="utf-8")
            app = Flask(__name__)
            register_v2(app, tmp, parse_report_md)
            with app.test_client() as c:
                self.assertEqual(c.get("/v2").status_code, 200)
                data = c.get("/api/v2").get_json()
                self.assertEqual(len(data["days"][DAY]), 3)
                self.assertEqual(len(annotate(parse_report_md(p), tmp, parse_report_md)["selection_v2"]), 3)


if __name__ == "__main__":
    unittest.main()
