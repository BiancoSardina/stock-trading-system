#!/usr/bin/env python3
"""AKShare 兜底桥 — 第三条独立取数通道（2026-10-21 用户需求）

定位：
  short_term.py 的市场闸门数据链是「新浪 → 东财」两跳。若两跳同时取不到
  （今天 15:43 就是上证日K单点失败 → 整个闸门 UNKNOWN），才由本桥用 AKShare
  补一次。本进程只取数 + 归一化，不做任何评分/等级判断，全部输出单行 JSON。

运行解释器：
  必须用独立 venv（akshare 依赖 pandas/lxml/py-mini-racer，不装进 Hermes 主环境）
    ~/.hermes/scripts/.venv_ak/bin/python3 ak_bridge.py <kind> [args...]

kinds：
  index_kline <sh000001> <rows>   指数日K → 新浪 hisdata 优先，其次腾讯（腾讯无成交量，volume_ok=false）
  index_spot                      三大指数实时（上证/创业板/科创50）
  limit_counts [YYYYMMDD]         涨停/跌停家数（东财涨停池/跌停股池）
  us_overnight                    隔夜纳指(.IXIC)/英伟达 涨跌幅%（与东财 100.NDX/105.NVDA 口径对齐）
  probe                            自检：逐个函数试一遍可用性

输出：{"ok": true, "src": "...", "asof": "...", "data": ...}
      {"ok": false, "error": "..."}   exit 1
"""
import json
import os
import sys
from datetime import date, datetime, timedelta

# 关闭 pandas/akshare 的进度条与警告，避免污染 stderr（stderr 由调用方忽略）
os.environ.setdefault("TQDM_DISABLE", "1")
os.environ.setdefault("PYTHONWARNINGS", "ignore")

INDEX_NAMES = [("sh000001", "上证指数"), ("sz399006", "创业板指"), ("sh000688", "科创50")]
STALE_DAYS = 5          # 日K末条超过该天数视为过期，宁可报错也不给旧数据


def _ak():
    import akshare as ak
    return ak


def _as_date(v):
    """date/Timestamp/str 统一成 'YYYY-MM-DD'"""
    if isinstance(v, (datetime, date)):
        return v.strftime("%Y-%m-%d")
    return str(v)[:10]


def _bars_from_df(df, with_volume=True):
    """统一成新浪 K线字段形状：day/open/high/low/close/volume"""
    cols = set(df.columns)
    if not {"date", "open", "close", "high", "low"} <= cols:
        raise ValueError(f"日K字段不符: {sorted(cols)}")
    out = []
    for row in df.to_dict("records"):
        out.append({
            "day": _as_date(row["date"]),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": float(row["volume"]) if with_volume and row.get("volume") is not None else 0.0,
        })
    return out


def _check_stale(bars, rows):
    if not bars:
        raise ValueError("日K为空")
    last = datetime.strptime(bars[-1]["day"], "%Y-%m-%d").date()
    if (date.today() - last).days > STALE_DAYS:
        raise ValueError(f"日K过期(末条{bars[-1]['day']})")
    return bars[-rows:]


def index_kline(symbol, rows=90):
    ak = _ak()
    errors = []
    # ① 新浪 hisdata（与 quotes.sina.cn 不同端点）
    try:
        df = ak.stock_zh_index_daily(symbol=symbol)
        bars = _check_stale(_bars_from_df(df, with_volume=True), rows)
        return {"src": "AKShare/新浪hisdata", "volume_ok": True,
                "asof": bars[-1]["day"], "bars": bars}
    except Exception as exc:
        errors.append(f"新浪hisdata:{type(exc).__name__}")
    # ② 腾讯日K（含当日，但只有成交额没有成交量）
    try:
        df = ak.stock_zh_index_daily_tx(symbol=symbol)
        bars = _check_stale(_bars_from_df(df, with_volume=False), rows)
        return {"src": "AKShare/腾讯日K", "volume_ok": False,
                "asof": bars[-1]["day"], "bars": bars}
    except Exception as exc:
        errors.append(f"腾讯:{type(exc).__name__}")
    raise RuntimeError("AK指数日K不可用(" + ",".join(errors) + ")")


def index_spot():
    ak = _ak()
    df = ak.stock_zh_index_spot_sina()
    if df is None or df.empty:
        raise ValueError("新浪指数快照为空")
    want = {code for code, _ in INDEX_NAMES}
    quotes = {}
    for row in df.to_dict("records"):
        code = str(row.get("代码", ""))
        if code not in want:
            continue
        name = dict((c, n) for c, n in INDEX_NAMES)[code]
        price = float(row["最新价"])
        prev = float(row["昨收"])
        if price <= 0 or prev <= 0:
            raise ValueError(f"{name}快照无有效价")
        quotes[name] = {
            "price": price, "prev": prev,
            "open": float(row.get("今开") or 0),
            "high": float(row.get("最高") or 0),
            "low": float(row.get("最低") or 0),
            "vol": float(row.get("成交量") or 0),
            "chg": round((price - prev) / prev * 100, 2),
        }
    missing = [n for _, n in INDEX_NAMES if n not in quotes]
    if missing:
        raise ValueError("指数快照缺:" + ",".join(missing))
    return {"src": "AKShare/新浪指数快照", "asof": date.today().strftime("%Y-%m-%d"),
            "quotes": quotes}


def limit_counts(day=""):
    ak = _ak()
    day = day or date.today().strftime("%Y%m%d")
    zt = ak.stock_zt_pool_em(date=day)
    dt = ak.stock_zt_pool_dtgc_em(date=day)
    zt_n, dt_n = (0 if zt is None else len(zt)), (0 if dt is None else len(dt))
    if zt_n + dt_n == 0:
        raise ValueError(f"{day}涨停/跌停池均为空，视为无数据")
    return {"src": "AKShare/东财涨跌停池", "asof": day, "zt": zt_n, "dt": dt_n}


def _us_change(df):
    closes = [float(v) for v in df["close"].tolist()]
    days = [_as_date(v) for v in df["date"].tolist()]
    if len(closes) < 2:
        raise ValueError("美股日线不足")
    last = datetime.strptime(days[-1], "%Y-%m-%d").date()
    if (date.today() - last).days > STALE_DAYS:
        raise ValueError(f"美股日线过期(末条{days[-1]})")
    return round((closes[-1] / closes[-2] - 1) * 100, 2), days[-1]


def us_overnight():
    ak = _ak()
    ndx_df = ak.index_us_stock_sina(symbol=".IXIC")   # 与东财 100.NDX 当日数值一致(-0.02%)
    nvda_df = ak.stock_us_daily(symbol="NVDA")
    ndx, ndx_day = _us_change(ndx_df)
    nvda, nvda_day = _us_change(nvda_df)
    return {"src": "AKShare/新浪美股", "asof": max(ndx_day, nvda_day),
            "ndx": ndx, "nvda": nvda}


def breadth():
    """全市场涨跌家数（AKShare stock_zh_a_spot 走新浪全市场，约 20s）。
    口径：与 short_term._sina_breadth_counts 一致——含北交所/ST，不过滤。"""
    ak = _ak()
    df = ak.stock_zh_a_spot()
    if df is None or df.empty:
        raise ValueError("AK全市场快照为空")
    if "涨跌幅" not in df.columns:
        raise ValueError(f"AK全市场快照缺涨跌幅列:{list(df.columns)[:8]}")
    up = dn = fl = 0
    for v in df["涨跌幅"].tolist():
        try:
            cp = float(v)
        except (TypeError, ValueError):
            continue
        if cp > 0:
            up += 1
        elif cp < 0:
            dn += 1
        else:
            fl += 1
    if up + dn + fl <= 0:
        raise ValueError("AK全市场涨跌家数为0")
    return {"src": "AKShare/新浪全市场", "asof": date.today().strftime("%Y-%m-%d"),
            "up": up, "dn": dn, "flat": fl, "rows": len(df)}


def probe():
    out = {}
    for kind in ("index_kline", "index_spot", "limit_counts", "us_overnight"):
        try:
            if kind == "index_kline":
                r = index_kline("sh000001", 5)
                out[kind] = {"ok": True, "src": r["src"], "asof": r["asof"], "bars": len(r["bars"])}
            else:
                r = globals()[kind]()
                out[kind] = {"ok": True, "src": r["src"], "asof": r["asof"]}
        except Exception as exc:
            out[kind] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:160]}
    return out


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"ok": False, "error": "usage: ak_bridge.py <kind> [args]"}, ensure_ascii=False))
        return 2
    kind, args = argv[1], argv[2:]
    try:
        if kind == "index_kline":
            data = index_kline(args[0], int(args[1]) if len(args) > 1 else 90)
        elif kind == "index_spot":
            data = index_spot()
        elif kind == "limit_counts":
            data = limit_counts(args[0] if args else "")
        elif kind == "breadth":
            data = breadth()
        elif kind == "us_overnight":
            data = us_overnight()
        elif kind == "probe":
            data = {"src": "AKShare/probe", "asof": date.today().strftime("%Y-%m-%d"), "checks": probe()}
        else:
            raise ValueError(f"未知 kind: {kind}")
        print(json.dumps({"ok": True, **data}, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
