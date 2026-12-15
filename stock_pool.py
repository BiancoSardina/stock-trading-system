#!/usr/bin/env python3
"""
当前生产入口已切换 startup/v1：整理启动/超跌企稳两条路径，机会评分优先，
MA20/MA60与传统强势分仅作背景。下述V1.x说明及generate_pool旧分支保留用于历史格式兼容。
研究参数、价格区间和部署边界见 STARTUP_RESEARCH.md。

股票池V1.3 — 主程序（stock_pool.py）
====================================
每日 17:30 运行：全流程串行 8-12 分钟
  ① 全市场拉取（新浪，供涨跌家数统计；2026-09-23 起市场评分复用本轮列表）
  ② 市场状态（复用 short_term.market_score，涨跌家数由①统计传入）
  ③ 基础过滤（stock_scanner）→ 行业映射 + 行业强度评分（industry_rank，不再硬过滤）
  ④ 候选=全量基础过滤股票（附行业标签；--fast 按成交额粗筛前N只）
  ⑤ 全量五因子评分（复用 short_term 五因子函数 + 新浪K线，K线加间隔防456限流）
  ⑥ 位置风险修正（rise20/偏离MA20/RSI）+ 位置硬排除（>30%涨幅/偏离>12% 出局）
  ⑦ 行业准入（<40排除；40-55仅watch且需个股≥75）—— 行业"不拖后腿"
  ⑧ 综合排序 + 生命周期 + 池生成（V1.2：个股底线+趋势硬条件+行业配额，容量上限不填满）
  ⑨ 输出 stock_pool.json

V1.2 核心（设计见 stock_pool_design_v2.md）：
  评分目标修正：找全市场最强个股（个股0.85），行业只做约束（0.15权重 + 准入线 + 配额），
  不再是"最强行业里最强股票"（V1.1 行业硬过滤≥70 导致 core 被单行业垄断）。

V1.3 收紧（2026-08-10 用户诊断"池里全是涨多的票"）：
  · 位置硬排除 50%/20% → 30%/12%
  · 位置扣分起扣线 30%/20% → 15%/6%（15-25%扣5 / 25-35%扣10 / >35%扣15）
  · 动量/RS 因子 chg20 涨幅加分 6分封顶 → 3分封顶（_f_momentum/_f_rs 加 chg20_cap 参数，
    默认6=盘中分析行为不变，股票池传3）

V1.3.1 CORE_STRONG 强者通道（2026-08-10 用户方案：B/C弱市空池兜底）：
  · 普通池 B/C 市门槛（80/85）收紧后易空池 → 开精品通道：前置强条件全过（个股≥85/行业≥65/
    RS≥15/资金≥18/趋势成立）才享综合分 78 门槛（不享受宽容期）；D市禁买不开
  · 容量≤3（占 core 总量8内，单行业配额同普通core），level="strong" 标记供外部AI裁决使用。
  · 降级=条件不满足自动回落普通池判断（RS 回到15/行业65才能再入，天然缓冲）

V1.4（2026-09-07 用户改版）：core 容量 A/B/C 全部 12/10/8 → 5（D 仍 0）；
  watch 容量 A/B/C/D 全部 → 8；行业配额 core≤2/watch≤3 → 全池同行业只取最强 1 只
  （core/watch 共享 ind_used 计数，按 total 降序先到先得；同分时个股分高者优先）。

用法：
  python3 stock_pool.py            # 完整生成（全量评分 ~10分钟）
  python3 stock_pool.py --limit 100  # 快速测试（只评分前N只）
  python3 stock_pool.py --fast      # 降级：按成交额粗筛前400只精评（~5分钟）
"""
import argparse
import json
import os
import sys
import time
import urllib.request
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

import short_term
from runtime import macd, positive, exclusive, data_path, quote_is_fresh, weekly_averages, align_daily_bars
import stock_scanner
import board_policy
import industry_rank
import pool_mode
import stock_pool_manager as spm
import startup_policy
import daily_history
from pool_batch import write_path
from runtime import atomic_json

# ===== 评分常量（V1.2：评分目标=全市场最强个股，行业"不拖后腿"；设计见 stock_pool_design_v2.md）=====
SCORE_W_STOCK = 0.85        # 综合评分：个股权重（V1.1 0.7 → 个股主导）
SCORE_W_INDUSTRY = 0.15     # 综合评分：行业权重（V1.1 0.3 → 行业只微调）
IND_ELIMINATE = 40          # 行业准入：<40 排除（行业拖后腿，短线不做）
IND_CORE_MIN = 55           # 行业准入：<55 只能进 watch（不能进 core）
IND_WATCH_STRONG = 75       # 行业40-55 的票进 watch 需个股五因子≥75（弱行业里必须强者）
CORE_MAX_PER_IND = 1        # 行业配额：全池同行业只取最强1只（2026-09-07 用户改版，原2；core/watch共享计数）
WATCH_MAX_PER_IND = 1       # 行业配额：同上（原3；两常量必须同为1，共享计数才能实现全池行业唯一）
CORE_STOCK_MIN = 70         # 个股底线：core 需个股五因子≥70（A级）
WATCH_STOCK_MIN = 60        # 个股底线：watch 需个股五因子≥60（B级）
WATCH_TOTAL_MIN = 65        # watch 综合分底线（设计文档v1：watch 65≤总分<core门槛；2026-08-12修复空池bug）
POS_EXCLUDE_RISE20 = 30     # 位置硬排除：20日涨幅>30% 直接出局（V1.3收紧，原50%放行太多高位票）
POS_EXCLUDE_DIST = 12       # 位置硬排除：偏离MA20>12% 直接出局（原20%）
KLINE_SLEEP = 0.05          # K线请求间隔（秒，串行/重试路径防456限流）
SCORE_WORKERS = int(os.environ.get("SCORE_WORKERS", "6"))   # 并发评分数（2026-10-17 全板块候选3000+）

FAST_PRESCREEN = 400        # --fast 模式：实时行情粗筛前N只再精评（降级用）
MAX_POS_DEDUCT = 30         # 位置扣分上限

# ===== CORE_STRONG 强者通道（V1.3.1 2026-08-10 用户方案：C市空池兜底，弱市精选极强龙头）=====
# 设计要点：普通池 C 市 85 分门槛在 V1.3 收紧后容易空池 → 开一条"前置强条件全过才享低综合分"的精品通道。
# 降级=条件不满足自动回落普通池判断（RS 需回到 15 / 行业回到 65 才能再入，天然有缓冲）。
STRONG_MARKET = ("B", "C")  # 开启市场：B/C弱市都开（2026-08-10 实测 B 市也空池；D市禁买不开；A市门槛低不需要）
STRONG_STOCK_MIN = 85       # 个股五因子≥85（V1.3压档口径，等效旧版92）
STRONG_IND_MIN = 65         # 行业≥65（普通core≥55；弱市需行业资金支持）
STRONG_RS_MIN = 15          # RS≥15（V1.3收紧档满分17：跑赢上证>10%+跑赢300>5%+20日微涨）
STRONG_CAPITAL_MIN = 18     # 资金≥18（全量评分口径=量能8+换手4~6+流动性4~6，主力资金缺失）
STRONG_TOTAL_MIN = 78       # 综合分（扣分后）≥78（普通C市85；前置强条件全过才享78）
STRONG_MAX = 3              # 容量≤3（弱市不抱太多；占core容量5之内，受全池行业唯一约束）

# ===== 位置风险修正（V1.1 修改二，total 层扣分，不进五因子）=====
# V1.3 收紧（2026-08-10 用户诊断：池里全是涨多的票）：起扣线 30%→15%、20%→6%，与硬排除线(30/12)衔接
def position_deduct(rise20, dist_ma20, rsi14):
    """
    返回 (扣分, 明细列表)
      rise20 15-25%→扣5；25-35%→扣10；>35%→扣15（>30 已被硬排除，档位为冗余保险）
      dist_ma20 6-10%→扣5；>10%→扣10（>12 已被硬排除）
      rsi14 70-80→扣5；>80→扣10
    """
    deduct, reasons = 0, []
    if rise20 is not None:
        if rise20 > 35:
            deduct += 15
            reasons.append(f"20日涨幅{rise20:.1f}%>35%扣15")
        elif rise20 > 25:
            deduct += 10
            reasons.append(f"20日涨幅{rise20:.1f}%>25%扣10")
        elif rise20 > 15:
            deduct += 5
            reasons.append(f"20日涨幅{rise20:.1f}%>15%扣5")
    if dist_ma20 is not None:
        if dist_ma20 > 10:
            deduct += 10
            reasons.append(f"偏离MA20 {dist_ma20:.1f}%>10%扣10")
        elif dist_ma20 > 6:
            deduct += 5
            reasons.append(f"偏离MA20 {dist_ma20:.1f}%>6%扣5")
    if rsi14 is not None:
        if rsi14 > 80:
            deduct += 10
            reasons.append(f"RSI{rsi14:.0f}>80扣10")
        elif rsi14 > 70:
            deduct += 5
            reasons.append(f"RSI{rsi14:.0f}>70扣5")
    return min(deduct, MAX_POS_DEDUCT), reasons


def _get_kline(code, days=120):
    """个股日K线（quotes.sina.cn 端点——实测连续20次无456限流；money.finance 端点会限流）"""
    pref = board_policy.sina_prefix(code)
    url = (f"https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
           f"?symbol={pref}{code}&scale=240&ma=no&datalen={days}")
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "ignore"))
    except Exception:
        return []


def score_stock(code, name, ind_score, bench_chg20, bench300_chg20, amount=None, turnover=None):
    """
    单只股票五因子评分 + 位置修正，返回完整条目 dict（或 None）。
    复用 short_term 的 get_rt/calc_*/_f_* 函数，口径与盘中分析一致（K线用抗限流端点）。
    amount/turnover：当日成交额/换手率（来自基础过滤），用于资金因子。
    """
    try:
        rt = short_term.get_rt(code)
    except Exception:
        return None
    if not rt or not quote_is_fresh(rt) or not positive(rt.get("cur")) or not positive(rt.get("prev")):
        return None
    try:
        kline = align_daily_bars(daily_history.get(code, 120, rt, lambda: _get_kline(code, 120)), rt)
        closes = [float(k["close"]) for k in kline]
        highs = [float(k["high"]) for k in kline]
        lows = [float(k["low"]) for k in kline]
        vols = [int(k["volume"]) for k in kline]
    except Exception:
        return None
    if not all(positive(x) for x in closes + highs + lows):
        return None
    if len(closes) < 60:
        # 数据不足而非取数失败：新股上市不足 60 个交易日（实测最短仅 2 日），
        # 东财 push2his 本机黑洞、腾讯/新浪旧代码均查无历史。若按“失败”计数会顶爆
        # 容忍阈值(15)导致整池中止，故按显式排除（写进位置硬排除清单+scan_metrics.short_history）。
        return {"code": code, "name": name,
                "_exclude": f"历史K线不足60日（仅{len(closes)}日，上市时间不足，无法评分）"}

    if not quote_is_fresh(rt) or not positive(rt.get("cur")) or not positive(rt.get("prev")):
        return None
    cur = rt["cur"]
    chg = round((cur - rt["prev"]) / rt["prev"] * 100, 2) if rt.get("prev") else 0.0
    ma5 = round(sum(closes[-5:]) / 5, 3) if len(closes) >= 5 else None
    ma10 = round(sum(closes[-10:]) / 10, 3) if len(closes) >= 10 else None
    ma20 = round(sum(closes[-20:]) / 20, 3) if len(closes) >= 20 else None
    ma60 = short_term.calc_ma(closes, 60)
    ma60_slope = None
    if len(closes) >= 65:
        ma60_prev = sum(closes[-65:-5]) / 60
        ma60_slope = round((ma60 - ma60_prev) / ma60_prev * 100, 2)
    rsi14 = short_term.calc_rsi(closes)
    atr14 = short_term.calc_atr(highs, lows, closes, 14)
    atr_pct = round(atr14 / cur * 100, 2) if atr14 and cur else None
    chg20 = round((cur / closes[-21] - 1) * 100, 2) if len(closes) >= 21 else None
    rs20 = round(chg20 - bench_chg20, 2) if chg20 is not None and bench_chg20 is not None else None
    rs20_300 = round(chg20 - bench300_chg20, 2) if chg20 is not None and bench300_chg20 is not None else None

    dif, dea, _hist = macd(closes)

    wma5, wma10 = weekly_averages(kline)
    bm = round(sum(closes[-20:]) / 20, 3) if len(closes) >= 20 else None

    hm = datetime.now().hour * 60 + datetime.now().minute
    elapsed = min(max(hm - 570, 0), 120) + min(max(hm - 780, 0), 120)
    progress = min(1., max(elapsed / 240, .05))
    avgv = sum(vols[-6:-1]) / 5
    vr = round(vols[-1] / progress / avgv, 2) if avgv > 0 else 1

    # 20日最大回撤
    max_dd20 = None
    if len(closes) >= 20:
        _peak, _dd = closes[-20], 0.0
        for _c in closes[-20:]:
            _peak = max(_peak, _c)
            _dd = min(_dd, (_c / _peak - 1) * 100)
        max_dd20 = round(_dd, 2)

    # 五因子（复用生产函数，口径一致）
    f_trend, _ = short_term._f_trend(cur, ma10, ma20, ma60, ma60_slope, bm, wma5, wma10)
    f_mom, _ = short_term._f_momentum(rsi14, dif, dea, chg20, chg20_cap=3)  # V1.3: 涨幅加分压档
    f_fund, _ = short_term._f_fund(vr, chg, {"turnover": turnover}, False)
    # V1.1 修改四：流动性评分并入资金因子（20日成交额 >10亿=6分/5-10亿=5/2-5亿=4，<2亿已被基础过滤淘汰）
    liq_extra = 0
    if amount is not None:
        liq_extra = 6 if amount > 10e8 else 5 if amount > 5e8 else 4
    f_fund = min(20, f_fund + liq_extra)
    f_rs, _ = short_term._f_rs(rs20, rs20_300, chg20, chg20_cap=3)  # V1.3: 涨幅加分压档
    f_risk, _ = short_term._f_risk(atr_pct, max_dd20)
    stock_score = min(100, f_trend + f_mom + f_fund + f_rs + f_risk)
    level, _ = short_term.score_grade(stock_score)

    # Old strength score is retained as background, never an early-entry gate.
    legacy_score = stock_score
    opportunity = startup_policy.evaluate(kline, rt, short_term.MARKET.get("state", "UNKNOWN"),
                                          benchmark=getattr(short_term, "STARTUP_BENCHMARK", {}))
    if opportunity["status"] == "数据不足":
        return None  # Count feed failures, rather than disguising them as rejections.
    if not opportunity["candidate"]:
        return {"code": code, "name": name, "_exclude": "；".join(opportunity["reasons"])}
    completed = startup_policy.completed_bars(kline, datetime.now().strftime("%Y-%m-%d"))
    # Sina daily volume is shares. Use a documented close*volume approximation
    # over completed sessions, not today's partial turnover or a budget test.
    historical_amount = sum(b["close"]*b["volume"] for b in completed[-20:])/20
    if historical_amount < stock_scanner.MIN_AMOUNT:
        return {"code": code, "name": name, "_exclude": "近20日均成交额近似值不足2亿元（流动性）"}
    stock_score = opportunity["score"]
    level, _ = short_term.score_grade(stock_score)

    # 位置风险修正
    rise20 = chg20  # rise20 = 20日涨幅（同 chg20）
    dist_ma20 = round((cur / ma20 - 1) * 100, 2) if ma20 else None
    # V1.2 位置硬排除（防高位接盘）：命中直接出局，不再进池（原V1.1仅扣分）
    if rise20 is not None and rise20 > POS_EXCLUDE_RISE20:
        return {"code": code, "name": name,
                "_exclude": f"20日涨幅{rise20:.1f}%>{POS_EXCLUDE_RISE20}%（高位）"}
    if dist_ma20 is not None and dist_ma20 > POS_EXCLUDE_DIST:
        return {"code": code, "name": name,
                "_exclude": f"偏离MA20 {dist_ma20:.1f}%>{POS_EXCLUDE_DIST}%（高位）"}
    deduct, pos_reasons = position_deduct(rise20, dist_ma20, rsi14)

    total = round(stock_score * SCORE_W_STOCK + ind_score * SCORE_W_INDUSTRY - deduct, 1)

    return {
        "code": code, "name": name,
        "stock_score": stock_score, "level": level, "grade": level,
        "score_basis": startup_policy.VERSION,
        "strength_score": legacy_score,
        "opportunity": opportunity,
        "buy_state": startup_policy.buy_state_record(opportunity),
        "historical_amount_20": round(historical_amount, 2),
        "total_score": total,
        "factor": opportunity["factors"],
        "position": {"rise20": round(rise20, 2) if rise20 is not None else None,
                     "distance_ma20": dist_ma20,
                     "rsi14": round(rsi14, 1) if rsi14 is not None else None,
                     "deduct": deduct, "reasons": pos_reasons},
        "trend": {"above_ma20": bool(ma20 and cur > ma20),
                  "above_ma60": bool(ma60 and cur > ma60),
                  "ma20_gt_ma60": bool(ma20 and ma60 and ma20 > ma60)},
        "chg20": chg20, "price": cur,
        "levels": {"ma5": ma5, "ma10": ma10, "ma20": ma20, "ma60": ma60,
                   "ma60_slope": ma60_slope, "atr14": atr14,
                   "support": opportunity["evidence"]["support"],
                   "resistance": opportunity["evidence"]["pivot"],
                   "stop": opportunity["evidence"]["stop"]},
        "quote_time": rt.get("date", "") + " " + rt.get("time", ""),
    }


def build_reasons(entry, ind_name, ind_score):
    """生成 reason 列表（供复盘）"""
    r = []
    if entry.get("opportunity"):
        op = entry["opportunity"]
        return [op["setup"], "启动潜力与位置评分，不以放量大涨为前提",
                f"行业{ind_score}分", op["status"]] + op["reasons"]
    if ind_score >= 70:
        r.append(f"行业强({ind_score}分)")
    if entry["trend"]["above_ma20"] and entry["trend"]["ma20_gt_ma60"]:
        r.append("趋势成立")
    if entry["factor"]["rs"] >= 12:
        r.append("RS领先")
    if entry["factor"]["trend"] >= 20:
        r.append("趋势分高")
    for x in entry["position"].get("reasons", []):
        r.append(x)
    return r


def generate_pool(scored, market_status, old_pool, today, quality_only=False):
    """
    startup/v1：候选形态成立、机会分≥60、行业≥40 即可入池。
    质量分类（core/watch）只看形态与行业，与扫描时点无关：
      · CORE = 未被行业中等限制(_watch_only) + 行业≥55 + 市场非D + 按 total 降序取前 cap_core
      · WATCH = 其余合格候选，容量 cap_watch
      · 每行业全池最多 1 只（core/watch 共享计数）
    买点状态另用 buy_state 字段表示（条件满足/等待/失效），不参与分类：
      · 午休(11:30-13:00)、盘后(15:00 后)扫描出的 CORE/WATCH 与盘中同质，只是 buy_state=等待
    MA20/MA60 与"此刻买点是否触发"都不是入选门槛。
    以下仅为无 opportunity 字段的旧格式兼容分支，不适用于启动候选：
      · 规模（上限不填满）：A5/8 B5/8 C5/8 D0/8 —— 容量是最高限制，宁缺毋滥
      · 门槛：A75/B80/C82/D90（宽容期 days≤3 → -3）
      · 行业唯一：全池同行业只取1只（按 total 降序先到先得=最强）
      · 个股底线：core 需 stock_score≥70(A级)；watch 需 ≥60(B级)
      · 趋势硬条件：core 需 价>MA20 且 MA20>MA60；watch 需 价>MA20
      · 行业准入：<40 已被 main 排除；40-55(_watch_only) 只能进 watch；≥55 可进 core
      · 淘汰：total<70 / 行业<40 / 破MA60（旧池股票）
    返回 (core_pool, watch_pool, stats)
    """
    cap_core, cap_watch = spm.pool_capacity(market_status)
    lcmap = spm.old_lifecycle_map(old_pool)
    stats = {"evicted": [], "new": 0, "kept": 0,
             "buy_states": dict.fromkeys(startup_policy.BUY_STATES, 0)}
    if market_status not in ("A", "B", "C", "D") and not quality_only:
        stats["error"] = "市场状态未知，拒绝生成候选池"
        return [], [], stats

    # 生命周期继承 + 淘汰
    entries = []
    for e in scored:
        code = e["code"]
        old_lc = lcmap.get(code)
        op = e.get("opportunity")
        if op is not None and (not op.get("candidate") or e.get("industry_score", 0) < IND_ELIMINATE):
            stats["evicted"].append(f"{code} {e['name']}: 早期形态失效或行业不合格")
            continue
        if old_lc:
            days = int(old_lc["days_in_pool"]) + int(old_lc.get("last_evaluated") != today)
            first_seen = old_lc.get("first_seen") or today
            evict, why = ((False, "") if op is not None else
                          spm.evict_check(e["total_score"], e.get("industry_score"), e["trend"]["above_ma60"]))
            if evict:
                stats["evicted"].append(f"{code} {e['name']}: {why}")
                continue
            stats["kept"] += 1
            is_old = True
        else:
            days, first_seen = 1, today
            stats["new"] += 1
            is_old = False
        e["first_seen"] = first_seen
        e["days_in_pool"] = days
        e["last_evaluated"] = today
        e["industry_score"] = e.get("industry_score", 0)
        e["_old"] = is_old
        entries.append(e)

    # 按总分降序（同分时个股分高者优先——同行业竞争时保证"最强"先占名额）
    entries.sort(key=lambda x: (-x["total_score"], -x["stock_score"]))

    core_pool, watch_pool = [], []
    ind_used = {}  # 2026-09-07 用户改版：全池行业唯一——core/watch 共享计数，同行业只取遍历先到的（=最强）1只
    n_strong = 0  # CORE_STRONG 强者通道计数（C市≤3）
    # core 严格门槛（对齐降级线：core 跌破即降 watch，故入 core 必须≥严格门槛；宽容票只能进 watch）
    # V1.3.3（2026-08-12 用户调整）：C级 85→82（C弱市普通票门槛过高易空池，微调3分；强者通道78仍兜底）
    core_min = {"A": 75, "B": 80, "C": 82, "D": 90}.get(market_status, 80)
    for e in entries:
        ind_name = e.get("industry", "") or "?"
        if e.get("opportunity") is not None:
            # 质量分类与买点状态解耦：core/watch 只看形态质量与行业，扫描时点不参与分类。
            # Both setup paths can remain below MA20/MA60. Recheck the setup
            # daily; neither historic membership nor a high score creates a buy.
            e.setdefault("buy_state", startup_policy.buy_state_record(e["opportunity"]))
            if ind_name in ind_used or e["stock_score"] < startup_policy.MIN_SCORE:
                continue
            if (not e.get("_watch_only") and e.get("industry_score", 0) >= IND_CORE_MIN
                    and (quality_only or market_status in ("A", "B", "C"))
                    and len(core_pool) < cap_core):
                e["level"] = "core"
                core_pool.append(e)
            elif len(watch_pool) < cap_watch:
                e["level"] = "watch"
                watch_pool.append(e)
            else:
                continue
            ind_used[ind_name] = 1
            _state = (e.get("buy_state") or {}).get("state")
            if _state in stats["buy_states"]:
                stats["buy_states"][_state] += 1
            continue
        if quality_only:
            continue  # 降级研究轮只收 startup/v1 形态候选；旧格式条目不进研究候选
        f = e.get("factor", {})
        # CORE_STRONG 强者通道（V1.3.1，仅C市）：弱市精选极强龙头，防空池。
        # 前置强条件全硬性（不享受宽容期）：个股≥85 + 行业≥65 + RS≥15 + 资金≥18 + 趋势成立
        strong_pre = (market_status in STRONG_MARKET
                      and e["stock_score"] >= STRONG_STOCK_MIN
                      and e.get("industry_score", 0) >= STRONG_IND_MIN
                      and f.get("rs", 0) >= STRONG_RS_MIN
                      and f.get("capital", 0) >= STRONG_CAPITAL_MIN
                      and bool(e["trend"]["above_ma20"]) and bool(e["trend"]["ma20_gt_ma60"]))
        # V1.3.2 总门槛修复（2026-08-12）：原统一用市场门槛(如B级80)在 can_core/can_watch 之前
        # continue，导致 65~79 分的 watch 候选被误杀 → watch 长期空池。现总门槛只拦
        # 低于 watch 底线(65)的票；core/strong 各自门槛在分支内检查（core 分支 total>=core_min，
        # strong 分支 total>=STRONG_TOTAL_MIN 见下）。
        if e["total_score"] < WATCH_TOTAL_MIN:
            continue  # 低于 watch 底线(65)，出局
        if ind_name in ind_used:
            continue  # 全池行业唯一：该行业已有更强票入池，同行业其余全部出局
        # V1.2 从严：core 需 行业≥55 + 个股A级 + 趋势成立(价>MA20且MA20>MA60)
        can_core = (not e.get("_watch_only")
                    and e["stock_score"] >= CORE_STOCK_MIN
                    and e.get("industry_score", 0) >= IND_CORE_MIN
                    and bool(e["trend"]["above_ma20"]) and bool(e["trend"]["ma20_gt_ma60"]))
        # watch 需 个股B级 + 价>MA20
        can_watch = (e["stock_score"] >= WATCH_STOCK_MIN
                     and bool(e["trend"]["above_ma20"]))
        if strong_pre and e["total_score"] >= STRONG_TOTAL_MIN \
           and len(core_pool) < cap_core and n_strong < STRONG_MAX:
            # 强者通道优先（总量仍受 cap_core 约束；行业唯一已由 ind_used 保证）
            e["level"] = "strong"
            core_pool.append(e)
            n_strong += 1
            ind_used[ind_name] = 1
        elif can_core and len(core_pool) < cap_core and e["total_score"] >= core_min:
            e["level"] = "core"
            core_pool.append(e)
            ind_used[ind_name] = 1
        elif can_watch and len(watch_pool) < cap_watch:
            watch_pool.append(e)
            ind_used[ind_name] = 1
        # 容量满/条件不满足 → 继续看下一只（不 break：其他行业仍可进）

    # 清理内部字段（不落盘）
    for grp in (core_pool, watch_pool):
        for e in grp:
            e.pop("_old", None)
            e.pop("_watch_only", None)

    return core_pool, watch_pool, stats


def _report_degraded(out, mode, all_stocks, kept, candidates, scored, stats):
    """降级研究候选报告：明确标注未更新正式池/未生成裁决包/未更新监测名单，禁止写成可买。"""
    core, watch = out.get("core_pool", []), out.get("watch_pool", [])
    if os.getenv("PIPELINE_COMPACT") == "1":
        print(f"[stock_pool] 降级研究摘要: 候选{len(core) + len(watch)}只"
              f"(研究重点{len(core)}/观察{len(watch)}) 原因={'；'.join(mode['degraded_reasons'])}",
              file=sys.stderr, flush=True)
        return
    print(f"⚠️ 降级研究候选 {out['date']}｜市场 UNKNOWN（{'；'.join(mode['degraded_reasons'])}）")
    print(f"链路: 全市场{len(all_stocks)} → 基础过滤{len(kept)} → 候选{len(candidates)} → 形态合格{len(scored)}只")
    print("状态: 未更新正式池（上一批继续生效）｜未生成裁决包｜未更新监测名单｜禁止买入")
    if not (core or watch):
        print("本轮无形态合格候选")
    for label, group in (("🔍 研究重点", core), ("👀 观察", watch)):
        if group:
            print(f"{label} {len(group)}只:")
            for e in group:
                print(f"  {e['code']} {e['name']} 机会分{e['stock_score']} grade={e.get('grade')} "
                      f"买点={((e.get('buy_state') or {}).get('state'))} "
                      f"{e.get('industry', '')}({e.get('industry_score', 0)})")
    print("说明: 研究候选可给条件区间/失效位/压力位，但不构成买入；"
          "升级须下一次市场与个股数据完整复核（不得自行升级为买点）")


@exclusive(lambda: data_path("stock_pool.run"))
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="只评分前N只（测试用）")
    ap.add_argument("--force-build", action="store_true", help="强制重建行业映射表（默认用当天缓存）")
    ap.add_argument("--fast", action="store_true",
                    help="降级模式：按成交额粗筛前N只精评（全量评分超时/限流风险时用）")
    args = ap.parse_args()

    if not args.limit:
        write_path("stock_pool.json")  # Fail before scanning if a pipeline is required.

    t0 = time.time()
    today = datetime.now().strftime("%Y-%m-%d")

    # ① 全市场快照（列表不完整 = 停止：数据真实性不软化）
    #    先拉全市场，再算市场评分：涨跌家数直接用本轮列表统计（零额外请求，且与
    #    池内候选同源）。2026-09-23 起东财 push2delay 域名间歇黑洞，新浪这条路
    #    是涨跌家数的主保障——否则市场评分缺项会把整轮打成"降级研究"。
    all_stocks = stock_scanner.fetch_all_stocks()
    if not stock_scanner.LAST_FETCH_COMPLETE:
        raise RuntimeError("数据分级=停止：全市场列表不完整，保留上一批正式池")
    # 涨跌家数用"与池内候选同一口径"的列表统计（board_policy 单一出口过滤），
    # 避免排除的板块仍计入 breadth 造成市场分偏置。
    breadth = short_term.breadth_from_rows(
        [r for r in all_stocks if board_policy.is_allowed(r.get("code", ""))])

    # ② 市场状态（不再直接 raise：由 pool_mode.classify 决定 正式/降级研究/停止）
    try:
        short_term.market_score(breadth=breadth)
    except Exception as exc:
        short_term.MARKET = {"state": "UNKNOWN", "score": None, "data_ok": False,
                             "missing": [f"市场评分异常：{type(exc).__name__}"]}
    m = short_term.MARKET or {}
    market_score_val = m.get("score")
    market_status = m.get("state", "UNKNOWN")
    market_data_ok = bool(m.get("data_ok")) and market_status in ("A", "B", "C", "D")
    market_missing = list(m.get("missing") or [])
    print(f"[stock_pool] 市场状态: {market_status}级({market_score_val}分) "
          f"data_ok={m.get('data_ok')} 缺失子项={market_missing}", file=sys.stderr, flush=True)
    print(f"[stock_pool] 市场子项: {m.get('parts')}", file=sys.stderr, flush=True)

    # ③ 基础过滤
    kept, dropped = stock_scanner.basic_filter(all_stocks, early_setups=True)
    print(f"[stock_pool] 全市场{len(all_stocks)} → 基础过滤后{len(kept)}只 "
          f"(剔除:{json.dumps(dropped, ensure_ascii=False)})", file=sys.stderr, flush=True)
    if not kept:
        print("[stock_pool] ❌ 基础过滤后为空，中止")
        sys.exit(1)

    # ③ 行业映射 + 行业评分（V1.2：不再硬过滤，改为后置准入约束）
    imap = industry_rank.build_industry_map(force=args.force_build)
    ind_scores = industry_rank.score_industries(all_stocks, imap)
    ind_index = industry_rank.stock_industry_index(imap)
    print(f"[stock_pool] 行业评分完成: {len(ind_scores)}个行业", file=sys.stderr, flush=True)

    # ④ V1.2 候选=全量基础过滤股票（股票先评分，行业后置约束），仅附行业标签
    candidates = []
    for k in kept:
        ind_name = ind_index.get(k["code"], "")
        ind_score = ind_scores.get(ind_name, {}).get("score", 0)
        k["industry"] = ind_name
        k["industry_score"] = ind_score
        if ind_score < IND_ELIMINATE:
            continue  # same industry safety gate, before expensive full-history reads
        candidates.append(k)
    candidates.sort(key=lambda x: -x["amount"])
    if args.fast:
        # --fast 降级模式：按成交额粗筛前N只精评（全量超时/限流风险时用）
        candidates = candidates[:FAST_PRESCREEN]
        print(f"[stock_pool] --fast 降级模式：按成交额粗筛前{len(candidates)}只精评", file=sys.stderr, flush=True)
    elif args.limit:
        candidates = candidates[:args.limit]
    print(f"[stock_pool] 启动机会评分目标 {len(candidates)}只（已先通过行业≥{IND_ELIMINATE}闸门）",
          file=sys.stderr, flush=True)

    # ⑤ 基准指数（上证/沪深300 近20日涨幅）
    bench_chg20 = bench300_chg20 = None
    short_term.STARTUP_BENCHMARK = {}
    try:
        k1 = short_term.get_index_kline("sh000001", 30)
        short_term.STARTUP_BENCHMARK = {str(b.get("day", ""))[:10]: b.get("close") for b in (k1 or [])}
        k3 = short_term.get_index_kline("sh000300", 30)
        if k1 and len(k1) >= 21:
            bench_chg20 = round((float(k1[-1]["close"]) / float(k1[-21]["close"]) - 1) * 100, 2)
        if k3 and len(k3) >= 21:
            bench300_chg20 = round((float(k3[-1]["close"]) / float(k3[-21]["close"]) - 1) * 100, 2)
    except Exception:
        pass

    # ⑥ 启动评分：完整日线缓存 + 新鲜报价；串行执行，实测耗时写入scan_metrics。
    scored, fail, pos_excluded, short_hist = [], 0, [], []
    scan_started = time.monotonic()
    step_deadline = float(os.environ.get("PIPELINE_STEP_DEADLINE", "inf"))
    metrics = {"source_count": len(all_stocks), "basic_count": len(kept),
               "candidate_count": len(candidates), "processed": 0, "success": 0, "failed": 0,
               "excluded": 0, "complete": False, "cache": dict(daily_history.STATS)}

    def save_progress():
        elapsed = time.monotonic() - scan_started
        metrics.update(success=len(scored), failed=fail,
                       excluded=len(pos_excluded), scan_seconds=round(elapsed, 2),
                       elapsed_seconds=round(time.time()-t0, 2), cache=dict(daily_history.STATS),
                       remaining_seconds=round(max(0, step_deadline-time.monotonic()), 2)
                       if step_deadline != float("inf") else None,
                       estimated_remaining_seconds=round(elapsed / metrics["processed"] *
                           (len(candidates)-metrics["processed"]), 2) if metrics["processed"] else None)
        if os.environ.get("POOL_BATCH_DIR"):
            atomic_json(os.path.join(os.environ["POOL_BATCH_DIR"], "scan_metrics.json"), metrics)
        print("[stock_pool] scan_metrics=" + json.dumps(metrics, ensure_ascii=False), file=sys.stderr, flush=True)

    save_progress()

    def _score_one(item):
        i, c = item
        try:
            return i, score_stock(c["code"], c["name"], c["industry_score"], bench_chg20,
                                  bench300_chg20, amount=c.get("amount"), turnover=c.get("turnover"))
        except Exception:
            return i, None

    # 2026-10-17 全板块口径（候选 1200 → 3000+）：并发评分压时间，失败项串行重试兜底。
    results = [None] * len(candidates)
    if SCORE_WORKERS > 1 and len(candidates) > 1:
        from concurrent.futures import ThreadPoolExecutor
        par_started = time.monotonic()
        with ThreadPoolExecutor(max_workers=SCORE_WORKERS) as ex:
            for i, e in ex.map(_score_one, list(enumerate(candidates))):
                results[i] = e
                metrics["processed"] = i + 1
                if (i + 1) % 200 == 0:
                    metrics["success"] = sum(1 for x in results[:i + 1] if x)
                    if os.environ.get("POOL_BATCH_DIR"):
                        atomic_json(os.path.join(os.environ["POOL_BATCH_DIR"], "scan_metrics.json"), metrics)
                    print(f"[stock_pool] 并发评分进度 {i+1}/{len(candidates)} "
                          f"({time.monotonic()-par_started:.0f}s)", file=sys.stderr, flush=True)
        retry = [i for i, e in enumerate(results) if e is None]
        if retry:
            # 并发阶段全失败 = 数据源整体不可用（或全市场跨天/限流）：串行重试只会
            # 白跑 3000+ 只（全A口径每只 ~0.3s，等于几十分钟），直接按硬闸门中止。
            if len(retry) == len(candidates):
                save_progress()
                raise RuntimeError(
                    f"候选行情失败过多（失败{len(retry)}/{len(candidates)}）；"
                    "并发阶段全部失败，跳过串行重试并保留旧批次")
            print(f"[stock_pool] 并发评分未成功{len(retry)}只 → 串行重试（限流/瞬时失败兜底）",
                  file=sys.stderr, flush=True)
            for i in retry:
                if time.monotonic() >= step_deadline:
                    save_progress()
                    raise TimeoutError("评分阶段预算耗尽；未发布部分股票池")
                c = candidates[i]
                results[i] = score_stock(c["code"], c["name"], c["industry_score"], bench_chg20,
                                         bench300_chg20, amount=c.get("amount"), turnover=c.get("turnover"))
                time.sleep(KLINE_SLEEP)
    else:
        for i, c in enumerate(candidates):
            if time.monotonic() >= step_deadline:
                save_progress()
                raise TimeoutError("评分阶段预算耗尽；未发布部分股票池")
            results[i] = score_stock(c["code"], c["name"], c["industry_score"], bench_chg20,
                                     bench300_chg20, amount=c.get("amount"), turnover=c.get("turnover"))
            time.sleep(KLINE_SLEEP)

    for i, c in enumerate(candidates):
        if time.monotonic() >= step_deadline:
            save_progress()
            raise TimeoutError("评分阶段预算耗尽；未发布部分股票池")
        e = results[i]
        if e:
            if e.get("_exclude"):
                item = f"{e['code']} {e['name']}: {e['_exclude']}"
                pos_excluded.append(item)
                if str(e.get("_exclude", "")).startswith("历史K线不足60日"):
                    short_hist.append(item)
            else:
                e["industry"] = c["industry"]
                e["industry_score"] = c["industry_score"]
                scored.append(e)
        else:
            fail += 1
            if fail <= 15:
                print(f"[stock_pool] ⚠️ 评分失败: {c['code']} {c['name']}", file=sys.stderr, flush=True)
        metrics["processed"] = i + 1
        if fail > max(15, int(len(candidates) * 0.02)):
            save_progress()
            raise RuntimeError(f"候选行情失败过多（失败{fail}/{len(candidates)}）；停止扫描并保留旧批次")
    metrics["complete"] = True
    metrics["short_history"] = len(short_hist)
    save_progress()
    print(f"[stock_pool] 评分完成: 成功{len(scored)} 失败{fail} 位置硬排除{len(pos_excluded)}"
          + (f"（其中历史不足{len(short_hist)}只：上市不足60日，已显式排除不计失败）" if short_hist else ""),
          file=sys.stderr, flush=True)
    if short_hist and len(short_hist) > max(15, int(len(candidates) * 0.10)):
        print(f"[stock_pool] ⚠️ 历史不足标的{len(short_hist)}只占候选{len(short_hist)/len(candidates)*100:.0f}%"
              f"（>10%），池覆盖受损，需补历史数据源", file=sys.stderr, flush=True)

    if bench_chg20 is None or bench300_chg20 is None:
        # 基准缺失不再整批中止：按 2026-09-22 规则降级为研究候选（RS 记 0 并标注）
        print("[stock_pool] ⚠️ 基准指数缺失（上证/沪深300 K线不可用）→ 本轮按降级研究处理",
              file=sys.stderr, flush=True)
    # 失败容忍：停牌/除权/新股等边缘标的单只行情失败属正常（实测967只偶发6只≈0.6%），
    # 保持既有容忍阈值：失败数超过 max(15, 候选数×2%) 才整体中止。
    if fail > max(15, int(len(candidates) * 0.02)):
        raise RuntimeError(f"候选行情失败过多（失败{fail}/{len(candidates)}），保留旧池")
    if fail:
        print(f"[stock_pool] ⚠️ 跳过{fail}只行情失败标的（≤2%可容忍），继续发布", file=sys.stderr, flush=True)

    # ⑥′ 数据分级（唯一口径，pool_mode）：正式 / 降级研究 / 停止
    mode = pool_mode.classify(
        market_status=market_status, market_data_ok=market_data_ok, market_missing=market_missing,
        fetch_complete=True, industry_count=len(ind_scores),
        industry_failed=getattr(industry_rank, "LAST_BUILD", {}).get("failed", []),
        benchmark_ok=bench_chg20 is not None and bench300_chg20 is not None,
        candidate_failures=fail, candidate_count=len(candidates),
        scan_complete=bool(metrics.get("complete")))
    degraded = pool_mode.is_degraded(mode["mode"])
    print(f"[stock_pool] 数据分级: {mode['mode']}"
          + (f"（{'；'.join(mode['reasons'])}）" if mode["reasons"] else ""), file=sys.stderr, flush=True)
    if pool_mode.is_stop(mode["mode"]):
        raise RuntimeError("数据分级=停止：" + "；".join(mode["stop_reasons"]) + "；保留上一批正式池")

    # ⑦ V1.2 行业准入（行业"不拖后腿"：<40 排除；40-55 仅 watch 且需个股≥75）
    indu_excluded = []
    after = []
    for e in scored:
        ind = e.get("industry_score", 0)
        if ind < IND_ELIMINATE:
            indu_excluded.append(f"{e['code']} {e['name']}: 行业{ind}<{IND_ELIMINATE}")
            continue
        if ind < IND_CORE_MIN:
            e["_watch_only"] = True  # 行业中等：只能进 watch
            if not e.get("opportunity") and e["stock_score"] < IND_WATCH_STRONG:
                indu_excluded.append(f"{e['code']} {e['name']}: 行业{ind}中等但个股{int(e['stock_score'])}<{IND_WATCH_STRONG}")
                continue
        after.append(e)
    scored = after
    print(f"[stock_pool] 行业准入排除 {len(indu_excluded)}只（<{IND_ELIMINATE} 或 行业中等但个股弱）",
          file=sys.stderr, flush=True)

    # ⑧ 池生成（生命周期 + 市场状态规模 + 行业配额/个股底线/趋势硬条件）
    total_scored = len(scored)  # 行业准入后数量（日报统计用）
    for e in scored:
        e["reason"] = build_reasons(e, e.get("industry", ""), e.get("industry_score", 0))
    old_pool = spm.load_old_pool()
    core_pool, watch_pool, stats = generate_pool(scored, market_status, old_pool, today,
                                                 quality_only=degraded)

    # ⑨ 输出：正式池（指针发布）或 降级研究候选（独立产物，不动正式池）
    if degraded:
        out = pool_mode.build_research_payload(
            mode, date=today, core_pool=core_pool, watch_pool=watch_pool, stats=stats,
            scan_metrics=metrics, formal_pool=old_pool,
            batch_id=os.environ.get("POOL_BATCH_ID"),
            extra={"score_basis": startup_policy.VERSION, "source_count": len(all_stocks),
                   "scored_count": len(candidates)})
        if args.limit:
            print("测试范围结果不写入（降级研究候选同样不落盘）")
        else:
            # 批次目录（供本轮流水的归档/重试）+ 运行数据目录 latest（供后续技术分析读取）
            _paths = [pool_mode.research_write_path()]
            _latest = str(pool_mode.DATA_DIR / pool_mode.RESEARCH_LATEST_FILE)
            if _paths[0] != _latest:
                _paths.append(_latest)
            for _p in _paths:
                atomic_json(_p, out)
            print(f"[stock_pool] ⚠️ 降级研究候选已生成（未更新正式池 / 未生成裁决包 / 未更新监测名单）"
                  f" 耗时{time.time()-t0:.0f}s → {_paths[0]}", file=sys.stderr, flush=True)
        _report_degraded(out, mode, all_stocks, kept, candidates, scored, stats)
        return

    out = {
        "mode": pool_mode.MODE_FORMAL,
        "batch_id": os.environ.get("POOL_BATCH_ID"),
        "scan_metrics": metrics,
        "score_basis": startup_policy.VERSION,
        "date": today,
        "market_status": market_status,
        "market_score": market_score_val,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "data_ok": True, "source_count": len(all_stocks), "scored_count": len(candidates),
        "core_pool": core_pool,
        "watch_pool": watch_pool,
    }
    if args.limit:
        print("测试范围结果不写入正式股票池")
    else:
        spm.save_pool(out)
    print(f"[stock_pool] ✅ stock_pool.json 已生成 耗时{time.time()-t0:.0f}s", file=sys.stderr, flush=True)

    # ===== 日报（stdout → no_agent 投递）=====
    cap_core, cap_watch = spm.pool_capacity(market_status)
    if os.getenv("PIPELINE_COMPACT") == "1":
        print(f"[stock_pool] 摘要留后台: {market_status}{market_score_val} "
              f"CORE={len(core_pool)} WATCH={len(watch_pool)}", file=sys.stderr)
        return
    print(f"📋 股票池日报 {today} | 市场{market_status}级({market_score_val}分)")
    print(f"候选链路: 全市场{len(all_stocks)} → 基础过滤{len(kept)} → 行业候选{len(candidates)} → 启动合格{total_scored}只"
          f"（位置硬排除{len(pos_excluded)} 行业准入排除{len(indu_excluded)}）")
    print(f"──────────────────────────────")
    _bs = stats.get("buy_states", {})
    print(f"🔔 买点状态分布: 条件满足{_bs.get('条件满足', 0)} 等待{_bs.get('等待', 0)} 失效{_bs.get('失效', 0)}"
          f"（时点量，不参与 CORE/WATCH 分级；盘后/午休扫描必然多为「等待」）")
    if core_pool:
        print(f"🎯 CORE 核心池 {len(core_pool)}只（容量上限{cap_core}，按形态质量取前N，与扫描时点无关；"
              f"startup/v1 机会分≥{startup_policy.MIN_SCORE}，行业≥{IND_CORE_MIN}，市场{market_status}级）:")
        for e in core_pool:
            print(f"  {e['code']} {e['name']} total={e['total_score']} 个股{e['stock_score']} "
                  f"grade={e.get('grade', e.get('level'))} {e['industry']}({e['industry_score']}) "
                  f"位置扣{e['position']['deduct']} 买点={((e.get('buy_state') or {}).get('state'))} d{e['days_in_pool']}天")
    else:
        print(f"🎯 CORE 核心池: 无达标票（启动形态、机会分≥{startup_policy.MIN_SCORE}、"
              f"行业≥{IND_CORE_MIN}；D级禁入CORE）")
    if watch_pool:
        print(f"👀 WATCH 观察池 {len(watch_pool)}只（容量上限{cap_watch}，与扫描时点无关）:")
        for e in watch_pool[:15]:
            print(f"  {e['code']} {e['name']} total={e['total_score']} 个股{e['stock_score']} "
                  f"grade={e.get('grade', e.get('level'))} {e['industry']}({e['industry_score']}) "
                  f"买点={((e.get('buy_state') or {}).get('state'))} d{e['days_in_pool']}天")
    elif market_status != "D":
        print(f"👀 WATCH 观察池: 无达标票（启动形态、机会分≥{startup_policy.MIN_SCORE}、行业≥{IND_ELIMINATE}）")
    # V1.2 行业分布（覆盖率软指标）
    from collections import Counter
    ind_core = Counter(e["industry"] for e in core_pool)
    ind_watch = Counter(e["industry"] for e in watch_pool)
    if ind_core or ind_watch:
        all_ind = set(ind_core) | set(ind_watch)
        dist = " ".join(
            f"{i}{ind_core.get(i, 0) + ind_watch.get(i, 0)}"
            for i in sorted(all_ind, key=lambda x: -(ind_core.get(x, 0) + ind_watch.get(x, 0)))
        )
        print(f"🧩 行业分布: {dist}（覆盖{len(all_ind)}个行业；全池同行业≤1只）")
    if stats["evicted"]:
        print(f"🗑 淘汰 {len(stats['evicted'])}只: " + "; ".join(stats["evicted"][:5]))
    print(f"──────────────────────────────")
    print("CORE/WATCH = 质量分级（形态+行业，与扫描时点无关）；买点状态单列，随时点变化")
    print("两者均为研究候选，等待外部AI按startup/v1裁决监测质量；不代表买入许可")


if __name__ == "__main__":
    main()
