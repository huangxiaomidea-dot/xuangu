"""Synthetic data only. Do not contact providers, publish alerts or place orders."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from scripts import replay_zt_v2, run_zt_screen as runner
from src import fetcher, zt_factors, zt_v2

RUN = "2026-12-04_145118"


def candidate(**changes):
    row = {"名称": "模拟", "代码": "600001", "池": "涨停", "排名": 1,
           "最后封板时间": "14:40:00", "首次封板时间": "10:00:00", "首封分钟": 600,
           "可成交性": "L6 尾盘封", "末封分钟": 880, "最新价": 10., "涨跌幅": 10.,
           "成交概率": 35., "连板数": 1, "换手率": 9., "封单额": .1, "封成比": 1.,
           "炸板次数": 2, "流通市值": 30., "成交额": 4., "板块": "模拟"}
    row.update(changes)
    return row


def bars(low=9.99):
    return pd.DataFrame({
        "时间": pd.to_datetime(["2026-12-04 14:50", "2026-12-04 14:55",
                              "2026-12-04 15:00", "2026-12-07 09:35"]),
        "开盘": [10, 10, 10, 10.1], "最低": [9, 9, low, 10.05],
        "收盘": [10, 10, 10, 10.2], "成交量": [1, 1, 1, 1],
    })


class TestLimitUp(unittest.TestCase):
    def test_clock(self):
        self.assertTrue(zt_v2.eligible(RUN, "20261204"))
        for bad in ("2026-12-04_145500", "2026-12-04_144959", "2026-12-05_145000",
                    "2027-01-01_145000", "2026-12-04_145160"):
            self.assertFalse(zt_v2.eligible(bad))
        self.assertFalse(zt_v2.eligible(RUN, "20261203"))
        self.assertTrue(zt_v2.valid_report(dict(run_id=RUN, run_clock="1450"), RUN))
        self.assertFalse(zt_v2.valid_report(dict(run_id=RUN, run_clock="1449"), RUN))

    def test_gates(self):
        self.assertEqual([], zt_v2.gate(candidate(换手率=12, 成交概率=65, 连板数=2), RUN))
        for pair in (dict(换手率=0), dict(成交概率=66), dict(连板数=3), dict(最后封板时间="14:45:00"),
                     dict(最后封板时间="14:52:00"), dict(可成交性="L0 一字板"), dict(池="炸板"),
                     dict(最新价=float("nan")), dict(可成交性="未知")):
            self.assertTrue(zt_v2.gate(candidate(**pair), RUN))

    def test_no_lookahead(self):
        result = zt_v2.simulate(RUN, 10, bars(10))
        self.assertEqual(result["window_start"], "14:55")
        self.assertEqual(result["filled"], 0)
        self.assertIsNone(result["net"])
        self.assertEqual(zt_v2.simulate("2026-12-04_145000", 10, bars(10))["filled"], 1)
        hit = zt_v2.simulate(RUN, 10, bars())
        self.assertEqual(hit["settle_date"], "20261207")
        self.assertAlmostEqual(hit["net"], .85)

    def test_incomplete(self):
        for df in (bars().iloc[:-1], bars().drop(2), bars().drop(columns=["成交量"]),
                   pd.concat([bars(), bars()]), bars().assign(成交量=0), bars(float("nan"))):
            self.assertIsNone(zt_v2.simulate(RUN, 10, df))
        self.assertIsNone(zt_v2.simulate(RUN, 0, bars()))

    def test_replay(self):
        r = dict(run_id=RUN, top3=[candidate()], run_clock="1450", is_tail=True)
        late = dict(r, run_id="2026-12-04_145401", top3=[])
        days, skipped = replay_zt_v2.replay([late, r], lambda _: bars(), "2026-12-04")
        self.assertEqual(skipped, [])
        self.assertEqual(replay_zt_v2.summary(days, True)["cumulative"], .283)
        self.assertEqual(replay_zt_v2.replay([r, late], lambda _: None, "2026-12-04"),
                         ([], ["2026-12-04"]))
        self.assertFalse(replay_zt_v2.replay([dict(r, pool_day="20261203")],
                                             lambda _: bars(), "2026-12-04")[0])

    def test_exchange(self):
        self.assertEqual(fetcher._market_symbol("920001"), "bj920001")
        self.assertEqual(fetcher._market_symbol("600001"), "sh600001")
        self.assertAlmostEqual(zt_factors.limit_pct("920001"), .30)

    def test_live_run_and_settle(self):
        with tempfile.TemporaryDirectory() as tmp, patch.multiple(
                runner, NOTES_DIR=tmp, ZT_POOL_DIR=os.path.join(tmp, "pool"),
                PICKS_FILE=os.path.join(tmp, "picks.json")), patch.object(
                runner, "load_config", return_value={"zt_min_fill_prob": 0}), patch.object(
                runner.zf, "fetch_zt_pool", return_value=pd.DataFrame([candidate()])), patch.object(
                runner.zf, "fetch_zb_pool", return_value=pd.DataFrame()), patch.object(
                runner.reporter, "push_zt_order_list") as send, patch.dict(
                os.environ, {"SERVERCHAN_KEY": "synthetic"}), patch.object(
                runner, "datetime", wraps=datetime) as clock, patch.object(
                runner.fetcher, "get_intraday_5min", return_value=bars()) as fetch, redirect_stdout(io.StringIO()):
            clock.now.return_value = datetime(2026, 12, 4, 14, 51, 18)
            runner.main()
            path = Path(tmp, "zt_" + RUN + ".json")
            old = path.read_bytes()
            self.assertTrue(json.loads(old)["is_tail"])
            runner.main()
            self.assertEqual(path.read_bytes(), old)
            clock.now.return_value = datetime(2026, 12, 4, 17, 10)
            runner.main()
            fetch.assert_not_called()
            send.assert_called_once()
            picks = runner.load_picks()
            self.assertEqual(len(picks), 1)
            clock.now.return_value = datetime(2026, 12, 7, 14, 51)
            self.assertEqual(len(runner.settle_picks(picks)), 1)
            self.assertEqual(runner.settle_picks(picks), [])
            self.assertEqual(zt_v2.stats(picks, False)["wins"], 1)
            self.assertEqual(runner.track_summary(picks)["total"], 0)

    def test_web_and_archive(self):
        import app
        with tempfile.TemporaryDirectory() as tmp, patch.object(app, "NOTES_DIR", tmp):
            zt_v2.atomic_save(os.path.join(tmp, "zt_" + RUN + ".json"), dict(run_id=RUN, top3=[candidate()]))
            zt_v2.atomic_save(os.path.join(tmp, "zt_v2_replay.json"),
                              dict(version="zt-v2", cost=.15, split=zt_v2.SPLIT, through="2026-12-29",
                                   days=[{"code": "private"}], holdout={}))
            row = dict(settled=True, version="zt-v2", date="20261204", filled=1, net=-1.)
            zt_v2.atomic_save(os.path.join(tmp, "zt_picks.json"), [
                dict(row, code="600001", v2_selected=False), dict(row, code="600002", v2_selected=True),
                dict(code="600003", settled=True, date="20261201", ret_open=5.)])
            client = app.app.test_client()
            self.assertEqual(client.get("/zt").status_code, 200)
            self.assertEqual(client.get("/api/zt/latest").get_json()["data"]["v2_candidates"][0]["v2_reasons"], [])
            tracked = client.get("/api/zt/track").get_json()
            self.assertEqual(tracked["baseline"]["filled"], 2)
            self.assertEqual(tracked["v2"]["filled"], 1)
            self.assertEqual(tracked["stats"]["total"], 1)
            self.assertNotIn("days", tracked["replay"])


if __name__ == "__main__":
    unittest.main()
