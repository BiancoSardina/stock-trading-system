#!/usr/bin/env python3
"""定时·盘后技术分析（cron 15:40，池任务 15:30 之后）。

流程见 analysis_cron_common.py：等“当日池 + 本轮裁决”→ 跑 tech_analysis_bundle（盘后技术分析）
→ 归档 data_packages/ + git push + QQ 提醒。

手动放宽调试：python3 analysis_close_cron.py --check（只做前置检查，不跑分析）
"""
import sys

from analysis_cron_common import run_slot

if __name__ == "__main__":
    sys.exit(run_slot("close", "盘后技术分析", sys.argv[1:]))
