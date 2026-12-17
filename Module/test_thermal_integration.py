#!/usr/bin/env python3
# 熱影像通道整合測試：驗證 Module/detector.py 的 camera_type="thermal" 分流 (BatchInferenceLoop.
# _process_one_thermal) 真的能跟既有的 zone_loader.ZoneLoader / dwell.DwellTracker 串起來，從合成
# 熱影像畫面一路跑到 DwellEvent 觸發，不是只測 thermal_detector.py/thermal_tracker.py 兩個模組本身
# (那兩個已經有 test_thermal_detector.py 的單元測試)。
#
# 會載入真的 yolov8n.pt (BatchInferenceLoop.__init__ 固定會做)，但強制 device="cpu" 且這個測試只用
# thermal 攝影機，不會真的跑到 YOLO 推論，只是建構流程需要它。
#
# 執行: python -m pytest test_thermal_integration.py -v

import json

import cv2
import numpy as np

from detector import BatchInferenceLoop
from zone_loader import ZoneLoader

CAM_ID = "rtsp://test/thermal1"


def _person(img: np.ndarray, x: int, y: int, w: int = 40, h: int = 120, v: int = 212) -> np.ndarray:
    cv2.ellipse(img, (x + w // 2, y + 12), (10, 12), 0, 0, 360, v, -1)
    cv2.rectangle(img, (x, y + 24), (x + w, y + h), v, -1)
    return img


def _bg(seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    g = rng.normal(95, 25, (480, 640)).clip(0, 255).astype(np.uint8)
    return cv2.GaussianBlur(g, (3, 3), 0)


def _write_zone_file(path, dwell_seconds: float = 0.5) -> None:
    # 警戒區涵蓋整個下半部畫面 (0~1 正規化座標)，人形畫在 x=300,y=250,w=40,h=120 (640x480 內)，
    # 腳點落在 y=370，在這個多邊形內。
    data = {
        CAM_ID: {
            "protocol": "rtsp",
            "points": [[0.0, 0.3], [1.0, 0.3], [1.0, 1.0], [0.0, 1.0]],
            "line_color": [0, 255, 0],
            "line_width": 2,
            "dwell_seconds": dwell_seconds,
            "object_size": {"min_w": 10, "min_h": 10, "max_w": 400, "max_h": 400},
            "modbus_address": None,
            "camera_type": "thermal",
        }
    }
    path.write_text(json.dumps(data), encoding="utf-8")


def test_thermal_channel_triggers_dwell_event(tmp_path):
    dwell_json = tmp_path / "DWell.json"
    _write_zone_file(dwell_json, dwell_seconds=0.5)
    zone_loader = ZoneLoader(str(dwell_json))

    pipeline = BatchInferenceLoop(zone_loader, active_camera_ids=[CAM_ID], device="cpu")
    assert CAM_ID in pipeline._thermal_detectors
    assert CAM_ID in pipeline._thermal_trackers
    assert CAM_ID not in pipeline._byte_trackers

    # 640x480，跟原生影格解析度一致 (不經縮放也成立)。前 3 幀走進來 (通過 SimpleTracker 的移動確認)，
    # 之後站著不動。
    xs = [288, 294, 300] + [300] * 7

    all_events = []
    # confirm_frames 預設 3：前幾幀只是累積命中次數，確認追蹤身分後才開始算 dwell 時間；
    # dwell_seconds=0.5，之後再多跑幾幀讓停留時間跨過門檻。
    for i, x in enumerate(xs):
        frame = _person(_bg(), x, 250)
        all_events.extend(pipeline._process_one_thermal(CAM_ID, timestamp=float(i) * 0.2, frame=frame))

    assert len(all_events) == 1
    event = all_events[0]
    assert event.camera_id == CAM_ID
    assert event.reason == "continuous"

    tracks = pipeline.get_latest_tracks(CAM_ID)
    assert len(tracks) == 1
    snap = tracks[0]
    assert snap.inside is True
    assert snap.alarmed is True
    # bbox 要在原生影格座標系下 (這裡原生就是 640x480，縮放係數 1:1)，粗略檢查框住人形位置。
    x1, y1, x2, y2 = snap.bbox
    assert 280 <= x1 <= 320 and 350 <= y2 <= 480


def test_thermal_channel_no_event_without_person(tmp_path):
    dwell_json = tmp_path / "DWell.json"
    _write_zone_file(dwell_json, dwell_seconds=0.5)
    zone_loader = ZoneLoader(str(dwell_json))
    pipeline = BatchInferenceLoop(zone_loader, active_camera_ids=[CAM_ID], device="cpu")

    frame = _bg(1)  # 純背景，沒有人形
    events = []
    for i in range(10):
        events.extend(pipeline._process_one_thermal(CAM_ID, timestamp=float(i) * 0.2, frame=frame))

    assert events == []
    assert pipeline.get_latest_tracks(CAM_ID) == []
