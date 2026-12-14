#!/usr/bin/env python3
"""Run one Shanghai opening session. Start at 09:25; direct QQ uses the Hermes bot."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3
import sys
import time

from opening_feed import OpeningFeed, load_groups
from opening_signals import OpeningSignals
from runtime import DATA_DIR, _lock_stream, _unlock_stream

SH = timezone(timedelta(hours=8))


def now():
    return datetime.now(SH)


@contextmanager
def session_lock(root):
    with (root / "monitor.guard").open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        _lock_stream(stream)
        try:
            yield
        finally:
            stream.seek(0)
            _unlock_stream(stream)


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.execute("CREATE TABLE IF NOT EXISTS checkpoint (id INTEGER PRIMARY KEY, body TEXT)")
    db.execute("""CREATE TABLE IF NOT EXISTS alerts
                  (id INTEGER PRIMARY KEY, body TEXT NOT NULL, status TEXT NOT NULL, detail TEXT)""")
    return db


def fresh_quote(quote, current):
    if not quote or quote.get("date") != current.date().isoformat():
        return False
    stamp = datetime.fromisoformat(quote["date"] + " " + quote["time"]).replace(tzinfo=SH)
    return 0 <= (current - stamp).total_seconds() <= 20


def render(event, quotes, current, signal):
    header = f"{signal:%Y-%m-%d} 行情 {signal:%H:%M} · 发送前 {current:%H:%M:%S}"
    title = f"{event['group']} {event['name']}（{event['code']}）"
    if (current - signal).total_seconds() >= 60:
        return f"{header}\n延迟记录｜{title}，原信号已过时。", "delayed"
    if event["kind"] in ("link", "pullback"):
        latest = quotes.get(event["code"])
        anchor = quotes.get(event["anchor"])
        if (not fresh_quote(anchor, current) or anchor["price"] <= event["anchor_floor"] or
                (event["anchor_was_locked"] and anchor["price"] <= anchor["limit"] * .985)):
            return f"{header}\n观察取消｜{title}，联动同伴行情过期或已走弱。", "missed"
        ask = latest.get("ask") if fresh_quote(latest, current) else None
        if not ask or max(ask, latest["price"], latest.get("session_high", 0)) >= latest["limit"]:
            return f"{header}\n已错过｜{title}，发送前缺少新鲜可用卖一或已触及涨停。", "missed"
        if latest["price"] <= event.get("stop", event["platform"]):
            return f"{header}\n观察取消｜{title}，最新价已触及失效位。", "missed"
        if event["kind"] == "pullback" and not event["entry_low"] <= ask <= event["entry_high"]:
            return f"{header}\n区间已错过｜{title}，最新卖一 {ask:.2f}，需要重新观察。", "missed"
        return f"{header}\n{event['text']}\n复核行情 {latest['time']}，最新卖一 {ask:.2f}", "live"
    return header + "\n" + event["text"], "notice"


def deliver(path, feed, day, preview):
    """One serialized consumer. Claim before network I/O; unknown delivery is not replayed."""
    from qq_send import send_report
    db = connect(path)
    try:
        for ident, raw in db.execute("SELECT id,body FROM alerts WHERE status='pending' ORDER BY id").fetchall():
            event = json.loads(raw)
            signal = datetime.fromisoformat(day + " " + event["minute"]).replace(tzinfo=SH)
            latest = {}
            if event["kind"] in ("link", "pullback") and (now() - signal).total_seconds() < 60:
                latest = feed.refresh([event["code"], event["anchor"]])
            message, validity = render(event, latest, now(), signal)
            with db:
                db.execute("UPDATE alerts SET status='sending',detail=? WHERE id=?", (message, ident))
            try:
                if preview:
                    print(message, flush=True)
                elif not send_report(message):
                    # Token acquisition failed before sending. Allow another attempt next minute.
                    with db:
                        db.execute("UPDATE alerts SET status='pending' WHERE id=?", (ident,))
                    return
                status = ("preview:" if preview else "sent:") + validity
            except Exception as exc:
                status = "unconfirmed"
                print(f"QQ送达待核 #{ident}: {exc}", file=sys.stderr, flush=True)
            with db:
                db.execute("UPDATE alerts SET status=? WHERE id=?", (status, ident))
    finally:
        db.close()


def run(root, shares, preview=False):
    start = now()
    if start.weekday() >= 5 or not "09:25" <= start.strftime("%H:%M") <= "11:30":
        return
    day = start.date().isoformat()
    if not preview and not os.getenv("QQ_TARGET_OPENID"):
        raise RuntimeError("开盘提醒需要配置 QQ_TARGET_OPENID")
    root.mkdir(parents=True, exist_ok=True)
    with session_lock(root):
        groups = load_groups()
        path = root / f"events-{day}.sqlite"
        db = connect(path)
        feed = OpeningFeed(day, groups, root)
        try:
            opening = start.replace(hour=9, minute=30, second=0, microsecond=0)
            feed.prepare(seconds=min(180, max(0, (opening - now()).total_seconds() - 12)))
            engine = OpeningSignals(groups, feed.context, reference_shares=shares)
            checkpoint = db.execute("SELECT body FROM checkpoint WHERE id=1").fetchone()
            if checkpoint:
                saved = json.loads(checkpoint[0])
                engine.restore(saved["signals"])
                engine.context = saved["context"]
                feed.sessions = saved["sessions"]
                feed.last_minute = saved["minute"]
                feed.previous = saved["previous"]
                feed.track(engine.tracking_codes())
            with ThreadPoolExecutor(max_workers=1) as sender:
                pending = None
                for offset in range(121):
                    edge = opening + timedelta(minutes=offset)
                    remaining = (edge + timedelta(seconds=2) - now()).total_seconds()
                    if remaining < -18:
                        continue
                    if remaining > 0:
                        time.sleep(remaining)
                    minute = edge.strftime("%H:%M")
                    if feed.last_minute and minute <= feed.last_minute:
                        continue
                    quotes = feed.poll(minute)
                    events = engine.process(minute, quotes)
                    feed.tracked.clear()
                    feed.track(engine.tracking_codes())
                    with db:
                        db.execute("INSERT OR REPLACE INTO checkpoint VALUES (1,?)",
                                   (json.dumps(dict(signals=engine.dump(), minute=minute,
                                                    previous=feed.previous, sessions=feed.sessions,
                                                    context=engine.context), ensure_ascii=False),))
                        db.executemany("INSERT INTO alerts(body,status) VALUES (?,'pending')",
                                       [(json.dumps(e, ensure_ascii=False),) for e in events])
                    print(json.dumps(feed.stats, ensure_ascii=False), flush=True)
                    if pending is None or pending.done():
                        if pending:
                            pending.result()
                        pending = sender.submit(deliver, path, feed, day, preview)
                if pending:
                    pending.result()
                deliver(path, feed, day, preview)
            unresolved = db.execute("SELECT COUNT(*) FROM alerts WHERE status IN ('pending','sending','unconfirmed')").fetchone()[0]
            if unresolved:
                raise RuntimeError(f"{unresolved} 条QQ回执待核，见 {path}")
        finally:
            feed.close()
            db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="用独立状态目录，仅输出消息")
    parser.add_argument("--reference-shares", type=int, default=1000, help="仅用于费用测算")
    args = parser.parse_args()
    preview = args.dry_run or bool(os.getenv("QQ_SEND_DISABLE"))
    run(DATA_DIR / ("opening_monitor_preview" if preview else "opening_monitor_data"),
        args.reference_shares, preview)


if __name__ == "__main__":
    main()
