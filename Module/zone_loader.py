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

from dwell import (
    DEFAULT_CLEAR_SEC,
    DEFAULT_CUMULATIVE_SEC,
    DEFAULT_CUMULATIVE_WINDOW_SEC,
    DEFAULT_DWELL_SEC,
    DEFAULT_OCCLUSION_GRACE_SEC,
)

DWELL_JSON = "DWell.json"
CAMERA_TYPES = ("color", "thermal")
DEFAULT_CAMERA_TYPE = "color"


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
    # 累積停留門檻：DWell.json 沒有這個欄位時用預設值 (5 秒)，明確寫 null 才停用。在
    # cumulative_window_seconds 的滑動窗口內累積「畫面警戒區有人」時間達到這個秒數就算警報
    # (見 Module/dwell.py 開頭的設計說明)。
    cumulative_seconds: float | None
    cumulative_window_seconds: float
    occlusion_grace_seconds: float  # 人形短暫偵測不到幾秒內仍視為「人還在」，容忍遮擋或漏偵測
    clear_seconds: float  # 警報觸發後畫面連續沒人幾秒才算事件結束，之後再有人才是新警報
    # "color"（彩色可見光，預設）或 "thermal"（熱影像）；detector.py 依這個欄位完全分流偵測管線——
    # 彩色走 YOLOv8n + BYTETracker，熱影像走 thermal_detector.ThermalPersonDetector +
    # thermal_tracker.SimpleTracker（不送 YOLO，COCO 可見光訓練模型對熱影像不可靠，見
    # MarkDown/熱影像攝影機人形偵測與警戒區入侵警報.md 第 2.1 節）。
    camera_type: str
    # 熱影像偵測器參數覆寫 (選填，只有 camera_type="thermal" 時有意義)：DWell.json 該路攝影機底下
    # 的 "thermal_detector" 子物件，鍵名對應 thermal_detector.DetectorConfig 的欄位 (hot_ratio/
    # abs_min/std_max/std_win/min_area/max_area_ratio/min_aspect/max_aspect/min_fill/merge_gap/
    # invert)，沒有這個欄位時為空字典 (detector.py 全部套用 DetectorConfig 預設值)。目前
    # DWell_Plot.py GUI 還沒有對應的輸入框，只能直接編輯 DWell.json——等實際部署的熱影像攝影機
    # 需要現場調參時再視情況補 GUI。
    thermal_detector_overrides: dict[str, float | bool]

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
            cumulative_seconds = entry.get("cumulative_seconds", DEFAULT_CUMULATIVE_SEC)
            camera_type = entry.get("camera_type", DEFAULT_CAMERA_TYPE)
            if camera_type not in CAMERA_TYPES:
                print(
                    f"警告: {camera_id} 的 camera_type ({camera_type!r}) 不是 {CAMERA_TYPES}，"
                    f"當作 {DEFAULT_CAMERA_TYPE!r} 處理",
                    flush=True,
                )
                camera_type = DEFAULT_CAMERA_TYPE
            zones[camera_id] = Zone(
                camera_id=camera_id,
                points_norm=[(float(p[0]), float(p[1])) for p in points],
                line_color=tuple(entry.get("line_color", [0, 255, 0])),
                line_width=int(entry.get("line_width", 2)),
                dwell_seconds=float(entry.get("dwell_seconds", DEFAULT_DWELL_SEC)),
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
                clear_seconds=float(entry.get("clear_seconds", DEFAULT_CLEAR_SEC)),
                camera_type=camera_type,
                thermal_detector_overrides=dict(entry.get("thermal_detector", {}) or {}),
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
