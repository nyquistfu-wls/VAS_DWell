#!/usr/bin/env python3
# 熱影像人形的簡易 IoU 追蹤器：給 Module/detector.py 的熱影像路徑用，取代彩色路徑的 BYTETracker
# （ThermalPersonDetector 偵測結果沒有 YOLO 那種每幀穩定的分類信心值可餵給 ByteTrack 的兩段式關聯，
# 用單純 IoU 關聯 + 連續命中幀數確認就足夠，見 thermal-person-detection skill 的 references/
# integration.md：「熱像用 SimpleTracker 產生 track_id；輸出轉成與 YOLO 相同的結構...後續共用同一套
# DwellTracker 與警戒區邏輯」）。
#
# 只保留追蹤本身：警戒區判斷、停留計時、警報輸出都交給既有的 Module/zone_loader.py（Zone）、
# Module/dwell.py（DwellTracker）、Module/alarm.py，不搬 skill 原本 thermal_alarm.py 裡的
# Zone/AlarmManager/draw（那些跟本專案既有模組功能重複）。
#
# track_id 從 1 起算，每支攝影機各自一個 SimpleTracker 實例，不同攝影機的 id 數字範圍可能重疊，
# 但 DwellTracker 以 (camera_id, track_id) 為鍵，不會互相干擾。
from __future__ import annotations

import time
from dataclasses import dataclass, field

from thermal_detector import Detection


@dataclass
class Track:
    tid: int
    det: Detection
    hits: int = 1
    miss: int = 0
    first_ts: float = field(default_factory=time.time)
    origin: tuple[float, float] = (0.0, 0.0)
    moved: bool = False

    def __post_init__(self) -> None:
        self.origin = self._anchor()

    def _anchor(self) -> tuple[float, float]:
        return (self.det.x1 + self.det.x2) / 2, float(self.det.y2)


def _iou(a: tuple[int, ...], b: tuple[int, ...]) -> float:
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / ua if ua else 0.0


class SimpleTracker:
    # 移動確認 (move_x_px/move_y_px，640x480 基準，0=停用)：白天被曬熱的樹幹同樣「高亮+平滑+直立」，
    # 北門2 錄影實測樹幹框中心水平位置標準差 <1px、腳點只抖動 <25px，真人則水平位移幾十 px 以上。
    # track 要曾經離開出生位置 (水平或腳點垂直任一超過門檻) 才算確認人形；確認後即使站著不動仍持續
    # 追蹤，停留計時不受影響。
    def __init__(
        self,
        iou_thr: float = 0.2,
        max_miss: int = 8,
        confirm_frames: int = 3,
        move_x_px: float = 8.0,
        move_y_px: float = 40.0,
    ) -> None:
        self.iou_thr, self.max_miss, self.confirm = iou_thr, max_miss, confirm_frames
        self.move_x_px, self.move_y_px = move_x_px, move_y_px
        self.tracks: dict[int, Track] = {}
        self._next = 1

    def _check_moved(self, t: Track) -> None:
        if t.moved:
            return
        if self.move_x_px <= 0 and self.move_y_px <= 0:
            t.moved = True
            return
        cx, fy = t._anchor()
        dx, dy = abs(cx - t.origin[0]), abs(fy - t.origin[1])
        t.moved = (self.move_x_px > 0 and dx >= self.move_x_px) or (self.move_y_px > 0 and dy >= self.move_y_px)

    def update(self, dets: list[Detection], now: float | None = None) -> list[Track]:
        now = now if now is not None else time.time()
        unmatched = list(range(len(dets)))
        for t in list(self.tracks.values()):
            best, bi = 0.0, -1
            for i in unmatched:
                v = _iou(t.det.box, dets[i].box)
                if v > best:
                    best, bi = v, i
            if best >= self.iou_thr:
                t.det, t.hits, t.miss = dets[bi], t.hits + 1, 0
                unmatched.remove(bi)
                self._check_moved(t)
            else:
                t.miss += 1
                if t.miss > self.max_miss:
                    del self.tracks[t.tid]
        for i in unmatched:
            t = Track(self._next, dets[i], first_ts=now)
            self._check_moved(t)
            self.tracks[self._next] = t
            self._next += 1
        return [t for t in self.tracks.values() if t.hits >= self.confirm and t.moved and t.miss == 0]
