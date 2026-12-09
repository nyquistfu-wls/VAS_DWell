#!/usr/bin/env python3
# 每支攝影機一個背景執行緒：連線 RTSP substream，以節流的 target_fps 讀取畫面，
# 丟進共用 frame_queue 給 batch_inference_loop 消費。
#
# 規格來源: MarkDown/VAS_DWell.md 第二、三節
# - CAP_PROP_BUFFERSIZE = 1 避免 OpenCV 內部累積延遲幀
# - 斷線重連加 2-5 秒隨機延遲，避免多路攝影機同時斷線時重連風暴
# - 佇列滿了就丟掉最舊的一筆再塞新的，維持近即時性，不讓抓幀執行緒被下游拖慢而卡住

from __future__ import annotations

import os
import queue
import random
import threading
import time

import cv2

# stimeout (微秒) 限制連線逾時，避免攝影機斷線/不可達時 cv2.VideoCapture() 卡住整個重連迴圈
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp|stimeout;5000000")

RECONNECT_DELAY_RANGE = (2.0, 5.0)


class CameraReader:
    def __init__(self, camera_id: str, frame_queue: "queue.Queue", target_fps: float = 8.0):
        if target_fps <= 0:
            raise ValueError(f"target_fps 必須大於 0，收到 {target_fps}")
        self.camera_id = camera_id
        self._queue = frame_queue
        self._interval = 1.0 / target_fps
        self._running = False
        self._thread: threading.Thread | None = None
        self.connected = False
        self.last_error: str | None = None
        self._latest_lock = threading.Lock()
        self._latest_frame = None  # 供 mosaic_server 這類「只看最新一張、不消耗佇列」的用途

    def start(self) -> "CameraReader":
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name=f"camera_reader:{self.camera_id}"
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        while self._running:
            cap = cv2.VideoCapture(self.camera_id, cv2.CAP_FFMPEG)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

            if not cap.isOpened():
                self.connected = False
                self.last_error = "無法開啟串流"
                cap.release()
                self._sleep_before_reconnect()
                continue

            self.connected = True
            self.last_error = None
            next_tick = time.monotonic()

            while self._running:
                ok, frame = cap.read()
                if not ok:
                    self.connected = False
                    self.last_error = "讀取影格失敗"
                    break

                self._enqueue(frame)

                next_tick += self._interval
                delay = next_tick - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                else:
                    next_tick = time.monotonic()  # 已落後節流目標，重新起算避免瘋狂補幀

            cap.release()
            if self._running:
                self._sleep_before_reconnect()

    def _sleep_before_reconnect(self) -> None:
        time.sleep(random.uniform(*RECONNECT_DELAY_RANGE))

    @property
    def latest_frame(self):
        with self._latest_lock:
            return self._latest_frame

    def _enqueue(self, frame) -> None:
        with self._latest_lock:
            self._latest_frame = frame
        item = (self.camera_id, time.time(), frame)
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            try:
                self._queue.get_nowait()  # 丟掉最舊的一筆
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                pass  # 極端情況：讓這一幀直接消失，優先保持佇列不卡死


class CameraReaderPool:
    """管理多支攝影機的 CameraReader，統一啟動/停止，共用同一個 frame_queue。"""

    def __init__(self, camera_ids: list[str], target_fps: float = 8.0, queue_maxsize: int = 64):
        self.frame_queue: "queue.Queue" = queue.Queue(maxsize=queue_maxsize)
        self._readers = {
            cid: CameraReader(cid, self.frame_queue, target_fps=target_fps) for cid in camera_ids
        }

    def start(self) -> None:
        for reader in self._readers.values():
            reader.start()

    def stop(self) -> None:
        for reader in self._readers.values():
            reader.stop()

    def status(self) -> dict[str, dict]:
        return {
            cid: {"connected": r.connected, "last_error": r.last_error}
            for cid, r in self._readers.items()
        }

    @property
    def readers(self) -> dict[str, CameraReader]:
        return self._readers
