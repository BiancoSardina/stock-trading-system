"""数据源自适应换源 + 失败记忆（2026-10-21 用户选定方案）离线契约。

设计：不拍死任何“首选”。某源失败一次 → 记进 source_health.json（含时间戳/次数/错误）
→ 冷却期内该源自动排到后面；一旦它再成功，立刻升回原位。AKShare 永远垫底。

实测背景（2026-10-21）：
  · 新浪日K三指数 0.32s 且含当日 bar；AK 2.18s 且末根是前一交易日 → AK 不能当首选
  · 东财 push2delay ulist 当天真的挂过（RemoteDisconnected）→ 需要“谁活着问谁”
本套件全离线：网络函数/子进程全打桩，数据目录指向临时目录，不碰生产 source_health.json。
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import short_term as st


def bars(n=90, close=100.0, last_day="2026-10-20"):
    return [{"day": f"2026-01-{(i % 28) + 1:02d}", "open": close, "high": close + 1,
             "low": close - 1, "close": close, "volume": 1e10} for i in range(n - 1)] + \
           [{"day": last_day, "open": close, "high": close + 1, "low": close - 1,
             "close": close, "volume": 1e10}]


class HealthBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.health_path = Path(self.tmp.name) / st.SRC_HEALTH_FILE
        self._patches = [
            patch.object(st, "data_path", lambda name: str(Path(self.tmp.name) / name)),
            patch.dict(os.environ, {}, clear=False),
        ]
        for p in self._patches:
            p.start()
        os.environ.pop("SRC_HEALTH_DISABLE", None)
        self.reset_health()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self.tmp.cleanup()

    def reset_health(self):
        st._SRC_HEALTH.clear()
        st._SRC_HEALTH_LOADED = False


class RegistryTests(HealthBase):
    def test_fail_puts_source_into_cooldown(self):
        st.mark_src_fail(st.SRC_SINA_KLINE, "456")
        self.assertTrue(st.src_cooldown(st.SRC_SINA_KLINE))
        rec = st._SRC_HEALTH[st.SRC_SINA_KLINE]
        self.assertEqual(rec["fails"], 1)
        self.assertIn("456", rec["last_error"])
        self.assertGreater(rec["fail_ts"], 0)

    def test_cooldown_expires_after_window(self):
        st.mark_src_fail(st.SRC_SINA_KLINE, "456")
        with patch.object(st, "SRC_COOLDOWN", 0):
            self.assertFalse(st.src_cooldown(st.SRC_SINA_KLINE))

    def test_success_promotes_back_immediately(self):
        st.mark_src_fail(st.SRC_SINA_KLINE, "456")
        st.mark_src_ok(st.SRC_SINA_KLINE)
        self.assertFalse(st.src_cooldown(st.SRC_SINA_KLINE))
        self.assertGreater(st._SRC_HEALTH[st.SRC_SINA_KLINE]["ok_ts"], 0)

    def test_fail_count_accumulates(self):
        st.mark_src_fail(st.SRC_EM_ULIST, "a")
        st.mark_src_fail(st.SRC_EM_ULIST, "b")
        self.assertEqual(st._SRC_HEALTH[st.SRC_EM_ULIST]["fails"], 2)
        self.assertEqual(st._SRC_HEALTH[st.SRC_EM_ULIST]["last_error"], "b")

    def test_memory_survives_new_process(self):
        """跨 cron 进程：写盘后清空内存再读，冷却状态仍在。"""
        st.mark_src_fail(st.SRC_EM_ULIST, "RemoteDisconnected")
        self.assertTrue(self.health_path.exists())
        saved = json.loads(self.health_path.read_text(encoding="utf-8"))
        self.assertIn(st.SRC_EM_ULIST, saved)
        self.reset_health()                      # 模拟新进程：内存清空
        self.assertTrue(st.src_cooldown(st.SRC_EM_ULIST))
        self.assertEqual(st._SRC_HEALTH[st.SRC_EM_ULIST]["fails"], 1)

    def test_disable_env_keeps_everything_healthy(self):
        st.mark_src_fail(st.SRC_SINA_KLINE, "456")
        with patch.dict(os.environ, {"SRC_HEALTH_DISABLE": "1"}):
            self.assertFalse(st.src_cooldown(st.SRC_SINA_KLINE))
            order = [n for n, _ in st.ordered_sources([("A", None), ("B", None)])]
        self.assertEqual(order, ["A", "B"])


class RetirementTests(HealthBase):
    """一直黑洞的源直接退役，别每轮陪它耗时间（2026-10-21 用户要求）。"""

    def test_three_consecutive_fails_retire_source(self):
        for _ in range(st.SRC_RETIRE_FAILS):
            st.mark_src_fail(st.SRC_EM_ULIST, "RemoteDisconnected")
        self.assertTrue(st.src_retired(st.SRC_EM_ULIST))
        self.assertTrue(st.src_skip(st.SRC_EM_ULIST))
        until = st._SRC_HEALTH[st.SRC_EM_ULIST]["retired_until"]
        self.assertGreater(until, time.time())

    def test_retired_source_not_queried(self):
        for _ in range(st.SRC_RETIRE_FAILS):
            st.mark_src_fail(st.SRC_SINA_KLINE, "456")
        with patch.object(st, "_sina_index_kline", side_effect=AssertionError("已停用不该再请求")), \
             patch.object(st, "_em_index_kline", return_value=bars()):
            diag = {}
            out = st.get_index_kline("sh000001", 90, diag=diag)
        self.assertEqual(len(out), 90)
        self.assertEqual(diag["src"], st.SRC_EM_KLINE)

    def test_retired_source_returns_after_window(self):
        for _ in range(st.SRC_RETIRE_FAILS):
            st.mark_src_fail(st.SRC_EM_KLINE, "empty")
        self.assertTrue(st.src_retired(st.SRC_EM_KLINE))
        with patch.object(st, "SRC_RETIRE_SEC", 0):     # 视作到期
            self.assertFalse(st.src_retired(st.SRC_EM_KLINE))
            order = [n for n, _ in st.ordered_sources([(st.SRC_SINA_KLINE, None),
                                                       (st.SRC_EM_KLINE, None)])]
        self.assertIn(st.SRC_EM_KLINE, order)

    def test_success_revives_and_clears_counter(self):
        for _ in range(st.SRC_RETIRE_FAILS):
            st.mark_src_fail(st.SRC_EM_ULIST, "x")
        st.mark_src_ok(st.SRC_EM_ULIST)
        rec = st._SRC_HEALTH[st.SRC_EM_ULIST]
        self.assertFalse(st.src_retired(st.SRC_EM_ULIST))
        self.assertEqual(rec["fails_consec"], 0)
        self.assertEqual(rec["retired_until"], 0)

    def test_all_retired_still_tries_instead_of_instant_missing(self):
        """全被停用时退回完整列表：宁可慢一次，也不能凭空判缺失。"""
        for name in (st.SRC_SINA_KLINE, st.SRC_EM_KLINE):
            for _ in range(st.SRC_RETIRE_FAILS):
                st.mark_src_fail(name, "x")
        with patch.object(st, "_sina_index_kline", return_value=bars()), \
             patch.object(st, "_em_index_kline", side_effect=AssertionError("不该轮到东财")):
            diag = {}
            out = st.get_index_kline("sh000001", 90, diag=diag)
        self.assertEqual(len(out), 90)

    def test_attempts_reduced_for_flaky_source(self):
        self.assertEqual(st.src_attempts(st.SRC_EM_US), 2)
        for _ in range(st.SRC_RETIRE_FAILS):
            st.mark_src_fail(st.SRC_EM_US, "x")
        self.assertEqual(st.src_attempts(st.SRC_EM_US), 1)

    def test_retire_disabled_by_env(self):
        with patch.object(st, "SRC_RETIRE_SEC", 0):
            for _ in range(st.SRC_RETIRE_FAILS + 2):
                st.mark_src_fail(st.SRC_EM_ULIST, "x")
            self.assertFalse(st.src_retired(st.SRC_EM_ULIST))

    def test_manual_retire_and_revive(self):
        """模拟 src_health.py retire/revive 的手工干预路径。"""
        st._load_src_health()
        rec = st._SRC_HEALTH.setdefault(st.SRC_EM_ULIST, {})
        rec["retired_until"] = time.time() + 3600
        st._save_src_health()
        self.assertTrue(st.src_retired(st.SRC_EM_ULIST))
        st.mark_src_ok(st.SRC_EM_ULIST)
        self.assertFalse(st.src_retired(st.SRC_EM_ULIST))

    def test_limit_counts_skipped_when_retired(self):
        for _ in range(st.SRC_RETIRE_FAILS):
            st.mark_src_fail(st.SRC_EM_ZTPOOL, "empty")
        with patch.object(st, "em_get", side_effect=AssertionError("已停用不该发请求")):
            zt, dt = st._limit_counts_via_em()
        self.assertEqual((zt, dt), (None, None))


class OrderingTests(HealthBase):
    def test_healthy_source_keeps_original_priority(self):
        order = [n for n, _ in st.ordered_sources([(st.SRC_SINA_KLINE, None),
                                                   (st.SRC_EM_KLINE, None), (st.SRC_AK, None)])]
        self.assertEqual(order, [st.SRC_SINA_KLINE, st.SRC_EM_KLINE, st.SRC_AK])

    def test_cooling_source_demoted(self):
        st.mark_src_fail(st.SRC_SINA_KLINE, "456")
        order = [n for n, _ in st.ordered_sources([(st.SRC_SINA_KLINE, None),
                                                   (st.SRC_EM_KLINE, None), (st.SRC_AK, None)])]
        self.assertEqual(order, [st.SRC_EM_KLINE, st.SRC_SINA_KLINE, st.SRC_AK])

    def test_akshare_always_last_even_if_others_cooling(self):
        st.mark_src_fail(st.SRC_SINA_KLINE, "456")
        st.mark_src_fail(st.SRC_EM_KLINE, "empty")
        order = [n for n, _ in st.ordered_sources([(st.SRC_SINA_KLINE, None),
                                                   (st.SRC_EM_KLINE, None), (st.SRC_AK, None)])]
        self.assertEqual(order[-1], st.SRC_AK)


class ChainIntegrationTests(HealthBase):
    def test_kline_skips_cooling_sina(self):
        st.mark_src_fail(st.SRC_SINA_KLINE, "456")
        with patch.object(st, "_sina_index_kline", side_effect=AssertionError("冷却期不该再问新浪")), \
             patch.object(st, "_em_index_kline", return_value=bars()):
            diag = {}
            out = st.get_index_kline("sh000001", 90, diag=diag)
        self.assertEqual(len(out), 90)
        self.assertEqual(diag["src"], st.SRC_EM_KLINE)

    def test_kline_failure_marks_source(self):
        with patch.object(st, "_sina_index_kline", side_effect=OSError("456")), \
             patch.object(st, "_em_index_kline", return_value=bars()), \
             patch.object(st.time, "sleep"):
            st.get_index_kline("sh000001", 90, diag={})
        self.assertTrue(st.src_cooldown(st.SRC_SINA_KLINE))

    def test_kline_success_clears_previous_failure(self):
        st.mark_src_fail(st.SRC_SINA_KLINE, "456")
        self.assertTrue(st.src_cooldown(st.SRC_SINA_KLINE))
        with patch.object(st, "_sina_index_kline", return_value=bars()), \
             patch.object(st, "_em_index_kline", return_value=bars()):
            # 新浪在冷却期 → 先问东财；再单独跑一次让新浪成功来验证“恢复即升回”
            st.get_index_kline("sh000001", 90, diag={})
        with patch.object(st.time, "sleep"), \
             patch.object(st, "src_cooldown", return_value=False), \
             patch.object(st, "_sina_index_kline", return_value=bars()):
            diag = {}
            st.get_index_kline("sh000001", 90, diag=diag)
        self.assertEqual(diag["src"], st.SRC_SINA_KLINE)
        self.assertFalse(st.src_cooldown(st.SRC_SINA_KLINE))

    def test_indices_prefers_sina_when_healthy(self):
        raw = ('var hq_str_sh000001="上证指数,100,99,100.5,101,98,0,0,1000,2000,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,'
               '2026-10-21,15:00:00,00";')
        with patch.object(st, "sina_get", return_value=raw.encode("gbk")), \
             patch.object(st, "ak_call", side_effect=AssertionError("不该走AK")):
            st.get_indices()
        self.assertFalse(st.src_cooldown(st.SRC_SINA_HQ))

    def test_indices_goes_ak_when_sina_cooling(self):
        st.mark_src_fail(st.SRC_SINA_HQ, "456")
        quotes = {n: {"price": 10.0, "prev": 9.0} for n in ("上证指数", "创业板指", "科创50")}
        with patch.object(st, "sina_get", side_effect=AssertionError("冷却期不该再问新浪")), \
             patch.object(st, "ak_call", return_value={"ok": True, "src": "AKShare/新浪指数快照",
                                                       "quotes": quotes}):
            got = st.get_indices()
        self.assertEqual(len(got), 3)

    def test_breadth_demotes_eastmoney_after_failure(self):
        st.mark_src_fail(st.SRC_EM_ULIST, "RemoteDisconnected")
        with patch.object(st, "_em_breadth_counts", side_effect=AssertionError("冷却期不该再问东财")), \
             patch.object(st, "_sina_breadth_counts", return_value=(3600, 1900, 67, "新浪全市场扫描")), \
             patch.object(st, "_ak_breadth_counts", side_effect=AssertionError("不该走AK")):
            _score, detail = st._breadth_score()
        self.assertIn("新浪全市场扫描", detail[0])

    def test_external_demotes_stale_source(self):
        st.mark_src_fail(st.SRC_EM_US, "empty reply")
        with patch.object(st, "em_get", side_effect=AssertionError("冷却期不该再问东财")), \
             patch.object(st, "_sina_us_change", side_effect=[0.82, 1.31]), \
             patch.object(st, "ak_call", side_effect=AssertionError("不该走AK")):
            score, detail = st._external_score()
        self.assertEqual(score, 8 + 9)
        self.assertTrue(all("·新浪" in d for d in detail))


if __name__ == "__main__":
    unittest.main(verbosity=2)
