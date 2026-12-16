#!/usr/bin/env python3
# 統一 batch inference：從共用 frame_queue 收集多路攝影機的畫面，依 camera_type 分流——
# "color"（彩色可見光）組成一個 batch 丟進 YOLOv8n 做一次推論（GPU 效率）；"thermal"（熱影像）
# 不送 YOLO（COCO 是可見光訓練，熱影像紋理/色彩分佈差異大，實測不可靠，見
# MarkDown/熱影像攝影機人形偵測與警戒區入侵警報.md 第 2.1 節），改逐路呼叫不吃 GPU 的
# thermal_detector.ThermalPersonDetector。兩條路徑最後都餵進各自獨立的 dwell_tracker 判斷是否觸發
# 警報，共用同一套 Module/dwell.py、Module/alarm.py、Module/mosaic_server.py。
#
# 規格來源: MarkDown/VAS_DWell.md 第二、四節；熱影像路徑規格來源見上述 .md 與
# .claude/skills/thermal-person-detection/ 的 thermal-person-detection skill。
#
# 重要實作細節（規格文件沒寫、實測後才確定的設計）：
# ultralytics 的 model.track() 傳入一個 list of numpy frame 時，只有真正的「stream」來源
# （RTSP URL 字串、webcam index 等 LoadStreams 辨識得出來的來源）才會替 list 裡每個位置建立
# 獨立的 tracker；直接傳解碼後的 numpy frame list，ultralytics 內部只會建立「一個」共用 tracker
# 給全部影格用（實測 predictor.dataset.mode 不是 "stream"，所有 index 共用 predictor.trackers[0]），
# 32 路攝影機的人流會被混進同一個 tracker 的 ID 空間，dwell 判斷會整個錯亂。
#
# 因此彩色路徑改成：用 model.predict()（純偵測，不含追蹤）做一次批次推論，
# 再對每一路攝影機各自維護一個獨立的 BYTETracker 實例（用 camera_id 當 key，不是 list 位置），
# 手動呼叫 tracker.update()——這就是 ultralytics 內部 on_predict_postprocess_end 對單一 stream
# 做的事，只是我們自己逐路呼叫，確保攝影機之間的追蹤身分完全不會互相污染。熱影像路徑則用
# thermal_tracker.SimpleTracker（IoU 關聯 + 連續命中幀數確認）取代 BYTETracker，原因是
# ThermalPersonDetector 的偵測結果沒有 YOLO 那種可以餵給 ByteTrack 兩段式關聯的穩定信心值分布。

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace

import cv2
import numpy as np
import torch
from ultralytics import YOLO
from ultralytics.trackers import BYTETracker
from ultralytics.utils import YAML
from ultralytics.utils.checks import check_yaml

from dwell import DwellEvent, DwellTracker
from thermal_detector import DetectorConfig, ThermalPersonDetector
from thermal_tracker import SimpleTracker
from zone_loader import ZoneLoader

PERSON_CLASS_ID = 0
DEFAULT_MODEL_PATH = "yolov8n.pt"
DEFAULT_TRACKER_CFG = "bytetrack.yaml"
# ByteTrack 內部會自行用 track_high_thresh/track_low_thresh 做兩段篩選，
# 餵進去的偵測信心值門檻要放低，跟 ultralytics model.track() 內部的預設值一致 (見 detector.py 開發筆記)。
TRACK_INPUT_CONF = 0.1
# 熱影像偵測固定縮放到這個解析度處理 (thermal_detector.DetectorConfig 的參數都以此為基準校正)，
# 跟熱影像感測器的原生解析度常見值一致，也是 thermal-person-detection skill 的慣例。
THERMAL_PROC_W, THERMAL_PROC_H = 640, 480
_THERMAL_DETECTOR_FIELDS = frozenset(DetectorConfig.__dataclass_fields__)


@dataclass
class TrackSnapshot:
    """單一 track 這一輪的即時狀態，給 mosaic_server 這類「只看最新一筆」的用途畫框/計時用。"""

    track_id: int
    bbox: tuple[float, float, float, float]  # x1,y1,x2,y2，跟偵測當下的原始影格座標系一致
    inside: bool
    dwell_time: float  # 未在區域內時固定 0.0
    alarmed: bool


def _make_tracker() -> BYTETracker:
    cfg = SimpleNamespace(**YAML.load(check_yaml(DEFAULT_TRACKER_CFG)))
    return BYTETracker(args=cfg)


def _make_thermal_config(zone) -> DetectorConfig:
    """依 zone.thermal_detector_overrides 組出 DetectorConfig；未知欄位名忽略並印警告，
    不讓 DWell.json 打錯字直接讓這支攝影機整個掛掉 (跟 zone_loader.py 對 camera_type 的
    容錯風格一致)。"""
    overrides = zone.thermal_detector_overrides
    unknown = set(overrides) - _THERMAL_DETECTOR_FIELDS
    if unknown:
        print(
            f"警告: {zone.camera_id} 的 thermal_detector 設定有未知欄位 {sorted(unknown)}，已忽略",
            flush=True,
        )
        overrides = {k: v for k, v in overrides.items() if k in _THERMAL_DETECTOR_FIELDS}
    return DetectorConfig(**overrides)


class BatchInferenceLoop:
    """單一 GPU worker：收集 batch、跑偵測、逐路更新追蹤器與 dwell 狀態。"""

    def __init__(
        self,
        zone_loader: ZoneLoader,
        active_camera_ids: list[str] | None = None,
        model_path: str = DEFAULT_MODEL_PATH,
        device: str | None = None,
        batch_size: int = 16,
        batch_timeout: float = 0.125,
        half: bool = False,
        max_vram_fraction: float | None = None,
        cpu_threads: int | None = None,
    ):
        self.zone_loader = zone_loader
        # 限制實際要建立 tracker 的攝影機範圍 (例如第一階段只跑 DWell.json 前 4 支)；
        # None 表示不限制，跟著 zone_loader 目前的完整清單走。
        self._active_camera_ids = None if active_camera_ids is None else set(active_camera_ids)
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        # FP16 只有 GPU 推論才有意義 (cpu 上 half tensor 反而會變慢/報錯)，device=cpu 時強制忽略。
        self.half = half and self.device != "cpu"

        if self.device != "cpu":
            if max_vram_fraction is not None:
                # 限制這個行程最多能用該顯卡多少比例的 VRAM，避免同一張卡還有其他服務在跑時被吃滿；
                # 只影響 PyTorch 自己的 allocator，不影響其他行程已經占用的部分。
                torch.cuda.set_per_process_memory_fraction(max_vram_fraction)
        elif cpu_threads is not None:
            # 只有真的用 CPU 推論時才限制執行緒數，避免 32 路同時跑把所有核心佔滿、拖累其他程式。
            torch.set_num_threads(cpu_threads)
            cv2.setNumThreads(cpu_threads)

        self.model = YOLO(model_path)
        self.model.to(self.device)
        if self.half:
            self.model.half()
        self.batch_size = batch_size
        self.batch_timeout = batch_timeout

        self._byte_trackers: dict[str, BYTETracker] = {}  # camera_type == "color"
        self._thermal_detectors: dict[str, ThermalPersonDetector] = {}  # camera_type == "thermal"
        self._thermal_trackers: dict[str, SimpleTracker] = {}  # camera_type == "thermal"
        self._thermal_cfg_params: dict[str, tuple] = {}  # 熱重載偵測 thermal_detector_overrides 異動
        self._dwell_trackers: dict[str, DwellTracker] = {}
        # 記錄各路目前套用的停留門檻組合 (連續+累積+窗口+容忍秒數)，偵測熱重載時這幾個欄位是否變動。
        self._dwell_params: dict[str, tuple] = {}
        # 這份字典的 key 集合就是「目前有在跑的攝影機」，取代舊版單純看 _byte_trackers 的 key——
        # 熱影像攝影機不會出現在 _byte_trackers 裡，但一樣要算進 active。value 是該路目前套用的
        # camera_type，熱重載時彩色/熱影像互換要整組重建 (BYTETracker ↔ ThermalPersonDetector+
        # SimpleTracker 狀態完全不相容，不能沿用)。
        self._camera_types: dict[str, str] = {}
        self._latest_tracks: dict[str, list[TrackSnapshot]] = {}
        self._tracks_lock = threading.Lock()
        self.sync_cameras()

    @staticmethod
    def _dwell_params_of(zone) -> tuple:
        return (
            zone.dwell_seconds,
            zone.cumulative_seconds,
            zone.cumulative_window_seconds,
            zone.occlusion_grace_seconds,
        )

    def _make_dwell_tracker(self, zone) -> DwellTracker:
        return DwellTracker(
            dwell_threshold_sec=zone.dwell_seconds,
            cumulative_threshold_sec=zone.cumulative_seconds,
            cumulative_window_sec=zone.cumulative_window_seconds,
            occlusion_grace_sec=zone.occlusion_grace_seconds,
        )

    def _setup_tracking(self, cid: str, zone) -> None:
        """依 zone.camera_type 建立該路攝影機的偵測/追蹤狀態 (呼叫前應先確保沒有殘留的舊狀態)。"""
        if zone.camera_type == "thermal":
            self._thermal_detectors[cid] = ThermalPersonDetector(_make_thermal_config(zone))
            self._thermal_trackers[cid] = SimpleTracker()
            self._thermal_cfg_params[cid] = tuple(sorted(zone.thermal_detector_overrides.items()))
        else:
            self._byte_trackers[cid] = _make_tracker()
        self._camera_types[cid] = zone.camera_type

    def _teardown_tracking(self, cid: str) -> None:
        self._byte_trackers.pop(cid, None)
        self._thermal_detectors.pop(cid, None)
        self._thermal_trackers.pop(cid, None)
        self._thermal_cfg_params.pop(cid, None)

    def sync_cameras(self) -> None:
        """依 zone_loader 目前的攝影機清單 (交集 active_camera_ids 範圍限制)，新增/移除各自獨立的
        偵測/追蹤/dwell 狀態；既有攝影機若停留門檻熱重載後變了 (連續/累積/窗口/容忍秒數任一個)，
        也會換一個新門檻的 DwellTracker (會遺失該路目前進行中的計時狀態，這是換門檻本來就預期的副作用)；
        camera_type 變了 (彩色/熱影像互換) 則整組重建偵測/追蹤狀態 (BYTETracker 跟
        ThermalPersonDetector+SimpleTracker 狀態完全不相容，不能沿用)；camera_type 不變但熱影像的
        thermal_detector_overrides 變了，只重建 ThermalPersonDetector (SimpleTracker 的追蹤身分
        不受影響，不用跟著重建)。"""
        active = set(self.zone_loader.camera_ids())
        if self._active_camera_ids is not None:
            active &= self._active_camera_ids

        for cid in active - self._camera_types.keys():
            zone = self.zone_loader.get(cid)
            self._setup_tracking(cid, zone)
            self._dwell_trackers[cid] = self._make_dwell_tracker(zone)
            self._dwell_params[cid] = self._dwell_params_of(zone)

        for cid in active & self._camera_types.keys():
            zone = self.zone_loader.get(cid)
            if zone is None:
                continue
            if zone.camera_type != self._camera_types.get(cid):
                self._teardown_tracking(cid)
                self._setup_tracking(cid, zone)
            elif zone.camera_type == "thermal":
                cfg_params = tuple(sorted(zone.thermal_detector_overrides.items()))
                if cfg_params != self._thermal_cfg_params.get(cid):
                    self._thermal_detectors[cid] = ThermalPersonDetector(_make_thermal_config(zone))
                    self._thermal_cfg_params[cid] = cfg_params
            if self._dwell_params_of(zone) != self._dwell_params.get(cid):
                self._dwell_trackers[cid] = self._make_dwell_tracker(zone)
                self._dwell_params[cid] = self._dwell_params_of(zone)

        for cid in self._camera_types.keys() - active:
            self._teardown_tracking(cid)
            self._camera_types.pop(cid, None)
            del self._dwell_trackers[cid]
            self._dwell_params.pop(cid, None)
            with self._tracks_lock:
                self._latest_tracks.pop(cid, None)

    def _collect_batch(self, frame_queue: "queue.Queue") -> list[tuple[str, float, np.ndarray]]:
        batch: list[tuple[str, float, np.ndarray]] = []
        deadline = time.monotonic() + self.batch_timeout
        while len(batch) < self.batch_size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                item = frame_queue.get(timeout=remaining)
            except queue.Empty:
                break
            batch.append(item)
        return batch

    def run_once(self, frame_queue: "queue.Queue") -> list[DwellEvent]:
        """收集這一輪 batch，依 camera_type 分流——彩色組成一個 YOLO batch 推論，熱影像逐路呼叫
        ThermalPersonDetector（不佔 GPU batch）；兩邊都更新各自的追蹤/dwell 狀態，回傳這一輪觸發的
        事件。"""
        batch = self._collect_batch(frame_queue)
        if not batch:
            return []

        # 只處理有設定警戒區 (DWell.json 有資料) 的攝影機，其餘直接跳過，省下推論開銷。
        batch = [item for item in batch if item[0] in self._camera_types]
        if not batch:
            return []

        color_items = [item for item in batch if self._camera_types[item[0]] == "color"]
        thermal_items = [item for item in batch if self._camera_types[item[0]] == "thermal"]

        events: list[DwellEvent] = []

        if color_items:
            cids = [item[0] for item in color_items]
            timestamps = [item[1] for item in color_items]
            frames = [item[2] for item in color_items]
            results = self.model.predict(
                frames, classes=[PERSON_CLASS_ID], conf=TRACK_INPUT_CONF, device=self.device, verbose=False
            )
            for cid, ts, result in zip(cids, timestamps, results):
                events.extend(self._process_one(cid, ts, result))

        for cid, ts, frame in thermal_items:
            events.extend(self._process_one_thermal(cid, ts, frame))

        return events

    def _process_one(self, camera_id: str, timestamp: float, result) -> list[DwellEvent]:
        byte_tracker = self._byte_trackers[camera_id]
        dwell_tracker = self._dwell_trackers[camera_id]
        zone = self.zone_loader.get(camera_id)
        if zone is None:
            return []

        det = result.boxes.cpu().numpy()
        tracks = byte_tracker.update(det, result.orig_img)

        events: list[DwellEvent] = []
        if len(tracks) == 0:
            dwell_tracker.cleanup_missing(camera_id, set(), timestamp)
            with self._tracks_lock:
                self._latest_tracks[camera_id] = []
            return events

        frame_h, frame_w = result.orig_shape
        polygon = zone.polygon_px(frame_w, frame_h).reshape(-1, 1, 2)

        current_ids: set[int] = set()
        snapshots: list[TrackSnapshot] = []
        for row in tracks:
            x1, y1, x2, y2, track_id, _score, _cls = row[:7]
            track_id = int(track_id)
            w, h = x2 - x1, y2 - y1
            if not zone.object_size.matches(w, h):
                continue  # 尺寸不合的偵測視為雜訊，不納入 dwell 判斷、也不佔用 track_id 狀態

            current_ids.add(track_id)
            # 判斷點用 bounding box 重心 (幾何中心)，而非腳底點：重心一出現在警戒區內就算數，立即開始計時
            # (與開發前原始規格不同，原規格 MarkDown/archive/ 底下兩份文件用的是腳底中心點)
            center_point = ((x1 + x2) / 2.0, (y1 + y2) / 2.0)
            inside = cv2.pointPolygonTest(polygon, center_point, False) >= 0

            event = dwell_tracker.update(camera_id, track_id, inside, timestamp)
            if event:
                events.append(event)

            dwell_time = dwell_tracker.get_dwell_time(camera_id, track_id, timestamp)
            snapshots.append(
                TrackSnapshot(
                    track_id=track_id,
                    bbox=(float(x1), float(y1), float(x2), float(y2)),
                    inside=inside,
                    dwell_time=dwell_time,
                    alarmed=dwell_tracker.is_alarmed(camera_id, track_id),
                )
            )

        dwell_tracker.cleanup_missing(camera_id, current_ids, timestamp)
        with self._tracks_lock:
            self._latest_tracks[camera_id] = snapshots
        return events

    def _process_one_thermal(self, camera_id: str, timestamp: float, frame: np.ndarray) -> list[DwellEvent]:
        detector = self._thermal_detectors[camera_id]
        tracker = self._thermal_trackers[camera_id]
        dwell_tracker = self._dwell_trackers[camera_id]
        zone = self.zone_loader.get(camera_id)
        if zone is None:
            return []

        frame_h, frame_w = frame.shape[:2]
        proc = cv2.resize(frame, (THERMAL_PROC_W, THERMAL_PROC_H), interpolation=cv2.INTER_AREA)
        tracks = tracker.update(detector.detect(proc), now=timestamp)

        events: list[DwellEvent] = []
        if len(tracks) == 0:
            dwell_tracker.cleanup_missing(camera_id, set(), timestamp)
            with self._tracks_lock:
                self._latest_tracks[camera_id] = []
            return events

        # 警戒多邊形跟腳點都在 640x480 的偵測處理解析度下比較 (thermal_detector.DetectorConfig
        # 的參數就是以此校正)；TrackSnapshot.bbox 另外換算回原始影格解析度，保持跟彩色路徑一樣的
        # 座標系 (mosaic_server/alarm.py 疊圖用的都是 camera_reader 讀到的原始影格)。
        polygon = zone.polygon_px(THERMAL_PROC_W, THERMAL_PROC_H).reshape(-1, 1, 2)
        scale_x, scale_y = frame_w / THERMAL_PROC_W, frame_h / THERMAL_PROC_H

        current_ids: set[int] = set()
        snapshots: list[TrackSnapshot] = []
        for t in tracks:
            d = t.det
            w, h = (d.x2 - d.x1) * scale_x, (d.y2 - d.y1) * scale_y
            if not zone.object_size.matches(w, h):
                continue  # 尺寸不合的偵測視為雜訊，不納入 dwell 判斷、也不佔用 track_id 狀態

            current_ids.add(t.tid)
            # 判斷點用腳點 (框底中心)，不是彩色路徑用的重心：熱影像下半身溫度較低時框常常只到
            # 上半身，用重心會把人形位置估得比實際腳點高，跟 thermal-person-detection skill /
            # MarkDown/熱影像攝影機人形偵測與警戒區入侵警報.md 第 4.2 節的設計一致。
            foot = (float(d.foot[0]), float(d.foot[1]))
            inside = cv2.pointPolygonTest(polygon, foot, False) >= 0

            event = dwell_tracker.update(camera_id, t.tid, inside, timestamp)
            if event:
                events.append(event)

            dwell_time = dwell_tracker.get_dwell_time(camera_id, t.tid, timestamp)
            snapshots.append(
                TrackSnapshot(
                    track_id=t.tid,
                    bbox=(d.x1 * scale_x, d.y1 * scale_y, d.x2 * scale_x, d.y2 * scale_y),
                    inside=inside,
                    dwell_time=dwell_time,
                    alarmed=dwell_tracker.is_alarmed(camera_id, t.tid),
                )
            )

        dwell_tracker.cleanup_missing(camera_id, current_ids, timestamp)
        with self._tracks_lock:
            self._latest_tracks[camera_id] = snapshots
        return events

    def get_dwell_snapshot(self, camera_id: str, track_id: int, now: float) -> float:
        tracker = self._dwell_trackers.get(camera_id)
        return 0.0 if tracker is None else tracker.get_dwell_time(camera_id, track_id, now)

    def get_latest_tracks(self, camera_id: str) -> list[TrackSnapshot]:
        """給 mosaic_server 用：這支攝影機最近一輪偵測到的所有 track（含框位置、是否在區內、停留秒數）。"""
        with self._tracks_lock:
            return list(self._latest_tracks.get(camera_id, []))
