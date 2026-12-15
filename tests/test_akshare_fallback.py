"""AKShare 兜底通道（第三跳）离线契约 — 2026-10-21 用户需求。

背景（实测）：
  2026-10-21 15:43 收盘分析，新浪 quotes.sina.cn 上证日K单点取不到 → _trend_score 记
  “上证指数数据缺失” → market.data_ok=False → 整轮分析被判“仅供研究、不可执行”。
  修复分两层：① 每源重试 + 东财 push2his 兜底；② 新浪/东财都失败时用 AKShare 桥补。

本套件全部离线：ak_call / 网络函数 / 子进程全部打桩，不联网、不写生产数据、不跑真实
.venv_ak 子进程。断言重点是「兜底顺序」「来源标签」「失败仍记缺失」。
"""
import json
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import short_term as st

# 本套件专测“三跳兜底顺序”，换源记忆会写生产 source_health.json → 关掉，
# 换源记忆由 test_source_health.py 用临时数据目录单独覆盖。
os.environ["SRC_HEALTH_DISABLE"] = "1"

TODAY = datetime.now().strftime("%Y-%m-%d")


def bars(n=90, close=100.0, volume=1e10, last_day="2026-10-20"):
    """造 n 根等值日K（末条日期可控）"""
    return [{"day": f"2026-01-{(i % 28) + 1:02d}", "open": close, "high": close + 1,
             "low": close - 1, "close": close, "volume": volume} for i in range(n - 1)] + \
           [{"day": last_day, "open": close, "high": close + 1, "low": close - 1,
             "close": close, "volume": volume}]


class AkCallTests(unittest.TestCase):
    def setUp(self):
        st.AK_CACHE.clear()
        # 离线测试环境里 .venv_ak 不存在，但「已安装」这道闸门必须先放行，
        # 否则永远走不到被 mock 的 subprocess.run
        self._p = [patch.object(st, "AK_PYTHON", sys.executable),
                   patch.object(st, "AK_BRIDGE_SCRIPT", __file__)]
        for p in self._p:
            p.start()

    def tearDown(self):
        for p in self._p:
            p.stop()

    def test_disabled_by_env(self):
        with patch.dict("os.environ", {"AK_BRIDGE_DISABLE": "1"}):
            with self.assertRaises(RuntimeError) as ctx:
                st.ak_call("index_spot")
        self.assertIn("禁用", str(ctx.exception))

    def test_missing_bridge_raises(self):
        with patch.object(st, "AK_PYTHON", "/nonexistent/python3"):
            with self.assertRaises(RuntimeError) as ctx:
                st.ak_call("index_spot")
        self.assertIn("未安装", str(ctx.exception))

    def test_parses_json_from_noisy_stdout(self):
        proc = MagicMock(returncode=0, stdout='warn: x\n{"ok": true, "src": "AKShare/测试", "data": 1}\n')
        with patch.object(st.subprocess, "run", return_value=proc):
            payload = st.ak_call("index_spot")
        self.assertEqual(payload["src"], "AKShare/测试")

    def test_error_payload_raises_and_is_cached(self):
        proc = MagicMock(returncode=1, stdout='{"ok": false, "error": "boom"}')
        with patch.object(st.subprocess, "run", return_value=proc) as run:
            with self.assertRaises(RuntimeError):
                st.ak_call("index_kline", "sh000001", 90)
            with self.assertRaises(RuntimeError):
                st.ak_call("index_kline", "sh000001", 90)
        self.assertEqual(run.call_count, 1)   # 失败结果复用，不再重复启动子进程

    def test_timeout_raises_with_reason(self):
        with patch.object(st.subprocess, "run", side_effect=st.subprocess.TimeoutExpired("x", 1)):
            with self.assertRaises(RuntimeError) as ctx:
                st.ak_call("breadth")
        self.assertIn("超时", str(ctx.exception))


class IndexKlineChainTests(unittest.TestCase):
    def test_sina_first_no_extra_calls(self):
        with patch.object(st, "_sina_index_kline", return_value=bars()) as sina, \
             patch.object(st, "_em_index_kline", side_effect=AssertionError("不该走东财")), \
             patch.object(st, "ak_call", side_effect=AssertionError("不该走AK")):
            diag = {}
            out = st.get_index_kline("sh000001", 90, diag=diag)
        self.assertEqual(len(out), 90)
        self.assertEqual(diag["src"], "新浪-日K")
        self.assertEqual(sina.call_count, 1)

    def test_sina_retry_then_success(self):
        with patch.object(st, "_sina_index_kline", side_effect=[OSError("456"), bars()]) as sina, \
             patch.object(st.time, "sleep"), \
             patch.object(st, "ak_call", side_effect=AssertionError("不该走AK")):
            diag = {}
            out = st.get_index_kline("sh000001", 90, diag=diag)
        self.assertEqual(len(out), 90)
        self.assertEqual(sina.call_count, 2)
        self.assertEqual(diag["src"], "新浪-日K")

    def test_eastmoney_used_when_sina_dead(self):
        with patch.object(st, "_sina_index_kline", side_effect=OSError("456")), \
             patch.object(st, "_em_index_kline", return_value=bars()) as em, \
             patch.object(st.time, "sleep"), \
             patch.object(st, "ak_call", side_effect=AssertionError("不该走AK")):
            diag = {}
            out = st.get_index_kline("sh000001", 90, diag=diag)
        self.assertEqual(len(out), 90)
        self.assertEqual(diag["src"], "东财-日K")
        self.assertEqual(em.call_count, 1)

    def test_akshare_used_when_both_dead(self):
        ak_payload = {"ok": True, "src": "AKShare/新浪hisdata", "volume_ok": True,
                      "asof": "2026-10-20", "bars": bars()}
        with patch.object(st, "_sina_index_kline", side_effect=OSError("456")), \
             patch.object(st, "_em_index_kline", side_effect=ValueError("空")), \
             patch.object(st.time, "sleep"), \
             patch.object(st, "ak_call", return_value=ak_payload) as ak:
            diag = {}
            out = st.get_index_kline("sh000001", 90, diag=diag)
        self.assertEqual(len(out), 90)
        self.assertEqual(diag["src"], "AKShare/新浪hisdata")
        self.assertTrue(diag["volume_ok"])
        self.assertEqual(ak.call_count, 1)

    def test_all_three_dead_returns_empty_with_reasons(self):
        with patch.object(st, "_sina_index_kline", side_effect=OSError("456")), \
             patch.object(st, "_em_index_kline", side_effect=ValueError("空")), \
             patch.object(st.time, "sleep"), \
             patch.object(st, "ak_call", side_effect=RuntimeError("AK桥超时")):
            diag = {}
            out = st.get_index_kline("sh000001", 90, diag=diag)
        self.assertEqual(out, [])
        joined = ";".join(diag["errors"])
        self.assertIn("新浪:OSError", joined)
        self.assertIn("东财:ValueError", joined)
        self.assertIn("AK:", joined)


class TodayBarMergeTests(unittest.TestCase):
    quote = {"price": 101.0, "prev": 100.0, "open": 100.5, "high": 101.5, "low": 99.5,
             "date": TODAY}

    def test_appends_today_bar_when_prev_matches(self):
        merged = st._with_today_bar(bars(), self.quote)
        self.assertEqual(len(merged), 91)
        self.assertEqual(merged[-1]["day"], TODAY)
        self.assertEqual(merged[-1]["close"], 101.0)
        self.assertEqual(merged[-1]["volume"], 0.0)   # 量能留空，不伪造

    def test_no_merge_when_prev_close_off(self):
        bad = dict(self.quote, prev=110.0)            # 偏离 10% > 1%
        self.assertEqual(len(st._with_today_bar(bars(), bad)), 90)

    def test_no_merge_when_quote_not_today(self):
        stale = dict(self.quote, date="2026-10-20")
        self.assertEqual(len(st._with_today_bar(bars(), stale)), 90)

    def test_no_merge_when_bar_already_today(self):
        self.assertEqual(len(st._with_today_bar(bars(last_day=TODAY), self.quote)), 90)


class TrendScoreAkTests(unittest.TestCase):
    def test_ak_kline_scored_and_tagged(self):
        def fake_kline(symbol, days=120, diag=None):
            diag.update({"src": "AKShare/新浪hisdata", "volume_ok": True, "errors": []})
            return bars()

        indices = {"上证指数": {"price": 110.0, "prev": 100.0, "date": TODAY},
                   "创业板指": {"price": 110.0, "prev": 100.0, "date": TODAY},
                   "科创50": {"price": 110.0, "prev": 100.0, "date": TODAY}}
        with patch.object(st, "get_index_kline", side_effect=fake_kline):
            score, detail = st._trend_score(indices)
        self.assertEqual(score, 30)
        self.assertTrue(all("[AKShare/新浪hisdata]" in d for d in detail))

    def test_all_dead_reports_reason_in_detail(self):
        def fake_kline(symbol, days=120, diag=None):
            diag["errors"] = ["新浪:OSError", "东财:ValueError", "AK:RuntimeError"]
            return []

        with patch.object(st, "get_index_kline", side_effect=fake_kline):
            score, detail = st._trend_score({"上证指数": {"price": 110.0}})
        self.assertEqual(score, 0)
        self.assertIn("数据缺失(新浪:OSError;东财:ValueError;AK:RuntimeError)", detail[0])


class VolumeScoreTests(unittest.TestCase):
    def test_zero_volume_today_falls_back_to_yesterday(self):
        """腾讯日K/AK补的当日 bar volume=0 → 退到最近完整交易日，不把 0 当缩量。"""
        kl = bars(n=10, volume=1e10, last_day=TODAY)
        kl[-1]["volume"] = 0.0
        with patch.object(st, "get_index_kline", return_value=kl):
            _score, detail = st._volume_score()
        self.assertIn("昨日", detail)
        self.assertNotIn("缺失", detail)

    def test_all_zero_volume_is_missing(self):
        kl = bars(n=10, volume=0.0)
        with patch.object(st, "get_index_kline", return_value=kl):
            _score, detail = st._volume_score()
        self.assertIn("缺失", detail)


class IndicesAkTests(unittest.TestCase):
    def test_ak_spot_when_sina_dead(self):
        quotes = {name: {"price": 10.0, "prev": 9.0, "chg": 11.1, "date": TODAY}
                  for name in ("上证指数", "创业板指", "科创50")}
        with patch.object(st, "sina_get", side_effect=OSError("456")), \
             patch.object(st.time, "sleep"), \
             patch.object(st, "ak_call", return_value={"ok": True, "src": "AKShare/新浪指数快照",
                                                       "quotes": quotes}):
            diag = {}
            got = st.get_indices(diag=diag)
        self.assertEqual(set(got), set(quotes))
        self.assertIn("AKShare", diag["src"])

    def test_sina_partial_filled_by_ak(self):
        raw = ('var hq_str_sh000001="上证指数,100,99,100.5,101,98,0,0,1000,2000,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,'
               + TODAY + ',15:00:00,00";')
        with patch.object(st, "sina_get", return_value=raw.encode("gbk")), \
             patch.object(st.time, "sleep"), \
             patch.object(st, "ak_call", return_value={"ok": True, "src": "AKShare/新浪指数快照",
                                                       "quotes": {"创业板指": {"price": 10.0, "prev": 9.0},
                                                                  "科创50": {"price": 10.0, "prev": 9.0}}}):
            got = st.get_indices()
        self.assertEqual(len(got), 3)


class GateIntegrationTests(unittest.TestCase):
    def _patched_scores(self, trend, breadth, volume, external):
        return [
            patch.object(st, "_trend_score", return_value=trend),
            patch.object(st, "_breadth_score", return_value=breadth),
            patch.object(st, "_volume_score", return_value=volume),
            patch.object(st, "_external_score", return_value=external),
            patch.object(st, "get_indices", return_value={n: {"price": 10.0}
                                                          for n in ("上证指数", "创业板指", "科创50")}),
        ]

    def test_gate_valid_when_ak_covered(self):
        """AK 兜底成功后闸门必须给出确定等级，不再是 UNKNOWN。"""
        patches = self._patched_scores(
            (10, ["上证指数站上MA20✓[AKShare/新浪hisdata]"]),
            (23, ["涨3600/跌1900/平67(上涨65%得15分·AKShare/新浪全市场)", "涨停50/跌停5(净+45得12分)"]),
            (10, "平量下跌：昨日量比0.95(400亿股/折算日均)得6分"),
            (10, ["纳指-0.02%(3分·AKShare/新浪美股)", "英伟达-0.29%(2分·AKShare/新浪美股)"]),
        )
        for p in patches:
            p.start()
        try:
            st.market_score(breadth=(3600, 1900, 67, "AKShare/新浪全市场"))
        finally:
            for p in patches:
                p.stop()
        self.assertTrue(st.MARKET["data_ok"])
        self.assertIn(st.MARKET["state"], ("A", "B", "C", "D"))

    def test_gate_unknown_when_ak_also_dead(self):
        patches = self._patched_scores(
            (0, ["上证指数数据缺失(新浪:OSError;东财:ValueError;AK:RuntimeError)"]),
            (8, ["涨跌家数数据缺失(中性8分)"]),
            (10, "量能数据缺失(中性10分)"),
            (11, ["纳指缺失(中性6分)", "英伟达缺失(中性5分)"]),
        )
        for p in patches:
            p.start()
        try:
            st.market_score(breadth=(1, 1, 1, "占位"))
        finally:
            for p in patches:
                p.stop()
        self.assertFalse(st.MARKET["data_ok"])
        self.assertEqual(st.MARKET["state"], "UNKNOWN")
        joined = " ".join(st.MARKET["missing"])
        self.assertIn("AK:RuntimeError", joined)   # 缺失原因可追溯


if __name__ == "__main__":
    unittest.main(verbosity=2)
