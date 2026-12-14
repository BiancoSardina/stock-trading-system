"""Opening alerts, historical cutoffs, delivery guardrails and first-pullback reachability."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from opening_feed import OpeningFeed
from opening_monitor import SH, connect, deliver, render
from opening_replay import HEAT_FIXTURE, replay
from opening_signals import OpeningSignals


class OpeningTests(unittest.TestCase):
    def setUp(self):
        self.engine = OpeningSignals({"测试行业": ["600001", "600002"]})

    def minute(self, at, price, high, low, vol, **extra):
        quote = dict(name="候选", price=price, prev=10, limit=11, ask=price, volume=vol,
                     baseline=100, high=high, low=low, ohlc_quality="minute", **extra)
        anchor = dict(quote, name="同伴", price=10.25, ask=10.26, high=10.26, low=10.22)
        return self.engine.process(at, {"600001": quote, "600002": anchor})

    def qualified(self):
        self.assertEqual(self.minute("09:31", 10.3, 10.31, 10.2, 300)[0]["kind"], "link")
        self.minute("09:32", 10.8, 10.82, 10.3, 420)
        self.minute("09:33", 10.46, 10.70, 10.45, 180)
        self.minute("09:34", 10.43, 10.47, 10.42, 120)
        return self.minute("09:35", 10.50, 10.52, 10.43, 200)[0]

    def test_first_pullback_and_restart(self):
        event = self.qualified()
        self.assertEqual((event["kind"], event["stop"], event["entry_low"]), ("pullback", 10.41, 10.48))
        self.assertGreaterEqual(event["entry_high"], 10.50)
        self.assertGreaterEqual(event["net_rr"], 1.5)
        state = json.loads(json.dumps(self.engine.dump()))
        self.engine = OpeningSignals(self.engine.groups)
        self.engine.restore(state)
        self.assertEqual(self.minute("09:35", 10.50, 10.52, 10.43, 200), [])
        self.assertEqual(self.minute("09:36", 10.44, 10.52, 10.4, 250)[0]["kind"], "invalid")
        self.assertEqual(self.minute("09:37", 10.52, 10.56, 10.44, 300), [])

    def test_real_heat_replay(self):
        fixture = json.loads(HEAT_FIXTURE.read_text(encoding="utf8"))
        self.assertEqual(replay(fixture, "09:33"), [])
        events = replay(fixture)
        self.assertEqual([(e["minute"], e["code"], e["kind"]) for e in events],
                         [("09:34", "605011", "link"), ("09:43", "605011", "missed")])
        self.assertEqual(events[:1], replay(fixture, "09:34"))
        self.assertEqual(events[0]["price"], 14.90)
        self.assertFalse(any(e["tradeable_verified"] for e in events))
        fixture["stocks"]["605011"]["bars"][4][3] = None
        self.assertEqual(replay(fixture)[1]["kind"], "invalid")

    def test_send_time_quote_and_deduplication(self):
        event = self.qualified()
        clock = datetime(2026, 12, 11, 9, 35, tzinfo=SH)
        stock = dict(date="2026-12-11", time="09:35:01", price=10.50, ask=10.51, limit=11)
        quotes = {"600001": stock, "600002": dict(stock, price=10.25)}
        current = clock + timedelta(seconds=5)
        self.assertEqual(render(event, quotes, current, clock)[1], "live")
        for changes in [dict(ask=10.99), dict(time="09:34:20"), dict(session_high=11)]:
            self.assertEqual(render(event, dict(quotes, **{"600001": dict(stock, **changes)}),
                                    current, clock)[1], "missed")
        self.assertEqual(render(event, {}, current+timedelta(minutes=1), clock)[1], "delayed")
        with tempfile.TemporaryDirectory() as root, patch("opening_monitor.now", return_value=current), \
                patch("qq_send.send_report", side_effect=[False, True]) as send:
            path = Path(root) / "events.sqlite"
            db = connect(path)
            try:
                with db:
                    db.execute("INSERT INTO alerts(body,status) VALUES (?,'pending')", (json.dumps(event),))
                feed = Mock()
                feed.refresh.return_value = quotes
                for _ in range(3):
                    deliver(path, feed, "2026-12-11", False)
                self.assertEqual(send.call_count, 2)
                self.assertEqual(db.execute("SELECT status FROM alerts").fetchone()[0], "sent:live")
            finally:
                db.close()

    def test_feed_uses_consecutive_same_day_snapshots(self):
        with tempfile.TemporaryDirectory() as root:
            feed = OpeningFeed("2026-12-11", {"板块": ["600001", "600002"]}, root)
            quote = dict(code="600001", name="候选", date=feed.day, price=10.5,
                         prev=10, limit=11, ask=10.51)
            def sample(at, stamp, total):
                snapshot = {"600001": dict(quote, time=stamp, total_volume=total)}
                with patch.object(feed, "refresh", return_value=snapshot):
                    return feed.poll(at)
            try:
                self.assertEqual(sample("09:30", "09:30:01", 1000), {})
                self.assertEqual(sample("09:31", "09:31:01", 1400)["600001"]["volume"], 400)
                self.assertEqual(sample("09:32", "09:31:10", 1410), {})
                self.assertEqual(sample("09:33", "09:33:01", 2300), {})
                feed.track("600001")
                with patch.object(feed, "_minute_bar", return_value=("600001", (10.45, 10.58, 10.50, 175))):
                    q = sample("09:34", "09:34:00", 2500)["600001"]
                self.assertEqual((q["volume"], q["low"], q["ohlc_quality"]), (175, 10.45, "minute"))
            finally:
                feed.close()


if __name__ == "__main__":
    unittest.main()
