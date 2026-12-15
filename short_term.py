#!/usr/bin/env python3
"""
短线套利分析系统 — 统一分析ETF+个股
供 09:30一条龙(09:50) / 11:10 / 12:30一条龙(12:50) / 14:20一条龙(14:40) 四个时段使用
"""
import json, urllib.request, sys, os, time, subprocess
from datetime import datetime, timedelta

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
import position_manager
import decision_manager
import entry_policy
import startup_policy
import pool_mode
import daily_history
import board_policy
from paper_execution import fee as planned_fee, SLIPPAGE as PLANNED_SLIPPAGE
from runtime import macd, data_path, analysis_only, positive, exclusive, quote_is_fresh, weekly_averages, restore_analysis_mode, align_daily_bars, position_key, atomic_json

# ETF配置
ETFS = [
    {"code": "510300", "name": "沪深300ETF", "hold": 0},
    {"code": "588000", "name": "科创50ETF",  "hold": 0},
    {"code": "159732", "name": "消费电子ETF", "hold": 0},
    {"code": "518880", "name": "黄金ETF",    "hold": 0},
]
EXTRA_ETFS = [
    {"code": "159516", "name": "半导体设备ETF"},
    {"code": "159858", "name": "创新药指ETF"},
    {"code": "512170", "name": "医疗ETF"},
    {"code": "588750", "name": "科创芯片ETF汇添富"},
]
# 观察清单（hold=0，只出信号不参与组合计算，有买入机会时提示）
WATCH_ETFS = [
    {"code": "515880", "name": "通信ETF",    "hold": 0},
    {"code": "562800", "name": "稀有金属ETF", "hold": 0},
    {"code": "512400", "name": "有色金属ETF", "hold": 0},
    {"code": "515220", "name": "煤炭ETF",    "hold": 0},
    {"code": "512170", "name": "医疗ETF",    "hold": 0},
    {"code": "513180", "name": "恒生科技ETF", "hold": 0},
    {"code": "510880", "name": "红利ETF",    "hold": 0},
    {"code": "512100", "name": "中证1000ETF", "hold": 0},
    {"code": "159869", "name": "游戏ETF",    "hold": 0},
]

# 个股配置
try:
    from stock_config import STOCKS
except:
    STOCKS = []

# 次日监测名单（18:00选股任务写入，盘中重点跟踪；未买入次日自动移出）
WATCH_STOCKS = []  # [{code, name, added, reason}]
def load_watch_stocks():
    """读取 watchlist.json 的监测个股，合并进 STOCKS 分析列表"""
    global WATCH_STOCKS
    WATCH_STOCKS = []
    try:
        wl_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watchlist.json")
        with open(wl_path, encoding="utf-8") as _f:
            _data = json.load(_f)
        WATCH_STOCKS = _data.get("stocks", []) or []
    except Exception:
        WATCH_STOCKS = []
    return WATCH_STOCKS

# 股票池（stock_pool.py 五因子选股；最终裁决由外部AI根据 decision_bundle 完成）
STOCK_POOL = {}  # {date, market_status, market_score, core, watch, valid, stale_days}
STARTUP_BENCHMARK = {}  # dated completed benchmark closes; aligned inside startup_policy
def load_stock_pool():
    """读取股票池（三路合并第1路）：正式池优先 → 降级研究候选 → 回退固定自选。

    2026-09-22 规则：正式池要求"市场/行业/个股数据完整"（mode=正式）；
    市场评分缺失那轮不再整批中止，而是产出"降级研究候选"——
    只作研究（tradeable=False）：禁止买入、不进正式裁决、不写 monitoring 名单，可看区间/失效位/压力位。
    """
    global STOCK_POOL
    STOCK_POOL = {"date": "", "market_status": "", "market_score": "",
                  "core": [], "watch": [], "valid": False, "stale_days": 0,
                  "provenance": pool_mode.PROVENANCE_FALLBACK, "degraded": False,
                  "tradeable": False, "degraded_reasons": []}
    try:
        _sp = data_path("stock_pool.json")
        with open(_sp, encoding="utf-8") as _f:
            _data = json.load(_f)
        _date = str(_data.get("date", ""))[:10]
        # 正式池：date 新鲜（0~4 自然日）且 mode 为正式（降级产物不得冒充正式池）
        valid = (pool_mode.is_fresh(_date)
                 and _data.get("mode", pool_mode.MODE_FORMAL) == pool_mode.MODE_FORMAL)
        STOCK_POOL = {
            "date": _date,
            "market_status": _data.get("market_status", ""),
            "market_score": _data.get("market_score", ""),
            "core": _data.get("core_pool", []) or [],
            "watch": _data.get("watch_pool", []) or [],
            "valid": bool(valid),
            "stale_days": pool_mode.freshness(_date),
            "provenance": pool_mode.PROVENANCE_FORMAL,
            "degraded": False,
            "tradeable": bool(valid),
            "degraded_reasons": [],
        }
        if valid:
            return STOCK_POOL
    except Exception:
        pass
    # 正式池不可用 → 尝试当轮降级研究候选（明确标注来源，且禁止买入/自行升级）
    _research = pool_mode.read_research()
    if _research:
        STOCK_POOL = {
            "date": str(_research.get("date", ""))[:10],
            "market_status": "UNKNOWN",
            "market_score": None,
            "core": _research.get("core_pool", []) or [],
            "watch": _research.get("watch_pool", []) or [],
            "valid": True,
            "stale_days": pool_mode.freshness(_research.get("date")),
            "provenance": pool_mode.PROVENANCE_DEGRADED,
            "degraded": True,
            "tradeable": False,
            "degraded_reasons": _research.get("degraded_reasons", []) or [],
            "valid_until": _research.get("valid_until"),
        }
    return STOCK_POOL

# 资金池（2026-08-05 用户确认：现有可用资金池只有 2万，非原10万假设）
# 买入建议金额 = total_amount × 等级比例（S/A 2%~5% = 400~1000元，B 2% = 400元）
TOTAL_ETF = position_manager.ETF_TOTAL
TOTAL_STOCK = position_manager.STOCK_TOTAL
WATCH_DETAIL_TOP = 5  # V1.7 筛选方案A（2026-08-26）：股票池 watch 只逐只分析综合分 top5，其余一行简略

# 策略版本号（v2.31 补丁：每次策略修改递增，写入 signal_log 供按版本复盘）
STRATEGY_VERSION = entry_policy.VERSION

# ===== 持仓映射（权威数据源：position_manager 的 ~/.hermes/scripts/positions.json）=====
POS_MAP = {}
def load_positions_map():
    """加载权威持仓 {code: {buy_price, buy_date, amount, stop_loss, ...}}，覆盖旧 /home/ubuntu/positions.json"""
    global POS_MAP
    POS_MAP = position_manager.aggregate_positions()
    return POS_MAP

# 操作清单汇总（供末尾输出）
ACTION_LIST = []
# V1.6 尾盘确定性结论（2026-08-21 用户要求：尾盘14:45确定性买卖——建仓/加仓/减仓/清仓/持有/不买六选一）
FINAL_LIST = []
# 信号记录（自动写入signal_log.csv，用于复盘胜率）
SIGNAL_LOG = []
ENTRY_REVIEWS = []
# 当前时段（main()设置：早盘/收割后/午后/尾盘），尾盘时买入建议改为"现价直接买"
CURRENT_PERIOD = "午后"
# V1.5 输出过滤（2026-08-21 用户要求）："A"=非持仓B级及以下不输出（定时任务开启）
FILTER_MIN_GRADE = ""

def sina_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0","Referer": "https://finance.sina.com.cn"})
    return urllib.request.urlopen(req, timeout=10).read()

def get_prefix(code):
    # 5/6/9开头=沪市（含56开头沪市ETF如562800稀有金属ETF），其余=深市
    return board_policy.sina_prefix(code)

# 行业推断（第八阶段复盘用）：按名称关键词匹配ETF行业，个股从stock_config映射
_INDUSTRY_MAP = [
    ("半导体", "半导体"), ("芯片", "半导体"), ("通信", "通信"), ("5G", "通信"),
    ("创新药", "医药"), ("医疗", "医药"), ("医药", "医药"), ("生物", "医药"),
    ("有色金属", "有色"), ("有色", "有色"), ("稀土", "有色"), ("煤炭", "煤炭"),
    ("黄金", "黄金"), ("游戏", "传媒"), ("传媒", "传媒"), ("消费电子", "消费电子"),
    ("科创50", "宽基"), ("科创", "科技"), ("沪深300", "宽基"), ("中证1000", "宽基"),
    ("红利", "红利"), ("恒生科技", "港股科技"), ("恒生", "港股"),
]
# 个股行业：代码前缀映射（简化，沪深主板主要行业）
_STOCK_INDUSTRY = {
    "600111": "稀土永磁", "002970": "电子", "600276": "医药", "601179": "电力设备",
    "600089": "电力设备", "688008": "半导体", "601869": "通信", "603629": "电子",
    "002156": "半导体", "603296": "消费电子", "002842": "有色", "600118": "航天军工",
}
def _industry_of(name, code=""):
    """推断标的行业（ETF按名称关键词，个股查映射表）"""
    if code and code in _STOCK_INDUSTRY:
        return _STOCK_INDUSTRY[code]
    for kw, ind in _INDUSTRY_MAP:
        if kw in name:
            return ind
    return "其他"

def get_kline(code, days=120):
    """个股日K线（quotes.sina.cn 抗限流端点；money.finance 连续请求会触发 HTTP 456，标的多时必换）"""
    pref = get_prefix(code)
    url = (f"https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
           f"?symbol={pref}{code}&scale=240&ma=5&datalen={days}")
    try:
        return json.loads(sina_get(url).decode("utf-8", "ignore"))
    except Exception:
        return []

def get_rt(code):
    pref = get_prefix(code)
    data = sina_get(f"https://hq.sinajs.cn/list={pref}{code}").decode("gbk")
    parts = data.split(",")
    if len(parts) >= 10:
        return {"open": float(parts[1]), "prev": float(parts[2]), "cur": float(parts[3]),
                "high": float(parts[4]), "low": float(parts[5]), "vol": int(parts[8]),
                "date": parts[30].strip() if len(parts) > 31 else "",
                "time": parts[31].strip() if len(parts) > 31 else ""}
    return None

# ===== A股手续费硬性规则（2026-08-06 用户要求：所有分析计划必须体现）=====
# 佣金万2.5最低5元/笔(买卖双向)；卖出个股印花税0.05%；过户费万0.1
# 划算线：单笔≥3000元(5元佣金占比≤0.17%)，低于此档位提示不划算
COMMISSION_RATE = 0.00025
COMMISSION_MIN = 5.0
STAMP_RATE = 0.0005
TRANSFER_RATE = 0.00001
FEE_OK_AMOUNT = 3000.0

def fee_cost(amount, is_sell=False):
    """单笔手续费(元)：佣金(最低5元)+过户费，卖出个股另加印花税"""
    if not amount or amount <= 0:
        return 0.0
    comm = max(amount * COMMISSION_RATE, COMMISSION_MIN)
    stamp = amount * STAMP_RATE if is_sell else 0
    transfer = amount * TRANSFER_RATE
    return round(comm + stamp + transfer, 2)

def fee_suffix(yuan, is_sell=False):
    """手续费提示后缀：单笔<3000元返回不划算提醒，否则返回空串"""
    if not yuan or yuan <= 0:
        return ""
    cost = fee_cost(yuan, is_sell)
    pct = cost / yuan * 100
    if yuan < FEE_OK_AMOUNT:
        return f" ⚠️手续费{cost}元({pct:.2f}%)，单笔<3000元不划算，量力加大份额"
    return ""

# ===== A股交易规则：买卖按100股/100份(1手)整数倍 =====
def round_lot(yuan, price, lot=100):
    """预算内整手数；不足一手返回零，禁止扩大预算。"""
    if not price or price <= 0:
        return 0
    return max(0, int(yuan / price / lot) * lot)

def lot_text(yuan, price, unit="股", is_sell=False):
    """金额建议→手数建议文本，如 '100股(约1391元)'；单笔<3000元附手续费提醒"""
    if not price or price <= 0:
        return f"~{int(yuan)}元"
    shares = round_lot(yuan, price)
    amt = shares * price
    return f"{shares}{unit}(约{int(amt)}元){fee_suffix(amt, is_sell)}"

def buy_range_text(amt_min, amt_max, price, unit="股"):
    """区间金额→手数区间文本，如 '100~200股(约1391~2782元)'；区间不足3000元附手续费提醒"""
    if not price or price <= 0:
        return f"{int(amt_min)}~{int(amt_max)}元"
    s_min, s_max = round_lot(amt_min, price), max(round_lot(amt_min, price), round_lot(amt_max, price))
    if s_min == s_max:
        return f"{s_min}{unit}(约{int(s_min*price)}元){fee_suffix(s_min*price)}"
    return f"{s_min}~{s_max}{unit}(约{int(s_min*price)}~{int(s_max*price)}元){fee_suffix(s_max*price)}"

def sell_text(amount, price, hold, unit="股"):
    """减仓金额→手数文本；不足1手可减则提示清仓"""
    if not price or price <= 0:
        return f"~{int(amount)}元"
    held_shares = int(hold / price)
    shares = max(100, int(amount / price / 100) * 100)
    if held_shares > 0 and shares >= held_shares:
        return f"清仓(约{int(held_shares*price)}元)"
    # 若已覆盖持仓98%以上（剩余不足一手），按清仓处理
    if held_shares > 0 and shares * price >= hold * 0.98:
        return f"清仓(约{int(held_shares*price)}元)"
    return f"减仓{shares}{unit}(约{int(shares*price)}元){fee_suffix(shares*price, is_sell=True)}"

# ==================== 四重退出系统（第五阶段核心）====================
# 唯一算法实现在 position_manager.build_exit_plan（本文件委托调用）：
# 1) 止损退出：跌破 MA20 或 买入价-2×ATR（与固定止损取高者=先触发那条）→ 无条件清仓
# 2) 趋势退出：盈利持仓上涨中不提前卖；收盘跌破MA10→减仓50%；跌破MA20→清仓
# 3) 盈利保护：盈利≥10%启动，自买入后最高价回撤8% → 卖出
# 4) 时间退出：买入后10个交易日未上涨（资金效率低）→ 卖出
def build_exit_plan(code, name, cur, kline, ma10, ma20, atr14, pos, no_sell=False, unit="份"):
    """
    计算四重退出信号（委托 position_manager.build_exit_plan，参数保留兼容）
    pos: {buy_price, buy_date, amount, stop_loss, ...}
    返回 (lines, triggered)：lines为输出行；triggered为触发的退出信号列表（供汇总表）
    """
    _pos = dict(pos)
    _pos.setdefault("code", code)
    _pos.setdefault("name", name)
    return position_manager.build_exit_plan(_pos, cur, kline, no_sell=no_sell)

def _position_health_report():
    """持仓健康评分（V3.0 第10节，Phase 3）：趋势30+行业20+资金20+盈利状态20+风险10
    结论：≥80 继续持有 / 60-80 观察 / <60 降低仓位（套牢票=做T减磅，禁清仓）。
    尾盘风控报告调用（main() 内，POS_MAP/EM_EXTRA/STOCK_POOL 已就绪）。"""
    if not POS_MAP:
        return ""
    no_sell_codes = position_manager.trapped_codes()
    lines = ["\n🧭 【持仓健康评分】趋势30+行业20+资金20+盈利20+风险10 | ≥80持有 / 60-80观察 / <60降仓"]
    for code in POS_MAP:
        pos = POS_MAP[code]
        name = pos.get("name", code)
        try:
            rt = get_rt(code)
            if not rt:
                continue
            cur = rt["cur"]
            kline = get_kline(code, 70)
            if not kline or len(kline) < 30:
                continue
            closes = [float(k["close"]) for k in kline]
            highs = [float(k["high"]) for k in kline]
            lows = [float(k["low"]) for k in kline]
            ma20 = calc_ma(closes, 20)
            ma60 = calc_ma(closes, 60)
            ma60_slope = None
            if len(closes) >= 65:
                ma60_prev = sum(closes[-65:-5]) / 60
                ma60_slope = round((ma60 - ma60_prev) / ma60_prev * 100, 2) if ma60_prev else None
            atr14 = calc_atr(highs, lows, closes, 14)
            atr_pct = round(atr14 / cur * 100, 2) if atr14 and cur else None

            # ① 趋势 30（价vsMA20 12 + MA20vsMA60 10 + MA60斜率 8）
            s_trend = 0
            if ma20 and cur > ma20:
                s_trend += 12
            elif ma20 and cur > ma20 * 0.97:
                s_trend += 6
            if ma20 and ma60:
                if ma20 > ma60:
                    s_trend += 10
                elif ma20 >= ma60 * 0.99:
                    s_trend += 5
            if ma60_slope is not None:
                if ma60_slope > 0.3:
                    s_trend += 8
                elif ma60_slope > 0:
                    s_trend += 6
                elif ma60_slope > -0.5:
                    s_trend += 3
            # ② 行业 20（股票池行业评分；池外中性12）
            s_indu = 12
            for _e in (STOCK_POOL.get("core", []) + STOCK_POOL.get("watch", [])):
                if _e.get("code") == code:
                    try:
                        s_indu = min(max(float(_e.get("industry_score", 0)), 0), 100) / 5
                    except Exception:
                        pass
                    break
            # ③ 资金 20（东财主力净流入占比 f184）
            s_fund = 10
            _em = EM_EXTRA.get(code)
            if _em and _em.get("inflow_pct") is not None:
                try:
                    _v = float(_em["inflow_pct"])
                    if _v > 5:
                        s_fund = 20
                    elif _v > 2:
                        s_fund = 17
                    elif _v > 0:
                        s_fund = 14
                    elif _v > -2:
                        s_fund = 10
                    elif _v > -5:
                        s_fund = 7
                    else:
                        s_fund = 4
                except Exception:
                    pass
            # ④ 盈利状态 20（盈亏幅度映射）
            cost = float(pos.get("buy_price") or 0)
            pnl_pct = round((cur - cost) / cost * 100, 2) if cost else 0
            if pnl_pct >= 10:
                s_pnl = 20
            elif pnl_pct >= 5:
                s_pnl = 17
            elif pnl_pct >= 0:
                s_pnl = 13
            elif pnl_pct >= -5:
                s_pnl = 9
            elif pnl_pct >= -10:
                s_pnl = 6
            else:
                s_pnl = 3
            # ⑤ 风险 10（ATR% 越低越稳）
            if atr_pct is None:
                s_risk = 5
            elif atr_pct <= 2:
                s_risk = 9
            elif atr_pct <= 3.5:
                s_risk = 7
            elif atr_pct <= 5:
                s_risk = 5
            elif atr_pct <= 8:
                s_risk = 3
            else:
                s_risk = 1
            total = s_trend + s_indu + s_fund + s_pnl + s_risk
            _icon = "🟢" if total >= 80 else ("🟡" if total >= 60 else "🔴")
            _concl = "继续持有" if total >= 80 else ("观察" if total >= 60 else "降低仓位")
            _extra = "（套牢票：降仓=做T减磅，禁清仓）" if total < 60 and code in no_sell_codes else ""
            lines.append(
                f"  {_icon} {name}({code}) 健康分 {total}/100 "
                f"[趋势{s_trend} 行业{s_indu} 资金{s_fund} 盈利{s_pnl} 风险{s_risk}] "
                f"→ {_concl}{_extra} 现价{cur} 盈亏{pnl_pct:+.1f}%"
            )
        except Exception:
            continue
    return "\n".join(lines)


INDEX_SYMBOLS = [("sh000001", "上证指数"), ("sz399006", "创业板指"), ("sh000688", "科创50")]
INDEX_NAMES = {code: name for code, name in INDEX_SYMBOLS}


def _parse_sina_index_raw(raw):
    """解析新浪 hq.sinajs.cn 指数行情（字段：名称,今开,昨收,现价,最高,最低,...成交量,成交额,...,日期,时间）"""
    result = {}
    for line in raw.split(";\n"):
        if "hq_str_" not in line: continue
        parts = line.split(",")
        if len(parts) < 6: continue
        name = parts[0].split('"')[-1] if '"' in parts[0] else "?"
        try:
            price, prev = float(parts[3]), float(parts[2])
            if price <= 0 or prev <= 0: continue
            result[name] = {
                "price": price, "prev": prev,
                "open": float(parts[1] or 0), "high": float(parts[4] or 0),
                "low": float(parts[5] or 0),
                "vol": float(parts[8] or 0) if len(parts) > 8 else 0.0,
                "date": parts[30][:10] if len(parts) > 30 else "",
                "chg": round((price - prev) / prev * 100, 2),
            }
        except (ValueError, IndexError):
            continue
    return result


def get_indices(diag=None):
    """三大指数实时：新浪 hq.sinajs.cn（重试2次）→ AKShare 新浪指数快照兜底。
    新浪处于失败冷却期时先走 AKShare（自适应换源），恢复后自动升回。
    diag 传入 dict 时写 {"src":..., "errors":[...]}。取不到返回 {}。"""
    d = diag if isinstance(diag, dict) else {}
    errors = d.setdefault("errors", [])
    result = {}
    if not src_skip(SRC_SINA_HQ) and not src_cooldown(SRC_SINA_HQ):
        attempts = src_attempts(SRC_SINA_HQ)
        for attempt in range(attempts):
            try:
                raw = sina_get("https://hq.sinajs.cn/list=sh000001,sz399006,sh000688").decode("gbk", "ignore")
                result = _parse_sina_index_raw(raw)
                if not result:
                    raise ValueError("新浪指数行情为空")
                mark_src_ok(SRC_SINA_HQ)
                d["src"] = "新浪"
                break
            except Exception as exc:
                if attempt < attempts - 1:
                    time.sleep(0.8)
                    continue
                mark_src_fail(SRC_SINA_HQ, exc)
                errors.append(f"新浪:{type(exc).__name__}")
    if result and len(result) >= len(INDEX_SYMBOLS):
        return result
    # 缺任一指数（或新浪在冷却期）→ 用 AKShare 补齐，只补缺口
    try:
        payload = ak_call("index_spot")
        for name, quote in (payload.get("quotes") or {}).items():
            result.setdefault(name, quote)
        mark_src_ok(SRC_AK)
        d["src"] = "新浪+AKShare补充" if result else payload.get("src", "AKShare")
    except Exception as exc:
        mark_src_fail(SRC_AK, exc)
        errors.append(f"AK指数实时:{str(exc)[:80]}")
    return result


# ===== 指数日K三跳：新浪(quotes.sina.cn) → 东财(push2his/curl) → AKShare =====

def _sina_index_kline(symbol, days):
    """新浪 quotes.sina.cn 日K（抗限流端点，含当日未完成bar）"""
    url = (f"https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
           f"?symbol={symbol}&scale=240&ma=5&datalen={days}")
    kl = json.loads(sina_get(url).decode("utf-8", "ignore"))
    if not isinstance(kl, list) or len(kl) < 2:
        raise ValueError("新浪指数日K为空")
    return [{"day": str(k["day"])[:10], "open": float(k["open"]), "high": float(k["high"]),
             "low": float(k["low"]), "close": float(k["close"]),
             "volume": float(k.get("volume") or 0)} for k in kl]


def _em_secid(symbol):
    """sh000001→1.000001 / sz399006→0.399006（东财 push2his 口径）"""
    return ("1." if symbol.startswith("sh") else "0.") + symbol[2:]


def _em_index_kline(symbol, days):
    """东财 push2his 日K。push2his 对 urllib 会偶发 RemoteDisconnected（curl 秒通），统一走 curl。"""
    url = (f"https://push2his.eastmoney.com/api/qt/stock/kline/get?secid={_em_secid(symbol)}"
           f"&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58"
           f"&klt=101&fqt=1&end=20500101&lmt={days}")
    proc = subprocess.run(["curl", "-s", "--max-time", "15",
                           "-H", "User-Agent: Mozilla/5.0",
                           "-H", "Referer: https://quote.eastmoney.com/", url],
                          capture_output=True)
    d = json.loads((proc.stdout or b"").decode("utf-8", "ignore"))
    klines = ((d.get("data") or {}).get("klines")) or []
    if not klines:
        raise ValueError("东财指数日K为空")
    out = []
    for ln in klines:
        p = ln.split(",")
        out.append({"day": p[0][:10], "open": float(p[1]), "close": float(p[2]),
                    "high": float(p[3]), "low": float(p[4]), "volume": float(p[5])})
    return out[-days:]


def _ak_index_kline(symbol, days):
    payload = ak_call("index_kline", symbol, max(days, 120))
    bars = payload.get("bars") or []
    if len(bars) < 2:
        raise ValueError("AK指数日K为空")
    return bars, payload.get("src", "AKShare"), bool(payload.get("volume_ok", False))


def get_index_kline(symbol, days=120, diag=None):
    """指数日K（三跳兜底）。失败返回 []。
    diag 传入 dict 时写 {"src": 来源, "volume_ok": bool, "errors":[各源失败原因]}。
    顺序：新浪 quotes.sina.cn（含当日bar）→ 东财 push2his → AKShare（新浪hisdata→腾讯）。"""
    d = diag if isinstance(diag, dict) else {}
    errors = d.setdefault("errors", [])
    kline_sources = [(SRC_SINA_KLINE, _sina_index_kline), (SRC_EM_KLINE, _em_index_kline)]
    for name, fetch in ordered_sources(kline_sources):
        attempts = src_attempts(name)
        for attempt in range(attempts):
            try:
                bars = fetch(symbol, days)
                if len(bars) < 2:
                    raise ValueError("日K不足2根")
                mark_src_ok(name)
                d.update({"src": name, "volume_ok": True})
                return bars
            except Exception as exc:
                if attempt < attempts - 1:
                    time.sleep(0.8)
                    continue
                mark_src_fail(name, exc)
                errors.append(f"{name.split('-')[0]}:{type(exc).__name__}")
    try:
        bars, src, vol_ok = _ak_index_kline(symbol, days)
        mark_src_ok(SRC_AK)
        d.update({"src": src, "volume_ok": vol_ok})
        return bars
    except Exception as exc:
        mark_src_fail(SRC_AK, exc)
        errors.append(f"AK:{str(exc)[:80]}")
    return []


def calc_ema(prices, n):
    if not prices or len(prices) < n: return None
    mul = 2/(n+1); ema = sum(prices[:n])/n
    for p in prices[n:]: ema = (p-ema)*mul + ema
    return round(ema, 3)

def calc_rsi(prices, n=14):
    if len(prices) < n+1: return None
    g = l = 0
    for i in range(-n, 0):
        d = prices[i] - prices[i-1]
        if d > 0: g += d
        else: l += abs(d)
    ag, al = g/n, l/n
    if ag == 0 and al == 0:
        return 50.0
    return round(100 - 100/(1+ag/al), 1) if al != 0 else 100

def calc_ma(prices, n):
    if not prices or len(prices) < n: return None
    return round(sum(prices[-n:])/n, 3)

def calc_atr(highs, lows, closes, n=14):
    """ATR14：平均真实波幅（衡量波动率，用于止损距离）"""
    if len(closes) < n+1: return None
    trs = []
    for i in range(-n, 0):
        h, l, pc = highs[i], lows[i], closes[i-1]
        trs.append(max(h-l, abs(h-pc), abs(l-pc)))
    return round(sum(trs)/n, 4)



# ===== 市场环境评分 Market Score（第一维度：仓位/风险总闸门） =====
# 四维加权：指数趋势30 + 赚钱效应30 + 成交量20 + 外部环境20 = 0~100分
# 状态分级：A强势(≥80,仓位80%) / B正常(65~79,仓位60%) / C防守(50~64,仓位30%) / D禁止交易(<50,仓位10%)
MARKET = {}  # 全局市场评分结果，供 analyze_item 等后续决策引用

def em_get(url, ref="https://quote.eastmoney.com/", timeout=10):
    """东方财富接口请求"""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": ref})
    return urllib.request.urlopen(req, timeout=timeout).read()

# ===== AKShare 兜底通道（第三条独立取数路径，2026-10-21 用户需求）=====
# 触发条件：新浪、东财两跳都取不到该字段时才调用（今天 15:43 上证日K单点失败 →
# 整个市场闸门 UNKNOWN，就是这种场景）。
# 运行方式：独立 venv（.venv_ak）子进程跑 ak_bridge.py，akshare/pandas 不装进主环境。
# 纪律（用户数据真实性铁律）：
#   ① AK 取到的数必须带来源标签写进评分明细，让别人一眼看到换过源；
#   ② AK 也失败 → 照旧记“缺失” → 闸门 UNKNOWN，绝不用中性分/旧数据冒充完整评分；
#   ③ 一次进程内失败结果缓存，避免 3 个指数各等一次超时。
AK_PYTHON = os.environ.get("AK_BRIDGE_PYTHON") or os.path.join(SCRIPT_DIR, ".venv_ak", "bin", "python3")
AK_BRIDGE_SCRIPT = os.path.join(SCRIPT_DIR, "ak_bridge.py")
AK_TIMEOUT = int(os.environ.get("AK_BRIDGE_TIMEOUT", "60"))
AK_CACHE = {}


def ak_call(kind, *args):
    """调 AKShare 桥，返回 payload dict；失败抛 RuntimeError（同进程内失败结果复用）。"""
    key = (kind,) + tuple(str(a) for a in args)
    if key in AK_CACHE:
        cached = AK_CACHE[key]
        if isinstance(cached, Exception):
            raise cached
        return cached

    def _fail(exc):
        AK_CACHE[key] = exc
        raise exc

    if os.environ.get("AK_BRIDGE_DISABLE") == "1":
        _fail(RuntimeError("AK桥已禁用(AK_BRIDGE_DISABLE=1)"))
    if not (os.path.exists(AK_PYTHON) and os.path.exists(AK_BRIDGE_SCRIPT)):
        _fail(RuntimeError("AK桥未安装(缺.venv_ak或ak_bridge.py)"))
    try:
        proc = subprocess.run([AK_PYTHON, AK_BRIDGE_SCRIPT, kind, *[str(a) for a in args]],
                              capture_output=True, text=True, timeout=AK_TIMEOUT)
    except subprocess.TimeoutExpired:
        _fail(RuntimeError(f"AK桥超时({AK_TIMEOUT}s)"))
    except Exception as exc:
        _fail(RuntimeError(f"AK桥启动失败:{type(exc).__name__}"))
    line = ""
    for raw in reversed((proc.stdout or "").strip().splitlines()):
        if raw.strip().startswith("{"):
            line = raw.strip()
            break
    try:
        payload = json.loads(line)
    except Exception:
        _fail(RuntimeError(f"AK桥输出异常(rc={proc.returncode})"))
    if not payload.get("ok"):
        _fail(RuntimeError(str(payload.get("error") or "AK桥返回失败")))
    AK_CACHE[key] = payload
    return payload

# ===== 自适应换源 + 失败记忆（2026-10-21 用户选定方案）=====
# 目标：不拍死任何“首选”。哪个源刚失败过，就在冷却期（默认300s）内排到后面；
# 一旦它再成功，立刻升回原位。AKShare 永远垫底（第三跳），只做兜底不做首选——
# 实测依据：AK 的指数通道上游仍是新浪(hisdata/spot/全市场)，且日K缺当日 bar、
# 单次 0.65~1.8s（新浪 0.1~0.3s），所以它能证明“多客户端”，不能证明“脱离新浪”。
SRC_COOLDOWN = int(os.environ.get("SRC_COOLDOWN_SEC", "300"))
# 退役规则（2026-10-21 用户要求）：“一直黑洞的源直接替换，别浪费时间”
# 连续失败 SRC_RETIRE_FAILS 次 → 停用 SRC_RETIRE_SEC（默认6h），期间**完全跳过**不发起请求；
# 到期后自动回到轮转（只试 1 次，再失败立即重新停用），成功后 fails_consec 归零、立刻复活。
SRC_RETIRE_FAILS = int(os.environ.get("SRC_RETIRE_FAILS", "3"))
SRC_RETIRE_SEC = int(os.environ.get("SRC_RETIRE_SEC", str(6 * 3600)))
SRC_HEALTH_FILE = "source_health.json"
SRC_SINA_KLINE, SRC_SINA_HQ, SRC_SINA_SCAN = "新浪-日K", "新浪-实时", "新浪-全市场"
SRC_EM_KLINE, SRC_EM_ULIST, SRC_EM_ZTPOOL, SRC_EM_US = "东财-日K", "东财-涨跌家数", "东财-涨跌停", "东财-美股"
SRC_SINA_US, SRC_AK = "新浪-美股", "AKShare"
_SRC_HEALTH = {}
_SRC_HEALTH_LOADED = False


def _load_src_health():
    """从 source_health.json 读上次运行留下的失败记忆（跨 cron 进程生效）。"""
    global _SRC_HEALTH_LOADED
    if _SRC_HEALTH_LOADED:
        return
    _SRC_HEALTH_LOADED = True
    if os.environ.get("SRC_HEALTH_DISABLE") == "1":
        return
    try:
        with open(data_path(SRC_HEALTH_FILE), encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            _SRC_HEALTH.update({k: v for k, v in data.items() if isinstance(v, dict)})
    except Exception:
        pass


def _save_src_health():
    if os.environ.get("SRC_HEALTH_DISABLE") == "1":
        return
    try:
        atomic_json(data_path(SRC_HEALTH_FILE), _SRC_HEALTH)
    except Exception:
        pass


def src_cooldown(name):
    """该源是否处于短期冷却期（失败后300s内排后，但仍会尝试）。"""
    if os.environ.get("SRC_HEALTH_DISABLE") == "1":
        return False
    _load_src_health()
    ts = float((_SRC_HEALTH.get(name) or {}).get("fail_ts") or 0)
    return bool(ts) and (time.time() - ts) < SRC_COOLDOWN


def src_retired(name):
    """该源是否已被停用（连续失败达到阈值后的长时间跳过）。"""
    if os.environ.get("SRC_HEALTH_DISABLE") == "1" or SRC_RETIRE_SEC <= 0:
        return False
    _load_src_health()
    until = float((_SRC_HEALTH.get(name) or {}).get("retired_until") or 0)
    return until > time.time()


def src_skip(name):
    """是否完全不该发起请求：已停用，或处于短期冷却（冷却只是排后，停用是跳过）。"""
    return src_retired(name)


def src_attempts(name):
    """该源本次该试几次：历史连续失败已达阈值的源只试 1 次，别在它身上耗两遍超时。"""
    _load_src_health()
    fails = int((_SRC_HEALTH.get(name) or {}).get("fails_consec") or 0)
    return 1 if fails >= max(1, SRC_RETIRE_FAILS) else 2


def mark_src_fail(name: str, error: object = "") -> None:
    if os.environ.get("SRC_HEALTH_DISABLE") == "1":
        return
    _load_src_health()
    rec = _SRC_HEALTH.setdefault(name, {})
    rec["fail_ts"] = time.time()
    rec["fails"] = int(rec.get("fails") or 0) + 1
    rec["fails_consec"] = int(rec.get("fails_consec") or 0) + 1
    rec["last_error"] = str(error)[:120]
    if SRC_RETIRE_SEC > 0 and rec["fails_consec"] >= max(1, SRC_RETIRE_FAILS):
        rec["retired_until"] = time.time() + SRC_RETIRE_SEC     # 一直黑洞 → 直接停用
    _save_src_health()


def mark_src_ok(name):
    """恢复即复活：清零连续失败、解除停用（只在原本处于失败/停用态时才写盘）。"""
    if os.environ.get("SRC_HEALTH_DISABLE") == "1":
        return
    _load_src_health()
    rec = _SRC_HEALTH.get(name)
    if rec and (rec.get("fail_ts") or rec.get("retired_until") or rec.get("fails_consec")):
        rec["fail_ts"] = 0
        rec["retired_until"] = 0
        rec["fails_consec"] = 0
        rec["ok_ts"] = time.time()
        _save_src_health()


def ordered_sources(providers, pinned_tail=(SRC_AK,)):
    """按健康度排序：已停用→剔除、冷却中→排后、其余保持原优先级；AKShare 永远垫底。
    全部源都被停用时退回完整列表（宁可慢一次，也不能凭空判缺失）。"""
    active = [p for p in providers if not src_skip(p[0])] or list(providers)

    def key(item):
        idx, (name, _fn) = item
        if name in pinned_tail:
            return (2, idx)
        return (1 if src_cooldown(name) else 0, idx)
    return [p for _i, p in sorted(enumerate(active), key=key)]


def _with_today_bar(bars, quote):
    """日K缺当日 bar 时用实时行情补一根（只为 MA/ATR 对齐口径，量能字段留 0）。
    校验：报价是今天、前收与日K末条收盘偏离≤1%、末条不是未来/过期；任一不满足则不补。"""
    if not bars or not quote:
        return bars
    today = datetime.now().strftime("%Y-%m-%d")
    if str(bars[-1].get("day"))[:10] >= today:
        return bars
    if str(quote.get("date") or "")[:10] != today:
        return bars
    prev, cur = float(quote.get("prev") or 0), float(quote.get("price") or 0)
    if prev <= 0 or cur <= 0:
        return bars
    try:
        if abs(float(bars[-1]["close"]) / prev - 1) > 0.01:
            return bars          # 前收对不上：可能有复权/缺交易日，宁可不补
    except (TypeError, ValueError, KeyError):
        return bars
    return bars + [{"day": today, "open": float(quote.get("open") or cur),
                    "high": float(quote.get("high") or cur),
                    "low": float(quote.get("low") or cur),
                    "close": cur, "volume": 0.0}]


def _trend_score(indices):
    """① 指数趋势分(30)：上证/创业板/科创50 现价 vs MA20/MA60，每个指数10分。
    日K来源带标签：换过源（东财/AKShare）会在明细里标出来；三跳全失败则把各源失败
    原因写进明细（"某指数数据缺失(原因)"），避免只看到一句“数据缺失”无从排查。"""
    score, detail = 0, []
    for sym, nm in INDEX_SYMBOLS:
        diag = {}
        kl = get_index_kline(sym, 90, diag=diag)
        try:
            kl = _with_today_bar(kl, (indices or {}).get(nm))
            closes = [float(k["close"]) for k in kl]
            cur = (indices or {}).get(nm, {}).get("price") or (closes[-1] if closes else None)
            if len(closes) < 60 or cur is None:
                raise ValueError(f"日K仅{len(closes)}根(<60)")
            ma20 = sum(closes[-20:]) / 20
            ma60 = sum(closes[-60:]) / 60
            src = diag.get("src") or "新浪"
            tag = "" if src.startswith("新浪") else f"[{src}]"
            if cur > ma20:
                score += 10
                detail.append(f"{nm}站上MA20✓{tag}")
            elif cur > ma60:
                score += 5
                detail.append(f"{nm}破MA20守MA60△{tag}")
            else:
                detail.append(f"{nm}破MA60✗{tag}")
        except Exception as exc:
            reason = ";".join(diag.get("errors") or []) or f"{type(exc).__name__}:{exc}"
            detail.append(f"{nm}数据缺失({reason})")
    return score, detail


# ===== 市场数据源兜底（2026-09-23 实测沉淀）=====
# 症状：push2delay.eastmoney.com TLS 握手完成但服务端空响应(Empty reply)+所有
# push2/push2delay 节点不可达 → ulist 涨跌家数与 f170 隔夜美股双双缺失 →
# market_score data_ok=False → 池链整轮被判"降级研究"（不出正式池）、
# 分析包标"市场闸门按未知处理，买点结论仅供研究不可执行"。
# 对策：东财优先，失败自动切新浪同源数据（东财恢复即自动切回，不改评分口径）。
BREADTH_CACHE_TTL = 300   # 秒：新浪全市场扫描结果缓存，避免同轮重复拉全市场触发新浪456

def _em_breadth_counts(attempts=2):
    """东财 ulist 涨跌家数（沪市1.000001 + 深市综指0.399106）——主源。"""
    url = ("https://push2delay.eastmoney.com/api/qt/ulist.np/get?fltt=2"
           "&secids=1.000001,0.399106&fields=f2,f3,f104,f105,f106")
    last = None
    for _ in range(max(1, attempts)):
        try:
            d = json.loads(em_get(url, timeout=6).decode("utf-8", "ignore"))
            up = dn = fl = 0
            for it in d["data"]["diff"]:
                up += int(it.get("f104", 0) or 0)
                dn += int(it.get("f105", 0) or 0)
                fl += int(it.get("f106", 0) or 0)
            if up + dn + fl <= 0:
                raise ValueError("涨跌家数缺失")
            return up, dn, fl, "东财"
        except Exception as exc:
            last = exc
    raise ValueError(f"东财涨跌家数不可用({type(last).__name__})")

def _sina_breadth_counts(force=False):
    """新浪 hs_a 全市场分页统计涨/跌/平——兜底源（与 stock_scanner 同源，56页~20s）。
    只在新浪列表完整时采用；不完整则抛错走"缺失"(保持 UNKNOWN，不猜等级)。"""
    if not force:
        try:
            with open(data_path("breadth_cache.json"), encoding="utf-8") as fh:
                cache = json.load(fh)
            fresh = time.time() - float(cache["ts"]) <= BREADTH_CACHE_TTL
            if fresh and cache.get("day") == datetime.now().strftime("%Y-%m-%d"):
                return int(cache["up"]), int(cache["dn"]), int(cache["flat"]), cache.get("src", "新浪全市场扫描")
        except Exception:
            pass
    import stock_scanner  # 延迟导入（stock_scanner 不依赖 short_term，避免循环导入）
    rows = stock_scanner.fetch_all_stocks()
    if not stock_scanner.LAST_FETCH_COMPLETE or not rows:
        raise ValueError("新浪全市场列表不完整")
    up = dn = fl = 0
    for row in rows:
        try:
            cp = float(row.get("changepercent"))
        except (TypeError, ValueError):
            continue
        if cp > 0:
            up += 1
        elif cp < 0:
            dn += 1
        else:
            fl += 1
    if up + dn + fl <= 0:
        raise ValueError("新浪全市场列表为空")
    try:
        atomic_json(data_path("breadth_cache.json"),
                    {"ts": time.time(), "day": datetime.now().strftime("%Y-%m-%d"),
                     "up": up, "dn": dn, "flat": fl, "src": "新浪全市场扫描"})
    except Exception:
        pass
    return up, dn, fl, "新浪全市场扫描"

def breadth_from_rows(rows):
    """把调用方已拉取的全市场列表折算成涨跌家数，供池链复用避免二次拉取。

    口径由调用方决定：池链传入的是已过 board_policy.is_allowed 的列表，
    保证涨跌家数与池内候选同一口径。"""
    up = dn = fl = 0
    for row in rows:
        try:
            cp = float(row.get("changepercent"))
        except (TypeError, ValueError):
            continue
        if cp > 0:
            up += 1
        elif cp < 0:
            dn += 1
        else:
            fl += 1
    if up + dn + fl <= 0:
        return None
    return up, dn, fl, "本轮全市场扫描"

def _ak_breadth_counts():
    """AKShare 全市场涨跌家数（第三跳，约20s）：东财 ulist 与新浪自建扫描都失败时才用。
    口径与 _sina_breadth_counts 一致（含北交所/ST，不过滤）。"""
    payload = ak_call("breadth")
    up, dn, fl = int(payload["up"]), int(payload["dn"]), int(payload["flat"])
    if up + dn + fl <= 0:
        raise ValueError("AK涨跌家数为0")
    return up, dn, fl, payload.get("src", "AKShare/新浪全市场")


def _limit_counts_via_em():
    """东财涨停池/跌停池家数 (zt, dt)；取不到返回 (None, None)。
    被停用（连续黑洞）时直接跳过不发请求，由调用方走 AKShare 兜底。"""
    if src_skip(SRC_EM_ZTPOOL):
        return None, None
    attempts = src_attempts(SRC_EM_ZTPOOL)
    day = datetime.now().strftime("%Y%m%d")

    def one(path):
        for attempt in range(attempts):
            try:
                url = (f"https://push2ex.eastmoney.com/{path}?ut=7eea3edcaed734bea9cbfc24409ed989"
                       f"&dpt=wz.ztzt&Pageindex=0&pagesize=1&sort=fbt%3Aasc&date={day}")
                d = json.loads(em_get(url).decode("utf-8", "ignore"))
                tc = (d.get("data") or {}).get("tc")
                if tc is not None:
                    mark_src_ok(SRC_EM_ZTPOOL)
                    return int(tc)
                raise ValueError("涨停池tc为空")
            except Exception as exc:
                if attempt < attempts - 1:
                    time.sleep(0.8)
                    continue
                mark_src_fail(SRC_EM_ZTPOOL, exc)
        return None
    return one("getTopicZTPool"), one("getTopicDTPool")


def _breadth_score(breadth=None):
    """② 赚钱效应分(30)：涨跌家数15 + 涨停/跌停15。
    breadth=None → 自行取数（东财 → 新浪全市场扫描 → AKShare 全市场兜底）；
    breadth=(up,dn,flat,src) → 直接用调用方已取到的统计（池链复用本轮扫描，零额外请求）。"""
    score, detail = 0, []
    # 涨跌家数（主源东财 ulist；push2delay 黑洞时切新浪全市场扫描；再失败切 AKShare）
    up = dn = fl = None
    src = ""
    if breadth:
        up, dn, fl = breadth[0], breadth[1], breadth[2]
        src = breadth[3] if len(breadth) > 3 else "外部传入"
    else:
        breadth_sources = [(SRC_EM_ULIST, _em_breadth_counts), (SRC_SINA_SCAN, _sina_breadth_counts),
                           (SRC_AK, _ak_breadth_counts)]
        for name, provider in ordered_sources(breadth_sources):
            try:
                up, dn, fl, src = provider()
                mark_src_ok(name)
                break
            except Exception as exc:
                mark_src_fail(name, exc)
                continue
    if up is None:
        score += 8
        detail.append("涨跌家数数据缺失(中性8分)")
    else:
        total = up + dn + fl
        ratio = up / total if total else 0
        if ratio >= 0.65: s = 15
        elif ratio >= 0.55: s = 12
        elif ratio >= 0.45: s = 8
        elif ratio >= 0.35: s = 4
        else: s = 0
        score += s
        detail.append(f"涨{up}/跌{dn}/平{fl}(上涨{ratio*100:.0f}%得{s}分·{src})")
    # 涨停/跌停家数（东财涨停池/跌停池 data.tc → AKShare 涨跌停股池兜底）
    zt, dt = _limit_counts_via_em()
    lim_src = ""
    if zt is None or dt is None:
        # 东财涨跌停池两跳都失败 → AKShare 兜底（同一 upstream，但走 akshare 的实现/重试）
        try:
            payload = ak_call("limit_counts", datetime.now().strftime("%Y%m%d"))
            zt, dt = int(payload["zt"]), int(payload["dt"])
            mark_src_ok(SRC_AK)
            lim_src = f"·{payload.get('src', 'AKShare')}"
        except Exception as exc:
            mark_src_fail(SRC_AK, exc)
            lim_src = f"(东财+AK均失败:{str(exc)[:60]})"
    if zt is None or dt is None:
        score += 8
        detail.append(f"涨停/跌停数据缺失(中性8分){lim_src}")
    else:
        net = zt - dt
        if net >= 50: s = 15
        elif net >= 20: s = 12
        elif net >= 5: s = 9
        elif net >= 0: s = 5
        elif net >= -10: s = 2
        else: s = 0
        score += s
        detail.append(f"涨停{zt}/跌停{dt}(净{net:+d}得{s}分{lim_src})")
    return score, detail

def _volume_score():
    """③ 成交量分(20)：上证指数量能 放量涨/缩量涨/放量跌（今日折算 vs 前5日均量）"""
    try:
        # 新浪K线替代：push2his.eastmoney.com 2026-09-04 起本机路由黑洞(HTTP:000)；
        # 新浪日K无成交额仅成交量(volume)，量比口径由成交额改成交量属合理近似
        kl = get_index_kline("sh000001", 30)
        if len(kl) < 7:
            raise ValueError("量能日线不足")
        days = [str(r["day"]) for r in kl]
        vols = [float(r["volume"]) for r in kl]      # 成交量(股)
        closes = [float(r["close"]) for r in kl]
        # 腾讯日K/AK补的当日 bar 只有成交额没有成交量（volume=0）→ 当日量能视为未取得，
        # 退到最近完整交易日，绝不把 0 当“缩量”参与评分
        if vols[-1] <= 0:
            days, vols, closes = days[:-1], vols[:-1], closes[:-1]
        if len(vols) < 6 or not any(vols[-5:]):
            raise ValueError("量能字段为空")
        chgs = [(closes[i] - closes[i - 1]) / closes[i - 1] * 100 for i in range(1, len(closes))]
        now = datetime.now()
        hm = now.hour * 60 + now.minute
        open_t = 9 * 60 + 30
        if days[-1] == now.strftime("%Y-%m-%d") and hm >= 10 * 60:
            # 盘中(10:00后)今日bar已更新：按时间进度折算全日；15:00后 prog=1 即完整日
            prog = min(1.0, max(0.05, (min(max(hm - open_t, 0), 120) + min(max(hm - 13 * 60, 0), 120)) / 240))
            vr = (vols[-1] / prog) / (sum(vols[-6:-1]) / 5) if vols[-1] else 1
            chg, tag, vol_now = chgs[-1], "今日", vols[-1] / 1e8
        else:
            # 早盘(10:00前)当日累计量无意义 / 今日bar未刷新：用最近完整交易日
            vr = vols[-2] / (sum(vols[-6:-2]) / 4) if vols[-2] else 1
            chg, tag, vol_now = chgs[-2], "昨日", vols[-2] / 1e8
        if chg > 0:
            if vr >= 1.2: s, st = 20, "放量上涨"
            elif vr >= 0.9: s, st = 15, "平量上涨"
            else: s, st = 10, "缩量上涨(动能不足)"
        else:
            if vr >= 1.2: s, st = 0, "放量下跌(恐慌)"
            elif vr >= 0.9: s, st = 6, "平量下跌"
            else: s, st = 10, "缩量下跌(抛压减轻)"
        return s, f"{st}：{tag}量比{vr:.2f}({vol_now:.0f}亿股/折算日均)得{s}分"
    except Exception:
        return 10, "量能数据缺失(中性10分)"

def _sina_us_change(symbol):
    """新浪美股接口兜底：gb_ndx / gb_nvda → 涨跌幅%（实测 2026-09-23 push2delay 黑洞时可用）。"""
    raw = sina_get(f"https://hq.sinajs.cn/list=gb_{symbol}").decode("gbk", "ignore")
    body = raw.split('="', 1)[1].split('"', 1)[0] if '="' in raw else ""
    parts = body.split(",")
    if len(parts) < 3 or not parts[2].strip():
        raise ValueError("新浪美股行情缺失")
    return float(parts[2])

def _external_score():
    """④ 外部环境分(20)：隔夜纳指11 + 英伟达9（东财f170=涨跌幅×100；失败切新浪 gb_ 兜底，
    再失败切 AKShare 新浪美股日线）。
    口径修正（2026-10-21 实测）：东财 100.NDX 实际是“纳斯达克综合”(与 gb_ixic/.IXIC 同值)，
    不是纳斯达克100(gb_ndx，当日 -0.13% vs -0.02%)。新浪兜底因此改用 gb_ixic 对齐主源口径，
    AK 用 .IXIC + NVDA，实测与东财 -0.02%/-0.29% 完全一致。"""
    score, detail = 0, []
    def f170(sec):
        url = f"https://push2delay.eastmoney.com/api/qt/stock/get?secid={sec}&fields=f170,f58"
        d = json.loads(em_get(url, timeout=6).decode("utf-8", "ignore"))
        return d["data"]["f170"] / 100.0
    def overnight(sec, sina_sym, ak_key, em_name, sina_name):
        """返回 (涨跌幅, 来源标签)：东财 → 新浪 gb_ → AKShare，前两跳按健康度自适应换序。"""
        order = [n for n, _ in ordered_sources([(em_name, None), (sina_name, None)])]
        for name in order:
            if name == em_name:
                attempts = src_attempts(em_name)
                for attempt in range(attempts):
                    try:
                        val = f170(sec)
                        mark_src_ok(em_name)
                        return val, ""
                    except Exception as exc:
                        if attempt < attempts - 1:
                            time.sleep(0.5)
                            continue
                        mark_src_fail(em_name, exc)
            else:
                try:
                    val = _sina_us_change(sina_sym)
                    mark_src_ok(sina_name)
                    return val, "·新浪"
                except Exception as exc:
                    mark_src_fail(sina_name, exc)
        try:
            payload = ak_call("us_overnight")
            mark_src_ok(SRC_AK)
            return float(payload[ak_key]), f"·{payload.get('src', 'AKShare')}"
        except Exception as exc:
            mark_src_fail(SRC_AK, exc)
            raise
    try:
        ndx, tag = overnight("100.NDX", "ixic", "ndx", SRC_EM_US, SRC_SINA_US)
        s = 11 if ndx >= 1 else 8 if ndx >= 0 else 3 if ndx >= -1 else 0
        score += s
        detail.append(f"纳指{ndx:+.2f}%({s}分{tag})")
    except Exception:
        score += 6
        detail.append("纳指缺失(中性6分)")
    try:
        nvda, tag = overnight("105.NVDA", "nvda", "nvda", SRC_EM_US, SRC_SINA_US)
        s = 9 if nvda >= 1 else 6 if nvda >= 0 else 2 if nvda >= -1 else 0
        score += s
        detail.append(f"英伟达{nvda:+.2f}%({s}分{tag})")
    except Exception:
        score += 5
        detail.append("英伟达缺失(中性5分)")
    return score, detail

def market_score(indices=None, breadth=None):
    """市场环境评分主函数：返回 dict{score,state,position,parts,lines} 并存入全局 MARKET
    breadth=(up,dn,flat,src) 可让调用方（池链）复用本轮已拉取的全市场统计，避免二次全量请求。"""
    global MARKET
    MARKET.clear()
    idx_diag = {}
    if indices is None:
        try:
            indices = get_indices(diag=idx_diag)
        except Exception as exc:
            indices = {}
            idx_diag["errors"] = [f"get_indices异常:{type(exc).__name__}"]
    t, t_d = _trend_score(indices)
    b, b_d = _breadth_score(breadth)
    v, v_d = _volume_score()
    e, e_d = _external_score()
    missing = []
    if not indices:
        reason = ";".join(idx_diag.get("errors") or [])
        missing.append("指数实时报价缺失" + (f"({reason})" if reason else ""))
    for component, details in (("指数趋势", t_d), ("赚钱效应", b_d),
                               ("成交量", v_d), ("外部环境", e_d)):
        for detail in details if isinstance(details, list) else [details]:
            if "缺失" in str(detail):
                missing.append(f"{component}：{detail}")
    if missing:
        MARKET.update({"score": None, "state": "UNKNOWN", "position": 0,
                       "data_ok": False, "missing": missing})
        return ["⚠️ 市场数据缺失：暂停新增买入，持仓风险仍独立检查",
                *[f"  缺失子项：{detail}" for detail in missing]]
    total = t + b + v + e
    if total >= 80: state, pos, icon = "A", 80, "🟢"
    elif total >= 65: state, pos, icon = "B", 60, "🟡"
    elif total >= 50: state, pos, icon = "C", 30, "🟠"
    else: state, pos, icon = "D", 10, "🔴"
    state_desc = {
        "A": "市场强势，可积极建仓/加仓，单日仓位上限80%",
        "B": "市场正常，仓位上限60%，追高谨慎",
        "C": "市场防守，仓位上限30%，只低吸不追涨",
        "D": "市场风险高，禁止开新仓！只处理止损/减仓",
    }[state]
    lines = [f"\n🏛️ 【市场环境评分】Market Score",
             f"  市场状态: {icon} {state}  |  市场评分: {total}分  |  允许仓位: {pos}%",
             f"  ① 指数趋势 {t}/30 | {' | '.join(t_d)}",
             f"  ② 赚钱效应 {b}/30 | {' | '.join(b_d)}",
             f"  ③ 成交量   {v}/20 | {v_d}",
             f"  ④ 外部环境 {e}/20 | {' | '.join(e_d)}",
             f"  💡 {state_desc}"]
    MARKET = {"data_ok": True, "score": total, "state": state, "position": pos, "parts": {"trend": t, "breadth": b, "volume": v, "external": e}}
    return lines

# ===== 五因子评分模型（0~100） =====
# 趋势30 + 动量20 + 资金20 + 相对强度20 + 风险10
# 等级：S≥80 / A 65~79 / B 50~64 / C 35~49 / D<35
EM_EXTRA = {}  # code -> {"turnover": 换手率%, "inflow_pct": 主力净流入占比%}（东财，失败时为空走中性分）

def _secid(code):
    return board_policy.em_secid(code)

def fetch_em_extra(codes):
    """东财 ulist 单次批量抓取 换手率(f8)+主力净流入占比(f184)，供资金因子使用"""
    if not codes:
        return
    secids = ",".join(_secid(c) for c in codes)
    try:
        url = ("https://push2delay.eastmoney.com/api/qt/ulist.np/get?fltt=2"
               f"&secids={secids}&fields=f12,f8,f184")
        d = json.loads(em_get(url, timeout=6).decode("utf-8", "ignore"))
        for it in (d.get("data") or {}).get("diff") or []:
            code = str(it.get("f12") or "")
            if code:
                EM_EXTRA[code] = {"turnover": it.get("f8"), "inflow_pct": it.get("f184")}
    except Exception:
        pass  # 失败则各标的走中性分兜底

def score_grade(score):
    """0~100 → (等级, 描述)
    V1.4（2026-08-12 规则体检）：A级门槛 65→70——实测 60-69 分段5日胜率仅31.4%
    且均涨-0.78%（负期望，见 rule_audit6），原A级(65-79)含该负段；70-79 胜率69%才合格。
    B级(50-69)胜率<50%：取消"轻仓试探"，下游只给观察/观望（quality=="B"分支已改）。
    """
    if score >= 80: return "S", "五因子高分，多指标共振看多！高置信度"
    if score >= 70: return "A", "信号偏多，可操作"
    if score >= 50: return "B", "中性偏多，观察为主（胜率不足，不轻仓试探）"
    if score >= 35: return "C", "中性偏弱，观望为主"
    return "D", "偏空，减仓/禁买"

def _f_trend(cur, ma10, ma20, ma60, ma60_slope, bm, wma5, wma10):
    """① 趋势因子(30)：价vsMA20 5 + 布林中轨 1 + MA20>MA60 8 + MA60斜率 8 + 周线 8"""
    s, d = 0, []
    if ma20 and cur > ma20 * 1.03: s += 5; d.append("价>MA20+3%")
    elif ma20 and cur > ma20: s += 4; d.append("价>MA20")
    elif ma10 and cur > ma10: s += 2; d.append("价>MA10")
    elif ma60 and cur > ma60: s += 1; d.append("价>MA60")
    else: d.append("价破MA60")
    if bm and cur > bm: s += 1; d.append("布林中轨上")
    if ma20 and ma60:
        if ma20 > ma60: s += 8; d.append("MA20>MA60")
        elif ma20 >= ma60 * 0.99: s += 4; d.append("MA20≈MA60粘合")
        else: d.append("MA20<MA60")
    if ma60_slope is not None:
        if ma60_slope > 1: s += 8; d.append(f"MA60↑{ma60_slope:+.1f}%")
        elif ma60_slope > 0.3: s += 7; d.append(f"MA60↑{ma60_slope:+.1f}%")
        elif ma60_slope > 0: s += 6; d.append(f"MA60微↑{ma60_slope:+.1f}%")
        elif ma60_slope > -0.5: s += 3; d.append(f"MA60微↓{ma60_slope:+.1f}%")
        else: d.append(f"MA60↓{ma60_slope:+.1f}%")
    if wma5 and wma10:
        if cur > wma5 > wma10: s += 8; d.append("周线多头")
        elif cur > wma10: s += 5; d.append("周线偏多")
        elif cur > wma5: s += 3; d.append("周线纠缠")
        else: d.append("周线空头")
    return min(s, 30), " ".join(d)

def _f_momentum(rsi14, dif, dea, chg20, chg20_cap=6):
    """② 动量因子(20)：RSI 7 + MACD 7 + 20日涨幅 6
    chg20_cap=3 时走收紧档（股票池V1.3用：涨得高不再自动拿高分）；默认6=原行为，盘中分析不变。"""
    s, d = 0, []
    if rsi14 is not None:
        if 55 <= rsi14 <= 70: s += 7; d.append(f"RSI{rsi14}健康多头")
        elif 45 <= rsi14 < 55: s += 6; d.append(f"RSI{rsi14}中性偏强")
        elif 70 < rsi14 <= 80: s += 5; d.append(f"RSI{rsi14}偏高(防超买)")
        elif 40 <= rsi14 < 45: s += 4; d.append(f"RSI{rsi14}中性")
        elif rsi14 > 80: s += 3; d.append(f"RSI{rsi14}超买(警惕回调)")
        elif 30 <= rsi14 < 40: s += 2; d.append(f"RSI{rsi14}偏弱")
        else: s += 1; d.append(f"RSI{rsi14}超卖(无动量)")
    if dif is not None and dea is not None:
        if dif > 0 and dif > dea: s += 7; d.append("MACD零轴上金叉")
        elif dif > dea: s += 5; d.append("MACD金叉")
        elif dif > 0: s += 2; d.append("MACD零轴上死叉")
        else: d.append("MACD零轴下死叉")
    if chg20 is not None:
        if chg20_cap <= 3:
            # 收紧档（V1.3）：涨幅加分减半，>15% 封顶3分（原6分）
            if chg20 > 15: s += 3; d.append(f"20日+{chg20:.1f}%")
            elif chg20 > 5: s += 2; d.append(f"20日+{chg20:.1f}%")
            elif chg20 > 0: s += 1; d.append(f"20日+{chg20:.1f}%")
            elif chg20 > -5: s += 1; d.append(f"20日{chg20:.1f}%")
            else: d.append(f"20日{chg20:.1f}%(弱)")
        else:
            if chg20 > 10: s += 6; d.append(f"20日+{chg20:.1f}%")
            elif chg20 > 5: s += 5; d.append(f"20日+{chg20:.1f}%")
            elif chg20 > 0: s += 4; d.append(f"20日+{chg20:.1f}%")
            elif chg20 > -5: s += 2; d.append(f"20日{chg20:.1f}%")
            else: d.append(f"20日{chg20:.1f}%(弱)")
    return min(s, 20), " ".join(d)

def _f_fund(vr, chg, em, is_etf):
    """③ 资金因子(20)：量能+方向 8 + 换手率 6 + 主力资金 6"""
    s, d = 0, []
    vs = 0
    if vr is not None:
        if vr > 1.5: vs = 5
        elif vr >= 1.2: vs = 4
        elif vr >= 0.8: vs = 3
        else: vs = 1
    if vr is not None and vr > 1.2 and chg > 0: vs = min(8, vs + 3); d.append(f"量比{vr}放量涨")
    elif vr is not None and vr > 1.2 and chg < 0: vs = max(0, vs - 2); d.append(f"量比{vr}放量跌")
    elif vr is not None and vr >= 1.0 and chg > 0: vs = min(8, vs + 1); d.append(f"量比{vr}温和放量涨")
    else: d.append(f"量比{vr}")
    s += vs
    to = (em or {}).get("turnover")
    if to is not None:
        if is_etf:
            if to >= 2: s += 6
            elif to >= 1: s += 5
            elif to >= 0.5: s += 4
            elif to >= 0.2: s += 3
            else: s += 2
        else:
            if to >= 5: s += 6
            elif to >= 2: s += 5
            elif to >= 1: s += 4
            elif to >= 0.5: s += 3
            else: s += 2
        d.append(f"换手{to}%")
    else:
        s += 3 if (vr or 1) >= 1.2 else 2
        d.append("换手缺失(中性)")
    inf = (em or {}).get("inflow_pct")
    if inf is not None:
        if inf >= 15: s += 6
        elif inf >= 8: s += 5
        elif inf >= 3: s += 4
        elif inf >= 0: s += 3
        elif inf >= -5: s += 2
        else: s += 1
        d.append(f"主力净{inf:+.1f}%")
    else:
        s += 3
        d.append("资金流缺失(中性)")
    return min(s, 20), " ".join(d)

def _f_rs(rs20, rs20_300, chg20, chg20_cap=6):
    """④ 相对强度(20)：跑赢上证 8 + 跑赢沪深300 6 + 20日绝对强度 6
    chg20_cap=3 时走收紧档（股票池V1.3用）；默认6=原行为，盘中分析不变。"""
    s, d = 0, []
    if rs20 is not None:
        if rs20 > 10: s += 8; d.append(f"跑赢上证{rs20:+.1f}%")
        elif rs20 > 5: s += 7; d.append(f"跑赢上证{rs20:+.1f}%")
        elif rs20 > 0: s += 6; d.append(f"跑赢上证{rs20:+.1f}%")
        elif rs20 > -5: s += 3; d.append(f"跑输上证{rs20:+.1f}%")
        else: d.append(f"大幅跑输上证{rs20:+.1f}%")
    else:
        s += 4; d.append("上证RS缺失(中性)")
    if rs20_300 is not None:
        if rs20_300 > 5: s += 6; d.append(f"跑赢沪深300 {rs20_300:+.1f}%")
        elif rs20_300 > 0: s += 5; d.append(f"跑赢沪深300 {rs20_300:+.1f}%")
        elif rs20_300 > -5: s += 2; d.append(f"跑输沪深300 {rs20_300:+.1f}%")
        else: d.append(f"跑输沪深300 {rs20_300:+.1f}%")
    else:
        s += 3; d.append("沪深300RS缺失(中性)")
    if chg20 is not None:
        if chg20_cap <= 3:
            # 收紧档（V1.3）：绝对强度加分减半，>20% 封顶3分（原6分）
            if chg20 > 20: s += 3; d.append(f"20日+{chg20:.1f}%强")
            elif chg20 > 10: s += 2; d.append(f"20日+{chg20:.1f}%")
            elif chg20 > 0: s += 1; d.append(f"20日+{chg20:.1f}%")
            else: d.append(f"20日{chg20:.1f}%弱")
        else:
            if chg20 > 15: s += 6; d.append(f"20日+{chg20:.1f}%强")
            elif chg20 > 8: s += 5; d.append(f"20日+{chg20:.1f}%强")
            elif chg20 > 3: s += 4; d.append(f"20日+{chg20:.1f}%")
            elif chg20 > 0: s += 3; d.append(f"20日+{chg20:.1f}%")
            elif chg20 > -8: s += 1; d.append(f"20日{chg20:.1f}%弱")
            else: d.append(f"20日{chg20:.1f}%很弱")
    return min(s, 20), " ".join(d)

def _f_risk(atr_pct, max_dd20):
    """⑤ 风险因子(10)：ATR波动 5 + 20日最大回撤 5（波动越低分越高）"""
    s, d = 0, []
    if atr_pct is not None:
        if atr_pct < 2: s += 5
        elif atr_pct < 3: s += 4
        elif atr_pct < 4: s += 3
        elif atr_pct < 5: s += 2
        elif atr_pct < 7: s += 1
        else: s += 0
        d.append(f"ATR{atr_pct}%")
    else:
        s += 3; d.append("ATR缺失(中性)")
    if max_dd20 is not None:
        if max_dd20 > -5: s += 5
        elif max_dd20 > -8: s += 4
        elif max_dd20 > -12: s += 3
        elif max_dd20 > -18: s += 2
        else: s += 1
        d.append(f"20日回撤{max_dd20:.1f}%")
    else:
        s += 2; d.append("回撤缺失(中性)")
    return min(s, 10), " ".join(d)

# ===== 分析完整性统计（问题2：报告非空/退出0 ≠ 分析完整）=====
# 逐只失败都会被记录；失败标的本轮不形成买点结论，其余标的结论不受影响。
ANALYSIS_STATS = {"targets": 0, "failed": []}


def _analysis_fail(code, name, reason):
    """记录单只失败，并返回与历史完全一致的行（失败标的一律不形成买点结论）。"""
    ANALYSIS_STATS["failed"].append({"code": code, "name": name, "reason": reason})
    return f"\n❌ {name} {reason}"


def analysis_metrics():
    """供 tech_analysis_bundle 判定 完整/部分缺失/不可用 的机器可读指标。"""
    targets = int(ANALYSIS_STATS["targets"])
    failed = list(ANALYSIS_STATS["failed"])
    analyzed = max(0, targets - len(failed))
    coverage = round(analyzed / targets, 4) if targets else 0.0
    market_ok = MARKET.get("data_ok")
    return {"schema": "analysis-metrics/v1",
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "analysis_only": bool(analysis_only()),
            "market": {"state": MARKET.get("state"), "score": MARKET.get("score"),
                       "data_ok": market_ok, "missing": MARKET.get("missing", [])},
            "market_data_ok": None if market_ok is None else bool(market_ok),
            "targets": targets, "analyzed": analyzed,
            "failed": failed, "coverage": coverage,
            "coverage_pct": round(coverage * 100, 1),
            "complete": bool(targets) and not failed}


def analyze_item(code, name, hold, total_amount=TOTAL_ETF, is_etf=True, bench_chg20=None, bench300_chg20=None, no_sell=False, pos=None, from_pool=False):
    """分析单个标的，返回结构化文本"""
    ANALYSIS_STATS["targets"] += 1
    no_sell = bool(no_sell or (pos or {}).get("no_sell"))
    try:
        rt = get_rt(code)
    except Exception:
        rt = None
    if not rt: return _analysis_fail(code, name, "数据获取失败")
    try:
        # Only research reuses completed daily history; holdings/ETF execution stay unchanged.
        rows = (daily_history.get(code, 120, rt, lambda: get_kline(code, 120))
                if analysis_only() and not is_etf and hold == 0 and not pos else get_kline(code, 120))
        kline = align_daily_bars(rows, rt)
        closes = [float(k["close"]) for k in kline]
        highs = [float(k["high"]) for k in kline]
        lows = [float(k["low"]) for k in kline]
        vols = [int(k["volume"]) for k in kline]
    except:
        return _analysis_fail(code, name, "K线失败")

    if len(closes) < 60 or not all(positive(x) for x in closes + highs + lows):
        return _analysis_fail(code, name, "K线不足或价格无效，暂停决策")
    cur, prev = rt["cur"], rt["prev"]
    if not positive(cur) or not positive(prev):
        return _analysis_fail(code, name, "报价无效，暂停决策")
    if not quote_is_fresh(rt):
        return _analysis_fail(code, name, "报价日期缺失或过期，暂停决策")
    chg = round((cur-prev)/prev*100, 2)
    ce = "🟢" if chg >= 0 else "🔴"
    is_watch = hold == 0
    label = "👀 观察中" if is_watch else f"持仓{hold}元"
    
    # 指标
    ma5 = round(sum(closes[-5:])/5, 3) if len(closes)>=5 else None
    ma10 = round(sum(closes[-10:])/10, 3) if len(closes)>=10 else None
    ma20 = round(sum(closes[-20:])/20, 3) if len(closes)>=20 else None
    ma60 = calc_ma(closes, 60)
    # MA60斜率：今日MA60 vs 5日前MA60（趋势三要件之一）
    ma60_slope = None
    if len(closes) >= 65:
        ma60_prev = sum(closes[-65:-5])/60
        ma60_slope = round((ma60 - ma60_prev)/ma60_prev*100, 2)
    rsi14 = calc_rsi(closes)
    rsi6 = calc_rsi(closes, 6)
    atr14 = calc_atr(highs, lows, closes, 14)
    atr_pct = round(atr14/cur*100, 2) if atr14 and cur else None
    # RS相对强度：标的近20日涨幅 - 大盘近20日涨幅
    rs20 = None
    chg20 = round((cur/closes[-21]-1)*100, 2) if len(closes) >= 21 else None
    if chg20 is not None and bench_chg20 is not None:
        rs20 = round(chg20 - bench_chg20, 2)
    dif, dea, _macd_hist = macd(closes)

    # 周线
    wma5, wma10 = weekly_averages(kline)
    
    # 布林
    bm = bt = bb = None
    if len(closes)>=20:
        bm = round(sum(closes[-20:])/20, 3)
        std = (sum((x-bm)**2 for x in closes[-20:])/20)**0.5
        bt = round(bm+2*std, 3); bb = round(bm-2*std, 3)
    
    # Today's cumulative volume and historical full-day volume need the same clock basis.
    hm = datetime.now().hour * 60 + datetime.now().minute
    elapsed = min(max(hm - 570, 0), 120) + min(max(hm - 780, 0), 120)
    progress = min(1.0, max(elapsed / 240, .05))
    avgv = sum(vols[-6:-1])/5
    vr = round(vols[-1]/progress/avgv, 2) if avgv>0 else 1
    
    high20 = round(max(closes[-20:]), 3) if len(closes)>=20 else None
    low20 = round(min(closes[-20:]), 3) if len(closes)>=20 else None
    
    # ===== 五因子评分模型（0~100）：趋势30 + 动量20 + 资金20 + 相对强度20 + 风险10 =====
    # 周线信号（大方向，供 can_buy 与多空计数使用）
    weekly_bull = 0
    if wma5 and wma10:
        if cur > wma5 > wma10: weekly_bull = 1
        elif cur < wma5 < wma10: weekly_bull = -1
    # 20日最大回撤（风险因子）
    max_dd20 = None
    if len(closes) >= 20:
        _peak, _dd = closes[-20], 0.0
        for _c in closes[-20:]:
            _peak = max(_peak, _c)
            _dd = min(_dd, (_c/_peak - 1)*100)
        max_dd20 = round(_dd, 2)
    # RS vs 沪深300（相对强度第二基准，跑赢宽基）
    rs20_300 = None
    if chg20 is not None and bench300_chg20 is not None:
        rs20_300 = round(chg20 - bench300_chg20, 2)

    f_trend, t_d = _f_trend(cur, ma10, ma20, ma60, ma60_slope, bm, wma5, wma10)
    f_mom,   m_d = _f_momentum(rsi14, dif, dea, chg20)
    f_fund,  u_d = _f_fund(vr, chg, EM_EXTRA.get(code, {}), is_etf)
    f_rs,    r_d = _f_rs(rs20, rs20_300, chg20)
    f_risk,  k_d = _f_risk(atr_pct, max_dd20)
    score = min(100, f_trend + f_mom + f_fund + f_rs + f_risk)
    quality, quality_desc = score_grade(score)

    # 多空计数（8项偏多信号，替代旧共振计数）
    bull_n = sum([
        ma20 is not None and cur > ma20,
        ma60 is not None and ma20 is not None and ma20 > ma60,
        ma60_slope is not None and ma60_slope > 0,
        wma5 is not None and wma10 is not None and cur > wma5 > wma10,
        dif is not None and dea is not None and dif > dea,
        rsi14 is not None and rsi14 > 50,
        vr is not None and vr > 1.0 and chg > 0,
        rs20 is not None and rs20 > 0,
    ])
    
    lines = [f"\n{ce} 【{name}({code})】{label} 评分:{score}/100 | 等级:{quality}"]
    lines.append(f"  🧮 五因子: 趋势{f_trend}/30 动量{f_mom}/20 资金{f_fund}/20 强度{f_rs}/20 风险{f_risk}/10")
    # 集合竞价信息（早盘时段：开盘价=竞价撮合结果，竞价量=开盘成交量）
    if CURRENT_PERIOD == "早盘":
        open_px = rt.get("open")
        open_chg = round((open_px - prev)/prev*100, 2) if open_px and prev else None
        auc_vol = rt.get("vol", 0)
        auc_icon = "🟢" if open_chg is not None and open_chg >= 0 else "🔴"
        if open_chg is not None:
            # 竞价强弱判断：高开幅度 + 竞价量 vs 5日均量
            auc_ratio = round(auc_vol/avgv*100, 1) if avgv > 0 else None
            auc_note = ""
            if open_chg >= 2: auc_note = "高开强势(防冲高回落)"
            elif open_chg >= 0.5: auc_note = "小幅高开(正常)"
            elif open_chg > -0.5: auc_note = "平开(方向未定)"
            elif open_chg > -2: auc_note = "小幅低开(观察承接)"
            else: auc_note = "低开弱势(勿抢反弹)"
            lines.append(f"  {auc_icon} 竞价: {auc_icon=='🟢' and '高开' or '低开'}{abs(open_chg):.2f}% (开{open_px} vs 昨收{prev}) | {auc_note}")
            if auc_ratio is not None:
                lines.append(f"  ⚖️ 竞价量: {auc_vol}手({auc_ratio}%×5日均量, {'放量' if auc_ratio > 30 else '正常' if auc_ratio > 10 else '缩量'})")
    lines.append(f"  价:{cur}  涨跌:{chg:+.2f}%  RSI14={rsi14}  量比={vr}")
    lines.append(f"  MA5={ma5} MA10={ma10} MA20={ma20}" + (f" MA60={ma60}" if ma60 else ""))
    # 趋势三要件（MA60向上 + 价在MA60上 + MA20在MA60上）
    trend_parts = []
    if ma60 and ma60_slope is not None:
        trend_parts.append(f"MA60{'↑' if ma60_slope > 0 else '↓'}({ma60_slope:+.2f}%)")
        trend_parts.append(f"价{'在' if cur > ma60 else '破'}MA60")
    if ma20 and ma60:
        trend_parts.append(f"MA20{'↑' if ma20 > ma60 else '↓'}MA60")
    if trend_parts:
        trend_ok = ma60 and ma60_slope and ma60_slope > 0 and cur > ma60 and ma20 and ma20 > ma60
        lines.append(f"  📐 趋势三要件: {'✅全满足' if trend_ok else '⚠️未全满足'} | {' '.join(trend_parts)}")
    # RS相对强度（跑赢大盘才算强势）
    if rs20 is not None:
        rs_icon = "🟢" if rs20 > 0 else "🔴"
        lines.append(f"  {rs_icon} RS强度: 20日{'跑赢' if rs20 > 0 else '跑输'}大盘{abs(rs20):.2f}% (标的{chg20:+.2f}% vs 大盘{bench_chg20:+.2f}%)")
    # ATR波动率
    if atr_pct is not None:
        lines.append(f"  📏 ATR波动率: {atr_pct:.2f}%/日 (止损参考≈{round(atr14*2,3) if atr14 else 0})")
    if bm: lines.append(f"  布林:上{bt} 中{bm} 下{bb}")
    if high20 and low20: lines.append(f"  🎯 支撑{low20}  压力{high20}")
    
    # 五因子拆解明细
    lines.append(f"  📈 {t_d}")
    lines.append(f"  ⚡ {m_d}")
    lines.append(f"  💰 {u_d}")
    lines.append(f"  🏆 {r_d}")
    lines.append(f"  🛡️ {k_d}")
    
    # 多空计数提示
    if bull_n >= 6:
        lines.append(f"  ✅ {bull_n}/8项偏多 → 共振看多")
    elif bull_n <= 2:
        lines.append(f"  🔴 {bull_n}/8项偏多 → 偏空承压")
    else:
        lines.append(f"  📊 {bull_n}/8项偏多")

    if not is_etf and analysis_only() and is_watch and not pos:
        # Research is independent of order sizing. Do not feed a synthetic lot
        # into execution to bypass minimum commissions or mutate signal state.
        opportunity = startup_policy.evaluate(kline, rt, MARKET.get("state", "UNKNOWN"),
                                               benchmark=STARTUP_BENCHMARK)
        if opportunity["status"] == "数据不足":
            return _analysis_fail(code, name, "启动分析数据不足：" + "；".join(opportunity["reasons"]))
        previous = decision_manager.load_states().get(code, {})
        cooldown = entry_policy.cooldown_reason(previous.get("last_stop_signal_date"),
                         [str(k['day'])[:10] for k in kline], datetime.now().strftime('%Y-%m-%d'))
        if cooldown:
            opportunity["triggered"] = False
            opportunity["status"] = "候选待确认" if opportunity["candidate"] else opportunity["status"]
            opportunity["reasons"].append(cooldown)
        # Do not bury early candidates behind the old S/A display filter.
        lines[0] = f"\n{ce} 【{name}({code})】👀 启动形态研究 | 机会评分:{opportunity['score']}/100"
        lines[1] = f"  传统强势评分:{score}/100（{quality}级，仅背景，不是入选或买入门槛）"
        lines.extend(startup_policy.render(opportunity))
        ENTRY_REVIEWS.append({"time": datetime.now().isoformat(), "version": startup_policy.VERSION,
                              "code": code, "name": name, "opportunity": opportunity,
                              "final_action": "RESEARCH_ONLY", "quantity_considered": None})
        if CURRENT_PERIOD == "尾盘":
            FINAL_LIST.append({"code": code, "name": name, "action": opportunity["status"],
                               "quantity": None, "text": "；".join(opportunity["reasons"])})
        return "\n".join(lines)
    
    # 操作建议+置信度
    action_type = None  # buy / sell / hold / watch
    buy_zone = sell_zone = stop_zone = None
    amount_advice = ""
    # V3.0：动作文本暂存，状态机（decision_manager）放行后才输出，防"信号被拦但文本已打印"
    _up_line = ""    # 买入/加仓动作文本（dm 裁决 BUY/ADD 才输出）
    _down_line = ""  # 减仓/清仓动作文本（dm 裁决 REDUCE/SELL 才输出）
    _up_stop = ""    # S级加仓的止损行（随 _up_line 输出）
    unit = "份" if is_etf else "股"  # A股规则：买卖按100股/100份(1手)整数倍
    # 买入纪律：趋势向下(现价<MA20或周线偏空)时禁止买入/加仓，只允许减仓
    can_buy = bool(ma20) and cur > ma20 and weekly_bull != -1
    # 市场总闸门（Market Score）：D级禁止交易时，一切买入/加仓建议降级为观望，只保留减仓/止损
    if MARKET.get("state") == "D":
        can_buy = False
    # 仓位缩放系数：允许仓位相对A级(80%)的比例 → A=1.0 B=0.75 C=0.375，买入/加仓金额按此缩放
    pos_factor = max(MARKET.get("position", 80) / 80.0, 0.1)
    mstate = MARKET.get("state", "UNKNOWN")  # 市场状态，用于追涨限制
    
    # 计算操作点位（动态支撑：近5日低点与MA10取较高者，防止"买入区永远够不着"）
    # 注：日线接口不含当日K线，需并入实时高低点，否则追涨/卖出位会低于现价
    rt_hi = rt.get("high") if rt else None
    rt_lo = rt.get("low") if rt else None
    sup5 = round(min(lows[-5:] + ([rt_lo] if rt_lo else [])), 3) if len(lows) >= 5 else low20
    res5 = round(max(highs[-5:] + ([rt_hi] if rt_hi else [])), 3) if len(highs) >= 5 else high20
    chase_zone = round(res5 * 1.005, 3) if res5 else None  # 突破追涨位（第二个可触发买点）
    if sup5 and res5:
        # 动态支撑 = 近5日低点 与 MA10 的较高者（趋势支撑，贴近现价）
        dyn_sup = sup5
        if ma10 and ma10 < cur:
            dyn_sup = max(sup5, round(ma10, 3))
        buy_zone = (round(dyn_sup, 3), round(min(cur, dyn_sup * 1.03), 3))
        sell_zone = (round(res5 * 0.98, 3), round(res5, 3))
        stop_zone = round(dyn_sup * 0.97, 3)

    entry_plan = entry_policy.make_plan(cur, ma10, kline)
    if entry_plan:
        buy_zone = (entry_plan['entry_low'], entry_plan['entry_high'])
        stop_zone = entry_plan['stop']
        # A resistance below entry is not advertised as a profitable exit.
        sell_zone = (entry_plan['target'], entry_plan['target']) if entry_plan['target'] > cur else None
    else:
        buy_zone = sell_zone = stop_zone = None
    # Breakouts require a newly validated setup; no unconditional chase-price order.
    chase_zone = None

    # ===== 买点形态闸门（2026-08-14 昆药复盘新增）：评分高≠买点好，情绪高位禁止现价追 =====
    # 触发任一条：S/A级买入/加仓降级为条件单（回踩企稳买/放量站稳再追），不追现价。
    # 背景：昆药集团08-13在"前日放量大涨+4%→当日冲高回落收长上影"时仍被全天喊买入，
    # 次日止损-3.5%。评分度量"票强不强"，闸门度量"现在是不是上车时机"。
    # 关键区分：拦截"追高位"，放行"回踩低吸位"（强势股回踩企稳是主用买点，不能误杀，
    # 如长江证券08-14：昨日+3.2%今日微跌-0.5%回踩到日内低位=低吸，放行）。
    _gate = []
    # 日内位置（0=最低 100=最高）：现价在日内低位=回踩低吸，高位=追涨
    _pos_pct = None
    _rt_lo = rt.get("low") if rt else None
    if rt_hi and _rt_lo and rt_hi > _rt_lo:
        _pos_pct = (cur - _rt_lo) / (rt_hi - _rt_lo) * 100
    _chasing = _pos_pct is None or _pos_pct >= 40  # 数据缺失时保守按追高处理
    if len(closes) >= 2:
        _prev_chg = (closes[-1] - closes[-2]) / closes[-2] * 100
        if vr and vr >= 1.5 and _prev_chg >= 3 and _chasing:
            _gate.append(f"昨日放量大涨{_prev_chg:.1f}%(量比{vr})现价未回踩到位")
        if vr and vr >= 1.5 and chg is not None and chg <= -1.5:
            _gate.append(f"昨日放量今日大跌({chg:+.1f}%)动能衰竭")
    if _chasing and rt_hi and cur and rt_hi > cur:
        _pull = (rt_hi - cur) / rt_hi * 100
        if _pull >= 3:
            _gate.append(f"当日自高点回落{_pull:.1f}%")
    if len(closes) >= 3:
        _c3 = (cur / closes[-3] - 1) * 100
        # 阈值12%（≈2个涨停）：低于此的启动期强势股属于正常范畴，交给①②③按位置判断；
        # 昆药案例3日最高仅+6.7%，靠①②③拦截，不依赖本条
        if _c3 >= 12:
            _gate.append(f"近3日累计+{_c3:.1f}%过热")


    
    if is_watch:
        is_final = CURRENT_PERIOD == "尾盘"  # 尾盘=主操作窗口，直接可操作，不挂单
        if quality in ("S", "A") and can_buy:
            amt_min, amt_max = int(total_amount*0.02*pos_factor), int(total_amount*0.05*pos_factor)
            if _gate:
                # 形态闸门（2026-08-14 昆药复盘）：评分高但买点差 → 不追现价，改挂条件单
                _gate_txt = "；".join(_gate)
                if is_final:
                    _up_line = f"  ▶ ⚠️【{quality}级】{quality_desc}但买点形态不佳({_gate_txt})→ 尾盘不买，明日回踩{buy_zone[0] if buy_zone else '支撑'}企稳再考虑"
                else:
                    _up_line = f"  ▶ 🟡【{quality}级】{quality_desc}但买点形态不佳({_gate_txt})→ 不追现价，挂条件单：回踩{buy_zone[0] if buy_zone else '支撑'}企稳买" + (f" / 放量站稳{chase_zone}再追" if chase_zone else "")
                action_type = "watch"
                amount_advice = ""
            elif is_final:
                _up_line = f"  ▶ 【{quality}级】进入入场资格检查；尾盘不改变结构买入区"
            else:
                _up_line = f"  ▶ 🟢【{quality}级】{quality_desc}！建议买入{buy_range_text(amt_min, amt_max, cur, unit)}建仓"
            if not _gate:
                action_type = "buy"
                amount_advice = buy_range_text(amt_min, amt_max, cur, unit)
        elif quality in ("S", "A"):
            if mstate in ("C", "D"):
                lines.append(f"  ▶ ⚠️ 指标偏多但市场{mstate}级(防守)：观察，站稳MA20({ma20})且市场转好再考虑")
            else:
                lines.append(f"  ▶ ⚠️ 指标偏多但趋势未确认(未站稳MA20/周线偏空)：观察，站稳MA20({ma20})或放量突破{chase_zone}再买")
            action_type = "watch"
        elif quality == "B" and can_buy:
            # V1.4（2026-08-12 体检）：B级5日胜率仅32-44%≈抛硬币，取消轻仓试探，改观察
            _obs = f"继续观察：回踩{buy_zone[0]:.3f}企稳买" if buy_zone else "继续观察"
            if chase_zone:
                _obs += f" / 放量突破{chase_zone}再考虑"
            lines.append(f"  ▶ ⚪【B级】未达到当前建仓资格（{quality_desc}），继续观察：{_obs}")
            action_type = "watch"
        elif quality == "D":
            lines.append(f"  ▶ 🔴【{quality}级】{quality_desc}：观察，企稳信号=缩量止跌+站回MA5({ma5})，破前低{low20}则放弃")
            action_type = "watch"
        else:
            _obs = f"继续观察：回踩{buy_zone[0]:.3f}企稳买" if buy_zone else "继续观察"
            if chase_zone and mstate not in ("C", "D"):
                _obs += f" / 突破{chase_zone}追" + ("(市场B级仅轻仓)" if mstate == "B" else "")
            elif chase_zone:
                _obs += f" / 市场{mstate}级不追涨只低吸"
            if buy_zone:
                _obs += f" / 破{round(buy_zone[0]*0.97,3):.3f}弃"
            lines.append(f"  ▶ ⚪ {_obs}")
            action_type = "watch"
    elif no_sell:
        # 做T点位：优先当日实时高低点（动态），辅以近3日高低点做参考
        # T+1铁律：当日买入当日不可卖。做T必须"先卖后买"（卖老仓→回落接回），
        # 接回的新仓次日才能再卖；禁止先买后卖式假T。
        # 现价位置判定：接近当日高点(>70%)=高抛区，接近当日低点(<30%)=低吸区
        day_hi, day_lo = rt.get("high"), rt.get("low")
        day_range = (day_hi - day_lo) if day_hi and day_lo else 0
        pos_pct = (cur - day_lo)/day_range*100 if day_range > 0 else 50
        t_high = round(max(highs[-3:]), 3) if len(highs) >= 3 else res5
        t_low = round(min(lows[-3:]), 3) if len(lows) >= 3 else sup5
        t_amount = lot_text(int(hold*0.15), cur, unit)  # 每次做T用15%底仓
        lines.append(f"  ▶ 🔄 套牢持有，做T+加仓摊成本（不清仓）")
        if pos_pct >= 70:
            # 现价在日内高位 → 提示高抛，回落再接
            lines.append(f"  🎯 做T(T+1先卖后买)：现价{cur}已在日内高位({pos_pct:.0f}%)，冲高即可高抛{t_amount}，回落{t_low:.3f}附近接回")
        elif pos_pct <= 30:
            # 现价在日内低位 → 提示低吸，反弹再卖
            lines.append(f"  🎯 做T(T+1先卖后买)：现价{cur}在日内低位({pos_pct:.0f}%)，可先低吸{t_amount}，反弹到{t_high:.3f}附近高抛")
        else:
            lines.append(f"  🎯 做T(T+1先卖后买)：高抛{t_high:.3f}附近卖{t_amount}，回落{t_low:.3f}附近接回")
        # 套牢持仓：只做T，禁止纯加仓（V3.0纪律 2026-08-07 用户拍板；做T=先卖后买摊成本）
        if quality in ("S", "A") and can_buy:
            lines.append(f"  ▶ 🟢【{quality}级】{quality_desc}！趋势转强，可加大做T仓位（先卖后买摊成本），禁止纯加仓")
        elif quality == "B" and can_buy:
            lines.append(f"  ▶ 🟡【B级】{quality_desc}，做T为主")
        else:
            lines.append(f"  ▶ ⚪ 信号未转强，暂以做T为主")
        action_type = "hold"
        if buy_zone:
            amount_advice = lot_text(int(hold*0.05), cur, unit)
    elif quality in ("S", "A") and can_buy and _gate:
        # 形态闸门：连涨过热时加仓同样等回踩（2026-08-14 昆药复盘）
        lines.append(f"  ▶ 🟡【{quality}级】{quality_desc}但买点形态不佳({'；'.join(_gate)})→ 暂不加仓，回踩{buy_zone[0] if buy_zone else 'MA10'}企稳再加")
        action_type = "hold"
    elif quality == "S" and can_buy:
        _up_line = f"  ▶ 🟢🟢【S级】{quality_desc}！可加仓{lot_text(int(hold*0.2*pos_factor), cur, unit)}"
        _up_stop = f"  🛑 止损: 破MA20({ma20})或前低({low20})就走"
        action_type = "buy"
        amount_advice = lot_text(int(hold*0.2*pos_factor), cur, unit)
    elif quality == "A" and can_buy:
        _up_line = f"  ▶ 🟢【A级】{quality_desc}，可加仓{lot_text(int(hold*0.15*pos_factor), cur, unit)}"
        action_type = "buy"
        amount_advice = lot_text(int(hold*0.15*pos_factor), cur, unit)
    elif quality == "B" and can_buy:
        # V1.4（2026-08-12 体检）：持仓B级5日胜率不足，取消小仓位试探，只维持持有
        lines.append(f"  ▶ ⚪【B级】{quality_desc}：维持持有；转为S/A级后仍须通过独立入场检查")
        action_type = "hold"
    elif quality in ("S", "A", "B"):
        # 修复：S/A级但趋势未确认(现价<MA20/周线偏空)时不再误落 D 级减仓分支
        lines.append(f"  ▶ ⚪ 信号尚可但趋势未确认(未站稳MA20/周线偏空)：观望，站稳MA20({ma20})再考虑加仓")
        action_type = "hold"
    elif quality == "C":
        _down_line = f"  ▶ 🟠【C级】{quality_desc} → {sell_text(int(hold*0.15), cur, hold, unit)}"
        action_type = "sell"
        amount_advice = sell_text(int(hold*0.15), cur, hold, unit)
    else:
        _down_line = f"  ▶ 🔴【D级】{quality_desc} → {sell_text(int(hold*0.2), cur, hold, unit)} | 破前低{low20}必须走"
        action_type = "sell"
        amount_advice = sell_text(int(hold*0.2), cur, hold, unit)
    
    # ===== V3.0 交易状态机裁决（decision_manager：优先级P0-P5+冷却+反转门槛+T+1） =====
    # 四重退出先行计算（P0强制退出/P2盈利保护 的触发输入）
    exit_trig, exit_lines = [], []
    if pos and pos.get("buy_price"):
        pos = dict(pos)
        previous = decision_manager.load_states().get(code, {})
        if previous.get("position_key") == [list(part) for part in position_key(pos)]:
            pos["highest_price"] = max(float(pos.get("highest_price") or 0), float(previous.get("highest_price") or 0))
        exit_lines, exit_trig = build_exit_plan(code, name, cur, kline, ma10, ma20, atr14, pos, no_sell=no_sell, unit=unit)
        if no_sell:
            # 套牢票禁清仓铁律（用户定死）：P0 强制退出类触发降级为警告——
            # 保留退出系统提示文本（position_manager 已按 no_sell 生成"禁清仓→做T"文案），
            # 但不把触发传给状态机（否则 P0 会输出"清仓"指令，违反禁清仓纪律）
            exit_trig = [t for t in exit_trig if t.get("kind") not in ("止损退出", "趋势退出清仓", "时间退出")]
    buy_budget = total_amount * .05 * pos_factor if is_watch else hold * (.2 if quality == "S" else .15) * pos_factor
    buy_quantity = round_lot(buy_budget, cur)
    while buy_quantity > 0 and buy_quantity * cur * (1 + PLANNED_SLIPPAGE) + planned_fee(buy_quantity * cur * (1 + PLANNED_SLIPPAGE), code) > buy_budget:
        buy_quantity -= 100
    if action_type == "buy" and buy_quantity == 0:
        can_buy = False
        lines.append("  ⚠️ 本次预算不足一手，取消买入建议")
    entry_check = entry_policy.assess(code, rt, entry_plan, buy_quantity, quality, is_etf, ma5)
    if quality in ("S", "A"):
        econ = entry_check.get('economics', {})
        if entry_plan:
            lines.append(f"  📍 结构买入区{entry_plan['entry_low']:.3f}~{entry_plan['entry_high']:.3f}；参考压力{entry_plan['target']:.3f}；新仓止损参考{entry_plan['stop']:.3f}")
        if econ.get('net_rr') is not None:
            lines.append(f"  ⚖️ 按{buy_quantity}{unit}估算：净目标收益{econ['net_profit']:.2f}元，风险{econ['risk']:.2f}元，净盈亏比{econ['net_rr']:.2f}（要求≥{entry_policy.MIN_NET_RR:g}）")
        if not entry_check['allowed']:
            lines.append("  🚦 入场检查：" + "；".join(entry_check['reasons']))
    dm = decision_manager.finalize(
        code=code, name=name, raw_action=action_type, quality=quality, score=score,
        cur=cur, pos=pos, hold=hold, is_etf=is_etf, market_state=mstate,
        exit_triggers=exit_trig, can_buy=can_buy and not _gate, rsi=rsi14,
        persist=not analysis_only(), no_sell=no_sell,
        requested_buy_shares=buy_quantity,
        entry_check=entry_check, completed_dates=[str(k['day'])[:10] for k in kline],
    )
    final_action = dm["action"]  # BUY / ADD / HOLD / REDUCE / SELL
    ENTRY_REVIEWS.append({"time": datetime.now().isoformat(), "version": STRATEGY_VERSION,
        "code": code, "name": name, "grade": quality, "score": score, "market_state": mstate,
        "price": cur, "quote_time": rt.get('date', '') + ' ' + rt.get('time', ''),
        "quantity_considered": buy_quantity, "entry_check": entry_check,
        "final_action": final_action, "final_reasons": dm['change_reason']})
    if final_action in ("BUY", "ADD"):
        action_type = "buy"
    elif final_action in ("REDUCE", "SELL"):
        action_type = "sell"
    else:
        action_type = "hold"

    # ===== 操作点位 + 动作文本（按状态机最终动作输出，被拦的原始信号不打印） =====
    if action_type == "buy" and _up_line:
        amount_advice = f"{dm['quantity']}{unit}(约{dm['quantity'] * cur:.2f}元)"
        _up_line = f"  ▶ 最终动作：{decision_manager._ACTION_LABEL[final_action]} {amount_advice}，按预算和整手数量限制"
        lines.append(_up_line)
        if _up_stop:
            lines.append(_up_stop)
        if no_sell:
            # 套牢持仓：输出做T点位，不显示清仓/止损（用户定死不清仓）
            lines.append(f"  🎯 做T点位：高抛{res5:.3f}附近卖 / 回落{buy_zone[0]:.3f}附近接回（先卖后买）")
            ACTION_LIST.append({
                "name": name, "code": code, "action": "套牢做T", "amount": amount_advice,
                "buy": f"{buy_zone[0]:.3f}~{buy_zone[1]:.3f}",
                "sell": f"做T高抛{res5:.3f}附近/不清仓", "stop": "无(做T摊成本)",
            })
        elif buy_zone and sell_zone and stop_zone:
            lines.append(f"  🎯 买入点位：回踩{buy_zone[0]:.3f} ~ {buy_zone[1]:.3f}")
            if chase_zone:
                lines.append(f"  ⚡ 追涨点位：放量突破{chase_zone}追入(止损{buy_zone[0]:.3f}下方)")
            lines.append(f"  🎯 卖出点位：{sell_zone[0]:.3f} ~ {sell_zone[1]:.3f}")
            lines.append(f"  🛑 止损点位：{stop_zone:.3f}")
            ACTION_LIST.append({
                "name": name, "code": code, "action": "买入", "amount": amount_advice,
                "buy": f"{buy_zone[0]:.3f}~{buy_zone[1]:.3f}",
                "sell": f"{sell_zone[0]:.3f}~{sell_zone[1]:.3f}",
                "stop": f"{stop_zone:.3f}",
            })
    elif action_type == "sell":
        amount_advice = f"{dm['quantity']}{unit}"
        _down_line = f"  ▶ 最终动作：{decision_manager._ACTION_LABEL[final_action]} {amount_advice}（受可卖数量约束）"
        lines.append(_down_line)
        if sell_zone and stop_zone:
            lines.append(f"  🎯 卖出点位：{sell_zone[0]:.3f} ~ {sell_zone[1]:.3f}")
            lines.append(f"  🛑 止损点位：{stop_zone:.3f}")
        ACTION_LIST.append({
            "name": name, "code": code, "action": "减仓/卖出", "amount": amount_advice,
            "buy": "已持有", "sell": f"{sell_zone[0]:.3f}~{sell_zone[1]:.3f}" if sell_zone else "—",
            "stop": f"{stop_zone:.3f}" if stop_zone else "—",
        })

    # ===== 状态机输出（四段式：当前状态/状态变化/最终动作/下一触发） =====
    lines.extend(dm["lines"])
    if dm["can_sell_shares"] is not None and final_action in ("REDUCE", "SELL"):
        lines.append(f"  🔒 可卖份额≈{dm['can_sell_shares']}{unit}（今日买入{dm['today_bought']}{unit} T+1不可卖）")
    _trig_parts = []
    if pos and pos.get("buy_price"):
        if final_action in ("HOLD", "REDUCE") and not no_sell:
            if chase_zone and mstate not in ("C", "D"):
                _trig_parts.append(f"突破{chase_zone}再加仓")
            if ma20:
                _trig_parts.append(f"跌破MA20({ma20:.3f})减仓")
            if pos.get("stop_loss"):
                _trig_parts.append(f"破{float(pos.get('stop_loss')):.3f}清仓")
    else:
        if buy_zone:
            _trig_parts.append(f"进入{buy_zone[0]:.3f}~{buy_zone[1]:.3f}后重新核验入场资格")
        if chase_zone and mstate not in ("C", "D"):
            _trig_parts.append(f"放量突破{chase_zone}追入")
        if buy_zone:
            _trig_parts.append(f"破{round(buy_zone[0]*0.97,3):.3f}放弃")
    if _trig_parts:
        lines.append("  🎯 下一触发: " + " / ".join(_trig_parts))

    # ===== 四重退出系统（第五阶段）：仅对真实持仓输出（有成本价的持仓）=====
    if exit_lines:
        if final_action in ("REDUCE", "SELL"):
            lines.append("  📤 退出原因：" + "；".join(t["kind"] for t in exit_trig))
        else:
            lines.append("  📤 退出系统：风险预案仅供参考，本次最终动作为持有；不生成可执行退出指令")
        for _t in []:
            ACTION_LIST.append({
                "name": name, "code": code, "action": f"🚨{_t['kind']}", "amount": _t["label"],
                "buy": f"成本{pos.get('buy_price')}", "sell": "触发即走", "stop": "—",
            })

    # 记录信号用于复盘（自动写入signal_log.csv，v2.31：增加状态/策略版本字段）
    # V3.0：按状态机最终动作记录（被冷却/反转门槛拦成hold的不记，防信号噪音）；
    #       附加 old_action/new_action/change_reason（V3.0 第7节 决策变化原因）
    # V1.4（2026-08-12 体检修复）：四重退出触发（exit_trig）此前只进 ACTION_LIST 不进
    # SIGNAL_LOG → 08-07 起卖出信号 0 条（v2.31 卖出14条全在 08-05/06）。现退出触发
    # 也记"卖出/减仓"（套牢票 no_sell 的退出提示已在 1102-1106 过滤为做T类，仍记减仓
    # 信号供虚拟账户跟踪；P0 类清仓触发不会出现在套牢票上）。
    # V1.4（2026-08-12 体检）：历史脏数据防御——old/new_action 必须是标准动作标签，
    # 否则置空（08-05/06/07 曾把 code/name 写进动作字段污染3行，见 rule_audit7）
    _VALID_ACTIONS = ("买入", "加仓", "持有", "减仓", "清仓")
    _oa = decision_manager._ACTION_LABEL.get(dm["prev_action"], dm["prev_action"])
    _na = decision_manager._ACTION_LABEL.get(dm["action"], dm["action"])
    if _oa not in _VALID_ACTIONS:
        _oa = ""
    if _na not in _VALID_ACTIONS:
        _na = ""
    if action_type in ("buy", "sell") and not analysis_only():
        SIGNAL_LOG.append({
            "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "code": code, "name": name,
            "action": "买入" if action_type == "buy" else "卖出/减仓",
            "price": cur, "grade": quality, "score": score,
            "quantity": dm["quantity"], "reduce_ratio": dm["reduce_ratio"],
            "quote_time": rt.get("date", "") + " " + rt.get("time", ""),
            "industry": _industry_of(name, code),
            "mkt_score": MARKET.get("score"),
            "mkt_state": MARKET.get("state"),
            "status": "待执行",  # 虚拟交易跟踪状态：待执行/虚拟买入/虚拟卖出/已忽略
            "version": STRATEGY_VERSION,
            "old_action": _oa,
            "new_action": _na,
            "change_reason": "；".join(dm["change_reason"][:3]) or "",
            "entry_stop": entry_plan['stop'] if action_type == 'buy' and entry_plan else '',
            "entry_target": entry_plan['target'] if action_type == 'buy' and entry_plan else '',
            "net_rr": entry_check.get('economics', {}).get('net_rr') if action_type == 'buy' else '',
        })

    # V1.5 输出过滤（2026-08-21 用户要求：4次定时分析输出太多）：
    # FILTER_MIN_GRADE=A 时，非持仓且等级≤B（B/C/D）的标的整块不输出
    # （不送AI分析、不推送QQ），日志照记。持仓/ETF核心池A/S级保留。
    # V1.6（2026-08-26）：股票池来源的票（from_pool=True）豁免过滤——
    # 用户要求股票池所有票定时/手动分析都逐只包含，不受等级过滤。
    if FILTER_MIN_GRADE == "A" and not pos and quality in ("B", "C", "D") and not from_pool:
        return ""

    if CURRENT_PERIOD == "尾盘":
        label = {"BUY": "建仓", "ADD": "加仓", "REDUCE": "减仓", "SELL": "清仓"}.get(final_action, "持有" if pos else "不买")
        FINAL_LIST.append({"code": code, "name": name, "action": label,
                           "quantity": dm["quantity"], "text": "；".join(dm["change_reason"])})

    return "\n".join(lines)


@exclusive(lambda: data_path("short_term.run"))
@restore_analysis_mode
def main():
    global ACTION_LIST, CURRENT_PERIOD, FILTER_MIN_GRADE, FINAL_LIST, SIGNAL_LOG, ENTRY_REVIEWS, STARTUP_BENCHMARK
    ACTION_LIST = []
    SIGNAL_LOG = []
    ENTRY_REVIEWS = []
    FINAL_LIST = []  # V1.6 尾盘确定性结论（每标的六动作之一）
    STARTUP_BENCHMARK = {}
    ANALYSIS_STATS.update({"targets": 0, "failed": []})  # 分析完整性统计（本轮重算）
    # V1.5（2026-08-21 用户要求）：FILTER_MIN_GRADE=A 时非持仓B级及以下不输出
    # （short_term_ai.py 4次定时任务开启；手动分析/晚间持仓任务不设置=全量）
    FILTER_MIN_GRADE = os.environ.get("FILTER_MIN_GRADE", "")
    # HOLD_ONLY=1：只分析现有持仓（positions.json 权威），跳过观察清单/股票池/监测名单等非持仓标的
    HOLD_ONLY = os.environ.get("HOLD_ONLY") == "1"
    load_positions_map()  # 加载权威持仓（成本价/买入日期/固定止损）
    load_stock_pool()  # 股票池三路合并第1路（17:30五因子选股，date校验）
    load_watch_stocks()  # 次日监测名单（三路合并第3路，供股票池区块去重）
    
    period_map = {9: "早盘", 11: "收割后", 13: "午后", 14: "尾盘"}
    hour = datetime.now().hour
    period = "尾盘"
    for h, p in sorted(period_map.items(), reverse=True):
        if hour >= h: period = p; break
    if hour < 9 or hour >= 15 or datetime.now().weekday() >= 5:
        period = "盘后预案"
        os.environ["ANALYSIS_ONLY"] = "1"
    CURRENT_PERIOD = period
    
    today = datetime.now().strftime("%Y-%m-%d")
    
    print(f"╔═══════════════════════════════╗")
    print(f"║  ⚡ 短线套利信号 {period}            ║")
    print(f"║  {today}                      ║")
    print(f"╚═══════════════════════════════╝")
    
    # 大盘
    print("\n📊 【大盘】")
    MARKET.clear()
    try:
        indices = get_indices()
    except Exception:
        indices = {}
    for name, d in indices.items():
        e = "🟢" if d["chg"]>=0 else "🔴"
        print(f"  {e} {name}: {d['chg']:+.2f}%")
    
    # 市场环境评分（总闸门：决定当日允许仓位）
    try:
        for _l in market_score(indices):
            print(_l)
    except Exception as _e:
        MARKET.update({"state": "UNKNOWN", "score": None, "position": 0,
                       "data_ok": False, "missing": [f"市场评分异常：{type(_e).__name__}"]})
        print(f"\n⚠️ 市场评分生成异常: {_e}")
    
    # 大盘近20日涨幅基准（RS相对强度对比用，默认上证指数）
    bench_chg20 = None
    try:
        _idx_k = get_index_kline("sh000001", 30)
        STARTUP_BENCHMARK = {str(b.get("day", ""))[:10]: b.get("close") for b in (_idx_k or [])}
        if _idx_k and len(_idx_k) >= 21:
            bench_chg20 = round((float(_idx_k[-1]["close"])/float(_idx_k[-21]["close"])-1)*100, 2)
    except Exception:
        pass
    # 沪深300近20日涨幅（相对强度第二基准：跑赢宽基）
    bench300_chg20 = None
    try:
        _idx_k = get_index_kline("sh000300", 30)
        if _idx_k and len(_idx_k) >= 21:
            bench300_chg20 = round((float(_idx_k[-1]["close"])/float(_idx_k[-21]["close"])-1)*100, 2)
    except Exception:
        pass
    
    # ETF 核心池（ETFS 全部输出，含未持仓的观察；hold=0 的按观察标的出信号）
    # HOLD_ONLY 模式：只保留实际持仓的ETF，其余不输出
    all_etfs = list({e["code"]: e for e in ETFS + EXTRA_ETFS + [p for p in POS_MAP.values() if p["type"] == "etf"]}.values())
    _analyzed = {e["code"] for e in all_etfs}
    if HOLD_ONLY:
        all_etfs = [e for e in all_etfs if e["code"] in POS_MAP]
    # 批量抓取换手率+主力资金（资金因子用，单次东财请求；含股票池core标的）
    try:
        if HOLD_ONLY:
            _em_codes = list(POS_MAP.keys())
        else:
            _pool_codes = [e.get("code") for e in STOCK_POOL.get("core", [])] if STOCK_POOL.get("valid") else []
            _em_codes = [e["code"] for e in all_etfs + WATCH_ETFS] + [c for c, *_ in STOCKS] + _pool_codes
        fetch_em_extra(_em_codes)
    except Exception:
        pass
    # V1.5 过滤：先收集，剔除空块（B级及以下非持仓），标题数量=实际输出数
    _etf_blocks = []
    for etf in all_etfs:
        _pos = POS_MAP.get(etf["code"])
        # 持仓金额以权威 POS_MAP 为准（与个股一致），防止硬编码 hold 过期
        _hold = _pos.get("amount", 0) if _pos else 0
        _r = analyze_item(etf["code"], etf["name"], _hold, total_amount=TOTAL_ETF, is_etf=True, bench_chg20=bench_chg20, bench300_chg20=bench300_chg20, no_sell=position_manager.is_trapped(etf["code"]), pos=_pos)
        if _r:
            _etf_blocks.append(_r)
    if _etf_blocks:
        print(f"\n📈 【ETF核心池 ({len(_etf_blocks)}只)】")
        print("="*55)
        for _b in _etf_blocks:
            print(_b)
    
    # 观察清单（HOLD_ONLY 模式下跳过——只分析现有持仓）
    if WATCH_ETFS and not HOLD_ONLY:
        _watch_blocks = []
        for etf in WATCH_ETFS:
            if etf["code"] in _analyzed:
                continue
            _analyzed.add(etf["code"])
            _pos = POS_MAP.get(etf["code"])
            _hold = _pos.get("amount", 0) if _pos else 0
            result = analyze_item(etf["code"], etf["name"], _hold, total_amount=TOTAL_ETF, is_etf=True, bench_chg20=bench_chg20, bench300_chg20=bench300_chg20, pos=_pos)
            if result:
                _watch_blocks.append((etf, result))
        if _watch_blocks:
            print(f"\n👀 【观察清单 ({len(_watch_blocks)}只)】")
            print("="*55)
        for etf, result in _watch_blocks:
            print(result)
            # 如果评分高，额外提示买入机会
            # Buy messages are emitted only by the final decision above.

    # ⚡ ETF T策略（持仓ETF日内高抛低吸降成本；引擎输出，AI解读不得改价）
    try:
        import etf_t_engine
        _t_held = [p for p in POS_MAP.values() if p.get("type") == "etf"
                   and (p.get("t_config") or {}).get("enable", True)]
        if _t_held and not analysis_only():
            print(f"\n⚡ 【ETF T策略】日内做T降成本（高抛低吸，持仓不变）")
            print("=" * 55)
            for _p in _t_held:
                _t = etf_t_engine.analyze(_p["code"], _p.get("name", ""))
                if _t.get("error"):
                    print(f"  {_p.get('name')}({_p['code']}): ⚠️ {_t['error']}")
                    continue
                print(f"  {_t['name']}({_t['code']}) 状态:{_t['state']} 窗口:{_t.get('window','?')}({_t.get('time','')}) 今日最高:{_t['today_high_pct']:+.2f}% 当前:{_t['cur_pct']:+.2f}% 日内位置:{_t.get('day_pos','-')}% T评分:{_t['t_score']}")
                print(f"    操作: {_t['action']}")
                if _t.get('sell_zone'):
                    print(f"    卖出区: {_t['sell_zone']}（T仓{_t.get('shares', 0)}份）")
                if _t.get('buyback_zone'):
                    print(f"    回补区: {_t['buyback_zone']}")
                if _t.get('risk'):
                    print(f"    风险: {_t['risk']}")
                for _r in _t.get('reasons', []):
                    print(f"    - {_r}")
                if _t.get('pending_warn'):
                    print(f"    ⚠️ {_t['pending_warn']}")
                # V2.0 低吸T区块（引擎输出，AI 不得改价/手数）
                _d = _t.get("dip")
                if _d:
                    print(f"    ── 低吸T: {_d['state']} 评分:{_d['score']} 窗口:{_d.get('window','?')}")
                    print(f"    低吸操作: {_d['action']}")
                    if _d.get('buy_zone'):
                        print(f"    低吸买入区: {_d['buy_zone']}（{_d.get('shares', 0)}份）")
                    if _d.get('sell_zone'):
                        print(f"    低吸卖出区: {_d['sell_zone']}")
                    if _d.get('stop_zone'):
                        print(f"    低吸止损: {_d['stop_zone']}")
                    if _d.get('ref_buy_zone') and not _d.get('buy_zone'):
                        print(f"    📍 参考低吸区: {_d['ref_buy_zone']}（预案，评分未触发）")
                    for _r in _d.get('reasons', []):
                        print(f"      - {_r}")
    except Exception as _e:
        print(f"  [etf_t_engine 异常] {_e}")

    # 个股（HOLD_ONLY 模式：只输出实际持仓的股票）
    if STOCKS or POS_MAP:
        _stocks = list({x[0]: x for x in STOCKS + [(p["code"], p["name"], get_prefix(p["code"]), p["amount"]) for p in POS_MAP.values() if p["type"] == "stock"]}.values())
        if HOLD_ONLY:
            _stocks = [s for s in _stocks if s[0] in POS_MAP]
        _stock_blocks = []
        for code, name, _ex, hold in _stocks:
            _analyzed.add(code)
            _pos = POS_MAP.get(code)
            hold = _pos.get("amount", 0) if _pos else 0
            if _pos:
                hold = _pos.get("amount", hold)  # 以权威持仓金额为准
            _r = analyze_item(code, name, hold, total_amount=TOTAL_STOCK, is_etf=False, bench_chg20=bench_chg20, bench300_chg20=bench300_chg20, pos=_pos)
            if _r:
                _stock_blocks.append(_r)
        if _stock_blocks:
            print(f"\n📈 【个股观察 ({len(_stock_blocks)}只, {TOTAL_STOCK}元)】")
            print("="*55)
            for _b in _stock_blocks:
                print(_b)

    # 🧺 股票池（stock_pool.py 五因子选股；V1.7 2026-08-26 筛选方案A：core 全部逐只 +
    # watch 综合分 top5 逐只，其余 watch 一行简略——用户嫌 V1.6 全量24只太臃肿；date 过期回退）
    # HOLD_ONLY 模式：跳过整个区块（只分析现有持仓）
    if STOCK_POOL.get("valid") and not HOLD_ONLY:
        _sp_core = STOCK_POOL.get("core", [])
        _sp_watch = STOCK_POOL.get("watch", [])
        # V1.7 筛选：watch 按综合分降序，前 WATCH_DETAIL_TOP 只逐只，其余一行简略
        _sp_watch_sorted = sorted(_sp_watch, key=lambda x: -(x.get("total_score") or 0))
        # Research must inspect every bounded watch candidate, not hide the
        # early/low-strength names below the former top-five display cutoff.
        _detail_count = len(_sp_watch_sorted) if analysis_only() else WATCH_DETAIL_TOP
        _sp_watch_detail = _sp_watch_sorted[:_detail_count]
        _sp_watch_brief = _sp_watch_sorted[_detail_count:]
        _sp_covered = {c for c, *_ in STOCKS} | {w.get("code", "") for w in WATCH_STOCKS}
        _pool_blocks, _pool_tags = [], []
        _brief_lines = []
        for _lvl, _lst in (("core", _sp_core), ("watch", _sp_watch_detail)):
            for _it in _lst:
                _code = _it.get("code", "")
                if not _code or _code in _sp_covered or _code in _analyzed:
                    continue
                _sp_covered.add(_code)
                _analyzed.add(_code)
                _name = _it.get("name", "")
                _pos = POS_MAP.get(_code)
                _r = analyze_item(_code, _name, _pos.get("amount", 0) if _pos else 0, total_amount=TOTAL_STOCK, is_etf=False,
                                  bench_chg20=bench_chg20, bench300_chg20=bench300_chg20,
                                  pos=_pos, from_pool=True)
                if _r:
                    _pool_blocks.append(_r)
                    _pool_tags.append((_lvl, _it))
        # 其余 watch：一行简略（不逐只展开）
        for _it in _sp_watch_brief:
            _code = _it.get("code", "")
            if not _code or _code in _sp_covered or _code in _analyzed:
                continue
            _sp_covered.add(_code)
            _brief_lines.append(
                f"  {_code} {_it.get('name','')} total={_it.get('total_score','-')} "
                f"{_it.get('industry','')}({_it.get('industry_score','-')}) 入池{_it.get('days_in_pool','-')}日")
        if _pool_blocks or _brief_lines:
            if STOCK_POOL.get("degraded"):
                print(f"\n⚠️ 【降级研究候选 ({len(_pool_blocks)}只逐只+{len(_brief_lines)}只简略, "
                      f"生成{STOCK_POOL.get('date','')}｜市场UNKNOWN)】")
                print(f"   原因: {'；'.join(STOCK_POOL.get('degraded_reasons') or [])}")
                print("   限制: 未更新正式池 / 未生成裁决包 / 未更新监测名单｜禁止买入｜"
                      "仅研究区间·失效位·压力位；升级须下一次数据完整复核")
            else:
                print(f"\n🧺 【股票池 ({len(_pool_blocks)}只逐只+{len(_brief_lines)}只简略, "
                      f"生成{STOCK_POOL.get('date','')} 市场{STOCK_POOL.get('market_status','')}级"
                      f"{STOCK_POOL.get('market_score','')}分)】")
            print("=" * 55)
            for _b, (_lvl, _it) in zip(_pool_blocks, _pool_tags):
                if STOCK_POOL.get("degraded"):
                    _tag = (f"  📌 降级研究候选: 机会分{_it.get('stock_score','-')} "
                            f"grade={_it.get('grade', _it.get('level','-'))} "
                            f"买点={((_it.get('buy_state') or {}).get('state'))} "
                            f"行业{_it.get('industry','')}({_it.get('industry_score','-')}分) "
                            f"| 禁止买入，待数据完整后复核升级")
                else:
                    _up = ("启动候选，等待价格条件" if _it.get("opportunity") else "升core需≥85分") if _lvl == "watch" else "core"
                    _tag = (f"  📌 股票池{_up}: 总分{_it.get('total_score','-')} 行业{_it.get('industry','')}"
                            f"({_it.get('industry_score','-')}分) 入池{_it.get('days_in_pool','-')}日 20日{_it.get('chg20','-')}%"
                            f" | 当日五因子选出，待外部AI裁决")
                print(_b + "\n" + _tag)
            if _brief_lines:
                print("  ── 其余 watch 简略（未逐只展开，可关注明日升core）──")
                for _l in _brief_lines:
                    print(_l)
    elif STOCK_POOL.get("date") and not HOLD_ONLY:
        print(f"\n⚠️ 股票池数据过期（生成于{STOCK_POOL.get('date','')}，间隔{STOCK_POOL.get('stale_days','-')}天，非最近交易日）→ 今日个股覆盖回退为固定自选+监测名单；下次定时将重新生成")
    elif not HOLD_ONLY:
        print("\n⚠️ 股票池文件缺失/不可读 → 今日个股覆盖回退为固定自选+监测名单；下次定时将重新生成")

    # 🎯 次日监测名单（18:00选股允许交易YES的标的，盘中重点跟踪；已由 main() 开头 load_watch_stocks 加载）
    # HOLD_ONLY 模式：跳过（只分析现有持仓）
    if WATCH_STOCKS and not HOLD_ONLY:
        _mon_blocks = []
        for w in WATCH_STOCKS:
            _code = w.get("code", "")
            _name = w.get("name", "")
            if not _code or _code in _analyzed:
                continue
            _analyzed.add(_code)
            _pos = POS_MAP.get(_code)
            _hold = _pos.get("amount", 0) if _pos else 0  # 已买入则按持仓显示
            _r = analyze_item(_code, _name, _hold, total_amount=TOTAL_STOCK, is_etf=False, bench_chg20=bench_chg20, bench300_chg20=bench300_chg20, pos=_pos)
            if _r:
                _mon_blocks.append(_r + f"\n  📌 监测来源：{w.get('reason','18:00选股')}（加入{w.get('added','')}；未买入则次日自动移出）")
        if _mon_blocks:
            print(f"\n🎯 【次日监测名单 ({len(_mon_blocks)}只)】")
            print("="*55)
            for _b in _mon_blocks:
                print(_b)
    elif STOCKS and not HOLD_ONLY:
        print("\n（今日无监测名单标的，18:00选股报告会生成）")
    
    # ⛔ 持仓退出检查（权威数据源 POS_MAP，含固定止损/四重退出，不允许止损下移）
    try:
        for _it in POS_MAP.values():
            _code, _stop = _it.get("code"), _it.get("stop_loss")
            if not _code or not _stop:
                continue
            _rt = get_rt(_code)
            if not _rt:
                continue
            if _rt["cur"] <= float(_stop):
                print(f"\n⛔ 【止损警报】{_it['name']}({_code}) 现价{_rt['cur']} 已跌破固定止损{_stop}！风险已触发；执行动作与数量以状态机最终裁决为准")
    except Exception:
        pass
    
    # 尾盘总结
    print(f"\n{'='*55}")
    print(f"💡 {period}总结")
    if period == "尾盘":
        print("  尾盘不强制买入；启动研究检查位置与价格盈亏比，实际订单另核验费用与数量")
        print("  市场禁买和止损观察期仍有效；没有合格买点可保留提前候选")
    elif period == "盘后预案":
        print("  收盘后复盘已完成的技术分析，记录市场与标的变化")
        print("  条件区间仅作下一交易时段预案；重新核验行情、市场闸门及有效日后再判断")
    elif period == "收割后":
        print(f"  量化收割结束，可观察捡漏")
        print(f"  但建议尾盘14:45再最终确认")
    elif period == "午后":
        print(f"  午后行情延续，观察方向确认")
        print(f"  尾盘14:45再做最终决策")
    else:
        print(f"  早盘趋势初显，观望为主")
        print(f"  关注突发消息对持仓的影响")
        print(f"  集合竞价已出：高开低开已定，挂单预案见各标的，勿追高开冲高")
    
    # 🧾 手续费硬性规则（用户2026-08-06要求：所有分析计划必须体现）
    print("\n🧾 【手续费硬性规则】佣金万2.5最低5元/笔(买卖双向) + 卖出印花税0.05%(个股) + 过户费万0.1")
    print("   小额交易先核验双边费用和滑点；不为摊薄手续费扩大原定风险预算")
    print("   成本档位(买入): 1000元≈5.1元(0.51%) | 2000元≈5.2元(0.26%) | 3000元≈5.3元(0.18%) | 5000元≈5.5元(0.11%) | 10000元≈6.0元(0.06%)")
    print("   卖出个股另加0.05%印花税；做T一买一卖成本≥10元，价差必须覆盖，否则白做")

    print(f"\n⚠️ 仅供参考，投资有风险！")
    
    # ===== 尾盘风控报告 =====
    if period == "尾盘":
        try:
            # 收集所有持仓的当前价格（权威口径：POS_MAP，而非脚本内硬编码 hold——避免漏掉新买入标的）
            prices = {}
            for _code in POS_MAP:
                rt = get_rt(_code)
                if rt:
                    prices[_code] = rt["cur"]
            print(position_manager.generate_risk_report(prices))
            print(position_manager.generate_signal_stats_report())
            print(_position_health_report())  # V3.0 持仓健康评分（Phase 3）
        except Exception as e:
            print(f"\n⚠️ 风控报告生成异常: {e}")
    
    if FINAL_LIST:
        print("\n📋 研究与执行汇总（启动研究不写订单或信号日志）")
        for item in FINAL_LIST:
            print(f"  {item['name']}({item['code']})：{item['action']} {item['text']}")
    # 分析完整性（机器可读指标 + 报告尾部可读块）：打包侧据此判定 完整/部分缺失/不可用
    _metrics = analysis_metrics()
    print("\n📊 【分析完整性】" + f"目标{_metrics['targets']}只 成功{_metrics['analyzed']}只 "
          f"失败{len(_metrics['failed'])}只 覆盖率{_metrics['coverage_pct']}% "
          f"市场数据{'完整' if _metrics['market_data_ok'] else '缺失或未知'}")
    if _metrics["failed"]:
        print("  失败标的（本轮不形成买点结论）: " + "; ".join(
            f"{x['code']} {x['name']}({x['reason']})" for x in _metrics["failed"]))
    print("  说明: 单只失败不影响其余标的结论；失败标的的价格区间不得作为买点依据")
    atomic_json(data_path("analysis_metrics.json"), _metrics)
    if not analysis_only():
        from signal_store import append_signals
        atomic_json(data_path('entry_reviews/' + datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '.json'), ENTRY_REVIEWS)
        append_signals(SIGNAL_LOG)


if __name__ == "__main__":
    main()
