#!/usr/bin/env python3
# 停留計時判斷模組：根據「某人是否在警戒區內」的狀態序列，判斷是否已連續停留達門檻秒數。
# 純邏輯，不依賴 cv2/YOLO/任何 I/O，可獨立單元測試 (見 test_dwell.py)。
#
# 規格來源: MarkDown/VAS_DWell.md 第四節 / MarkDown/archive/dwell_py_開發指導方針.md（已封存原始規格稿）
#
# 內部狀態一律用 (camera_id, track_id) 複合 key：32 路混批推論時不同攝影機的 YOLO track_id
# 會重複編號，只用 track_id 當 key 會導致跨攝影機互相覆蓋。camera_id 在本專案中就是 RTSP URL
# 字串 (跟 IP_RTSP2.txt / DWell.json 的 key 一致)。
#
# 每支攝影機的停留門檻秒數可能不同 (DWell.json 每路各自存 dwell_seconds)，所以正式運行時是
# 「每支攝影機各自一個 DwellTracker 實例」，而不是全部攝影機共用一個 threshold。

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class DwellState:
    enter_time: float
    alarmed: bool = False


@dataclass
class DwellEvent:
    camera_id: str
    track_id: int
    dwell_time: float
    timestamp: float


class DwellTracker:
    def __init__(self, dwell_threshold_sec: float = 10.0):
        self._threshold = dwell_threshold_sec
        self._state: dict[tuple[str, int], DwellState] = {}

    def update(
        self, camera_id: str, track_id: int, is_inside: bool, timestamp: float
    ) -> DwellEvent | None:
        """每次有新的偵測結果時呼叫一次，回傳 DwellEvent（剛好觸發）或 None。"""
        key = (camera_id, track_id)

        if not is_inside:
            # 離開警戒區：立即清除狀態，下次進入視為全新事件，重新計時。
            self._state.pop(key, None)
            return None

        state = self._state.get(key)
        if state is None:
            self._state[key] = DwellState(enter_time=timestamp)
            return None

        dwell_time = timestamp - state.enter_time
        if not state.alarmed and dwell_time >= self._threshold:
            state.alarmed = True
            return DwellEvent(
                camera_id=camera_id, track_id=track_id, dwell_time=dwell_time, timestamp=timestamp
            )
        return None

    def cleanup_missing(self, camera_id: str, current_track_ids: set[int]) -> None:
        """每個 frame 處理完後呼叫，清除該路畫面中已消失的 track_id 計時，避免記憶體洩漏。"""
        stale_keys = [
            key for key in self._state if key[0] == camera_id and key[1] not in current_track_ids
        ]
        for key in stale_keys:
            del self._state[key]

    def get_dwell_time(self, camera_id: str, track_id: int, now: float) -> float:
        """查詢目前某人已停留秒數，供除錯/視覺化使用；查無資料回傳 0.0。"""
        state = self._state.get((camera_id, track_id))
        if state is None:
            return 0.0
        return now - state.enter_time
