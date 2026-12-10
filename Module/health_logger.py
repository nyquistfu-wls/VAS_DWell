#!/usr/bin/env python3
# 系統健康度定時記錄——每隔固定秒數記一筆 CPU/RAM/GPU/VRAM/網路流量/攝影機連線數/frame_queue 深度，
# 寫進 CSV，供事後評估系統長時間運行的穩定性（抓資源洩漏、網路異常、攝影機斷線規律等）。
#
# log 存放位置: {log_dir}/Health_log_{YYYY-MM-DD}.csv，依記錄當下日期自動每天換檔，跟 alarm.py
# 的 Alarm_log 同慣例（同一個 --log-dir）；log_dir 不存在時自動建立。用逗號分隔格式，方便直接用
# Excel 開，不用另外轉檔。
#
# CPU 用 psutil.cpu_percent(interval=None)：每次呼叫回報的是「跟上次呼叫之間」這段時間的平均值，
# 不是瞬時值；跟本模組每 interval 秒才取樣一次剛好搭配，不需要額外阻塞 interval 秒做量測。
# 網路流量同理，用 psutil.net_io_counters() 兩次取樣的差值除以經過時間換算成 KB/s——這是
# 全機 NIC 總流量（不是單純 RTSP 串流的流量），當作系統整體網路負載的參考指標，不是每支攝影機
# 各自的頻寬。

from __future__ import annotations

import csv
import datetime
import threading
import time
from pathlib import Path

import psutil

from camera_reader import CameraReaderPool

try:
    import pynvml

    pynvml.nvmlInit()
    _GPU_HANDLE = pynvml.nvmlDeviceGetHandleByIndex(0)
except Exception:
    pynvml = None
    _GPU_HANDLE = None

LOG_DIR = "log"
DEFAULT_INTERVAL = 60.0
_CSV_HEADER = [
    "timestamp",
    "cpu_percent",
    "ram_percent",
    "gpu_percent",
    "vram_used_mb",
    "vram_total_mb",
    "net_sent_kbps",
    "net_recv_kbps",
    "cameras_connected",
    "cameras_total",
    "frame_queue_size",
]


def _gpu_stats() -> dict | None:
    if _GPU_HANDLE is None:
        return None
    try:
        util = pynvml.nvmlDeviceGetUtilizationRates(_GPU_HANDLE)
        mem = pynvml.nvmlDeviceGetMemoryInfo(_GPU_HANDLE)
        return {
            "util": util.gpu,
            "mem_used_mb": mem.used // (1024 * 1024),
            "mem_total_mb": mem.total // (1024 * 1024),
        }
    except Exception:
        return None


class HealthLogger:
    """背景執行緒：每隔 interval 秒取樣一次系統資源+攝影機連線狀態，寫進每日 CSV。"""

    def __init__(
        self,
        pool: CameraReaderPool,
        log_dir: str = LOG_DIR,
        interval: float = DEFAULT_INTERVAL,
    ):
        self.pool = pool
        self.log_dir = log_dir
        self.interval = interval
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="health_logger")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._thread.join(timeout=2.0)

    def _run(self) -> None:
        psutil.cpu_percent(interval=None)  # 第一次呼叫只是建立基準點，數值本身沒意義，丟掉
        last_net = psutil.net_io_counters()
        last_time = time.monotonic()

        # wait() 逾時回傳 False 才繼續取樣，stop() 被呼叫時立刻回傳 True 結束迴圈，
        # 不會像 time.sleep() 一樣要等到下一整個 interval 才能停下來。
        while not self._stop_event.wait(self.interval):
            now = time.monotonic()
            elapsed = now - last_time
            net = psutil.net_io_counters()
            sent_kbps = (net.bytes_sent - last_net.bytes_sent) / 1024.0 / elapsed if elapsed > 0 else 0.0
            recv_kbps = (net.bytes_recv - last_net.bytes_recv) / 1024.0 / elapsed if elapsed > 0 else 0.0
            last_net, last_time = net, now

            try:
                self._write_row(sent_kbps, recv_kbps)
            except OSError as e:
                print(f"警告: 無法寫入系統健康度 log ({self.log_dir}): {e}", flush=True)

    def _write_row(self, sent_kbps: float, recv_kbps: float) -> None:
        dt = datetime.datetime.now()
        cpu = psutil.cpu_percent(interval=None)
        ram = psutil.virtual_memory().percent
        gpu = _gpu_stats()
        status = self.pool.status()
        connected = sum(1 for v in status.values() if v["connected"])

        row = [
            dt.strftime("%Y-%m-%d %H:%M:%S"),
            f"{cpu:.1f}",
            f"{ram:.1f}",
            gpu["util"] if gpu is not None else "NA",
            gpu["mem_used_mb"] if gpu is not None else "NA",
            gpu["mem_total_mb"] if gpu is not None else "NA",
            f"{sent_kbps:.1f}",
            f"{recv_kbps:.1f}",
            connected,
            len(status),
            self.pool.frame_queue.qsize(),
        ]

        log_path = Path(self.log_dir) / f"Health_log_{dt:%Y-%m-%d}.csv"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not log_path.exists()
        with open(log_path, "a", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            if is_new:
                writer.writerow(_CSV_HEADER)
            writer.writerow(row)
