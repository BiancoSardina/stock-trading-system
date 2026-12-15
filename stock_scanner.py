#!/usr/bin/env python3
"""
股票池V1.1 — 第一层：全市场拉取 + 基础过滤（stock_scanner）
============================================================
数据源：新浪 Market_Center（实测 26s 拉全市场 5538 只，稳定）
板块口径：2026-10-17 起取消板块过滤，主板/创业板/科创板统一入扫描；
           2026-10-20 起北交所在 board_policy 代码层排除（EXCLUDE_BJ，报告不标注）。
           前缀、涨跌幅限制见 board_policy.py；BOARD_FILTER=main 可回滚为只做沪深主板。

设计依据：~/.hermes/scripts/stock_pool_design_v1.md §4.1 + V1.1修改四
"""
import json
import math
import time
import urllib.request

import board_policy

SINA_HQ = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "Market_Center.getHQNodeData")
MAIN_BOARD_PREFIX = board_policy.MAIN_BOARD_PREFIX   # 兼容旧引用（现仅作主板口径判定）
MIN_PRICE = 5.0            # 股价门槛
MIN_AMOUNT = 2e8           # 成交额门槛 ≥2亿（V1.1 修改四：原5亿→2亿，当日近似）
LIMIT_DOWN = -9.9          # 兼容旧引用；实际按 board_policy.limit_pct 逐票计算
PAGE_SIZE = 100
LAST_FETCH_COMPLETE = False
MAX_PAGE = 70              # 全市场 hs_a 约 56 页
MIN_MARKET_ROWS = 3000     # 完整性下限：A股实际≈5500只，低于3000视为分页被限流截断


def _fetch(url, retries=3, timeout=25):
    """新浪接口请求（带重试）"""
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"})
            return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")
        except Exception:
            if i == retries - 1:
                raise
            time.sleep(3 * (i + 1))
    return ""


def fetch_all_stocks(max_page=MAX_PAGE):
    """拉取全市场A股（新浪 node=hs_a，含北交所，后续过滤）"""
    global LAST_FETCH_COMPLETE
    LAST_FETCH_COMPLETE = False
    out = []
    pn = 1
    while pn <= max_page:
        url = (f"{SINA_HQ}?page={pn}&num={PAGE_SIZE}&sort=symbol&asc=1"
               f"&node=hs_a&symbol=&_s_r_a=init")
        raw = None
        # 2026-08-26 修复：晚间任务 S5 首板池连续两天 0只——行业映射等大量请求后
        # 新浪接口限流，首页返回 null 直接 break → 全市场误判失败。
        # 每页最多重试3次（2s/4s 退避），首页尤其关键。
        for attempt in range(3):
            try:
                raw = _fetch(url)
            except Exception:
                raw = None
            if raw and raw.strip() != "null":
                break
            if attempt < 2:
                time.sleep(2 + attempt * 2)
        if not raw or raw.strip() == "null":
            break  # 3次尝试后仍失败：用已拉到的数据
        try:
            arr = json.loads(raw)
        except json.JSONDecodeError:
            break
        if not isinstance(arr, list):
            break
        if not arr:
            # 空页既可能是“翻到末页”，也可能是第4页起被 456 限流返回空数组。
            # 2026-10-20 午盘事故：仅拉到300只（3页）就被判 complete，全市场口径失真5%。
            # 完整性以 MIN_MARKET_ROWS 兜底；未达下限先退避重试该页，仍空则判不完整。
            if len(out) < MIN_MARKET_ROWS:
                retried = False
                for attempt in range(3):
                    time.sleep(4 + attempt * 4)
                    try:
                        raw = _fetch(url)
                    except Exception:
                        raw = None
                    if not raw or raw.strip() == "null":
                        continue
                    try:
                        arr = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(arr, list) and arr:
                        retried = True
                        break
                if retried:
                    out.extend(arr)
                    pn += 1
                    time.sleep(0.2)
                    continue
            LAST_FETCH_COMPLETE = len(out) >= MIN_MARKET_ROWS
            break
        out.extend(arr)
        if len(arr) < PAGE_SIZE:
            LAST_FETCH_COMPLETE = len(out) >= MIN_MARKET_ROWS
            break
        pn += 1
        time.sleep(0.2)  # 新浪分页限速（实测 0.2s 稳定）
    return out


def is_main_board(code):
    """兼容旧调用：板块过滤已取消，等价于 is_allowed（全A股放行）。"""
    return board_policy.is_allowed(code)


def is_allowed(code):
    return board_policy.is_allowed(code)


def basic_filter(stocks, early_setups=False):
    """
    基础过滤：
      ① 板块过滤（2026-10-17 取消：全A股放行；BOARD_FILTER=main 可回滚）
      ② 剔除 ST/*ST/退市整理
      ③ 股价 ≥5 元
      ④ 成交额 ≥2亿（当日近似 20 日均额）
      ⑤ 当天跌停剔除
    返回 (kept, dropped_stats)
    """
    kept, dropped = [], {"perm": 0, "st": 0, "price": 0, "amount": 0, "limitdown": 0, "other": 0}
    for s in stocks:
        code = str(s.get("code", ""))
        if not board_policy.is_allowed(code):
            dropped["perm"] += 1
            continue
        name = str(s.get("name", ""))
        if "ST" in name.upper() or "退" in name:
            dropped["st"] += 1
            continue
        try:
            price = float(s.get("trade", 0) or 0)
            amount = float(s.get("amount", 0) or 0)
            chg = float(s.get("changepercent", 0) or 0)
            turnover = float(s.get("turnoverratio", 0) or 0)
            mktcap = float(s.get("mktcap", 0) or 0)
        except (TypeError, ValueError):
            dropped["other"] += 1
            continue
        # Startup research has no nominal-price/budget gate. Historical liquidity
        # is checked after loading bars; today's low volume is not illiquidity.
        if not math.isfinite(price) or price <= 0 or (not early_setups and price < MIN_PRICE):
            dropped["price"] += 1
            continue
        if not early_setups and amount < MIN_AMOUNT:
            dropped["amount"] += 1
            continue
        # 跌停剔除按板块口径：主板-10% / 创业板科创板-20% / 北交所-30%
        if chg <= -(board_policy.limit_pct(code) - 0.1):
            dropped["limitdown"] += 1
            continue
        kept.append({
            "code": code, "name": name, "price": price, "amount": amount,
            "chg": chg, "turnover": turnover, "mktcap": mktcap,
        })
    return kept, dropped


if __name__ == "__main__":
    import sys
    t0 = time.time()
    all_stocks = fetch_all_stocks()
    print(f"[stock_scanner] 全市场 {len(all_stocks)}只 耗时{time.time()-t0:.0f}s")
    kept, dropped = basic_filter(all_stocks)
    print(f"[stock_scanner] 主板过滤后 {len(kept)}只")
    print(f"[stock_scanner] 剔除明细: {json.dumps(dropped, ensure_ascii=False)}")
    # 展示 top10（按成交额）
    kept_sorted = sorted(kept, key=lambda x: -x["amount"])[:10]
    for k in kept_sorted:
        print(f"  {k['code']} {k['name']} 价{k['price']} 额{k['amount']/1e8:.1f}亿 换手{k['turnover']}%")
