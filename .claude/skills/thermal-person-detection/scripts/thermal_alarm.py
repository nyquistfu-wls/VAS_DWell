"""追蹤確認 + 警戒區判斷 + 警報輸出

- SimpleTracker：IoU 關聯，連續 confirm_frames 幀命中才視為「確認人形」，抑制單幀雜訊
- Zone：多邊形警戒區，以腳點判斷（cv2.pointPolygonTest），與電子圍籬 zooms.txt 同格式
- AlarmManager：停留秒數達標 → 觸發；同一目標只觸發一次（alarmed 旗標）；
                 存快照、寫 CSV、呼叫外部 callback（可接 Modbus DO / 蜂鳴器 / LINE / VMS 事件）
"""
from __future__ import annotations

import csv
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import cv2
import numpy as np

from thermal_detector import Detection


# ---------------- 追蹤 ----------------
@dataclass
class Track:
    tid: int
    det: Detection
    hits: int = 1
    miss: int = 0
    first_ts: float = field(default_factory=time.time)
    alarmed: bool = False


def _iou(a: tuple[int, ...], b: tuple[int, ...]) -> float:
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / ua if ua else 0.0


class SimpleTracker:
    def __init__(self, iou_thr: float = 0.2, max_miss: int = 8, confirm_frames: int = 3) -> None:
        self.iou_thr, self.max_miss, self.confirm = iou_thr, max_miss, confirm_frames
        self.tracks: dict[int, Track] = {}
        self._next = 1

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
            else:
                t.miss += 1
                if t.miss > self.max_miss:
                    del self.tracks[t.tid]
        for i in unmatched:
            self.tracks[self._next] = Track(self._next, dets[i], first_ts=now)
            self._next += 1
        return [t for t in self.tracks.values() if t.hits >= self.confirm and t.miss == 0]


# ---------------- 警戒區 ----------------
@dataclass
class Zone:
    name: str
    pts: np.ndarray            # (N,2) int32

    def contains(self, p: tuple[int, int]) -> bool:
        return cv2.pointPolygonTest(self.pts, (float(p[0]), float(p[1])), False) >= 0


def load_zones(path: str | Path | None, w: int, h: int) -> list[Zone]:
    """格式（每行一區）：名稱;x1,y1 x2,y2 x3,y3 ...   未提供檔案則整個畫面為警戒區"""
    if not path or not Path(path).exists():
        return [Zone("全畫面", np.array([[0, 0], [w, 0], [w, h], [0, h]], np.int32))]
    zones = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, pts = line.split(";", 1)
        arr = np.array([[int(v) for v in p.split(",")] for p in pts.split()], np.int32)
        zones.append(Zone(name.strip(), arr))
    return zones


# ---------------- 警報 ----------------
class AlarmManager:
    def __init__(
        self,
        out_dir: str | Path,
        dwell_sec: float = 1.0,
        cooldown_sec: float = 10.0,
        on_alarm: Callable[[str, Track, Zone], None] | None = None,
    ) -> None:
        self.out = Path(out_dir)
        self.out.mkdir(parents=True, exist_ok=True)
        self.dwell, self.cooldown, self.on_alarm = dwell_sec, cooldown_sec, on_alarm
        self._last: dict[str, float] = {}
        self._csv = self.out / "alarm_log.csv"
        if not self._csv.exists():
            self._csv.write_text("時間,攝影機,區域,目標ID,x1,y1,x2,y2,分數,快照\n", encoding="utf-8-sig")

    def check(self, cam: str, tracks: list[Track], zones: list[Zone], frame: np.ndarray,
              now: float | None = None) -> list[tuple[Track, Zone]]:
        now = now if now is not None else time.time()
        fired = []
        for t in tracks:
            if t.alarmed:
                continue
            for z in zones:
                if not z.contains(t.det.foot) or now - t.first_ts < self.dwell:
                    continue
                key = f"{cam}|{z.name}"
                if key in self._last and now - self._last[key] < self.cooldown:
                    t.alarmed = True          # 冷卻期間內同區不重複發報
                    break
                self._last[key] = now
                t.alarmed = True
                self._emit(cam, t, z, frame, now)
                fired.append((t, z))
                break
        return fired

    def _emit(self, cam: str, t: Track, z: Zone, frame: np.ndarray, now: float) -> None:
        ts = time.strftime("%Y%m%d_%H%M%S", time.localtime(now)) + f"{int(now * 1000) % 1000:03d}"
        snap = self.out / f"{cam}_{ts}_T{t.tid}.jpg"
        img = draw(frame, [t], [z], alarm=True)
        cv2.imencode(".jpg", img)[1].tofile(str(snap))   # 支援中文路徑
        d = t.det
        with self._csv.open("a", encoding="utf-8-sig", newline="") as f:
            csv.writer(f).writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                                    cam, z.name, t.tid, *d.box, d.score, snap.name])
        print(f"[警報] {cam} / {z.name} 偵測到人形 T{t.tid} score={d.score}")
        if self.on_alarm:
            self.on_alarm(cam, t, z)


# ---------------- 繪圖 ----------------
def draw(frame: np.ndarray, tracks: list[Track], zones: list[Zone], alarm: bool = False) -> np.ndarray:
    img = frame.copy() if frame.ndim == 3 else cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
    for z in zones:
        cv2.polylines(img, [z.pts], True, (0, 255, 255), 2)
    for t in tracks:
        d = t.det
        hit = any(z.contains(d.foot) for z in zones)
        col = (0, 0, 255) if hit else (0, 200, 0)
        cv2.rectangle(img, d.box[:2], d.box[2:], col, 2)
        cv2.circle(img, d.foot, 4, col, -1)
        cv2.putText(img, f"T{t.tid} {d.score:.2f}", (d.x1, max(15, d.y1 - 5)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, col, 2)
    if alarm:
        cv2.rectangle(img, (0, 0), (img.shape[1] - 1, img.shape[0] - 1), (0, 0, 255), 6)
        cv2.putText(img, "INTRUSION", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (0, 0, 255), 2)
    return img
