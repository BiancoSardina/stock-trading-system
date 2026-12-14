"""Offline, prefix-only replay of real opening minute data. Never sends QQ."""
import argparse
import json
from pathlib import Path

from opening_signals import OpeningSignals

HEAT_FIXTURE = Path(__file__).resolve().parent / "tests/fixtures/opening_heat_20261211.json"


def replay(fixture, until="11:30", shares=1000):
    engine = OpeningSignals(fixture["groups"], reference_shares=shares)
    timeline = {}
    for code, stock in fixture["stocks"].items():
        for minute, price, volume, candle in stock["bars"]:
            if minute <= until:
                timeline.setdefault(minute, {})[code] = (stock, price, volume, candle)
    events = []
    highs = {}
    for minute, rows in sorted(timeline.items()):
        tracked = engine.tracking_codes()
        quotes = {}
        for code, (stock, price, volume, candle) in rows.items():
            highs[code] = max(highs.get(code, 0), candle[1] if candle else price, price)
            low = high = price
            quality = "snapshot"
            if code in tracked and candle:
                low, high, price, volume = candle
                quality = "minute"
            quotes[code] = dict(name=stock["name"], prev=stock["prev"], limit=stock["limit"],
                                price=price, volume=volume, high=high, low=low, session_high=highs[code],
                                baseline=None, ask=price, ask_proxy=True, ohlc_quality=quality,
                                pressures=stock["prior_highs"])
        events.extend(engine.process(minute, quotes))
    return events


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--fixture", type=Path, default=HEAT_FIXTURE)
    p.add_argument("--until", default="11:30")
    p.add_argument("--reference-shares", type=int, default=1000)
    args = p.parse_args()
    sample = json.loads(args.fixture.read_text(encoding="utf8"))
    print(sample["date"], "逐分钟冷启动回放；历史卖一缺失，末价代理，未投递QQ")
    for event in replay(sample, args.until, args.reference_shares):
        print(event["text"])
