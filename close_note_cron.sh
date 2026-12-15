#!/bin/bash
# close_note_cron.sh — 每日收盘笔记 cron 入口（16:30 周一至周五）
# 用装了 openpyxl 的 venv 解释器；脚本自身负责 git 推送 + QQ 通知。
set -uo pipefail
PY=/home/ubuntu/.hermes/venvs/notes/bin/python
cd /home/ubuntu/.hermes/scripts || exit 1
if [ ! -x "$PY" ]; then
  echo "❌ venv 解释器缺失: $PY（需 uv venv + openpyxl）" >&2
  exit 1
fi
exec "$PY" close_note.py "$@"
