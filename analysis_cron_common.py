#!/usr/bin/env python3
"""定时技术分析的公共前置闸门（供 analysis_midday_cron.py / analysis_close_cron.py 复用）。

背景（2026-10-19 用户要求）：
  11:30 / 15:30 的定时任务只出池 + 裁决包（stock_pool_full.py / stock_pool_evening.py），
  11:40 / 15:40 另起定时任务跑技术分析并把数据包推 git。

  但技术分析依赖两件事同时成立：
    1) 池指针 pool_batch_latest.json 已是【当日正式批次】（池任务跑完并发布了指针）
    2) 外部 AI 裁决已回写 watchlist.json（远程 origin/main，由分析脚本自动合并）
  所以这里先做有界等待（默认 ADJ_WAIT_MIN=5 分钟，每 60s 探一次），三种结局：
    · 池当日 + 裁决到位  → 强校验跑分析（--require-adjudication）
    · 池当日 + 裁决未到位 → 放宽跑（--no-require-adjudication），但输出明确标注
                            “本次分析不含新监测名单”，不伪装成完整裁决结果
    · 池非当日（池任务没跑完/降级研究轮）→ 拒绝跑分析，返回 3（绝不用旧池出报告）

用法：由两个 cron 入口脚本 import，不直接运行。
"""
import datetime
import os
import time

from analysis_after_decision import main
from check_adjudication import probe

DEFAULT_WAIT_MIN = int(os.environ.get("ADJ_WAIT_MIN", "5"))
POLL_SECONDS = 60


def _pool_is_today(pool: dict) -> bool:
    """池批次是否为当日（batch_id 前 8 位 = 今天，或 generated_at 是今天）。"""
    today = datetime.datetime.now().strftime("%Y%m%d")
    batch_id = str(pool.get("batch_id") or "")
    if batch_id[:8] == today:
        return True
    return str(pool.get("generated_at") or "")[:10] == datetime.date.today().isoformat()


def wait_gate(minutes: int = DEFAULT_WAIT_MIN):
    """有界等待“当日的池 + 本轮裁决”，返回 (pool_today, adjudication_landed, last_probe)。"""
    deadline = time.time() + max(0, minutes) * 60
    attempt = 0
    last = {}
    while True:
        attempt += 1
        try:
            r = probe()
        except Exception as exc:  # noqa: BLE001 — 网络/ssh 抖动不该把任务直接判死
            print(f"[定时分析] 第{attempt}次探测异常: {exc}")
            r = {}
        last = r
        pool = r.get("pool") or {}
        remote = (r.get("remote") or {}).get("watchlist") or {}
        pool_today = _pool_is_today(pool)
        landed = bool((r.get("remote") or {}).get("ready")) or bool(r.get("local_ready"))
        print(f"[定时分析] 第{attempt}次探测 池当日={'✅' if pool_today else '❌'} "
              f"裁决={'✅' if landed else '⏳'} "
              f"批次={pool.get('batch_id') or '-'} 生成={pool.get('generated_at') or '-'} "
              f"裁决时间={remote.get('decided_at') or '-'} {remote.get('count', '-')}只")
        if pool_today and landed:
            return True, True, last
        if time.time() >= deadline:
            return pool_today, landed, last
        time.sleep(POLL_SECONDS)


def run_slot(slot: str, label: str, argv=()) -> int:
    """cron 入口主流程：等待闸门 → 跑分析（数据包由 tech_analysis_bundle 归档 + push git + QQ）。"""
    argv = list(argv)
    if "--check" in argv:
        return main(slot, ["--check"])

    minutes = DEFAULT_WAIT_MIN
    print(f"[定时分析] {label} · 等待闸门（池当日 + 本轮裁决），最多 {minutes} 分钟")
    pool_today, landed, _ = wait_gate(minutes)

    if not pool_today:
        print(f"[定时分析] ❌ 等待 {minutes} 分钟后池指针仍不是当日正式批次"
              "（池任务未跑完 / 本轮为降级研究轮）；拒绝用旧池出报告，本次不跑分析")
        return 3

    if landed:
        print("[定时分析] ✅ 池当日 + 本轮裁决已到位 → 强校验执行")
        return main(slot, [], require_adjudication_default=True)

    print(f"[定时分析] ⚠️ 池当日但等待 {minutes} 分钟后本轮裁决仍未回写 → 放宽执行："
          "池/市场等级为当日真实数据，但【不含新监测名单】，报告与数据包已如实标注")
    return main(slot, ["--no-require-adjudication"], require_adjudication_default=True)


if __name__ == "__main__":
    raise SystemExit("本文件是公共模块，请用 analysis_midday_cron.py / analysis_close_cron.py")
