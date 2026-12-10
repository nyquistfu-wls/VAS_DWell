#!/usr/bin/env python3
# 停留計時判斷模組：根據「某人是否在警戒區內」的狀態序列，判斷是否已達到停留門檻。
# 純邏輯，不依賴 cv2/YOLO/任何 I/O，可獨立單元測試 (見 test_dwell.py)。
#
# 規格來源: MarkDown/VAS_DWell.md 第四節 / MarkDown/archive/dwell_py_開發指導方針.md（已封存原始規格稿）
#
# 內部狀態一律用 (camera_id, track_id) 複合 key：32 路混批推論時不同攝影機的 YOLO track_id
# 會重複編號，只用 track_id 當 key 會導致跨攝影機互相覆蓋。camera_id 在本專案中就是 RTSP URL
# 字串 (跟 IP_RTSP2.txt / DWell.json 的 key 一致)。
#
# 每支攝影機的停留門檻可能不同 (DWell.json 每路各自存 dwell_seconds/cumulative_seconds/...)，
# 所以正式運行時是「每支攝影機各自一個 DwellTracker 實例」，而不是全部攝影機共用一組門檻。
#
# 兩種獨立的觸發條件 (任一滿足就算警報，兩者各自有自己的「已觸發」旗標，不會互相影響)：
#   1. 連續 (continuous)：進入警戒區後不間斷停留達 dwell_threshold_sec 秒。
#   2. 累積 (cumulative，選填，cumulative_threshold_sec 為 None 時停用)：在最近
#      cumulative_window_sec 秒的滑動窗口內，「在警戒區內」的時間總和達 cumulative_threshold_sec 秒，
#      不要求連續——中途離開又回來、或下面說的追蹤短暫中斷，都還是算同一段累積。
#
# 人形短暫被遮擋、或攝影機/網路短暫斷線造成漏偵測幾幀時，YOLO/ByteTrack 那一輪可能完全沒回報這個
# track_id（不是 is_inside=False，是這個人根本沒出現在那一輪的偵測結果裡）。這種情況不會呼叫
# update()，只會呼叫 cleanup_missing()——如果沒有容忍機制，cleanup_missing() 會在消失的「當下那一
# 幀」就把狀態整個刪掉，連續/累積計時全部歸零，造成本來該觸發的停留反而因為遮擋/斷線幾百毫秒就測不到
# (False Negative，比誤報更糟，不會留下任何記錄讓人發現漏抓)。所以 cleanup_missing() 改成「容忍
# occlusion_grace_sec 秒」才真正清除狀態：這段容忍期內 last_seen 不會更新、current_segment_start
# 也不會被關閉，等 track_id 重新出現時 (多半是 ByteTrack 自己内部的 lost-track 緩衝把同一個 track_id
# 接回來) update() 會直接從原本的 enter_time 繼續算，容忍期間完全無感；只有真的消失超過容忍時間才會
# 當作這個人已經離開視野，清除狀態讓下次出現視為全新的人。

from __future__ import annotations

from dataclasses import dataclass, field

DEFAULT_CUMULATIVE_WINDOW_SEC = 60.0
DEFAULT_OCCLUSION_GRACE_SEC = 3.0


@dataclass
class DwellState:
    current_segment_start: float | None = None  # 目前這一段連續「在區內」從何時開始，None=目前不在區內
    segments: list[tuple[float, float]] = field(default_factory=list)  # 已結束的「在區內」區段，供累積計算
    last_seen: float = 0.0  # 這個 track 最後一次被看到的時間 (不論在不在區內)，給 occlusion 容忍期用
    alarmed_continuous: bool = False
    alarmed_cumulative: bool = False


@dataclass
class DwellEvent:
    camera_id: str
    track_id: int
    dwell_time: float  # 觸發當下的停留秒數 (連續觸發=連續秒數；累積觸發=窗口內累積秒數)
    timestamp: float
    reason: str = "continuous"  # "continuous" 或 "cumulative"，alarm.py 寫 log 時用來標示觸發原因


class DwellTracker:
    def __init__(
        self,
        dwell_threshold_sec: float = 10.0,
        cumulative_threshold_sec: float | None = None,
        cumulative_window_sec: float = DEFAULT_CUMULATIVE_WINDOW_SEC,
        occlusion_grace_sec: float = DEFAULT_OCCLUSION_GRACE_SEC,
    ):
        self._threshold = dwell_threshold_sec
        self._cumulative_threshold = cumulative_threshold_sec
        self._cumulative_window = cumulative_window_sec
        self._occlusion_grace = occlusion_grace_sec
        self._state: dict[tuple[str, int], DwellState] = {}

    def update(
        self, camera_id: str, track_id: int, is_inside: bool, timestamp: float
    ) -> DwellEvent | None:
        """每次有新的偵測結果時呼叫一次 (track 這一輪確實出現，不論在不在區內)，
        回傳剛好觸發的 DwellEvent (連續或累積兩者之一)，或 None。"""
        key = (camera_id, track_id)
        state = self._state.get(key)
        if state is None:
            state = DwellState()
            self._state[key] = state
        state.last_seen = timestamp

        if is_inside:
            if state.current_segment_start is None:
                state.current_segment_start = timestamp  # 新進入一段連續在區內的區間
        else:
            if state.current_segment_start is not None:
                state.segments.append((state.current_segment_start, timestamp))
                state.current_segment_start = None
            state.alarmed_continuous = False  # 離開警戒區，下次重新進入可以再次觸發「連續」門檻

        continuous = 0.0 if state.current_segment_start is None else timestamp - state.current_segment_start

        # 滑動窗口：只保留窗口內還有重疊的區段，避免 segments 無限累積 (長時間存在的 track 記憶體洩漏)。
        window_start = timestamp - self._cumulative_window
        state.segments = [seg for seg in state.segments if seg[1] > window_start]
        cumulative = sum(min(end, timestamp) - max(start, window_start) for start, end in state.segments)
        if state.current_segment_start is not None:
            cumulative += timestamp - max(state.current_segment_start, window_start)

        event: DwellEvent | None = None
        if not state.alarmed_continuous and continuous >= self._threshold:
            state.alarmed_continuous = True
            event = DwellEvent(
                camera_id=camera_id, track_id=track_id, dwell_time=continuous, timestamp=timestamp,
                reason="continuous",
            )

        if self._cumulative_threshold is not None:
            if cumulative >= self._cumulative_threshold:
                if not state.alarmed_cumulative:
                    state.alarmed_cumulative = True
                    # 連續/累積剛好同一輪一起達標時，只回報「連續」這一個事件就好，不疊兩次警報；
                    # 累積的「已觸發」旗標仍照常設起來，避免之後重複觸發。
                    if event is None:
                        event = DwellEvent(
                            camera_id=camera_id, track_id=track_id, dwell_time=cumulative,
                            timestamp=timestamp, reason="cumulative",
                        )
            else:
                state.alarmed_cumulative = False  # 累積秒數隨滑動窗口降回門檻以下，重新允許下次再觸發

        return event

    def cleanup_missing(self, camera_id: str, current_track_ids: set[int], now: float) -> None:
        """每個 frame 處理完後呼叫，清掉「真的已經消失超過容忍時間」的 track 狀態。

        跟 update() 不同：這裡不會對還在容忍期內的 track 做任何事 (不關閉 current_segment_start、
        不更新 last_seen)，讓它重新出現時能從原本的 enter_time 繼續算，達到容忍短暫遮擋/斷線的效果。
        """
        stale_keys = [
            key
            for key, state in self._state.items()
            if key[0] == camera_id
            and key[1] not in current_track_ids
            and now - state.last_seen > self._occlusion_grace
        ]
        for key in stale_keys:
            del self._state[key]

    def get_dwell_time(self, camera_id: str, track_id: int, now: float) -> float:
        """查詢目前「連續」停留秒數，供除錯/視覺化使用；不在區內 (或查無資料) 回傳 0.0。"""
        state = self._state.get((camera_id, track_id))
        if state is None or state.current_segment_start is None:
            return 0.0
        return now - state.current_segment_start

    def is_alarmed(self, camera_id: str, track_id: int) -> bool:
        """查詢這個 track 目前是否處於警報狀態 (連續或累積任一已觸發)，供視覺化標示用。"""
        state = self._state.get((camera_id, track_id))
        return state is not None and (state.alarmed_continuous or state.alarmed_cumulative)
