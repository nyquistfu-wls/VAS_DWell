#!/usr/bin/env python3
# 停留計時判斷模組：以「攝影機」為單位判斷警戒區內是否有人形停留達門檻。
# 純邏輯，不依賴 cv2/YOLO/任何 I/O，可獨立單元測試 (見 test_dwell.py)。
#
# 規格 (2026-12-17 重新規劃)：每支攝影機各自一個 DwellTracker。每一輪偵測只回報「這支攝影機的警戒
# 多邊形內有沒有人形」(present)，不分是哪個人、哪個 track_id——熱影像同一個人常被拆成好幾個追蹤目標，
# 以 track 為單位計時會同一個人重複警報。兩種觸發條件任一滿足就算「同一個警報事件」，只報一次：
#   1. 連續 (continuous)：畫面有人不間斷達 dwell_threshold_sec 秒 (預設 3 秒)。
#   2. 累積 (cumulative，cumulative_threshold_sec=None 時停用)：最近 cumulative_window_sec 秒
#      (預設 60 秒) 內畫面有人的時間總和達 cumulative_threshold_sec 秒 (預設 5 秒)。
# 偵測短暫漏掉 (遮擋、追蹤中斷、漏幀) 不超過 occlusion_grace_sec 秒時視為人仍在，不中斷連續計時。
# 警報觸發後事件持續到畫面連續 clear_sec 秒 (預設 10 秒) 沒人才結束，結束時清空累積紀錄；之後
# 再有人出現才算新的警報事件。

from __future__ import annotations

from dataclasses import dataclass, field

DEFAULT_DWELL_SEC = 3.0
DEFAULT_CUMULATIVE_SEC = 5.0
DEFAULT_CUMULATIVE_WINDOW_SEC = 60.0
DEFAULT_OCCLUSION_GRACE_SEC = 1.0
DEFAULT_CLEAR_SEC = 10.0


@dataclass
class DwellEvent:
    camera_id: str
    track_id: int  # 觸發當下警戒區內的代表人形 (alarm.py 快照用來畫框)，事件本身是以攝影機為單位
    dwell_time: float  # 觸發當下的停留秒數 (連續觸發=連續秒數；累積觸發=窗口內累積秒數)
    timestamp: float
    reason: str = "continuous"  # "continuous" 或 "cumulative"，alarm.py 寫 log 時用來標示觸發原因


@dataclass
class _State:
    segment_start: float | None = None  # 目前這一段「畫面有人」從何時開始，None=目前沒人
    last_present: float | None = None  # 最後一次畫面有人的時間
    segments: list[tuple[float, float]] = field(default_factory=list)  # 已結束的有人區段
    alarmed: bool = False


class DwellTracker:
    def __init__(
        self,
        camera_id: str,
        dwell_threshold_sec: float = DEFAULT_DWELL_SEC,
        cumulative_threshold_sec: float | None = DEFAULT_CUMULATIVE_SEC,
        cumulative_window_sec: float = DEFAULT_CUMULATIVE_WINDOW_SEC,
        occlusion_grace_sec: float = DEFAULT_OCCLUSION_GRACE_SEC,
        clear_sec: float = DEFAULT_CLEAR_SEC,
    ):
        self.camera_id = camera_id
        self._threshold = dwell_threshold_sec
        self._cumulative_threshold = cumulative_threshold_sec
        self._cumulative_window = cumulative_window_sec
        self._grace = occlusion_grace_sec
        self._clear = clear_sec
        self._s = _State()

    def update(self, present: bool, timestamp: float, track_id: int | None = None) -> DwellEvent | None:
        """每一輪偵測呼叫一次。present=警戒區內至少有一個人形；track_id=其中一個代表人形 (給事件用)。
        回傳剛好觸發的 DwellEvent，或 None。"""
        s = self._s
        if present:
            if s.segment_start is not None and timestamp - s.last_present > self._grace:
                self._close_segment()
            if s.segment_start is None:
                s.segment_start = timestamp
            s.last_present = timestamp
        elif s.segment_start is not None and timestamp - s.last_present > self._grace:
            self._close_segment()

        if s.alarmed:
            if s.last_present is None or timestamp - s.last_present >= self._clear:
                self._s = _State()  # 畫面淨空夠久，事件結束，下次有人重新計
            return None

        if not present:
            return None
        continuous = self.continuous_time(timestamp)
        if continuous >= self._threshold:
            reason, dwell = "continuous", continuous
        elif self._cumulative_threshold is not None and self._cumulative(timestamp) >= self._cumulative_threshold:
            reason, dwell = "cumulative", self._cumulative(timestamp)
        else:
            return None
        s.alarmed = True
        return DwellEvent(
            camera_id=self.camera_id, track_id=-1 if track_id is None else track_id,
            dwell_time=dwell, timestamp=timestamp, reason=reason,
        )

    def _close_segment(self) -> None:
        s = self._s
        s.segments.append((s.segment_start, s.last_present))
        s.segment_start = None

    def _cumulative(self, now: float) -> float:
        s = self._s
        window_start = now - self._cumulative_window
        s.segments = [seg for seg in s.segments if seg[1] > window_start]
        total = sum(end - max(start, window_start) for start, end in s.segments)
        if s.segment_start is not None:
            total += now - max(s.segment_start, window_start)
        return total

    def continuous_time(self, now: float) -> float:
        """目前畫面連續有人的秒數 (含容忍期)，沒人時 0.0；給監看牆疊圖顯示用。"""
        s = self._s
        return 0.0 if s.segment_start is None else now - s.segment_start

    @property
    def alarmed(self) -> bool:
        """目前是否處於警報事件中 (觸發後到畫面淨空 clear_sec 秒為止)。"""
        return self._s.alarmed
