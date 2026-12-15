#!/usr/bin/env python3
"""
close_note.py — 每日收盘笔记（真实数据，不预测、不补造）
========================================================
用户需求（2026-10-20）：每个交易日收盘后生成一份"收盘笔记"，必须包含
  ① 完整行业榜（名称/代码/涨跌幅/成交额亿元/涨幅排名/成交额排名/分类体系与统计范围）
  ② 主线持续性：当日领涨前三行业近5个交易日累计涨跌幅（注明起止日期与口径）
  ③ 跨日轮换：上一交易日同一来源同一分类的涨幅前三，及其今天的涨跌幅与排名
  ④ 同口径的三大指数、沪深总成交额、涨跌家数、涨跌停家数、连板梯队
  ⑤ 每项附来源网址、数据日期、行情时点；缺失项必须标 "未取得"，禁止编造
产出 market_notes/<日期>/ 下的 md + xlsx + csv + raw json，并只提交这些文件到 git。

数据源（全部实测可用，2026-10-20）：
  · 行业榜：同花顺行业（二级，90个板块，板块指数 881xxx）
      http://q.10jqka.com.cn/thshy/index/field/199112/order/desc/page/N/
      → 涨跌幅/总成交量(万手)/总成交额(亿元)/净流入(亿元)/上涨家数/下跌家数/领涨股
      注意：总成交额与净流入是两列，本脚本只用"总成交额"，绝不拿净流入当成交额
  · 板块成分股：http://q.10jqka.com.cn/thshy/detail/code/<板块代码>/page/N/
      → 用于把板块聚合计值里的北交所成分剔掉（成交额/上涨下跌家数/领涨股按成分重算）
      成分变动很慢 → 缓存 ths_board_members.json（默认 7 天过期，--refresh-members 强制重建）
  · 板块指数日K：http://d.10jqka.com.cn/v6/line/bk_<code>/01/<year>.js
      → 用于上一交易日行业榜（无快照时的推算兜底）与近5日累计涨跌幅
  · 板块指数收盘实时：http://d.10jqka.com.cn/v6/realhead/bk_<code>/defer/last.js
      → 当日板块指数收盘点位(10)/成交额(19)，与页面数值交叉校验
  · 指数/成交额：新浪 hq.sinajs.cn（上证/深成/深综/创业板/科创50）
  · 涨跌家数：新浪 hs_a 全量（复用 stock_scanner.fetch_all_stocks）
  · 涨停/跌停池 + 连板数：东财 push2ex getTopicZTPool / getTopicDTPool

口径（2026-10-20 用户确认）：
  · ST：不获取（不统计、不剔除说明，报告中不出现 ST 相关字段）
  · 北交所：全部剔除（指数/涨跌家数/涨跌停/连板/行业成分/成交额 一律不含 920/43/83/87/88）
      唯一例外：同花顺板块指数涨跌幅为官方指数值（其成分含北交所，指数值无法拆分），原值引用并注明
  · 行业榜原样快照：每个交易日把抓到的榜单原始行 + 原始 HTML 存一份到
      market_notes/<日期>/snapshot_ths_industry_<日期>.json 与 snapshot/ 目录
      次日起"上一交易日涨幅前三"优先取原样快照，无快照才用日K推算并注明

纪律（与用户数据真实性铁律一致）：
  · 抓取时点若非收盘后（上证指数行情时间 < 15:00 或 日期≠今天）→ 直接拒绝生成，不产出快照
  · 任一核心项缺失 → 该项写 "未取得"，并在报告中列出；不推断、不补造、不用中性值伪装
  · 校验（页面涨跌幅 vs 板块指数日K推算、页面成交额 vs 实时接口、Σ板块成交额 vs 沪深总成交额）
    全部写入报告和 raw json 的 integrity 段

用法：
  python3 close_note.py                 # 生成今日收盘笔记 + git 上传 + QQ 通知
  python3 close_note.py --no-git        # 只生成文件
  python3 close_note.py --no-qq         # 不上 QQ
  python3 close_note.py --date 20261019 # 指定日期（只允许当天或历史补跑，历史日期需日K齐全）
"""
import argparse
import html as html_mod
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = SCRIPT_DIR                      # git 仓库根目录
NOTES_DIR = os.path.join(REPO_DIR, "market_notes")

THS_BASE = "http://q.10jqka.com.cn/thshy"
THS_LINE = "http://d.10jqka.com.cn/v6/line/bk_{code}/01/{year}.js"
THS_HEAD = "http://d.10jqka.com.cn/v6/realhead/bk_{code}/defer/last.js"
EM_ZT = ("https://push2ex.eastmoney.com/getTopicZTPool?ut=7eea3edcaed734bea9cbfc24409ed989"
         "&dpt=wz.ztzt&Pageindex={page}&pagesize=100&sort=fbt%3Aasc&date={date}")
EM_DT = ("https://push2ex.eastmoney.com/getTopicDTPool?ut=7eea3edcaed734bea9cbfc24409ed989"
         "&dpt=wz.ztzt&Pageindex={page}&pagesize=100&sort=fund%3Aasc&date={date}")
SINA_HQ = "https://hq.sinajs.cn/list="
THS_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
SINA_REF = "https://finance.sina.com.cn/"
EXPECT_INDUSTRIES = 90          # 同花顺行业（二级）实测 90 个
MIN_INDUSTRIES = 85             # 低于此值判不完整，报告标注
MIN_MARKET_ROWS = 4000          # 沪深A股下限（剔除北交所后实测 ≈5200）
QQ_OPENID = "4280B621120ABAD4D7E837F57EF66187"
BJ_PREFIXES = ("920", "43", "83", "87", "88")
MEMBERS_PATH = os.path.join(SCRIPT_DIR, "ths_board_members.json")
MEMBERS_MAX_AGE_DAYS = int(os.environ.get("THS_MEMBERS_MAX_AGE_DAYS", "30"))
MEMBER_SLEEP = float(os.environ.get("THS_MEMBER_SLEEP", "6"))
MEMBERS_REFRESH_PER_RUN = int(os.environ.get("THS_MEMBERS_REFRESH_PER_RUN", "6"))
SNAPSHOT_DIR = "snapshot"

CHECKS = []                     # integrity 校验记录
MISSING = []                    # 未取得项


def is_bj(code):
    """北交所代码：920 新号段 + 43/83/87/88 老号段（与 board_policy.sina_prefix 同口径）"""
    return str(code).startswith(BJ_PREFIXES)


class SrcBlocked(RuntimeError):
    """同花顺风控（403/429/456）：立即停手切兜底，不硬刷"""


def note_check(name, ok, detail):
    CHECKS.append({"check": name, "status": "通过" if ok else "异常", "detail": detail})
    return ok


def note_missing(item, reason):
    MISSING.append({"item": item, "reason": reason})


# ----------------------------------------------------------------------------- http

def http(url, referer, decode="utf-8", retries=3, timeout=30):
    last = ""
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": THS_UA, "Referer": referer})
            raw = urllib.request.urlopen(req, timeout=timeout).read()
            return raw.decode(decode, "ignore")
        except Exception as exc:                      # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
            if i < retries - 1:
                time.sleep(2 * (i + 1))
    raise RuntimeError(f"请求失败 {url} ({last})")


def _http_ths(url, referer=f"{THS_BASE}/", decode="gbk"):
    """同花顺专用请求：风控错误统一升级成 SrcBlocked，供上层切兜底"""
    try:
        return http(url, referer, decode=decode)
    except RuntimeError as exc:
        if any(k in str(exc) for k in ("403", "429", "456", "Forbidden", "Too Many")):
            raise SrcBlocked(f"同花顺风控: {str(exc)[:100]}") from exc
        raise


def strip_tags(s):
    return html_mod.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


def to_float(s):
    s = strip_tags(s).replace(",", "").replace("%", "")
    if s in ("", "-", "--", "—"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def to_int(s):
    v = to_float(s)
    return int(v) if v is not None else None


# ------------------------------------------------------------------- 同花顺行业榜

def parse_ths_rows(page_html):
    rows = []
    for blk in re.findall(r"<tr[^>]*>(.*?)</tr>", page_html, re.S):
        tds = re.findall(r"<td[^>]*>(.*?)</td>", blk, re.S)
        if len(tds) < 12:
            continue
        rank = to_int(tds[0])
        m = re.search(r"code/(\d+)/", tds[1])
        if rank is None or not m:
            continue
        lead = re.search(r"stockpage\.10jqka\.com\.cn/(\d{6})", tds[9]) or re.search(
            r"/(\d{6})/", tds[9])
        rows.append({
            "rank_chg": rank,
            "code": m.group(1),
            "name": strip_tags(tds[1]),
            "chg": to_float(tds[2]),
            "vol_wan": to_float(tds[3]),          # 总成交量（万手）
            "amount_yi": to_float(tds[4]),        # 总成交额（亿元）← 唯一成交额口径
            "netin_yi": to_float(tds[5]),         # 净流入（亿元）← 仅参考，不当成交额
            "up": to_int(tds[6]),
            "down": to_int(tds[7]),
            "avg_price": to_float(tds[8]),
            "lead_name": strip_tags(tds[9]),
            "lead_code": lead.group(1) if lead else "",
            "lead_price": to_float(tds[10]),
            "lead_chg": to_float(tds[11]),
        })
    return rows


def fetch_industry_board():
    """抓同花顺行业榜全部页（默认按涨跌幅降序）→ 完整榜单 + 原样快照素材"""
    out, page, page_info, pages = [], 1, "", []
    while page <= 8:
        url = f"{THS_BASE}/index/field/199112/order/desc/page/{page}/"
        h = _http_ths(url)
        pages.append({"page": page, "url": url, "html": h})
        rows = parse_ths_rows(h)
        info = re.search(r'class="page_info"[^>]*>([^<]*)<', h)
        if info:
            page_info = info.group(1).strip()
        if not rows:
            break
        for r in rows:
            r["page"] = page
        out.extend(rows)
        if page_info and "/" in page_info and page >= int(page_info.split("/")[1]):
            break
        page += 1
        time.sleep(0.6)
    seen = set()
    uniq = []
    for r in out:
        if r["code"] in seen:
            continue
        seen.add(r["code"])
        uniq.append(r)
    # 成交额排名（本地排序，页面默认按涨幅排序）
    for i, r in enumerate(sorted(uniq, key=lambda x: -(x["amount_yi"] or 0)), 1):
        r["rank_amt"] = i
    snap_rows = [{k: r.get(k) for k in ("page", "rank_chg", "code", "name", "chg", "vol_wan",
                                        "amount_yi", "netin_yi", "up", "down", "avg_price",
                                        "lead_name", "lead_code", "lead_price", "lead_chg")}
                 for r in uniq]
    return {"rows": uniq, "page_info": page_info, "pages": pages,
            "snap_rows": snap_rows, "captured_at": time.strftime("%Y-%m-%d %H:%M:%S")}


# ------------------------------------------------------------ 板块指数（同花顺）

def fetch_board_kline(code, year):
    url = THS_LINE.format(code=code, year=year)
    raw = _http_ths(url, "http://q.10jqka.com.cn/", decode="utf-8")
    m = re.match(r"^[^(]*\((.*)\)\s*;?\s*$", raw.strip(), re.S)
    if not m:
        raise RuntimeError(f"板块K线格式异常 {code}")
    obj = json.loads(m.group(1))
    bars = []
    for line in (obj.get("data") or "").split(";"):
        p = line.split(",")
        if len(p) < 7 or len(p[0]) != 8:
            continue
        try:
            bars.append({"date": f"{p[0][:4]}-{p[0][4:6]}-{p[0][6:]}",
                         "open": float(p[1]), "high": float(p[2]), "low": float(p[3]),
                         "close": float(p[4]), "volume": float(p[5]), "amount": float(p[6])})
        except ValueError:
            continue
    return bars


_BARS_CACHE = {}


def fetch_board_history(code, today, need=10):
    """取到最近 need 根日K（跨年时自动补上一年）。同一次运行内按 (code,today,need) 记忆，避免兜底模式重复请求"""
    key = (code, today, need)
    if key in _BARS_CACHE:
        return _BARS_CACHE[key]
    bars = fetch_board_kline(code, today[:4])
    if len(bars) < need:
        try:
            prev = fetch_board_kline(code, str(int(today[:4]) - 1))
            bars = prev + bars
        except Exception:                            # noqa: BLE001
            pass
    out = bars[-max(need, 12):]
    _BARS_CACHE[key] = out
    return out


_RT_CACHE = {}


def fetch_board_rt(code):
    """板块指数收盘实时：10=最新/收盘点位, 13=成交量(股), 19=成交额(元), 8/9=最高/最低"""
    if code in _RT_CACHE:
        return _RT_CACHE[code]
    url = THS_HEAD.format(code=code)
    raw = _http_ths(url, "http://q.10jqka.com.cn/", decode="utf-8")
    m = re.match(r"^[^(]*\((.*)\)\s*;?\s*$", raw.strip(), re.S)
    if not m:
        raise RuntimeError(f"板块实时格式异常 {code}")
    items = json.loads(m.group(1)).get("items", {})

    def g(k):
        v = items.get(str(k))
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    out = {"close": g(10), "high": g(8), "low": g(9),
           "volume": g(13), "amount": g(19)}
    _RT_CACHE[code] = out
    return out


# ------------------------------------------------------------------ 市场概览

INDEX_LIST = [("sh000001", "上证指数"), ("sz399001", "深证成指"), ("sz399106", "深证综指"),
              ("sz399006", "创业板指"), ("sh000688", "科创50")]


def fetch_indices():
    raw = http(SINA_HQ + ",".join(c for c, _ in INDEX_LIST), SINA_REF, decode="gbk")
    out = {}
    for line in raw.strip().split("\n"):
        m = re.match(r'var hq_str_(\w+)="(.*)";?', line.strip())
        if not m:
            continue
        f = m.group(2).split(",")
        if len(f) < 32:
            continue
        try:
            prev, cur = float(f[2]), float(f[3])
        except ValueError:
            continue
        if prev <= 0:
            continue
        out[m.group(1)] = {
            "name": f[0], "prev_close": prev, "close": cur,
            "open": float(f[1]), "high": float(f[4]), "low": float(f[5]),
            "chg": round((cur / prev - 1) * 100, 2),
            "amount_yi": round(float(f[9] or 0) / 1e8, 2),
            "date": f[30], "time": f[31],
        }
    return out


def fetch_universe():
    """新浪 hs_a 全量 → (沪深统计, 全部个股价索引)。

    统计口径（北交所全部剔除）= 沪深主板/创业板/科创板，不含 920/43/83/87/88。
    索引 idx 含北交所个股（带 bj 标记），供板块成分校验用；统计只用非北交所。
    ST 不获取：不统计 ST 家数、不做 ST 相关剔除说明。
    """
    try:
        import stock_scanner
    except Exception as exc:                          # noqa: BLE001
        note_missing("涨跌家数", f"stock_scanner 导入失败: {exc}")
        return None, {}
    stocks = stock_scanner.fetch_all_stocks()
    if len(stocks) < MIN_MARKET_ROWS or not stock_scanner.LAST_FETCH_COMPLETE:
        note_missing("涨跌家数", f"hs_a 仅取到 {len(stocks)} 只（完整性未达标），按 未取得 处理")
        return None, {}

    stat = {"total": 0, "up": 0, "down": 0, "flat": 0, "amount_yi": 0.0, "excluded_bj": 0}
    idx = {}
    for s in stocks:
        code = str(s.get("code", ""))
        bj = is_bj(code)
        try:
            chg = float(s.get("changepercent", 0) or 0)
            amt = float(s.get("amount", 0) or 0) / 1e8
        except (TypeError, ValueError):
            continue
        idx[code] = {"code": code, "name": str(s.get("name", "")), "chg": chg,
                     "amount_yi": amt, "bj": bj}
        if bj:
            stat["excluded_bj"] += 1
            continue
        stat["total"] += 1
        stat["amount_yi"] += amt
        if chg > 0:
            stat["up"] += 1
        elif chg < 0:
            stat["down"] += 1
        else:
            stat["flat"] += 1
    stat["amount_yi"] = round(stat["amount_yi"], 2)
    return stat, idx


# --------------------------------------------------- 板块成分（剔除北交所用）

def parse_member_rows(page_html):
    out = []
    for blk in re.findall(r"<tr[^>]*>(.*?)</tr>", page_html, re.S):
        tds = re.findall(r"<td[^>]*>(.*?)</td>", blk, re.S)
        if len(tds) < 3:
            continue
        rank = to_int(tds[0])
        code = strip_tags(tds[1])
        if rank is None or not re.fullmatch(r"\d{6}", code):
            continue
        out.append({"code": code, "name": strip_tags(tds[2]), "rank": rank})
    return out


def fetch_board_members(code):
    """单个板块全部成分（保留北交所原始成分，剔除在聚合阶段做）

    分页连续性硬校验：每页首行的"序号"必须接上一页末尾（page1 从 1 开始），
    实测同花顺偶发把某页回退成第 1 页内容 → 去重后成分残缺、成交额静默偏低。
    序号对不上就当场抛错，宁可标未取得也不拿残缺成分算数。
    """
    h = _http_ths(f"{THS_BASE}/detail/code/{code}/")
    m = re.search(r'class="page_info"[^>]*>([^<]*)<', h)
    pages = 1
    if m and "/" in m.group(1):
        try:
            pages = int(m.group(1).split("/")[1])
        except ValueError:
            pages = 1
    members = parse_member_rows(h)
    if not members:
        raise RuntimeError("成分页无数据行")
    expect = 1
    if members[0]["rank"] != 1:
        raise RuntimeError(f"成分页序号异常（首行 {members[0]['rank']}）")
    expect = members[-1]["rank"] + 1
    for pn in range(2, pages + 1):
        page_rows = parse_member_rows(_http_ths(f"{THS_BASE}/detail/code/{code}/page/{pn}/"))
        if not page_rows:
            break
        if page_rows[0]["rank"] != expect:
            raise RuntimeError(f"成分分页不连续（第{pn}页首行序号 {page_rows[0]['rank']} ≠ 期望 {expect}）")
        members.extend(page_rows)
        expect = page_rows[-1]["rank"] + 1
        time.sleep(0.2)
    seen, out = set(), []
    for mbr in members:
        if mbr["code"] in seen:
            continue
        seen.add(mbr["code"])
        out.append(mbr)
    return out


def _board_fresh(info):
    if not info or not info.get("members"):
        return False
    try:
        ts = time.mktime(time.strptime(str(info.get("fetched_at", "")), "%Y-%m-%d"))
    except (TypeError, ValueError):
        return False
    return (time.time() - ts) / 86400 <= MEMBERS_MAX_AGE_DAYS


def _save_members_cache(boards):
    tmp = MEMBERS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"updated": time.strftime("%Y-%m-%d"), "boards": boards}, f, ensure_ascii=False)
    os.replace(tmp, MEMBERS_PATH)


def build_members_cache(rows, force=False, sleep=MEMBER_SLEEP):
    """同花顺行业板块成分表（缓存 ths_board_members.json，默认 30 天过期）

    成分变动很慢（只随新股上市/行业调整变化），串行抓取 + 增量落盘：
    抓一个存一个，被风控打断也不会丢已抓到的板块；下次运行只补缺的。
    """
    cache = {"updated": "", "boards": {}}
    try:
        with open(MEMBERS_PATH, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:                                 # noqa: BLE001
        pass
    boards = cache.get("boards") or {}
    # 每次运行最多刷新 N 个最老的板块（默认 8），把月度全量重建摊到十几天，避免一次性 300+ 请求触发风控
    todo = sorted((r for r in rows if force or not _board_fresh(boards.get(r["code"]))),
                  key=lambda r: str((boards.get(r["code"]) or {}).get("fetched_at", "")))
    if not force:
        cap = MEMBERS_REFRESH_PER_RUN if len(boards) >= MIN_INDUSTRIES else max(MEMBERS_REFRESH_PER_RUN, 30)
        todo = todo[:max(1, cap)]
    if not todo:
        return boards, {"mode": "cache", "todo": 0, "failed": [], "blocked": None,
                        "updated": cache.get("updated")}
    failed, blocked = [], None
    for r in todo:
        if blocked:
            failed.append(r["name"])
            continue
        try:
            members = fetch_board_members(r["code"])
            if not members:
                raise RuntimeError("成分页为空")
            boards[r["code"]] = {"name": r["name"], "members": members,
                                 "fetched_at": time.strftime("%Y-%m-%d")}
            _save_members_cache(boards)
        except SrcBlocked as exc:
            blocked = str(exc)[:120]
            failed.append(r["name"])
        except Exception:                             # noqa: BLE001
            failed.append(r["name"])
        if sleep:
            time.sleep(sleep)
    if not failed:
        _save_members_cache(boards)
    return boards, {"mode": "cache" if len(todo) == 0 else ("partial" if failed else "rebuild"),
                    "todo": len(todo), "failed": failed, "blocked": blocked,
                    "updated": time.strftime("%Y-%m-%d")}


def board_names_from_history():
    """页面不可用时的板块清单来源：成分缓存 → 最近一份原样快照"""
    boards = {}
    try:
        with open(MEMBERS_PATH, encoding="utf-8") as f:
            cache = json.load(f)
        for code, info in (cache.get("boards") or {}).items():
            boards[code] = info.get("name") or ""
    except Exception:                                 # noqa: BLE001
        pass
    if len(boards) >= MIN_INDUSTRIES:
        return boards, "成分缓存"
    try:
        dirs = sorted(os.listdir(NOTES_DIR), reverse=True)
    except OSError:
        dirs = []
    for d in dirs:
        snap = load_snapshot(os.path.join(NOTES_DIR, d))
        if snap and len(snap["rows"]) >= MIN_INDUSTRIES:
            for r in snap["rows"]:
                boards.setdefault(r["code"], r["name"])
            if len(boards) >= MIN_INDUSTRIES:
                return boards, f"原样快照 {snap['_file']}"
    return boards, "无"


def fetch_board_from_indices(board_names, today_iso):
    """兜底：同花顺榜单页被风控时，用板块指数收盘接口(d.10jqka) + 日K 生成榜单。

    可取得：涨跌幅（收盘点位/前收-1）、成交额（板块指数成交额）；
    上涨下跌家数与领涨股由成分股重算（成分缓存有才可得）。
    净流入/成交量/均价是页面专有列 → 未取得，不推断。
    """
    rows = []
    for code, name in board_names.items():
        try:
            rt = fetch_board_rt(code)
            bars = fetch_board_history(code, today_iso, need=6)
        except Exception:                             # noqa: BLE001
            continue
        hist = [b for b in bars if b["date"] < today_iso]
        if not rt.get("close") or not hist or hist[-1]["close"] <= 0:
            continue
        chg = round((rt["close"] / hist[-1]["close"] - 1) * 100, 2)
        rows.append({"rank_chg": 0, "code": code, "name": name, "chg": chg,
                     "vol_wan": None, "amount_yi": round((rt.get("amount") or 0) / 1e8, 2),
                     "netin_yi": None, "up": None, "down": None, "avg_price": None,
                     "lead_name": None, "lead_code": "", "lead_price": None, "lead_chg": None,
                     "close_rt": rt["close"], "kline_bars": len(bars),
                     "kline_last_date": bars[-1]["date"] if bars else ""})
        time.sleep(0.1)
    rows.sort(key=lambda r: -(r["chg"] if r["chg"] is not None else -999))
    for i, r in enumerate(rows, 1):
        r["rank_chg"] = i
    return rows


def apply_bj_exclusion(rows, stock_index, members_map):
    """按板块成分剔除北交所：成交额(亿元)/上涨下跌家数/领涨股 全部按非北交所成分重算。

    页面原值保留在 *_page 字段便于核对；板块指数涨跌幅无法拆分，仍引用同花顺官方值。
    完整性自检：成分成交额合计必须与页面成交额贴合（≤6% 偏差），且成分缺失率 ≤10%；
    否则判该板块成分表不完整 → 保留页面原值并记入失败（不拿残缺成分算数）。
    """
    excluded, failed = 0, []
    for r in rows:
        r["amount_yi_page"] = r["amount_yi"]
        r["up_page"], r["down_page"] = r["up"], r["down"]
        r["lead_name_page"], r["lead_code_page"] = r["lead_name"], r["lead_code"]
        r["lead_chg_page"] = r["lead_chg"]
        members = (members_map.get(r["code"]) or {}).get("members") or []
        if not members:
            failed.append(r["name"])
            continue
        amt_full, amt_ex, bj_cnt = 0.0, 0.0, 0
        up = down = flat = missing = 0
        lead = None
        for mbr in members:
            s = stock_index.get(mbr["code"])
            if not s:
                missing += 1
                continue
            amt_full += s["amount_yi"]
            if s.get("bj") or is_bj(mbr["code"]):
                bj_cnt += 1
                continue
            amt_ex += s["amount_yi"]
            chg = s["chg"]
            if chg > 0:
                up += 1
            elif chg < 0:
                down += 1
            else:
                flat += 1
            if lead is None or chg > lead["chg"]:
                lead = {"name": s["name"], "code": mbr["code"], "chg": round(chg, 2)}
        page_amt = r["amount_yi_page"] or 0
        miss_ratio = missing / len(members) if members else 1.0
        bad = []
        if miss_ratio > 0.10:
            bad.append(f"成分缺行情 {missing}/{len(members)}")
        if page_amt > 0 and abs(amt_full - page_amt) / page_amt > 0.06:
            bad.append(f"成分合计{amt_full:,.1f}亿≠页面{page_amt:,.1f}亿")
        if not (up or down or flat):
            bad.append("无有效成分")
        if bad:
            failed.append(f"{r['name']}[{'；'.join(bad)}]")
            continue
        excluded += bj_cnt
        r["amount_yi"] = round(amt_ex, 2)
        r["up"], r["down"] = up, down
        r["bj_members"] = bj_cnt
        if lead:
            r["lead_name"], r["lead_code"], r["lead_chg"] = lead["name"], lead["code"], lead["chg"]
    for i, r in enumerate(sorted(rows, key=lambda x: -(x["amount_yi"] or 0)), 1):
        r["rank_amt"] = i
    return {"excluded_members": excluded, "failed": failed,
            "boards_ok": len(rows) - len(failed), "boards_total": len(rows)}


# --------------------------------------------------------- 行业榜原样快照

def save_snapshot(outdir, today, board):
    """原样快照：榜单原始行(json) + 原始页面(html, GBK 原样) —— 从 2026-10-20 起每日一份"""
    sdir = os.path.join(outdir, SNAPSHOT_DIR)
    os.makedirs(sdir, exist_ok=True)
    for pg in board["pages"]:
        with open(os.path.join(sdir, f"ths_industry_page{pg['page']}.html"), "w",
                  encoding="gbk", errors="ignore") as f:
            f.write(pg["html"])
    jpath = os.path.join(outdir, f"snapshot_ths_industry_{today}.json")
    payload = {"date": today, "captured_at": board["captured_at"],
               "source": [pg["url"] for pg in board["pages"]],
               "page_info": board["page_info"],
               "columns": ("page,rank_chg,code,name,chg,vol_wan,amount_yi(亿元,含北交所成分),"
                           "netin_yi(参考),up,down,avg_price,lead_name,lead_code,lead_price,lead_chg"),
               "rows": board["snap_rows"]}
    with open(jpath, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return jpath


def load_snapshot(date_dir):
    """读某日目录下的行业榜原样快照（次日跨日轮换优先用它）"""
    try:
        names = [n for n in os.listdir(date_dir)
                 if n.startswith("snapshot_ths_industry_") and n.endswith(".json")]
    except OSError:
        return None
    for n in sorted(names):
        try:
            with open(os.path.join(date_dir, n), encoding="utf-8") as f:
                data = json.load(f)
        except Exception:                             # noqa: BLE001
            continue
        if data.get("rows"):
            data["_file"] = os.path.relpath(os.path.join(date_dir, n), REPO_DIR)
            return data
    return None


def fetch_pool(url_tpl, date, exclude_bj=True):
    """涨跌停池：分页拉全，北交所一律剔除（count 为剔除后家数，raw_count 为东财原池家数）"""
    items, tc, page, qdate = [], None, 0, None
    while page <= 8:
        raw = http(url_tpl.format(page=page, date=date), "https://quote.eastmoney.com/")
        try:
            data = (json.loads(raw) or {}).get("data") or {}
        except json.JSONDecodeError:
            raise RuntimeError(f"涨跌停池解析失败 date={date}")
        tc = data.get("tc", tc)
        qdate = data.get("qdate", qdate)
        batch = data.get("pool") or []
        items.extend(batch)
        if not batch or (tc is not None and len(items) >= tc):
            break
        page += 1
        time.sleep(0.2)
    raw_count = tc if tc is not None else len(items)
    bj_n = 0
    if exclude_bj:
        kept = []
        for s in items:
            if is_bj(s.get("c", "")):
                bj_n += 1
            else:
                kept.append(s)
        items = kept
    return {"count": len(items) if exclude_bj else raw_count, "raw_count": raw_count,
            "excluded_bj": bj_n, "stocks": items, "qdate": str(qdate or "")}


def build_ladder(zt):
    """连板梯队：按连板数分组，降序"""
    groups = {}
    for s in zt:
        n = int(s.get("lbc") or 1)
        groups.setdefault(n, []).append({
            "code": s.get("c", ""), "name": s.get("n", ""),
            "chg": round(float(s.get("zdp") or 0), 2),
            "first_seal": s.get("fbt", ""), "last_seal": s.get("lbt", ""),
            "open_times": s.get("zbc", 0), "industry": s.get("hybk", ""),
            "amount_yi": round(float(s.get("amount") or 0) / 1e8, 2),
        })
    return [{"boards": n, "count": len(v), "stocks": v} for n, v in sorted(groups.items(), reverse=True)]


# --------------------------------------------------------------- 行业持续性/轮换

def enrich_industries(rows, today):
    """为每个行业取日K；计算上一交易日涨跌幅与排名；取收盘实时点位。

    ⚠️ 同花顺板块日K在收盘后会“部分”写入当日 bar，且个别板块当日 bar 的 close
    仍等于前一日收盘（占位值，2026-10-20 实测：保险 881156 当日 bar close=昨收）。
    因此当日点位一律以 realhead 收盘接口为准，日K只用于“今天之前”的历史：
    计算一律先剔除日期 == today 的 bar。
    """
    bars_by_code, prev_rows = {}, []
    dk_blocked = None
    for i, r in enumerate(rows, 1):
        if dk_blocked:
            bars_by_code[r["code"]] = []
            continue
        try:
            bars = fetch_board_history(r["code"], today, need=10)
        except SrcBlocked as exc:
            dk_blocked = str(exc)[:100]
            bars = []
            note_missing("板块指数日K（部分未取得）", dk_blocked)
        except Exception as exc:                      # noqa: BLE001
            bars = []
            if i <= 3:
                note_missing(f"{r['name']} 板块日K", str(exc)[:80])
        bars_by_code[r["code"]] = bars
        r["kline_last_date"] = bars[-1]["date"] if bars else ""
        r["kline_bars"] = len(bars)
        hist = [b for b in bars if b["date"] < today]     # 只保留今天之前（剔除当日占位bar）
        if len(hist) >= 2 and hist[-2]["close"] > 0:
            prev_rows.append({"code": r["code"], "name": r["name"],
                              "date": hist[-1]["date"],
                              "chg": round((hist[-1]["close"] / hist[-2]["close"] - 1) * 100, 2)})
        time.sleep(0.12)
    # 上一交易日行业涨幅排名（同源同分类：同花顺板块指数日K）
    prev_rows.sort(key=lambda x: -x["chg"])
    for i, x in enumerate(prev_rows, 1):
        x["rank_chg"] = i
    # 收盘实时点位：全部板块都取（用于涨跌幅/成交额交叉校验；当日涨跌幅一律以此为准）
    for r in rows:
        if dk_blocked:
            break
        try:
            rt = fetch_board_rt(r["code"])
        except SrcBlocked as exc:
            dk_blocked = str(exc)[:100]
            note_missing("板块收盘点位（部分未取得）", dk_blocked)
            break
        except Exception as exc:                      # noqa: BLE001
            note_missing(f"{r['name']} 板块收盘点位", str(exc)[:80])
            continue
        if not rt["close"]:
            note_missing(f"{r['name']} 板块收盘点位", "realhead 无收盘点位")
            continue
        r["close_rt"] = rt["close"]
        r["amount_rt_yi"] = round((rt["amount"] or 0) / 1e8, 2)
        time.sleep(0.08)
    return bars_by_code, prev_rows


def series_with_today(bars, today, close_rt):
    """日K（剔除当日占位bar）+ 当日收盘实时点位"""
    hist = [b for b in bars if b["date"] < today]
    dates = [b["date"] for b in hist]
    closes = [b["close"] for b in hist]
    if close_rt is None:
        return dates, closes
    return dates + [today], closes + [close_rt]


def cum_window(bars, today, close_rt, n=5):
    """近 n 个交易日累计涨跌幅（含今日），基准为窗口前一交易日收盘"""
    dates, closes = series_with_today(bars, today, close_rt)
    if len(closes) < n + 1:
        return None
    base_idx = len(closes) - n - 1
    if closes[base_idx] <= 0:
        return None
    return {"cum": round((closes[-1] / closes[base_idx] - 1) * 100, 2),
            "start": dates[base_idx + 1], "end": dates[-1],
            "base_date": dates[base_idx],
            "base_close": round(closes[base_idx], 2),
            "end_close": round(closes[-1], 2),
            "today_source": "同花顺板块收盘实时(realhead)" if close_rt is not None else "日K",
            "days": n}


# ------------------------------------------------------------------- 输出文件

def fmt(v, nd=2, dash="—"):
    if v is None:
        return dash
    if isinstance(v, float):
        return f"{v:,.{nd}f}"
    return str(v)


def write_csv(path, rows):
    import csv
    cols = [("rank_chg", "涨幅排名"), ("rank_amt", "成交额排名"), ("name", "行业名称"),
            ("code", "行业代码"), ("chg", "涨跌幅(%)"),
            ("amount_yi", "成交额(亿元,剔北交所)"),
            ("amount_yi_page", "成交额(页面原值,含北交所)"),
            ("vol_wan", "成交量(万手)"), ("netin_yi", "净流入(亿元,参考)"),
            ("up", "上涨家数(剔北交所)"), ("down", "下跌家数(剔北交所)"),
            ("lead_name", "领涨股(剔北交所)"), ("lead_code", "领涨股代码"),
            ("lead_chg", "领涨股涨跌幅(%)")]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow([c[1] for c in cols])
        for r in rows:
            w.writerow([r.get(k, "") if r.get(k) is not None else "" for k, _ in cols])


def write_xlsx(path, payload):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except Exception as exc:                          # noqa: BLE001
        note_missing("Excel(.xlsx)", f"openpyxl 不可用: {exc}（已生成 csv/md 替代）")
        return False
    wb = Workbook()
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="305496")

    def sheet(title, headers, rows, widths=None, first=False):
        ws = wb.active if first else wb.create_sheet()
        ws.title = title
        ws.append(headers)
        for c in ws[1]:
            c.font, c.fill = head_font, head_fill
            c.alignment = Alignment(horizontal="center", vertical="center")
        for r in rows:
            ws.append(r)
        ws.freeze_panes = "A2"
        for i, w in enumerate(widths or [], 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        return ws

    m = payload["market"]
    today = payload["date"]
    # 1) 数据说明
    info = [["生成时间", payload["generated_at"]],
            ["数据日期 / 时点", f"{today} 收盘后（指数行情时点 {m.get('quote_time', '未取得')}）"],
            ["行业分类体系", "同花顺行业（二级，90个板块，板块指数代码 881xxx）"],
            ["行业榜来源", f"{THS_BASE}/index/field/199112/order/desc/page/N/"],
            ["行业榜原样快照", payload["snapshot"]["file"] + f"（抓取于 {payload['snapshot']['captured_at']}）"],
            ["统计范围", payload["scope"]["成分覆盖"]],
            ["成交额口径", payload["scope"]["成交额口径"]],
            ["涨跌幅口径", payload["scope"]["涨跌幅口径"]],
            ["近5日口径", payload["sustainability"]["window_text"]],
            ["跨日口径", payload["rotation"]["method"]],
            ["沪深总成交额", "上证综指(000001)成交额 + 深证综指(399106)成交额（不含北交所）"],
            ["涨跌家数口径", "新浪 hq hs_a 全量，已剔除北交所"],
            ["涨跌停口径", "东财涨停池/跌停池 getTopicZTPool/getTopicDTPool，已剔除北交所"],
            ["未取得项", "；".join(f"{x['item']}({x['reason']})" for x in payload["missing"]) or "无"]]
    sheet("数据说明", ["项目", "内容"], info, [22, 120], first=True)
    # 2) 市场概览
    idx_rows = [[v["name"], v["close"], v["chg"], v["amount_yi"], v["date"], v["time"]]
                for v in m.get("indices", {}).values()]
    idx_rows.append(["沪深合计成交额", None, None,
                     m.get("total_amount_yi"), today, m.get("quote_time")])
    ws = sheet("市场概览", ["指数/项目", "收盘", "涨跌幅(%)", "成交额(亿元)", "数据日期", "行情时点"],
               idx_rows, [24, 12, 12, 14, 12, 12])
    br = m.get("breadth")
    r0 = ws.max_row + 2
    extra = [["上涨家数", br["up"] if br else "未取得"], ["下跌家数", br["down"] if br else "未取得"],
             ["平盘家数", br["flat"] if br else "未取得"], ["统计股票总数", br["total"] if br else "未取得"],
             ["涨停家数", m.get("limit_up", {}).get("count")],
             ["跌停家数", m.get("limit_down", {}).get("count")]]
    for i, (k, v) in enumerate(extra):
        ws.cell(row=r0 + i, column=1, value=k)
        ws.cell(row=r0 + i, column=2, value=v if v is not None else "未取得")
    # 3) 行业榜（按涨幅排名 = 完整 90 行）
    ind = payload["industries"]
    sheet("行业榜-按涨幅", ["涨幅排名", "成交额排名", "行业名称", "行业代码", "涨跌幅(%)",
                        "成交额(亿元,剔北交所)", "成交额(页面原值,含北交所)", "成交量(万手)",
                        "净流入(亿元,参考)", "上涨家数", "下跌家数", "领涨股", "领涨股涨跌幅(%)"],
          [[r["rank_chg"], r["rank_amt"], r["name"], r["code"], r["chg"], r["amount_yi"],
            r.get("amount_yi_page"), r["vol_wan"], r["netin_yi"], r["up"], r["down"],
            r["lead_name"], r["lead_chg"]]
           for r in ind], [10, 10, 16, 10, 10, 16, 18, 12, 14, 10, 10, 14, 12])
    # 4) 行业榜（按成交额排名）
    sheet("行业榜-按成交额", ["成交额排名", "涨幅排名", "行业名称", "行业代码", "成交额(亿元)", "涨跌幅(%)"],
          [[r["rank_amt"], r["rank_chg"], r["name"], r["code"], r["amount_yi"], r["chg"]]
           for r in sorted(ind, key=lambda x: x["rank_amt"])], [10, 10, 16, 10, 12, 10])
    # 5) 主线持续性
    sus = payload["sustainability"]
    sheet("主线持续性", ["涨幅排名", "行业名称", "行业代码", "今日涨跌幅(%)",
                     "近5日累计(%)", "起(首个交易日)", "止", "基准日收盘", "今日收盘", "口径"],
          [[r["rank_chg"], r["name"], r["code"], r["chg"], (r.get("cum5") or {}).get("cum"),
            (r.get("cum5") or {}).get("start"), (r.get("cum5") or {}).get("end"),
            (r.get("cum5") or {}).get("base_close"), (r.get("cum5") or {}).get("end_close"),
            "板块指数日涨跌幅复利累乘"] for r in sus["rows"]],
          [10, 16, 10, 12, 12, 14, 12, 12, 12, 26])
    # 6) 跨日轮换
    rot = payload["rotation"]
    sheet("跨日轮换", [f"{rot['prev_date']}涨幅排名", "行业名称", "行业代码", f"{rot['prev_date']}涨跌幅(%)",
                   f"{today}涨跌幅(%)", f"{today}涨幅排名", f"{today}成交额排名", "排名变化"],
          [[r["prev_rank"], r["name"], r["code"], r["prev_chg"], r.get("chg"), r.get("rank_chg"),
            r.get("rank_amt"), (r["prev_rank"] - r["rank_chg"]) if r.get("rank_chg") else None]
           for r in rot["rows"]], [16, 16, 10, 16, 14, 14, 14, 10])
    # 7) 连板梯队
    lad = []
    for g in m.get("ladder", []):
        lad.append([f"{g['boards']}板", g["count"], "、".join(f"{s['name']}({s['code']})" for s in g["stocks"])])
    sheet("连板梯队", ["连板高度", "家数", "个股"], lad, [12, 8, 120])
    wb.save(path)
    return True


def write_md(path, p):
    m, ind, sus, rot = p["market"], p["industries"], p["sustainability"], p["rotation"]
    L = []
    L.append(f"# 收盘笔记 {p['date']}（收盘数据）")
    L.append("")
    L.append(f"生成时间：{p['generated_at']}　｜　行情时点：{m.get('quote_time', '未取得')}（收盘后）")
    L.append("")
    if (p.get("snapshot") or {}).get("blocked"):
        L.append(f"> ⚠️ 本日同花顺榜单页被风控（{(p['snapshot'].get('blocked') or '')[:80]}），"
                 f"行业榜采用**兜底模式**：涨跌幅/成交额由同花顺板块指数收盘接口+板块日K生成，"
                 f"上涨下跌家数与领涨股由成分股重算；净流入/总成交量/均价**未取得**，当日无原样快照。")
        L.append("")
    L.append("## 0. 统计范围与口径声明")
    for k, v in p["scope"].items():
        L.append(f"- **{k}**：{v}")
    L.append("")
    L.append("## 1. 数据来源（逐项）")
    L.append("")
    L.append("| 项目 | 来源网址 | 数据日期 | 行情时点 | 是否收盘数据 |")
    L.append("|---|---|---|---|---|")
    for s in p["sources"]:
        L.append(f"| {s['item']} | {s['url']} | {s['data_date']} | {s['as_of']} | {s['closing']} |")
    L.append("")
    L.append("## 2. 市场概览（同口径）")
    L.append("")
    L.append("| 指数 | 收盘 | 涨跌幅 | 成交额(亿元) | 数据日期 | 时点 |")
    L.append("|---|---|---|---|---|---|")
    for v in m.get("indices", {}).values():
        L.append(f"| {v['name']} | {v['close']:.2f} | {v['chg']:+.2f}% | {v['amount_yi']:,.2f} | {v['date']} | {v['time']} |")
    if m.get("total_amount_yi") is not None:
        L.append(f"| **沪深合计成交额** | — | — | **{m['total_amount_yi']:,.2f}** | {p['date']} | {m.get('quote_time')} |")
    L.append("")
    br = m.get("breadth")
    if br:
        L.append(f"涨跌家数（沪深A股，已剔除北交所，新浪 hs_a 全量统计 {br['total']} 只）："
                 f"上涨 **{br['up']}** 家 / 下跌 **{br['down']}** 家 / 平盘 {br['flat']} 家。")
    else:
        L.append("涨跌家数：**未取得**（见第 7 节）")
    L.append("")
    zt, dt = m.get("limit_up") or {}, m.get("limit_down") or {}
    L.append(f"涨停 **{zt.get('count', '未取得')}** 家，跌停 **{dt.get('count', '未取得')}** 家"
             f"（已剔除北交所；东财原池 {zt.get('raw_count', '—')}/{dt.get('raw_count', '—')}）；"
             f"首板 {sum(g['count'] for g in m.get('ladder', []) if g['boards'] == 1)} 家。")
    L.append("")
    if m.get("ladder"):
        L.append("连板梯队：")
        L.append("")
        L.append("| 高度 | 家数 | 个股 |")
        L.append("|---|---|---|")
        for g in m["ladder"]:
            names = "、".join(f"{s['name']}({s['code']})" for s in g["stocks"])
            L.append(f"| {g['boards']}板 | {g['count']} | {names} |")
        L.append("")
    L.append("## 3. 完整行业榜（同花顺行业，90个板块，按当日涨幅排名）")
    L.append("")
    L.append("成交额为板块成分股当日成交额合计（**按成分重算、已剔除北交所**，亿元）；"
             "**净流入不是成交额**，单列仅供参考；上涨/下跌家数与领涨股同样剔除北交所成分。"
             "涨跌幅为同花顺板块指数官方值（其成分无法拆分北交所，指数值原样引用）。")
    L.append("")
    L.append("| 涨幅排名 | 行业名称 | 行业代码 | 涨跌幅 | 成交额(亿元) | 成交额排名 | 上涨/下跌 | 领涨股 |")
    L.append("|---|---|---|---|---|---|---|---|")
    for r in ind:
        chg = f"{r['chg']:+.2f}%" if r.get("chg") is not None else "未取得"
        amt = f"{r['amount_yi']:,.2f}" if r.get("amount_yi") is not None else "未取得"
        cnt = (f"{r['up']}/{r['down']}" if r.get("up") is not None and r.get("down") is not None
               else "未取得")
        lead = (f"{r['lead_name']} {r['lead_chg']:+.2f}%"
                if r.get("lead_name") and r.get("lead_chg") is not None else "未取得")
        L.append(f"| {r['rank_chg']} | {r['name']} | {r['code']} | {chg} | "
                 f"{amt} | {r['rank_amt']} | {cnt} | {lead} |")
    L.append("")
    L.append("### 3.1 成交额前 10（换排序，同一批数据）")
    L.append("")
    L.append("| 成交额排名 | 行业名称 | 行业代码 | 成交额(亿元) | 涨跌幅 | 涨幅排名 |")
    L.append("|---|---|---|---|---|---|")
    for r in sorted(ind, key=lambda x: x["rank_amt"])[:10]:
        L.append(f"| {r['rank_amt']} | {r['name']} | {r['code']} | {r['amount_yi']:,.2f} | "
                 f"{r['chg']:+.2f}% | {r['rank_chg']} |")
    L.append("")
    L.append("## 4. 主线持续性：领涨前三的近5个交易日累计涨跌幅")
    L.append("")
    L.append(f"口径：{sus['window_text']}")
    L.append("")
    L.append("| 今日排名 | 行业 | 代码 | 今日 | 近5日累计 | 起止日期 | 基准收盘 | 今日收盘 |")
    L.append("|---|---|---|---|---|---|---|---|")
    for r in sus["rows"]:
        c = r.get("cum5")
        if c:
            L.append(f"| {r['rank_chg']} | {r['name']} | {r['code']} | {r['chg']:+.2f}% | "
                     f"**{c['cum']:+.2f}%** | {c['start']} ~ {c['end']}（基准 {c['base_date']}） | "
                     f"{c['base_close']:,.2f} | {c['end_close']:,.2f} |")
        else:
            L.append(f"| {r['rank_chg']} | {r['name']} | {r['code']} | {r['chg']:+.2f}% | 未取得 | — | — | — |")
    L.append("")
    L.append("## 5. 跨日轮换：上一交易日涨幅前三 → 今日表现")
    L.append("")
    L.append(f"上一交易日：**{rot['prev_date']}**。{rot['method']}")
    L.append("")
    L.append(f"| {rot['prev_date']}排名 | 行业 | 代码 | {rot['prev_date']}涨跌幅 | 今日涨跌幅 | 今日涨幅排名 | 今日成交额排名 | 排名变化 |")
    L.append("|---|---|---|---|---|---|---|---|")
    for r in rot["rows"]:
        chg = f"{r['chg']:+.2f}%" if r.get("chg") is not None else "未取得"
        rk = r.get("rank_chg") or "未取得"
        ra = r.get("rank_amt") or "未取得"
        delta = f"{r['prev_rank'] - r['rank_chg']:+d}" if r.get("rank_chg") else "未取得"
        L.append(f"| {r['prev_rank']} | {r['name']} | {r['code']} | {r['prev_chg']:+.2f}% | "
                 f"{chg} | {rk} | {ra} | {delta} |")
    L.append("")
    L.append("## 6. 主线判断所需的其他对照（不做预测）")
    L.append("")
    top5 = sorted(ind, key=lambda x: x["rank_chg"])[:5]
    L.append("今日涨幅前五：" + "；".join(f"{r['name']} {r['chg']:+.2f}%（成交额{r['amount_yi']:,.1f}亿）" for r in top5))
    strong_amt = sorted(ind, key=lambda x: x["rank_amt"])[:3]
    L.append("")
    L.append("今日成交额前三：" + "；".join(f"{r['name']} {r['amount_yi']:,.1f}亿（{r['chg']:+.2f}%）" for r in strong_amt))
    L.append("")
    L.append("## 7. 完整性校验与未取得项")
    L.append("")
    L.append("| 校验项 | 结果 | 说明 |")
    L.append("|---|---|---|")
    for c in p["integrity"]:
        L.append(f"| {c['check']} | {c['status']} | {c['detail']} |")
    L.append("")
    if p["missing"]:
        L.append("**未取得项（不做推断、不补造）：**")
        for x in p["missing"]:
            L.append(f"- {x['item']}：{x['reason']}")
    else:
        L.append("**未取得项：无**")
    L.append("")
    L.append("---")
    L.append(f"本笔记由 close_note.py 自动生成，数据截至 {p['date']} 收盘。不构成投资建议。")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")


# ------------------------------------------------------------------- git 上传

def _run(cmd, check=True):
    # core.quotepath=false：否则中文路径被转义成 \346\224\266...，集合比对必然失败
    if cmd and cmd[0] == "git":
        cmd = ["git", "-c", "core.quotepath=false"] + list(cmd[1:])
    p = subprocess.run(cmd, cwd=REPO_DIR, capture_output=True, text=True, timeout=180)
    if check and p.returncode != 0:
        raise RuntimeError(f"命令失败: {' '.join(cmd)}\n{(p.stderr or p.stdout).strip()[:500]}")
    return p


def git_upload(rel_paths, msg):
    branch = _run(["git", "branch", "--show-current"]).stdout.strip()
    if branch != "main":
        raise RuntimeError(f"上传要求 main 分支，当前 {branch}")
    staged_before = set(_run(["git", "diff", "--cached", "--name-only"]).stdout.split())
    if staged_before:
        raise RuntimeError("暂存区已有其他文件，拒绝提交：" + "、".join(sorted(staged_before)[:8]))
    _run(["git", "add", "--"] + list(rel_paths))
    staged = set(_run(["git", "diff", "--cached", "--name-only"]).stdout.split())
    extra = staged - set(rel_paths)
    if extra:
        raise RuntimeError("暂存了预期外文件：" + "、".join(sorted(extra)[:8]))
    if _run(["git", "diff", "--cached", "--quiet"], check=False).returncode == 1:
        _run(["git", "commit", "-m", msg])
    push = _run(["git", "push", "origin", "main"], check=False)
    if push.returncode != 0:
        blob = (push.stderr or "") + (push.stdout or "")
        if ("fetch first" in blob or "non-fast-forward" in blob
                or "Updates were rejected" in blob):
            _run(["git", "fetch", "origin", "main"])
            ahead = _run(["git", "diff", "--name-only", "HEAD", "origin/main"]).stdout.split()
            code = [p for p in ahead if os.path.splitext(p)[1].lower() not in
                    (".json", ".csv", ".md", ".xlsx", ".txt", ".log")]
            if code:
                raise RuntimeError("远程领先包含代码/配置，需人工合并：" + "、".join(code[:6]))
            if ahead:
                _run(["git", "merge", "origin/main", "--no-edit"])
            _run(["git", "push", "origin", "main"])
        else:
            raise RuntimeError(f"git push 失败：{blob.strip()[:400]}")
    return _run(["git", "rev-parse", "--short", "HEAD"]).stdout.strip()


def send_qq(text):
    """直接推送 QQ 文本；失败则原文打到 stdout 兜底（与全系统 qq_send 用法一致）"""
    try:
        import qq_send
        ok = qq_send.send_report(text, openid=QQ_OPENID)
        if not ok:
            print(text)
        return ok
    except Exception as exc:                          # noqa: BLE001
        print(text)
        print(f"[close_note] QQ 通知失败: {exc}", file=sys.stderr)
        return False


def alert(text):
    print(f"[close_note] {text}", file=sys.stderr)
    send_qq(f"⚠️ 收盘笔记异常\n{text}")


def qq_notify(p, commit):
    m, ind, rot = p["market"], p["industries"], p["rotation"]
    top3 = sorted(ind, key=lambda x: x["rank_chg"])[:3]
    lines = [f"📊 收盘笔记 {p['date']} 已生成并推送 git（{commit}）",
             f"行情时点 {m.get('quote_time', '未取得')}｜沪深成交额 {m.get('total_amount_yi')} 亿",
             "涨幅前三：" + "、".join(f"{r['name']}{r['chg']:+.2f}%({r['amount_yi']:,.0f}亿)" for r in top3)]
    if m.get("breadth"):
        lines.append(f"涨跌家数 {m['breadth']['up']}↑/{m['breadth']['down']}↓　"
                     f"涨停{m.get('limit_up', {}).get('count')}/跌停{m.get('limit_down', {}).get('count')}")
    lines.append(f"跨日：{rot['prev_date']}前三 → 今日 " +
                 "、".join(f"{r['name']}{r.get('chg') if r.get('chg') is not None else '未取得'}"
                          f"({r.get('rank_chg') or '未取得'}名)" for r in rot["rows"]))
    return send_qq("\n".join(lines))


# ------------------------------------------------------------------------ main

def main():
    ap = argparse.ArgumentParser(description="每日收盘笔记（行业榜/持续性/轮换/市场概览）→ git")
    ap.add_argument("--date", default="", help="YYYYMMDD，默认今天")
    ap.add_argument("--no-git", action="store_true")
    ap.add_argument("--no-qq", action="store_true")
    ap.add_argument("--refresh-members", action="store_true", help="强制重建板块成分缓存")
    args = ap.parse_args()

    today = args.date or time.strftime("%Y%m%d")
    today_iso = f"{today[:4]}-{today[4:6]}-{today[6:]}"
    outdir = os.path.join(NOTES_DIR, today_iso)
    os.makedirs(outdir, exist_ok=True)

    # ① 收盘校验：非交易日/盘中一律拒绝，避免生成收盘前快照
    idx = fetch_indices()
    sh = idx.get("sh000001")
    if not sh:
        print("❌ 无法取得上证指数行情，拒绝生成（不补造）", file=sys.stderr)
        return 3
    quote_date, quote_time = sh["date"], sh["time"]
    if quote_date != today_iso:
        # 非交易日：不生成、不发 QQ（静默跳过，避免节假日刷屏）
        print(f"今日非交易日（上证指数行情日期 {quote_date} ≠ {today_iso}），未生成收盘笔记，"
              f"不补造任何数据")
        return 0
    if quote_time < "15:00:00":
        alert(f"当前行情时点 {quote_time} 未收盘，拒绝生成收盘笔记（禁止盘中午盘快照）")
        return 4
    note_check("收盘时点", True, f"上证指数行情 {quote_date} {quote_time}，为收盘后数据")

    # ② 行业榜（完整 90 行）+ 原样快照（自 2026-10-20 起每日存一份）
    page_blocked = None
    try:
        board = fetch_industry_board()
        rows, page_info = board["rows"], board["page_info"]
        snap_path = save_snapshot(outdir, today, board)
        note_check("行业榜原样快照", os.path.exists(snap_path),
                   f"{os.path.relpath(snap_path, REPO_DIR)}（抓取于 {board['captured_at']}；"
                   f"{len(board['pages'])} 个原始页面 + {len(board['snap_rows'])} 行原样数据）")
    except SrcBlocked as exc:
        page_blocked = str(exc)
        board = None
        names, name_src = board_names_from_history()
        rows = fetch_board_from_indices(names, today_iso)
        page_info = f"兜底({name_src})"
        snap_path = ""
        note_check("行业榜来源", len(rows) >= MIN_INDUSTRIES,
                   f"榜单页面被风控（{page_blocked}）→ 兜底模式：板块指数收盘接口+板块日K 生成涨跌幅/成交额，"
                   f"板块清单来自{name_src}（{len(rows)} 个板块）")
        note_missing("行业榜原样快照", f"同花顺榜单页被风控（{page_blocked}），当日未抓取，不补造")
        note_missing("净流入/总成交量/均价", "同花顺榜单页被风控，兜底模式无法取得这三列")
    ranks = sorted(r["rank_chg"] for r in rows)
    note_check("行业榜完整性", len(rows) >= MIN_INDUSTRIES,
               f"取到 {len(rows)} 个同花顺行业（期望 {EXPECT_INDUSTRIES}，分页 {page_info or '单页'}）")
    continuous = ranks == list(range(1, len(rows) + 1))
    note_check("涨幅排名连续", continuous, f"序号 1..{len(rows)}" if continuous else f"缺号/重号：{ranks[:5]}...")
    if not rows:
        alert("同花顺行业榜为空，终止（不补造）")
        return 3
    n_chg_missing = sum(1 for r in rows if r["chg"] is None)
    n_amt_missing = sum(1 for r in rows if r["amount_yi"] is None)
    note_check("行业字段完整", n_chg_missing == 0 and n_amt_missing == 0,
               f"涨跌幅缺失 {n_chg_missing} 行，成交额缺失 {n_amt_missing} 行")

    # ③ 市场宽度（剔除北交所）+ 板块成分剔除北交所 + 涨跌停
    breadth, stock_index = fetch_universe()
    if breadth:
        note_check("涨跌家数", True,
                   f"沪深A股 {breadth['total']} 只（已剔除北交所 {breadth['excluded_bj']} 只）："
                   f"{breadth['up']}↑/{breadth['down']}↓/{breadth['flat']}-")
    members_map, members_meta = build_members_cache(rows, force=args.refresh_members)
    ex = apply_bj_exclusion(rows, stock_index or {}, members_map)
    note_check("行业成分剔除北交所", not ex["failed"],
               f"{ex['boards_ok']}/{ex['boards_total']} 个板块按成分重算（成分缓存 {members_meta.get('updated') or '未取得'}，"
               f"模式 {members_meta['mode']}），共剔除北交所成分 {ex['excluded_members']} 个"
               + (f"；失败板块：{'、'.join(ex['failed'][:6])}" if ex["failed"] else ""))
    if ex["failed"]:
        note_missing("行业榜北交所剔除（部分/全部板块未生效）",
                     f"{len(ex['failed'])}/{ex['boards_total']} 个板块成分未取到（同花顺成分页被风控），"
                     f"这些板块的成交额/上涨下跌家数/领涨股仍为页面聚合原值（含北交所）："
                     + "、".join(x.split("[")[0] for x in ex["failed"][:12])
                     + ("…" if len(ex["failed"]) > 12 else ""))
    zt = fetch_pool(EM_ZT, today)
    dt = fetch_pool(EM_DT, today)
    ladder = build_ladder(zt["stocks"])
    pool_dates_ok = zt["qdate"] == today and dt["qdate"] == today
    note_check("涨跌停池", pool_dates_ok and zt["count"] is not None and dt["count"] is not None,
               f"涨停 {zt['count']} / 跌停 {dt['count']}（东财原池 {zt['raw_count']}/{dt['raw_count']}，"
               f"剔除北交所 {zt['excluded_bj']}/{dt['excluded_bj']}；qdate "
               f"{zt['qdate'] or '未取得'}/{dt['qdate'] or '未取得'}，应为 {today}）")
    if not pool_dates_ok:
        note_missing("涨跌停/连板梯队", f"东财池日期 {zt['qdate']}/{dt['qdate']} ≠ {today}，非当日数据")

    # ④ 行业日K + 上一交易日榜（优先原样快照；无快照才用日K推算并注明）
    top3 = sorted(rows, key=lambda x: x["rank_chg"])[:3]
    bars_by_code, prev_rows = enrich_industries(rows, today_iso)
    prev_date = prev_rows[0]["date"] if prev_rows else "未取得"
    prev_snap = load_snapshot(os.path.join(NOTES_DIR, prev_date)) if prev_date != "未取得" else None
    if prev_snap:
        snap_sorted = sorted(prev_snap["rows"], key=lambda x: x.get("rank_chg") or 10 ** 6)[:3]
        prev_top3 = [{"code": r.get("code"), "name": r.get("name"), "chg": r.get("chg"),
                      "rank_chg": r.get("rank_chg")} for r in snap_sorted]
        rot_source = "snapshot"
        rot_method = (f"{prev_date} 榜单取同花顺行业榜原样快照 {prev_snap['_file']}"
                      f"（抓取于 {prev_snap.get('captured_at')}；同源同分类：同花顺行业二级，按当日涨跌幅降序）")
        note_check("上一交易日行业榜", len(prev_top3) == 3,
                   f"原样快照 {prev_snap['_file']}（{len(prev_snap['rows'])} 行，抓取于 {prev_snap.get('captured_at')}）")
    elif prev_rows:
        prev_top3 = prev_rows[:3]
        rot_source = "kline_estimate"
        rot_method = (f"{prev_date} 榜单由同花顺同一分类（行业二级）的板块指数日K收盘推算："
                      f"当日涨跌幅 = 当日收盘/前一交易日收盘 - 1，再按涨跌幅降序排名"
                      f"（与今日榜单同源同分类；原样快照自 2026-10-20 起保存，故此前日期只能推算）")
        note_check("上一交易日行业榜", len(prev_rows) >= MIN_INDUSTRIES,
                   f"无 {prev_date} 原样快照，改用板块指数日K推算 {len(prev_rows)} 个行业")
    else:
        prev_top3, rot_source, rot_method = [], "none", "未取得（既无原样快照，板块日K也不足2根）"
        note_missing("上一交易日行业榜", "既无原样快照，板块指数日K也不足2根")

    # ⑤ 校验：页面涨跌幅 vs 板块指数日K推算
    diffs = []
    for r in rows:
        hist = [b for b in (bars_by_code.get(r["code"]) or []) if b["date"] < today_iso]
        if not hist or r["chg"] is None or not r.get("close_rt"):
            continue
        prev_close, today_close = hist[-1]["close"], r["close_rt"]
        if prev_close <= 0:
            continue
        k_chg = (today_close / prev_close - 1) * 100
        diffs.append((abs(k_chg - r["chg"]), r["name"], round(k_chg, 2), r["chg"]))
    if diffs:
        diffs.sort(reverse=True)
        bad = [d for d in diffs if d[0] > 0.15]
        note_check("涨跌幅交叉校验", not bad,
                   f"覆盖 {len(diffs)} 个板块；最大偏差 {diffs[0][1]} {diffs[0][0]:.2f}pp"
                   f"（页面 {diffs[0][3]:+.2f}% vs 收盘点位/前日收盘 {diffs[0][2]:+.2f}%）"
                   + (f"；超差板块：{', '.join(b[1] for b in bad[:6])}" if bad else ""))
    else:
        note_missing("涨跌幅交叉校验", "无可用板块（日K或收盘点位缺失）")
    # ⑥ 校验：页面成交额（原值，含北交所成分） vs 板块收盘实时接口
    amt_bad = []
    for r in rows:
        if r.get("amount_rt_yi") and r.get("amount_yi_page"):
            dev = abs(r["amount_rt_yi"] - r["amount_yi_page"]) / r["amount_yi_page"]
            if dev > 0.005:
                amt_bad.append((r["name"], r["amount_yi_page"], r["amount_rt_yi"]))
    note_check("成交额交叉校验", not amt_bad,
               f"页面原值 vs 板块收盘实时接口（覆盖 "
               f"{sum(1 for r in rows if r.get('amount_rt_yi'))} 个板块），"
               + ("全部一致（偏差≤0.5%）" if not amt_bad else f"偏差超0.5%：{amt_bad[:3]}"))
    # ⑥b 剔除北交所对成交额的影响（可量化、可复核）
    sum_page = round(sum(r.get("amount_yi_page") or 0 for r in rows), 2)
    devs = []
    for r in rows:
        a_page, a_ex = r.get("amount_yi_page"), r.get("amount_yi")
        if a_page and a_ex is not None and a_page > 0:
            devs.append(((a_page - a_ex) / a_page, r["name"], a_page, a_ex))
    if devs:
        devs.sort(reverse=True)
        note_check("剔除北交所影响", True,
                   f"Σ板块成交额 页面原值 {sum_page:,.1f}亿 → 剔除北交所后 "
                   f"{round(sum(r.get('amount_yi') or 0 for r in rows), 2):,.1f}亿；"
                   f"单板块最大降幅 {devs[0][1]} {devs[0][0]*100:.2f}%"
                   f"（{devs[0][2]:,.1f}→{devs[0][3]:,.1f}亿）")
    # ⑦ 校验：Σ行业成交额（剔除北交所） vs 沪深总成交额
    total_amount = round(sh["amount_yi"] + idx["sz399106"]["amount_yi"], 2)
    sum_ind = round(sum(r["amount_yi"] or 0 for r in rows), 2)
    ratio = sum_ind / total_amount if total_amount else 0
    note_check("成交额总量校验", 0.95 <= ratio <= 1.05,
               f"Σ行业成交额（剔除北交所后 {ex['boards_ok']}/{ex['boards_total']} 板块生效）"
               f"{sum_ind:,.1f}亿 / 沪深合计 {total_amount:,.1f}亿 = {ratio*100:.1f}%")

    # ⑧ 组装
    for r in rows:
        bars = bars_by_code.get(r["code"]) or []
        c5 = cum_window(bars, today_iso, r.get("close_rt"))
        r["cum5"] = c5
    for r in prev_top3:
        cur = next((x for x in rows if x["code"] == r["code"]), None)
        r["today"] = cur
    rot_rows = [{"prev_rank": i, "name": r["name"], "code": r["code"], "prev_chg": r["chg"],
                 "chg": (r["today"] or {}).get("chg"),
                 "rank_chg": (r["today"] or {}).get("rank_chg"),
                 "rank_amt": (r["today"] or {}).get("rank_amt")}
                for i, r in enumerate(prev_top3, 1)]

    sus_rows = []
    for r in top3:
        sus_rows.append({"rank_chg": r["rank_chg"], "name": r["name"], "code": r["code"],
                         "chg": r["chg"], "cum5": r["cum5"]})
        if not r["cum5"]:
            note_missing(f"{r['name']} 近5日累计", "板块指数日K不足6根")
    window_text = ("近5个交易日累计涨跌幅 = 板块指数收盘价复利累乘："
                   "以窗口前一交易日收盘为基准，区间含首尾交易日；"
                   f"今日收盘取同花顺板块指数收盘实时接口，历史日收盘取同花顺板块日K。"
                   f"本期区间 {sus_rows[0]['cum5']['start']} ~ {sus_rows[0]['cum5']['end']}"
                   if sus_rows and sus_rows[0]["cum5"] else "未取得（板块日K不足）")

    snap_meta = ({"file": os.path.relpath(snap_path, REPO_DIR),
                  "captured_at": board["captured_at"], "pages": len(board["pages"]),
                  "rows": len(board["snap_rows"]),
                  "html": [os.path.relpath(os.path.join(NOTES_DIR, today_iso, SNAPSHOT_DIR,
                                                        f"ths_industry_page{pg['page']}.html"), REPO_DIR)
                           for pg in board["pages"]]}
                 if board else {"file": "", "captured_at": "", "pages": 0, "rows": 0,
                                "html": [], "blocked": page_blocked})

    payload = {
        "date": today_iso,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "market": {
            "indices": idx,
            "quote_time": f"{quote_date} {quote_time}",
            "total_amount_yi": total_amount,
            "breadth": breadth,
            "limit_up": {"count": zt["count"], "raw_count": zt["raw_count"],
                         "excluded_bj": zt["excluded_bj"],
                         "stocks": [{"code": s.get("c"), "name": s.get("n"), "boards": s.get("lbc"),
                                     "industry": s.get("hybk"), "first_seal": s.get("fbt")}
                                    for s in zt["stocks"]]},
            "limit_down": {"count": dt["count"], "raw_count": dt["raw_count"],
                           "excluded_bj": dt["excluded_bj"],
                           "stocks": [{"code": s.get("c"), "name": s.get("n"),
                                       "industry": s.get("hybk")} for s in dt["stocks"]]},
            "ladder": ladder,
        },
        "bj_exclusion": {"指数": "北证50 不纳入（指数表仅沪深/科创/创业板）",
                         "涨跌家数剔除家数": (breadth or {}).get("excluded_bj"),
                         "涨停池剔除家数": zt["excluded_bj"], "跌停池剔除家数": dt["excluded_bj"],
                         "行业成分剔除个数": ex["excluded_members"],
                         "板块重算": f"{ex['boards_ok']}/{ex['boards_total']}",
                         "成分缓存": {"updated": members_meta.get("updated"),
                                      "mode": members_meta["mode"], "failed": members_meta["failed"]}},
        "snapshot": snap_meta,
        "scope": {
            "行业分类体系": "同花顺行业（二级，90个板块），板块指数代码 881xxx；来源 q.10jqka.com.cn/thshy",
            "成分覆盖": "沪深主板/创业板/科创板；北交所已全部剔除（920/43/83/87/88），不含B股/基金/债券",
            "涨跌幅口径": "同花顺板块指数当日收盘涨跌幅（页面原始值，收盘后抓取）；该指数按其官方成分计算，"
                        "无法单独剔除北交所成分，故指数涨跌幅为官方原值",
            "成交额口径": "板块成分股当日成交额合计（按成分重算、已剔除北交所），单位亿元；与“净流入”列严格区分",
            "上涨下跌家数口径": "板块成分股剔除北交所后的当日涨跌家数（按成分重算，页面原值见原样快照）",
            "领涨股口径": "板块成分股剔除北交所后当日涨幅最高者（页面原值见原样快照）",
            "北交所剔除执行情况": (f"行业榜 {ex['boards_ok']}/{ex['boards_total']} 个板块已按成分剔除北交所"
                              + ("（其余板块成分未取到，成交额/涨跌家数/领涨股仍含北交所成分，见第 7 节）"
                                 if ex["failed"] else "（全部板块生效）")
                              + "；指数、涨跌家数、涨跌停、连板梯队一律不含北交所"),
            "市场统计口径": "沪深合计成交额 = 上证综指(000001) + 深证综指(399106)；"
                          "涨跌家数/涨跌停/连板梯队均为沪深A股口径（已剔除北交所）",
        },
        "sources": [
            {"item": "行业榜（90个板块）", "url": f"{THS_BASE}/index/field/199112/order/desc/page/N/",
             "data_date": today_iso, "as_of": quote_time, "closing": "是（收盘后抓取）"},
            {"item": "行业榜原样快照（每日存档）",
             "url": os.path.relpath(snap_path, REPO_DIR) if snap_path else "未取得（页面被风控）",
             "data_date": today_iso, "as_of": board["captured_at"] if board else "未取得",
             "closing": "是" if board else "未取得"},
            {"item": "板块成分股（剔北交所用）", "url": f"{THS_BASE}/detail/code/<板块代码>/page/N/",
             "data_date": f"成分缓存 {members_meta.get('updated') or '未取得'}",
             "as_of": f"模式 {members_meta['mode']}", "closing": "成分表（非行情）"},
            {"item": "板块指数收盘点位/成交额", "url": "http://d.10jqka.com.cn/v6/realhead/bk_<code>/defer/last.js",
             "data_date": today_iso, "as_of": quote_time, "closing": "是"},
            {"item": "板块指数日K（近5日；无快照时推算上一交易日榜）",
             "url": "http://d.10jqka.com.cn/v6/line/bk_<code>/01/<year>.js",
             "data_date": f"截至 {prev_date}", "as_of": "日K收盘", "closing": "是"},
            {"item": "指数/成交额", "url": f"https://hq.sinajs.cn/list={','.join(c for c, _ in INDEX_LIST)}",
             "data_date": quote_date, "as_of": quote_time, "closing": "是"},
            {"item": "涨跌家数（hs_a 全量，剔除北交所）",
             "url": "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?node=hs_a",
             "data_date": today_iso, "as_of": f"收盘后（快照 {time.strftime('%H:%M:%S')}）", "closing": "是"},
            {"item": "涨停池/跌停池/连板数（剔除北交所）",
             "url": "https://push2ex.eastmoney.com/getTopicZTPool?date=YYYYMMDD（跌停 getTopicDTPool）",
             "data_date": today_iso, "as_of": "收盘后", "closing": "是"},
        ],
        "integrity": CHECKS,
        "missing": MISSING,
        "industries": rows,
        "sustainability": {"rows": sus_rows, "window_text": window_text},
        "rotation": {"prev_date": prev_date, "source": rot_source, "method": rot_method,
                     "rows": rot_rows},
    }

    # ⑨ 落文件
    base = f"收盘笔记_{today}"
    md_path = os.path.join(outdir, base + ".md")
    xlsx_path = os.path.join(outdir, base + ".xlsx")
    csv_path = os.path.join(outdir, f"行业榜_{today}.csv")
    json_path = os.path.join(outdir, f"raw_{today}.json")
    write_md(md_path, payload)
    write_csv(csv_path, rows)
    write_xlsx(xlsx_path, payload)
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    rel = [os.path.relpath(p_, REPO_DIR)
           for p_ in (md_path, csv_path, xlsx_path, json_path, snap_path)
           if p_ and os.path.exists(p_)]
    if board:
        rel += [os.path.relpath(os.path.join(outdir, SNAPSHOT_DIR, f"ths_industry_page{pg['page']}.html"),
                                REPO_DIR) for pg in board["pages"]]
    print(f"[close_note] ✅ 生成 {today} 收盘笔记：{len(rows)} 个行业", file=sys.stderr)
    print(f"[close_note]    目录 {outdir}", file=sys.stderr)
    for p_ in rel:
        print(f"[close_note]    - {p_}", file=sys.stderr)

    commit = ""
    if not args.no_git:
        try:
            commit = git_upload(rel, f"收盘笔记 {today_iso}（行业榜90个/持续性/跨日轮换/市场概览）")
            print(f"[close_note] ✅ git push 成功 commit={commit}", file=sys.stderr)
        except Exception as exc:                      # noqa: BLE001
            alert(f"git 上传失败：{exc}\n文件已保留在 {outdir}，可修复后重跑 --no-git 之外的命令")
            return 1
    if not args.no_qq and commit:
        qq_notify(payload, commit)

    # 控制台摘要
    print(f"\n=== 收盘笔记 {today_iso} === 行情时点 {quote_date} {quote_time}")
    if breadth:
        print(f"沪深成交额 {total_amount:,.1f}亿｜涨跌 {breadth['up']}↑/{breadth['down']}↓"
              f"（已剔除北交所 {breadth['excluded_bj']} 只）")
    else:
        print(f"沪深成交额 {total_amount:,.1f}亿（涨跌家数未取得）")
    print(f"涨停 {zt['count']} / 跌停 {dt['count']}"
          f"（东财原池 {zt['raw_count']}/{dt['raw_count']}，已剔除北交所）")
    for r in top3:
        c5 = r.get("cum5") or {}
        print(f"  {r['rank_chg']}. {r['name']}({r['code']}) {r['chg']:+.2f}% "
              f"成交额{r['amount_yi']:,.1f}亿(第{r['rank_amt']}) 近5日{c5.get('cum', '未取得')}%")
    print(f"上一交易日({prev_date})前三 → 今日：")
    for r in rot_rows:
        print(f"  {r['prev_rank']}. {r['name']} {r['prev_chg']:+.2f}% → 今日 "
              f"{r['chg'] if r['chg'] is not None else '未取得'}% 排名{r['rank_chg'] or '未取得'}")
    if MISSING:
        print("未取得：", "；".join(f"{x['item']}" for x in MISSING))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:                          # noqa: BLE001
        import traceback
        traceback.print_exc()
        try:
            send_qq(f"⚠️ 收盘笔记脚本异常 {time.strftime('%Y-%m-%d %H:%M')}\n"
                    f"{type(exc).__name__}: {exc}")
        except Exception:                             # noqa: BLE001
            pass
        sys.exit(1)
