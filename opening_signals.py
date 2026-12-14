"""Point-in-time rules shared by the opening monitor and its minute replay.

All prices belong to the completed minute supplied by the caller. Volumes are
shares traded *in that minute*. A replay may explicitly mark a last-price
proxy when a historical order book is unavailable.
"""
from copy import deepcopy
from math import isfinite
from statistics import median

from entry_policy import MIN_NET_RR, economics
from paper_execution import SLIPPAGE


MIN_GAIN = 0.02
VOLUME_RATIO = 1.5
MIN_DIP = 0.005
REQUIRED_RR = max(1.5, MIN_NET_RR)


def _number(value):
    try:
        value = float(value)
        return value if isfinite(value) and value > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _cents(value):
    return int(round(float(value) * 100))


def _offer(q):
    """A locked board is a sector anchor, never a fillable candidate."""
    price, limit = _number(q.get("price")), _number(q.get("limit"))
    ask = _number(q.get("ask"))
    if not ask and q.get("ask_proxy") and _number(q.get("volume")):
        ask = price
    return ask if 0 < ask < limit and 0 < price < limit and _number(q.get("session_high")) < limit else None


def _net_ceiling(code, trigger, stop, pressure, shares):
    """Search real exchange ticks using the repository's per-order fee model."""
    low, high = _cents(trigger), _cents(pressure) - 1
    best = None
    while low <= high:
        middle = (low + high) // 2
        result = economics(code, middle / 100, stop, pressure, shares)
        if (result["net_rr"] or 0) >= REQUIRED_RR:
            best = middle / 100
            low = middle + 1
        else:
            high = middle - 1
    return best


class OpeningSignals:
    def __init__(self, groups, context=None, *, reference_shares=1000):
        if not isinstance(reference_shares, int) or reference_shares <= 0 or reference_shares % 100:
            raise ValueError("费用测算数量须为100股的正整数倍")
        self.groups = {name: tuple(dict.fromkeys(codes)) for name, codes in groups.items()}
        self.context = context or {}
        self.shares = reference_shares
        self.last = -1
        self.history = {}
        self.impulses = {}
        self.tracks = {}

    def dump(self):
        return deepcopy({"last": self.last, "history": self.history,
                         "impulses": self.impulses, "tracks": self.tracks})

    def restore(self, payload):
        self.last = int(payload["last"])
        self.history = deepcopy(payload["history"])
        self.impulses = deepcopy(payload["impulses"])
        self.tracks = deepcopy(payload["tracks"])

    def tracking_codes(self):
        return {code for t in self.tracks.values() if t["phase"] != "done"
                for code in t["members"]}

    def _emit(self, kind, group, minute, t, detail, **extra):
        label = {"link": "开盘板块联动", "pullback": "首次回踩确认",
                 "invalid": "首踩观察失效", "missed": "本次首踩已错过"}[kind]
        prefix = f"{label}｜{group}｜{t['name']}（{t['code']}）｜行情 {minute}"
        if t["proxy"]:
            detail += "。回放使用分钟末价代理，无法核实当时卖一、成交和分钟内全部路径"
        return dict(kind=kind, group=group, minute=minute, code=t["code"], name=t["name"],
                    members=list(t["members"]), leader=t["leader"], limit=t["limit"],
                    anchor=t["anchor"], anchor_floor=t["anchor_floor"],
                    anchor_was_locked=t["anchor_was_locked"], platform=t["support"],
                    tradeable_verified=not t["proxy"], text=prefix + "\n" + detail, **extra)

    def _finish(self, kind, group, minute, t, detail, **extra):
        t["phase"] = "done"
        return self._emit(kind, group, minute, t, detail,
                          stop=t.get("stop", t["support"]), **extra)

    def _remember(self, clock, quotes, discover):
        for code, q in quotes.items():
            hist = self.history.get(code, [])
            if hist and hist[-1][0] != clock - 1:
                hist = []
            price, prev = _number(q.get("price")), _number(q.get("prev"))
            if not price or not prev:
                continue
            vol = _number(q.get("volume"))
            seed = self.impulses.get(code)
            if seed and clock - seed["at"] > 3:
                del self.impulses[code]
                seed = None
            if (discover and seed is None and price >= prev * (1 + MIN_GAIN)
                    and vol and (hist or clock <= 571)):
                baseline = _number(q.get("baseline"))
                local = median([x[2] for x in hist]) if len(hist) >= 2 else 0
                normal = baseline or local
                platform = max([prev] + [x[1] for x in hist])
                if normal and vol >= normal * VOLUME_RATIO and price > platform:
                    self.impulses[code] = dict(at=clock, platform=platform, peak=price,
                                               volume=vol, historical=bool(baseline), dipped=False)
            elif seed and clock - seed["at"] <= 3:
                # A leading stock can already have pulled back before its peer arrives.
                if min(price, _number(q.get("low")) or price) <= seed["peak"] * (1 - MIN_DIP):
                    seed["dipped"] = True
                seed["peak"] = max(seed["peak"], _number(q.get("high")) or price)
            self.history[code] = (hist + [[clock, price, vol]])[-3:]

    def _discover(self, clock, minute, quotes):
        events = []
        taken = {t["code"] for t in self.tracks.values()}
        # Prefer the smaller (more specific) constituent group for overlapping themes.
        for group, codes in sorted(self.groups.items(), key=lambda item: (len(item[1]), item[0])):
            if group in self.tracks or self.context.get(group, "").startswith("近期已有联动"):
                continue
            front = []
            for c in codes:
                seed, q = self.impulses.get(c), quotes.get(c)
                if not seed or not q or clock - seed["at"] > 3:
                    continue
                history = self.history.get(c, [])
                if len(history) < min(3, clock - seed["at"] + 1):
                    continue
                if _number(q.get("price")) < max(seed["platform"], _number(q.get("prev")) * 1.015):
                    continue
                front.append(c)
            if len(front) < 2 or not any(self.impulses[c]["at"] == clock for c in front):
                continue
            front.sort(key=lambda c: (self.impulses[c]["at"],
                                      -quotes[c]["price"] / quotes[c]["prev"], c))
            # Never promote an arbitrary laggard simply because the leader became locked.
            candidate = next((c for c in front if _offer(quotes[c]) and not self.impulses[c]["dipped"]), None)
            if not candidate or candidate in taken:
                continue
            q, seed = quotes[candidate], self.impulses[candidate]
            leader = front[0]
            anchor = next(c for c in front if c != candidate)
            t = dict(code=candidate, name=q["name"], leader=leader, anchor=anchor,
                     anchor_floor=self.impulses[anchor]["platform"],
                     anchor_was_locked=quotes[anchor]["price"] >= quotes[anchor]["limit"],
                     members=front, limit=q["limit"], support=seed["platform"],
                     peak=max(seed["peak"], _number(q.get("high")) or q["price"]),
                     impulse_volume=seed["volume"], phase="rising",
                     proxy=bool(q.get("ask_proxy")), last_price=q["price"])
            self.tracks[group] = t
            taken.add(candidate)
            basis = "历史同分钟量" if all(self.impulses[c]["historical"] for c in front) else "当日短窗量，疑似联动"
            names = "、".join(
                f"{quotes[c]['name']}({c})" + (" 已触板" if quotes[c]["price"] >= quotes[c]["limit"] else "")
                for c in front[:4])
            events.append(self._emit("link", group, minute, t,
                f"{self.context.get(group, '疑似启动')}；{basis}。前排 {names}。"
                f"跟踪 {q['name']}，末价 {q['price']:.2f}，"
                f"观察首次缩量回踩，跌回 {t['support']:.2f} 取消",
                ask=_offer(q), price=q["price"], support=t["support"]))
        return events

    def _advance(self, group, minute, quotes, gap):
        t = self.tracks[group]
        code = t["code"]
        q, anchor = quotes.get(code), quotes.get(t["anchor"])
        if gap or not q or not anchor:
            return self._finish("invalid", group, minute, t, "连续分钟行情缺失，无法核实首次回踩")
        if (q.get("ohlc_quality") != "minute" or
                not all(_number(q.get(field)) for field in ("low", "high"))):
            return self._finish("invalid", group, minute, t, "缺少连续分钟高低价，无法核实期间是否跌破支撑")
        price = q["price"]
        low, high = _number(q.get("low")) or price, _number(q.get("high")) or price
        vol = _number(q.get("volume"))
        if _number(anchor.get("limit")) and anchor["price"] >= anchor["limit"]:
            t["anchor_was_locked"] = True
        if (anchor["price"] <= t["anchor_floor"] or
                (t["anchor_was_locked"] and anchor["price"] <= anchor["limit"] * .985)):
            return self._finish("invalid", group, minute, t, "联动同伴跌回启动平台或开板后明显走弱")
        floor = t.get("stop", t["support"])
        if low <= floor:
            return self._finish("invalid", group, minute, t, f"触及结构失效价 {floor:.2f}")
        if t["phase"] == "qualified":
            if high >= t["pressure"]:
                return self._finish("missed", group, minute, t, "已触及参考压力，原低吸区间到期")
            return None
        if max(high, _number(q.get("session_high"))) >= t["limit"]:
            return self._finish("missed", group, minute, t, "已触及涨停，首轮跟踪结束")
        if not vol:
            return None
        previous_close, t["last_price"] = t["last_price"], price
        if t["phase"] == "rising":
            if price >= previous_close or price > t["peak"] * (1 - MIN_DIP):
                if high >= t["peak"]:
                    t["impulse_volume"] = max(t["impulse_volume"], vol)
                t["peak"] = max(t["peak"], high)
                return None
            # Peak and trough of the same bar have unknown ordering.
            if high > t["peak"]:
                return self._finish("missed", group, minute, t, "同一分钟创新高又明显回落，先后次序待核")
            t.update(phase="pulling", trough=low, turn_high=high, min_volume=vol)
            return None

        # Confirm only against levels established at the *previous* minute.
        # An outside bar could hit a new low after its recovery.
        if price <= t["turn_high"]:
            t.update(trough=min(t["trough"], low), turn_high=high,
                     min_volume=min(t["min_volume"], vol))
            return None
        if low < t["trough"]:
            return self._finish("missed", group, minute, t, "同一分钟创新低又反弹，首踩时序待核")
        if t["min_volume"] >= t["impulse_volume"]:
            return self._finish("missed", group, minute, t, "首次回踩未见缩量")
        relatives = [quotes[c]["price"] / quotes[c]["prev"] for c in self.groups[group]
                     if c in quotes and _number(quotes[c].get("prev"))]
        if len(relatives) >= 5 and price / q["prev"] < median(relatives):
            return self._finish("missed", group, minute, t, "确认时涨幅已落后板块中位数")

        trigger = (_cents(t["turn_high"]) + 1) / 100
        stop = (_cents(t["trough"]) - 1) / 100
        t["stop"] = stop
        if high >= t["peak"]:
            return self._finish("missed", group, minute, t, "确认时已触及首波高点", pressure=t["peak"])
        near = [t["peak"], t["limit"]] + [_number(p) for p in q.get("pressures", [])]
        targets = [p for p in near if p >= trigger]
        pressure = min(targets) if targets else trigger
        ceiling = _net_ceiling(code, trigger, stop, pressure, self.shares)
        ask = _offer(q)
        reason = ""
        if high >= pressure:
            reason = "确认分钟已触及参考压力"
        elif ceiling is None:
            reason = f"计入费用后没有满足 {REQUIRED_RR:g} 倍的价格区间"
        elif ask is None or not trigger <= ask <= ceiling:
            reason = f"卖一缺失或已在有效区间 {trigger:.2f}–{ceiling:.2f} 之外"
        if reason:
            return self._finish("missed", group, minute, t,
                f"确认价 {price:.2f}，回踩低点 {t['trough']:.2f}，压力 {pressure:.2f}。{reason}", pressure=pressure)
        rr = economics(code, ceiling, stop, pressure, self.shares)["net_rr"]
        t.update(phase="qualified", pressure=pressure)
        return self._emit("pullback", group, minute, t,
            f"首次缩量回踩后转强。低吸参考 {trigger:.2f}–{ceiling:.2f}，卖一参考 {ask:.2f}，"
            f"失效 {stop:.2f}，近压 {pressure:.2f}。同伴失守启动平台则放弃。"
            f"按 {self.shares} 股计费，上沿净盈亏比 {rr:.2f}，含双边费用及单边滑点 {SLIPPAGE:.2%}",
            entry_low=trigger, entry_high=ceiling, stop=stop, pressure=pressure,
            net_rr=rr, ask=ask, price=price, reference_shares=self.shares)

    def process(self, minute, quotes):
        hour, part = map(int, minute.split(":"))
        clock = hour * 60 + part
        if not 570 <= clock <= 690 or clock <= self.last:
            return []
        gap = self.last >= 0 and clock != self.last + 1
        self.last = clock
        events = []
        for group, t in self.tracks.items():
            if t["phase"] != "done":
                event = self._advance(group, minute, quotes, gap)
                if event:
                    events.append(event)
        discover = clock <= 630
        if discover:
            self._remember(clock, quotes, discover)
            events.extend(self._discover(clock, minute, quotes))
        return events
