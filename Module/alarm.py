#!/usr/bin/env python3
# 警報通知模組——目前是簡化版本：印出 + 寫入每日 log 檔 + 存一張警報快照 + 觸發 modbus coil。
# EVO 事件回寫、推播通知都還沒設計 (見 MarkDown/VAS_DWell.md 第七節待辦 #4)，先留這層介面，
# 之後要接 EVO API 或推播，只需要改 trigger() 內部實作，呼叫端 (VAS_DWell.py) 不用動。
#
# modbus_server 不為 None 且該路 zone 有設定 modbus_address 時，會呼叫
# modbus_server.pulse_coil() 把對應 coil set "1"，1 秒後自動 reset "0" (見 Module/modbus_server.py)。
#
# log 存放位置: {log_dir}/Alarm_log_{YYYY-MM-DD}.log，日期取事件實際發生的時間 (event.timestamp)，
# 每天自動換一個新檔，不需要重啟程式；log_dir 不存在時會自動建立。
#
# 快照存放位置: {snapshot_dir}/Alarm_{ip}_{YYYYMMDD_HHMMSS}.jpg，
# {ip} 從 camera_id (RTSP URL，含帳密) 用正規表示式抓出純 IP，避免帳密洩漏進檔名；
# 呼叫端沒有可用影格 (frame=None，例如攝影機剛好斷線重連中) 時直接略過存檔，不當作錯誤。
# 疊圖只畫在傳入 frame 的副本上，不會動到 camera_reader 持有的原始影格 (跟 mosaic_server.py 同慣例)。

from __future__ import annotations

import datetime
import re
from pathlib import Path

import cv2
import numpy as np

from dwell import DwellEvent
from zone_loader import Zone

LOG_DIR = "log"
SNAPSHOT_DIR = "SnapShot"

_IP_RE = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
_BBOX_COLOR = (0, 0, 255)  # BGR


def _camera_ip(camera_id: str) -> str:
    m = _IP_RE.search(camera_id)
    return m.group(0) if m else "unknown"


def _save_snapshot(
    event: DwellEvent,
    frame: np.ndarray,
    zone: Zone | None,
    bbox: tuple[float, float, float, float] | None,
    snapshot_dir: str,
    dt: datetime.datetime,
) -> None:
    image = frame.copy()

    if zone is not None:
        h, w = image.shape[:2]
        polygon = zone.polygon_px(w, h).astype(np.int32).reshape(-1, 1, 2)
        bgr = tuple(reversed(zone.line_color))
        cv2.polylines(image, [polygon], True, bgr, zone.line_width, cv2.LINE_AA)

    if bbox is not None:
        x1, y1, x2, y2 = (int(v) for v in bbox)
        cv2.rectangle(image, (x1, y1), (x2, y2), _BBOX_COLOR, 2)
        label = f"track {event.track_id}  {event.dwell_time:.1f}s"
        cv2.putText(
            image, label, (x1, max(14, y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, _BBOX_COLOR, 2, cv2.LINE_AA
        )

    ip = _camera_ip(event.camera_id)
    snapshot_path = Path(snapshot_dir) / f"Alarm_{ip}_{dt:%Y%m%d_%H%M%S}.jpg"
    try:
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(snapshot_path), image)
    except OSError as e:
        print(f"警告: 無法寫入警報照片 ({snapshot_path}): {e}", flush=True)


def trigger(
    event: DwellEvent,
    log_dir: str = LOG_DIR,
    snapshot_dir: str = SNAPSHOT_DIR,
    frame: np.ndarray | None = None,
    zone: Zone | None = None,
    bbox: tuple[float, float, float, float] | None = None,
    modbus_server=None,
) -> None:
    dt = datetime.datetime.fromtimestamp(event.timestamp)
    reason_label = "累積" if event.reason == "cumulative" else "連續"
    message = (
        f"[{dt:%Y-%m-%d %H:%M:%S}] 警報: {event.camera_id} track_id={event.track_id} "
        f"{reason_label}停留 {event.dwell_time:.1f} 秒"
    )
    print(message, flush=True)

    log_path = Path(log_dir) / f"Alarm_log_{dt:%Y-%m-%d}.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(message + "\n")
    except OSError as e:
        print(f"警告: 無法寫入警報 log ({log_path}): {e}", flush=True)

    if frame is not None:
        _save_snapshot(event, frame, zone, bbox, snapshot_dir, dt)

    if modbus_server is not None and zone is not None and zone.modbus_address is not None:
        modbus_server.pulse_coil(zone.modbus_address)
