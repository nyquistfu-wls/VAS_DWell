#!/usr/bin/env python3
# 讀取 DWell.json，取得每路攝影機的警戒多邊形、線條樣式、停留門檻秒數、物件尺寸過濾範圍。
# DWell.json 由既有的 DWell_Plot.py 產生 (見 MarkDown/VAS_DWell.md 第五、六節)，
# key 是 RTSP URL (= camera_id)，點位是正規化比例座標 (0~1)，不受攝影機實際解析度影響。
#
# 支援熱重載：呼叫 check_reload() 會比對檔案 mtime，異動時才重新解析，不需重啟程式。

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from dwell import DEFAULT_CUMULATIVE_WINDOW_SEC, DEFAULT_OCCLUSION_GRACE_SEC

DWELL_JSON = "DWell.json"


@dataclass
class ObjectSize:
    min_w: int
    min_h: int
    max_w: int
    max_h: int

    def matches(self, w: float, h: float) -> bool:
        return self.min_w <= w <= self.max_w and self.min_h <= h <= self.max_h


@dataclass
class Zone:
    camera_id: str  # = RTSP URL
    points_norm: list[tuple[float, float]]  # 正規化比例座標 (0~1)
    line_color: tuple[int, int, int]
    line_width: int
    dwell_seconds: float  # 連續停留門檻秒數
    object_size: ObjectSize
    modbus_address: int | None  # DWell.json 選填欄位，對應 modbus_server.py 的 coil address；未設定則 None
    # 累積停留門檻：選填，DWell.json 沒有這個欄位時為 None (停用，只看連續停留)。
    # 用途是容忍人形被短暫遮擋/走出走入警戒區邊界，只要在 cumulative_window_seconds 的滑動窗口內
    # 累積「在區內」時間達到這個秒數，一樣視為警報 (見 Module/dwell.py 開頭的設計說明)。
    cumulative_seconds: float | None
    cumulative_window_seconds: float
    occlusion_grace_seconds: float  # 人形/追蹤短暫消失幾秒內不視為「已離開」，容忍遮擋或斷線漏偵測

    def polygon_px(self, frame_w: int, frame_h: int) -> np.ndarray:
        """依實際影格寬高，把正規化座標換算成像素座標，回傳 (N, 2) float32 陣列。"""
        pts = [(x * frame_w, y * frame_h) for x, y in self.points_norm]
        return np.array(pts, dtype=np.float32)


class ZoneLoader:
    """讀取 DWell.json，依檔案修改時間自動熱重載。"""

    def __init__(self, path: str = DWELL_JSON):
        self._path = Path(path)
        self._lock = threading.Lock()
        self._zones: dict[str, Zone] = {}
        self._mtime: float | None = None
        self.reload()

    def reload(self) -> None:
        if not self._path.exists():
            with self._lock:
                self._zones = {}
                self._mtime = None
            return

        with open(self._path, "r", encoding="utf-8") as f:
            raw = json.load(f)

        zones: dict[str, Zone] = {}
        for camera_id, entry in raw.items():
            points = entry.get("points", [])
            if len(points) < 3:
                continue  # 少於 3 點無法構成封閉區域，忽略
            obj = entry.get("object_size", {})
            modbus_address = entry.get("modbus_address")
            cumulative_seconds = entry.get("cumulative_seconds")
            zones[camera_id] = Zone(
                camera_id=camera_id,
                points_norm=[(float(p[0]), float(p[1])) for p in points],
                line_color=tuple(entry.get("line_color", [0, 255, 0])),
                line_width=int(entry.get("line_width", 2)),
                dwell_seconds=float(entry.get("dwell_seconds", 10.0)),
                object_size=ObjectSize(
                    min_w=int(obj.get("min_w", 0)),
                    min_h=int(obj.get("min_h", 0)),
                    max_w=int(obj.get("max_w", 10_000)),
                    max_h=int(obj.get("max_h", 10_000)),
                ),
                modbus_address=None if modbus_address is None else int(modbus_address),
                cumulative_seconds=None if cumulative_seconds is None else float(cumulative_seconds),
                cumulative_window_seconds=float(
                    entry.get("cumulative_window_seconds", DEFAULT_CUMULATIVE_WINDOW_SEC)
                ),
                occlusion_grace_seconds=float(
                    entry.get("occlusion_grace_seconds", DEFAULT_OCCLUSION_GRACE_SEC)
                ),
            )

        with self._lock:
            self._zones = zones
            self._mtime = self._path.stat().st_mtime

    def check_reload(self) -> bool:
        """輪詢用：檔案異動時重新載入，回傳是否有重新載入。main loop 定期呼叫即可。

        `DWell_Plot.py` 存檔雖然已改成原子性替換 (寫暫存檔再 os.replace)，這裡仍對解析失敗做防禦：
        萬一讀到殘缺/格式錯誤的 JSON，保留上一次成功載入的資料，不讓呼叫端的背景執行緒因此掛掉。
        """
        try:
            exists = self._path.exists()
            mtime = self._path.stat().st_mtime if exists else None
        except OSError:
            return False
        if mtime == self._mtime:
            return False
        try:
            self.reload()
        except (OSError, ValueError) as e:
            print(f"警告: 讀取 {self._path} 失敗，沿用上一次的警戒區資料 ({e})", flush=True)
            return False
        return True

    def get(self, camera_id: str) -> Zone | None:
        with self._lock:
            return self._zones.get(camera_id)

    def camera_ids(self) -> list[str]:
        with self._lock:
            return list(self._zones.keys())
