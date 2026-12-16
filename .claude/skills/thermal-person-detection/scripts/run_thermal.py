"""熱影像人形警戒 主程式

用法：
  # 即時 RTSP（Hanwha 熱像通道，URL 依實機 profile 調整）
  python run_thermal.py --source "rtsp://user:pass@192.168.1.100/1/profile2/media.smp" --cam TH01 --zones zones_th.txt --show

  # 測試：資料夾內的螢幕擷取畫面（需裁切出影像區）
  python run_thermal.py --source "D:/.../北門2 TH" --crop 492,175,1023,764 --cam TH01 --out result
"""
from __future__ import annotations

import argparse
import time
from pathlib import Path

import cv2
import numpy as np

from thermal_alarm import AlarmManager, SimpleTracker, draw, load_zones
from thermal_detector import DetectorConfig, ThermalPersonDetector

IMG_EXT = {".png", ".jpg", ".jpeg", ".bmp"}
PROC_W, PROC_H = 640, 480          # 熱像原生解析度，處理一律縮到此尺寸


def frames_from(src: str, crop: tuple[int, int, int, int] | None):
    p = Path(src)
    if p.is_dir():
        for f in sorted(x for x in p.iterdir() if x.suffix.lower() in IMG_EXT):
            img = cv2.imdecode(np.fromfile(str(f), np.uint8), cv2.IMREAD_COLOR)
            yield f.stem, _prep(img, crop), True
        return
    cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG)
    while True:
        ok, img = cap.read()
        if not ok:
            print("串流中斷，2 秒後重連…")
            time.sleep(2)
            cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG)
            continue
        yield None, _prep(img, crop), False


def _prep(img: np.ndarray, crop: tuple[int, int, int, int] | None) -> np.ndarray:
    if crop:
        x, y, w, h = crop
        img = img[y:y + h, x:x + w]
    return cv2.resize(img, (PROC_W, PROC_H), interpolation=cv2.INTER_AREA)


def is_thermal(img: np.ndarray) -> bool:
    """灰階調色盤判斷：可見光畫面（彩色）跳過"""
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    return float(hsv[..., 1].mean()) < 15


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True)
    ap.add_argument("--cam", default="TH01")
    ap.add_argument("--zones", default=None, help="警戒區檔（640x480 座標）")
    ap.add_argument("--crop", default=None, help="x,y,w,h 裁切（螢幕擷取畫面用）")
    ap.add_argument("--out", default="thermal_alarm_out")
    ap.add_argument("--dwell", type=float, default=1.0, help="停留秒數才發報")
    ap.add_argument("--confirm", type=int, default=3, help="連續命中幀數")
    ap.add_argument("--black-hot", action="store_true")
    ap.add_argument("--show", action="store_true")
    a = ap.parse_args()

    crop = tuple(int(v) for v in a.crop.split(",")) if a.crop else None
    det = ThermalPersonDetector(DetectorConfig(invert=a.black_hot))
    zones = load_zones(a.zones, PROC_W, PROC_H)
    alarm = AlarmManager(a.out, dwell_sec=a.dwell)
    out = Path(a.out)
    tracker_rt = SimpleTracker(confirm_frames=a.confirm)   # 即時串流用

    for name, frame, still in frames_from(a.source, crop):
        if still:
            # 靜態圖：每張獨立判斷，不做多幀確認
            if not is_thermal(frame):
                print(f"{name}: 非熱像畫面，略過")
                continue
            now = time.time()
            tracker = SimpleTracker(confirm_frames=1)
            tracks = tracker.update(det.detect(frame), now=now - a.dwell)   # 靜態圖視為已停留
            fired = alarm.check(f"{a.cam}_{name}", tracks, zones, frame, now=now)
            img = draw(frame, tracks, zones, alarm=bool(fired))
            cv2.imencode(".jpg", img)[1].tofile(str(out / f"{name}_result.jpg"))
            print(f"{name}: 人形 {len(tracks)} 個  {[t.det.box for t in tracks]}")
            alarm._last.clear()
            continue

        tracks = tracker_rt.update(det.detect(frame))
        fired = alarm.check(a.cam, tracks, zones, frame)
        if a.show:
            cv2.imshow(a.cam, draw(frame, tracks, zones, alarm=bool(fired)))
            if cv2.waitKey(1) & 0xFF == 27:
                break


if __name__ == "__main__":
    main()
