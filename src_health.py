#!/usr/bin/env python3
"""数据源健康台账 CLI — 查看 / 手动停用 / 复活 / 真探活（2026-10-21）

配合 short_term.py 的「三跳兜底 + 换源记忆 + 自动退役」：
  连续失败 SRC_RETIRE_FAILS(默认3) 次 → 自动停用 SRC_RETIRE_SEC(默认6h)，期间完全不发请求；
  到期自动回轮转（只试1次），成功即复活。

用法：
  python3 src_health.py show                 # 看所有源状态
  python3 src_health.py reset [名字...]       # 清除失败/停用（不带名字=全清）
  python3 src_health.py retire 东财-涨跌家数 [小时]   # 手动停用（默认6h）
  python3 src_health.py revive 东财-涨跌家数  # 立即复活
  python3 src_health.py probe [--full]       # 真跑一遍各通道，打印可用性并写入台账
                                             # --full 含新浪全市场扫描+AK全市场(各约20s)

停用/复活会立刻生效到下一次分析（同一份 source_health.json，跨 cron 进程）。
"""
import sys
import time

import short_term as st


def _fmt_ts(ts):
    if not ts:
        return "-"
    return time.strftime("%m-%d %H:%M:%S", time.localtime(float(ts)))


def _state(name):
    if st.src_retired(name):
        until = float((st._SRC_HEALTH.get(name) or {}).get("retired_until") or 0)
        return f"已停用(至{_fmt_ts(until)})"
    if st.src_cooldown(name):
        return "冷却中"
    return "可用"


def cmd_show(_args):
    st._load_src_health()
    print(f"台账: {st.data_path(st.SRC_HEALTH_FILE)}")
    print(f"规则: 连续失败≥{st.SRC_RETIRE_FAILS}次 → 停用 {st.SRC_RETIRE_SEC//3600}h；"
          f"失败后冷却 {st.SRC_COOLDOWN}s 内排后\n")
    print(f"{'数据源':<16}{'状态':<24}{'连续失败':<8}{'累计':<6}{'最后错误'}")
    print("-" * 100)
    for name, rec in sorted(st._SRC_HEALTH.items()):
        print(f"{name:<16}{_state(name):<24}{int(rec.get('fails_consec') or 0):<8}"
              f"{int(rec.get('fails') or 0):<6}{str(rec.get('last_error') or '-')[:44]}")
    if not st._SRC_HEALTH:
        print("(空：还没有任何失败记录)")


def cmd_reset(args):
    st._load_src_health()
    if args:
        for name in args:
            st._SRC_HEALTH.pop(name, None)
            print(f"已清除 {name}")
    else:
        st._SRC_HEALTH.clear()
        print("已清除全部数据源失败记录")
    st._save_src_health()


def cmd_retire(args):
    if not args:
        print("用法: retire <数据源名> [小时]")
        return 2
    name = args[0]
    hours = float(args[1]) if len(args) > 1 else st.SRC_RETIRE_SEC / 3600
    st._load_src_health()
    rec = st._SRC_HEALTH.setdefault(name, {})
    rec["retired_until"] = time.time() + hours * 3600
    rec["fails_consec"] = max(int(rec.get("fails_consec") or 0), st.SRC_RETIRE_FAILS)
    rec["last_error"] = f"手动停用 {hours:g}h"
    st._save_src_health()
    print(f"已停用 {name} 至 {_fmt_ts(rec['retired_until'])}（期间该源不发起任何请求）")
    return 0


def cmd_revive(args):
    if not args:
        print("用法: revive <数据源名>")
        return 2
    st.mark_src_ok(args[0])
    print(f"{args[0]} 已复活（连续失败清零、解除停用）")
    return 0


def _probe(label, name, fn):
    t0 = time.time()
    try:
        detail = fn()
        st.mark_src_ok(name)
        print(f"  ✅ {label:<22} {time.time()-t0:5.1f}s  {detail}")
        return True
    except Exception as exc:
        st.mark_src_fail(name, exc)
        print(f"  ❌ {label:<22} {time.time()-t0:5.1f}s  {type(exc).__name__}: {str(exc)[:70]}")
        return False


def cmd_probe(args):
    full = "--full" in args
    print("探活（真实网络，会写台账；连续失败会把该源停用）\n[指数日K]")
    _probe("新浪-日K", st.SRC_SINA_KLINE,
           lambda: f"{len(st._sina_index_kline('sh000001', 90))}根 末根{st._sina_index_kline('sh000001', 90)[-1]['day']}")
    _probe("东财-日K", st.SRC_EM_KLINE,
           lambda: f"{len(st._em_index_kline('sh000001', 90))}根 末根{st._em_index_kline('sh000001', 90)[-1]['day']}")
    _probe("AKShare日K", st.SRC_AK,
           lambda: st.ak_call("index_kline", "sh000001", 120)["src"])
    print("[指数实时]")
    _probe("新浪-实时", st.SRC_SINA_HQ,
           lambda: f"{len(st._parse_sina_index_raw(st.sina_get('https://hq.sinajs.cn/list=sh000001,sz399006,sh000688').decode('gbk','ignore')))}只")
    _probe("AKShare实时", st.SRC_AK, lambda: st.ak_call("index_spot")["src"])
    print("[涨跌家数 / 涨跌停]")
    _probe("东财-涨跌家数", st.SRC_EM_ULIST,
           lambda: "涨%d/跌%d/平%d" % st._em_breadth_counts()[:3])
    if full:
        _probe("新浪-全市场", st.SRC_SINA_SCAN,
               lambda: "涨%d/跌%d/平%d" % st._sina_breadth_counts(force=True)[:3])
        _probe("AKShare全市场", st.SRC_AK,
               lambda: "涨%d/跌%d/平%d" % st._ak_breadth_counts()[:3])
    _probe("东财-涨跌停", st.SRC_EM_ZTPOOL,
           lambda: "涨停%d 跌停%d" % (st._limit_counts_via_em() or (None, None)))
    print("[隔夜外盘]")
    _probe("东财-美股", st.SRC_EM_US,
           lambda: "纳指%+.2f%%" % (float(__import__("json").loads(
               st.em_get("https://push2delay.eastmoney.com/api/qt/stock/get?secid=100.NDX&fields=f170")
               .decode("utf-8", "ignore"))["data"]["f170"]) / 100))
    _probe("新浪-美股", st.SRC_SINA_US, lambda: "纳指%+.2f%%" % st._sina_us_change("ixic"))
    _probe("AKShare美股", st.SRC_AK, lambda: str(st.ak_call("us_overnight")["src"]))
    print("\n下一步：python3 src_health.py show")
    return 0


def cmd_limit(args):
    """内部用：返回 (zt, dt)，供 probe 复用"""
    return st._limit_counts_via_em()


COMMANDS = {"show": cmd_show, "reset": cmd_reset, "retire": cmd_retire,
            "revive": cmd_revive, "probe": cmd_probe, "unretire": cmd_revive}


def main(argv):
    if len(argv) < 2 or argv[1] not in COMMANDS:
        print(__doc__)
        return 0 if len(argv) < 2 else 2
    return COMMANDS[argv[1]](argv[2:]) or 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
