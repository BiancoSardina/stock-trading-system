"""Hermes daily entry point. Keep the two-hour session independent of cron script timeouts."""
import os
from pathlib import Path
import subprocess
import sys

from opening_monitor import now
from runtime import DATA_DIR


def main():
    start = now()
    if start.weekday() >= 5 or not "09:25" <= start.strftime("%H:%M") <= "11:30":
        return
    preview = "--dry-run" in sys.argv[1:] or bool(os.getenv("QQ_SEND_DISABLE"))
    root = DATA_DIR / ("opening_monitor_preview" if preview else "opening_monitor_data")
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"monitor-{start:%Y-%m-%d}.log"
    options = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
               if os.name == "nt" else {"start_new_session": True})
    with path.open("ab") as log:
        worker = subprocess.Popen([sys.executable, "-u", str(Path(__file__).with_name("opening_monitor.py")),
                                   *sys.argv[1:]], stdin=subprocess.DEVNULL, stdout=log, stderr=log, **options)
    try:
        status = worker.wait(timeout=1.5)
    except subprocess.TimeoutExpired:
        print(f"开盘监控已启动，PID {worker.pid}，运行记录 {path}")
        return
    if status:
        raise SystemExit(f"开盘监控启动失败，详见 {path}")


if __name__ == "__main__":
    main()
