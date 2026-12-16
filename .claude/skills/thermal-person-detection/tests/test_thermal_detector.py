"""熱像人形偵測單元測試（合成影像，不依賴現場截圖）"""
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from thermal_alarm import AlarmManager, SimpleTracker, Zone  # noqa: E402
from thermal_detector import Detection, ThermalPersonDetector  # noqa: E402


def _bg(seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    g = rng.normal(95, 25, (480, 640)).clip(0, 255).astype(np.uint8)   # 雜紋理背景
    return cv2.GaussianBlur(g, (3, 3), 0)


def _person(img: np.ndarray, x: int, y: int, w: int = 40, h: int = 120, v: int = 212) -> np.ndarray:
    cv2.ellipse(img, (x + w // 2, y + 12), (10, 12), 0, 0, 360, v, -1)          # 頭
    cv2.rectangle(img, (x, y + 24), (x + w, y + h), v, -1)                     # 身體
    return img


def test_detects_smooth_hot_person():
    dets = ThermalPersonDetector().detect(_person(_bg(), 300, 250))
    assert len(dets) == 1
    d = dets[0]
    assert 290 <= d.x1 <= 310 and d.y2 >= 360


def test_ignores_textured_bright_patch():
    img = _bg(1)
    rng = np.random.default_rng(2)
    patch = rng.integers(150, 256, (80, 40), dtype=np.uint8)                   # 葉縫天空：亮但雜亂
    img[50:130, 100:140] = patch
    assert ThermalPersonDetector().detect(img) == []


def test_rejects_wide_hot_blob():
    img = _bg(3)
    cv2.rectangle(img, (100, 300), (400, 340), 212, -1)                        # 扁平熱源（管線、車頂）
    assert ThermalPersonDetector().detect(img) == []


def test_merges_vertically_split_person():
    img = _person(_bg(4), 300, 200, h=160)
    img[290:300, 290:350] = 60                                                 # 欄杆切斷
    dets = ThermalPersonDetector().detect(img)
    assert len(dets) == 1 and dets[0].y2 - dets[0].y1 > 140


def test_black_hot_invert():
    from thermal_detector import DetectorConfig
    img = 255 - _person(_bg(5), 200, 250)
    assert len(ThermalPersonDetector(DetectorConfig(invert=True)).detect(img)) == 1


def test_tracker_confirm_and_alarm_once(tmp_path):
    trk = SimpleTracker(confirm_frames=3)
    d = Detection(100, 200, 140, 320, 0.8)
    zone = Zone("Z", np.array([[0, 240], [640, 240], [640, 480], [0, 480]], np.int32))
    am = AlarmManager(tmp_path, dwell_sec=1.0, cooldown_sec=10.0)
    frame = np.zeros((480, 640), np.uint8)
    fired = []
    for i in range(8):
        tracks = trk.update([d], now=float(i) * 0.5)
        fired += am.check("C1", tracks, [zone], frame, now=float(i) * 0.5)
    assert len(fired) == 1                                                     # 只報一次
    assert (tmp_path / "alarm_log.csv").exists()
