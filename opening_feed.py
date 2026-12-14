"""Opening-session quote feed. Minute labels are right edges in Shanghai time."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
import math
from pathlib import Path
import re
import sqlite3
from statistics import median
import time
import urllib.request

from board_policy import is_main_board, sina_prefix
from runtime import data_path


HERE = Path(__file__).resolve().parent
QUOTE_URL = "https://qt.gtimg.cn/q="
BAR_URL = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
WORKERS = 8
BATCH = 76


def load_groups(industry_path=None, themes_path=None):
    industry = Path(data_path("industry_map.json"))
    with Path(industry_path or (industry if industry.is_file() else HERE / "industry_map.json")).open(encoding="utf-8") as f:
        sectors = json.load(f)["industries"]
    with Path(themes_path or HERE / "opening_themes.json").open(encoding="utf-8") as f:
        themes = json.load(f)["themes"]
    groups = {name: sector["stocks"] for name, sector in sectors.items()}
    if groups.keys() & themes.keys():
        raise ValueError("行业和细分题材同名")
    groups.update(themes)
    return {name: members for name, raw in groups.items()
            if len(members := list(dict.fromkeys(
                code for code in raw if re.fullmatch(r"\d{6}", code) and is_main_board(code)
            ))) >= 2}


def _read(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/",
    })
    with urllib.request.urlopen(req, timeout=3) as response:
        return response.read()


def _bars(symbol, scale, count):
    return json.loads(_read(f"{BAR_URL}?symbol={symbol}&scale={scale}&ma=no&datalen={count}"))


def _daily(code):
    return _bars(sina_prefix(code) + code, 240, 65)


def _quote(fields, day):
    if len(fields) <= 48:
        return None
    name, code = fields[1:3]
    stamp = fields[30]
    if (not re.fullmatch(r"\d{14}", stamp) or stamp[:8] != day.replace("-", "")
            or not is_main_board(code) or "ST" in name.upper() or "退" in name
            or name.upper().startswith(("N", "C"))):
        return None
    price, prev = float(fields[3]), float(fields[4])
    ask = float(fields[19] or 0)
    limit = Decimal(fields[47])
    down = Decimal(fields[48])
    # Require the provider's actual daily bands, including cent rounding.
    # IPO/no-limit and abnormal trading days cannot fall back to an assumed band.
    ref = Decimal(fields[4])
    expected = tuple((ref * k).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
                     for k in (Decimal("1.1"), Decimal(".9")))
    if (limit, down) != expected or not 0 < down <= price <= float(limit) + 1e-8:
        return None
    shares = int(fields[36]) * 100  # Tencent quotes report cumulative board lots.
    if not math.isfinite(ask) or not shares or prev <= 0:
        return None
    return {"code": code, "name": name, "date": day, "time": f"{stamp[8:10]}:{stamp[10:12]}:{stamp[12:]}",
            "price": price, "prev": prev, "ask": ask if ask > 0 and int(fields[20] or 0) > 0 else None,
            "limit": float(limit), "session_high": float(fields[33]), "total_volume": shares}


def _batch(day_codes):
    day, codes = day_codes
    symbols = ",".join(sina_prefix(c) + c for c in codes)
    try:
        text = _read(QUOTE_URL + symbols).decode("gb18030")
    except (OSError, UnicodeError):
        return {}
    out = {}
    for raw in re.findall(r'v_(?:sh|sz)\d{6}="([^"]*)"', text):
        try:
            item = _quote(raw.split("~"), day)
            if item and item["code"] in codes:
                out[item["code"]] = item
        except (ArithmeticError, ValueError):
            continue
    return out


def _seconds(hms):
    hh, mm, ss = map(int, hms.split(":"))
    return hh * 3600 + mm * 60 + ss


def _history(rows, day):
    if not isinstance(rows, list):
        return []
    bars = [b for b in rows if str(b.get("day", ""))[:10] < day]
    if len(bars) < 6:
        return []
    days = [b["day"][:10] for b in bars]
    if days != sorted(set(days)):
        return []
    return bars


class OpeningFeed:
    """Public APIs: prepare, poll, track, refresh and close. No outbound notifications."""

    def __init__(self, day, groups, state_dir):
        self.day = date.fromisoformat(str(day)).isoformat()
        self.groups = groups
        self.codes = list(dict.fromkeys(code for members in groups.values() for code in members))
        self.root = Path(state_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / (self.day + ".sqlite"))
        self.db.execute("CREATE TABLE IF NOT EXISTS minutes "
                        "(minute TEXT, code TEXT, volume INTEGER, PRIMARY KEY(minute, code))")
        self.pool = ThreadPoolExecutor(max_workers=WORKERS)
        self.previous = {}
        self.tracked = set()
        self.last_minute = None
        self.history = {}
        self.sessions = []
        self.stats = {}
        self.context = {group: "疑似启动（前三日历史待核）" for group in groups}
        self.baselines = {}
        self.history_attempts = set()
        self._load_baselines()

    def close(self):
        self.pool.shutdown(wait=True)
        self.db.close()

    def _load_baselines(self):
        # Use the last three recorded trading dates, never today or later files.
        paths = sorted((p for p in self.root.glob("????-??-??.sqlite") if p.stem < self.day),
                       reverse=True)
        totals = {}
        sessions = 0
        for path in paths:
            if (date.fromisoformat(self.day) - date.fromisoformat(path.stem)).days > 16:
                continue
            conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
            try:
                if not conn.execute("SELECT 1 FROM minutes LIMIT 1").fetchone():
                    continue
                for minute, code, volume in conn.execute("SELECT minute,code,volume FROM minutes"):
                    count, size = totals.get((minute, code), (0, 0))
                    totals[(minute, code)] = count + 1, size + volume
                sessions += 1
            finally:
                conn.close()
            if sessions == 3:
                break
        self.baselines = {k: s / n for k, (n, s) in totals.items() if n >= 2 and s > 0}

    def _cached_history(self, code):
        root = Path(data_path("daily_history"))
        for folder in self.cache_dirs:
            files = sorted((root / folder).glob(code + "_*.json"))
            for path in files:
                try:
                    with path.open(encoding="utf-8") as stream:
                        data = json.load(stream)
                    if data.get("schema") == "completed-daily/v1":
                        bars = _history(data.get("bars"), self.day)
                        if bars and bars[-1]["day"][:10] == self.sessions[-1]:
                            return bars
                except (OSError, ValueError, TypeError, KeyError):
                    continue
        return None

    def _fetch_prior(self, code):
        try:
            bars = _history(_daily(code), self.day)
            if bars and [r["day"][:10] for r in bars[-4:]] == self.sessions:
                return bars
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None

    def prepare(self, seconds=130):
        """Load three prior sessions for sector context; premarket deadline takes precedence."""
        if seconds <= 0:
            return
        deadline = time.monotonic() + seconds
        try:
            index = _history(_bars("sh000001", 240, 9), self.day)
            if len(index) < 4:
                return
            self.sessions = [r["day"][:10] for r in index[-4:]]
        except (OSError, ValueError, TypeError, KeyError):
            return
        # Recent completed daily caches can lack yesterday's bar. Require all four dates.
        cache_root = Path(data_path("daily_history"))
        self.cache_dirs = sorted((p.name for p in cache_root.glob("????-??-??")
                                  if p.name <= self.day), reverse=True)[:2]
        reps = list(dict.fromkeys(c for i in range(8) for g in self.groups.values()
                                  for c in g[i:i + 1]))
        for offset in range(0, len(reps), WORKERS):
            if time.monotonic() + 4 >= deadline:
                break
            batch = reps[offset:offset + WORKERS]
            def load(c):
                bars = self._cached_history(c) or self._fetch_prior(c)
                return c, bars
            self.history.update((c, bars) for c, bars in self.pool.map(load, batch) if bars)
        for group, members in self.groups.items():
            sample = [self.history[c] for c in members[:8] if c in self.history
                      and [r["day"][:10] for r in self.history[c][-4:]] == self.sessions]
            if len(sample) < max(2, math.ceil(len(members[:8]) * .6)):
                continue
            medians = []
            for i in range(-3, 0):
                changes = [100 * (float(b[i]["close"]) / float(b[i - 1]["close"]) - 1)
                           for b in sample if float(b[i - 1]["close"]) > 0]
                if changes:
                    medians.append(median(changes))
            if len(medians) == 3:
                tag = "近期已有联动，延续待核" if medians[-1] >= 2 or sum(medians) >= 4 else "疑似启动"
                self.context[group] = f"{tag}（盘前{len(sample)}股样本近三日中位涨幅" + ",".join(
                    f"{x:+.1f}%" for x in medians) + "）"

    def track(self, codes):
        if isinstance(codes, str):
            codes = [codes]
        self.tracked.update(c for c in codes if c in self.codes)

    def refresh(self, codes):
        if isinstance(codes, str):
            codes = [codes]
        codes = list(codes)
        jobs = [(self.day, codes[i:i + BATCH]) for i in range(0, len(codes), BATCH)]
        out = {}
        for group in self.pool.map(_batch, jobs):
            out.update(group)
        return out

    def _minute_bar(self, code_minute):
        code, minute = code_minute
        try:
            rows = _bars(sina_prefix(code) + code, 1, 4)
            stamp = self.day + " " + minute + ":00"
            for row in rows:
                if row["day"] == stamp:
                    low, high, close, vol = (float(row[k]) for k in ("low", "high", "close", "volume"))
                    if 0 < low <= close <= high and vol >= 0:
                        return code, (low, high, close, vol)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return code, None

    def poll(self, minute):
        """Sample within 20s of the minute edge. Never smear a cumulative delta across a gap."""
        if not "09:30" <= minute <= "11:30" or (self.last_minute and minute <= self.last_minute):
            return {}
        requested = self.codes if minute <= "10:30" else list(self.tracked)
        snapshot = self.refresh(requested)
        edge = _seconds(minute + ":00")
        observed = {}
        quotes = {}
        for code, x in snapshot.items():
            sec = _seconds(x["time"])
            if not edge - 6 <= sec <= edge + 20:
                continue
            # Only use quotes on this edge; never accept stale data from a previous minute cycle.
            observed[code] = (sec, x["total_volume"])
            before = self.previous.get(code)
            if (not before or self.last_minute is None or _seconds(self.last_minute + ":00") != edge - 60
                    or sec <= before[0] or x["total_volume"] < before[1]):
                continue
            vol = x["total_volume"] - before[1]
            quotes[code] = dict(x, volume=vol, low=x["price"], high=x["price"],
                                baseline=self.baselines.get((minute, code)), ohlc_quality="snapshot")
        self.previous, self.last_minute = observed, minute
        active = self.tracked.intersection(quotes)
        for code, bar in self.pool.map(self._minute_bar, [(c, minute) for c in active]):
            if bar:
                low, high, close, vol = bar
                quotes[code].update(price=close, low=low, high=high, volume=vol, ohlc_quality="minute")
        # Pull historical highs only for tracked names missing premarket coverage.
        pending = [c for c in active if c not in self.history and c not in self.history_attempts]
        if self.sessions and pending:
            for c, bars in zip(pending, self.pool.map(self._fetch_prior, pending)):
                self.history_attempts.add(c)
                if bars:
                    self.history[c] = bars
        records = []
        for c, x in quotes.items():
            bars = self.history.get(c)
            if bars and abs(float(bars[-1]["close"]) / x["prev"] - 1) < .005:
                x["pressures"] = sorted({float(b["high"]) for b in bars[-60:]})
            else:
                x["pressures"] = []
            records.append((minute, c, x["volume"]))
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO minutes VALUES(?,?,?)", records)
        self.stats = {"minute": minute, "requested": len(requested), "received": len(snapshot),
                      "on_edge": len(observed), "contiguous": len(quotes), "minute_bars": sum(
                          q["ohlc_quality"] == "minute" for q in quotes.values()),
                      "prior_volume": sum(q["baseline"] is not None for q in quotes.values())}
        return quotes
