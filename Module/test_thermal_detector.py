#!/usr/bin/env python3
# thermal_detector.py / thermal_tracker.py 的 pytest 單元測試（合成影像，不依賴現場截圖）。
# 移植自 .claude/skills/thermal-person-detection/tests/test_thermal_detector.py，拿掉 skill 自帶的
# Zone/AlarmManager（本專案改用 zone_loader.Zone + dwell.DwellTracker + alarm.py，見
# Module/detector.py 的 _process_one_thermal()），改用 thermal_tracker.SimpleTracker。
#
# 執行: python -m pytest test_thermal_detector.py -v

import cv2
import numpy as np

from thermal_detector import DetectorConfig, ThermalPersonDetector
from thermal_tracker import SimpleTracker


def _bg(seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    g = rng.normal(95, 25, (480, 640)).clip(0, 255).astype(np.uint8)  # 雜紋理背景
    return cv2.GaussianBlur(g, (3, 3), 0)


def _person(img: np.ndarray, x: int, y: int, w: int = 40, h: int = 120, v: int = 212) -> np.ndarray:
    cv2.ellipse(img, (x + w // 2, y + 12), (10, 12), 0, 0, 360, v, -1)  # 頭
    cv2.rectangle(img, (x, y + 24), (x + w, y + h), v, -1)  # 身體
    return img


def test_detects_smooth_hot_person():
    dets = ThermalPersonDetector().detect(_person(_bg(), 300, 250))
    assert len(dets) == 1
    d = dets[0]
    assert 290 <= d.x1 <= 310 and d.y2 >= 360


def test_ignores_textured_bright_patch():
    img = _bg(1)
    rng = np.random.default_rng(2)
    patch = rng.integers(150, 256, (80, 40), dtype=np.uint8)  # 葉縫天空：亮但雜亂
    img[50:130, 100:140] = patch
    assert ThermalPersonDetector().detect(img) == []


def test_rejects_wide_hot_blob():
    img = _bg(3)
    cv2.rectangle(img, (100, 300), (400, 340), 212, -1)  # 扁平熱源（管線、車頂）
    assert ThermalPersonDetector().detect(img) == []


def test_merges_vertically_split_person():
    img = _person(_bg(4), 300, 200, h=160)
    img[290:300, 290:350] = 60  # 欄杆切斷
    dets = ThermalPersonDetector().detect(img)
    assert len(dets) == 1 and dets[0].y2 - dets[0].y1 > 140


def test_black_hot_invert():
    img = 255 - _person(_bg(5), 200, 250)
    assert len(ThermalPersonDetector(DetectorConfig(invert=True)).detect(img)) == 1


def test_tracker_confirms_after_n_hits_then_tracks_continuously():
    trk = SimpleTracker(confirm_frames=3)
    det = ThermalPersonDetector()
    for i, x in enumerate((288, 294)):  # 走進畫面
        assert trk.update(det.detect(_person(_bg(6), x, 250)), now=float(i)) == []  # 還沒確認
    confirmed = trk.update(det.detect(_person(_bg(6), 300, 250)), now=2.0)
    assert len(confirmed) == 1
    tid = confirmed[0].tid
    for i in range(3, 8):  # 確認後站著不動，仍持續追蹤
        confirmed = trk.update(det.detect(_person(_bg(6), 300, 250)), now=float(i))
        assert len(confirmed) == 1 and confirmed[0].tid == tid  # 同一個目標身分不變


def test_tracker_ignores_static_hot_object():
    # 白天被曬熱的樹幹：高亮+平滑+直立但從不移動，不應被確認成人形
    trk = SimpleTracker(confirm_frames=3)
    img = _person(_bg(8), 300, 250)
    for i in range(30):
        assert trk.update(ThermalPersonDetector().detect(img), now=float(i)) == []


def test_tracker_motion_gate_can_be_disabled():
    trk = SimpleTracker(confirm_frames=3, move_x_px=0, move_y_px=0)
    img = _person(_bg(9), 300, 250)
    results = [trk.update(ThermalPersonDetector().detect(img), now=float(i)) for i in range(3)]
    assert results[-1] and len(results[-1]) == 1


def test_tracker_drops_track_after_max_miss():
    trk = SimpleTracker(confirm_frames=1, max_miss=2, move_x_px=0, move_y_px=0)
    det = ThermalPersonDetector().detect(_person(_bg(7), 300, 250))
    assert len(trk.update(det, now=0.0)) == 1
    for i in range(1, 5):
        trk.update([], now=float(i))  # 目標消失
    assert trk.tracks == {}  # 超過 max_miss 後整個軌跡被刪除
