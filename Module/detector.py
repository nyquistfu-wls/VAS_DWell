#!/usr/bin/env python3
# 統一 batch inference：從共用 frame_queue 收集多路攝影機的畫面，組成一個 batch 丟進 YOLOv8n
# 做一次推論（GPU 效率），逐路解析結果餵進各自獨立的 dwell_tracker 判斷是否觸發警報。
#
# 規格來源: MarkDown/VAS_DWell.md 第二、四節
#
# 重要實作細節（規格文件沒寫、實測後才確定的設計）：
# ultralytics 的 model.track() 傳入一個 list of numpy frame 時，只有真正的「stream」來源
# （RTSP URL 字串、webcam index 等 LoadStreams 辨識得出來的來源）才會替 list 裡每個位置建立
# 獨立的 tracker；直接傳解碼後的 numpy frame list，ultralytics 內部只會建立「一個」共用 tracker
# 給全部影格用（實測 predictor.dataset.mode 不是 "stream"，所有 index 共用 predictor.trackers[0]），
# 32 路攝影機的人流會被混進同一個 tracker 的 ID 空間，dwell 判斷會整個錯亂。
#
# 因此本模組改成：用 model.predict()（純偵測，不含追蹤）做一次批次推論，
# 再對每一路攝影機各自維護一個獨立的 BYTETracker 實例（用 camera_id 當 key，不是 list 位置），
# 手動呼叫 tracker.update()——這就是 ultralytics 內部 on_predict_postprocess_end 對單一 stream
# 做的事，只是我們自己逐路呼叫，確保攝影機之間的追蹤身分完全不會互相污染。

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
from zone_loader import ZoneLoader

PERSON_CLASS_ID = 0
DEFAULT_MODEL_PATH = "yolov8n.pt"
DEFAULT_TRACKER_CFG = "bytetrack.yaml"
# ByteTrack 內部會自行用 track_high_thresh/track_low_thresh 做兩段篩選，
# 餵進去的偵測信心值門檻要放低，跟 ultralytics model.track() 內部的預設值一致 (見 detector.py 開發筆記)。
TRACK_INPUT_CONF = 0.1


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

        self._byte_trackers: dict[str, BYTETracker] = {}
        self._dwell_trackers: dict[str, DwellTracker] = {}
        # 記錄各路目前套用的停留門檻組合 (連續+累積+窗口+容忍秒數)，偵測熱重載時這幾個欄位是否變動。
        self._dwell_params: dict[str, tuple] = {}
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

    def sync_cameras(self) -> None:
        """依 zone_loader 目前的攝影機清單 (交集 active_camera_ids 範圍限制)，新增/移除各自獨立的
        byte/dwell tracker；既有攝影機若停留門檻熱重載後變了 (連續/累積/窗口/容忍秒數任一個)，
        也會換一個新門檻的 DwellTracker (會遺失該路目前進行中的計時狀態，這是換門檻本來就預期的副作用)。"""
        active = set(self.zone_loader.camera_ids())
        if self._active_camera_ids is not None:
            active &= self._active_camera_ids

        for cid in active - self._byte_trackers.keys():
            self._byte_trackers[cid] = _make_tracker()
            zone = self.zone_loader.get(cid)
            self._dwell_trackers[cid] = self._make_dwell_tracker(zone)
            self._dwell_params[cid] = self._dwell_params_of(zone)

        for cid in active & self._byte_trackers.keys():
            zone = self.zone_loader.get(cid)
            if zone is not None and self._dwell_params_of(zone) != self._dwell_params.get(cid):
                self._dwell_trackers[cid] = self._make_dwell_tracker(zone)
                self._dwell_params[cid] = self._dwell_params_of(zone)

        for cid in self._byte_trackers.keys() - active:
            del self._byte_trackers[cid]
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
        """收集這一輪 batch、跑一次推論、逐路更新追蹤/dwell 狀態，回傳這一輪觸發的事件。"""
        batch = self._collect_batch(frame_queue)
        if not batch:
            return []

        # 只處理有設定警戒區 (DWell.json 有資料) 的攝影機，其餘直接跳過，省下推論開銷。
        batch = [item for item in batch if item[0] in self._byte_trackers]
        if not batch:
            return []

        cids = [item[0] for item in batch]
        timestamps = [item[1] for item in batch]
        frames = [item[2] for item in batch]

        results = self.model.predict(
            frames, classes=[PERSON_CLASS_ID], conf=TRACK_INPUT_CONF, device=self.device, verbose=False
        )

        events: list[DwellEvent] = []
        for cid, ts, result in zip(cids, timestamps, results):
            events.extend(self._process_one(cid, ts, result))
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

    def get_dwell_snapshot(self, camera_id: str, track_id: int, now: float) -> float:
        tracker = self._dwell_trackers.get(camera_id)
        return 0.0 if tracker is None else tracker.get_dwell_time(camera_id, track_id, now)

    def get_latest_tracks(self, camera_id: str) -> list[TrackSnapshot]:
        """給 mosaic_server 用：這支攝影機最近一輪偵測到的所有 track（含框位置、是否在區內、停留秒數）。"""
        with self._tracks_lock:
            return list(self._latest_tracks.get(camera_id, []))
