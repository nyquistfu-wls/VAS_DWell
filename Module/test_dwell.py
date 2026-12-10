#!/usr/bin/env python3
# dwell.py 的 pytest 單元測試。純邏輯測試，不需要攝影機/GPU。
#
# 執行: python -m pytest test_dwell.py -v

from dwell import DwellTracker


def test_enter_and_reach_threshold_triggers_alarm():
    tracker = DwellTracker(dwell_threshold_sec=10.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    event = tracker.update("cam_01", 1, is_inside=True, timestamp=10.5)
    assert event is not None
    assert event.reason == "continuous"
    assert event.dwell_time >= 10.0


def test_alarm_not_repeated_after_triggered():
    tracker = DwellTracker(dwell_threshold_sec=10.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=10.5)  # 觸發
    event = tracker.update("cam_01", 1, is_inside=True, timestamp=15.0)
    assert event is None  # 不應重複觸發


def test_leaving_zone_resets_continuous_timer():
    tracker = DwellTracker(dwell_threshold_sec=10.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    tracker.update("cam_01", 1, is_inside=False, timestamp=5.0)  # 離開
    event = tracker.update("cam_01", 1, is_inside=True, timestamp=6.0)  # 重新進入
    assert event is None
    # 重新進入後要滿 10 秒才觸發：從 t=6.0 算，t=17.0 時已停留 11 秒 (>=10)。
    # 若計時器沒有正確歸零 (誤用了 t=0.0 的 enter_time)，dwell_time 會是 17.0 而非 11.0。
    event2 = tracker.update("cam_01", 1, is_inside=True, timestamp=17.0)
    assert event2 is not None
    assert 10.0 <= event2.dwell_time < 12.0  # 應該是從 t=6.0 重新算，非 t=0.0


def test_different_cameras_same_track_id_isolated():
    tracker = DwellTracker(dwell_threshold_sec=10.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    tracker.update("cam_02", 1, is_inside=True, timestamp=0.0)  # 不同路，同 track_id
    event1 = tracker.update("cam_01", 1, is_inside=True, timestamp=10.5)
    assert event1 is not None
    # cam_02 的計時應完全獨立，此時尚未觸發
    assert tracker.get_dwell_time("cam_02", 1, now=10.5) >= 10.0
    event2 = tracker.update("cam_02", 1, is_inside=True, timestamp=10.5)
    assert event2 is not None
    assert event2.camera_id == "cam_02"


def test_cleanup_missing_removes_stale_state_after_grace():
    tracker = DwellTracker(dwell_threshold_sec=10.0, occlusion_grace_sec=3.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    tracker.cleanup_missing("cam_01", current_track_ids=set(), now=0.5)  # 容忍期內，狀態還在
    assert tracker.get_dwell_time("cam_01", 1, now=0.5) > 0.0
    tracker.cleanup_missing("cam_01", current_track_ids=set(), now=20.0)  # 超過容忍期，真正清除
    assert tracker.get_dwell_time("cam_01", 1, now=20.0) == 0.0  # 狀態應已清除


def test_cleanup_missing_keeps_other_cameras():
    tracker = DwellTracker(dwell_threshold_sec=10.0, occlusion_grace_sec=0.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    tracker.update("cam_02", 1, is_inside=True, timestamp=0.0)
    tracker.cleanup_missing("cam_01", current_track_ids=set(), now=5.0)
    assert tracker.get_dwell_time("cam_01", 1, now=5.0) == 0.0
    assert tracker.get_dwell_time("cam_02", 1, now=5.0) == 5.0  # cam_02 不受影響


def test_repeated_enter_leave_each_starts_fresh():
    tracker = DwellTracker(dwell_threshold_sec=10.0, occlusion_grace_sec=0.0)
    for start in (0.0, 20.0, 40.0):
        tracker.update("cam_01", 1, is_inside=True, timestamp=start)
        event = tracker.update("cam_01", 1, is_inside=True, timestamp=start + 5.0)  # 未達門檻
        assert event is None
        tracker.update("cam_01", 1, is_inside=False, timestamp=start + 6.0)  # 離開，重置


def test_occlusion_within_grace_bridges_continuous_timer():
    """人形被短暫遮擋 (這一輪 YOLO/ByteTrack 完全沒回報這個 track_id)，容忍期內重新出現時
    連續計時應該從原本的 enter_time 繼續算，不會被容忍期間的消失打斷。"""
    tracker = DwellTracker(dwell_threshold_sec=10.0, occlusion_grace_sec=3.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    # 遮擋 2 秒 (小於 3 秒容忍期)：這段時間完全不會呼叫 update()，只有 cleanup_missing() 被呼叫。
    tracker.cleanup_missing("cam_01", current_track_ids=set(), now=2.0)
    assert tracker.get_dwell_time("cam_01", 1, now=2.0) > 0.0  # 狀態還在，沒被清掉
    # 重新出現，仍在區內：應該從 t=0.0 繼續算，t=10.5 時已停留 10.5 秒，達標觸發。
    event = tracker.update("cam_01", 1, is_inside=True, timestamp=10.5)
    assert event is not None
    assert 10.0 <= event.dwell_time < 11.0


def test_occlusion_beyond_grace_starts_fresh():
    """消失超過容忍期才真正視為離開，之後重新出現要重新計時。"""
    tracker = DwellTracker(dwell_threshold_sec=10.0, occlusion_grace_sec=3.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    tracker.cleanup_missing("cam_01", current_track_ids=set(), now=5.0)  # 超過 3 秒容忍期
    assert tracker.get_dwell_time("cam_01", 1, now=5.0) == 0.0  # 狀態已清除
    event = tracker.update("cam_01", 1, is_inside=True, timestamp=6.0)  # 視為全新的人
    assert event is None
    event2 = tracker.update("cam_01", 1, is_inside=True, timestamp=16.5)
    assert event2 is not None
    assert 10.0 <= event2.dwell_time < 11.0  # 從 t=6.0 重新算


def test_cumulative_threshold_triggers_without_continuous_streak():
    """連續停留永遠不夠久 (每次只進去 3 秒就離開)，但 60 秒窗口內累積超過 8 秒時仍應觸發累積警報。
    連續門檻 (10 秒) 全程不會達到，所以觸發的事件一定是 cumulative，不會是 continuous。"""
    tracker = DwellTracker(
        dwell_threshold_sec=10.0, cumulative_threshold_sec=8.0, cumulative_window_sec=60.0,
        occlusion_grace_sec=0.0,
    )
    events = []
    t = 0.0
    for _ in range(4):
        tracker.update("cam_01", 1, is_inside=True, timestamp=t)
        event = tracker.update("cam_01", 1, is_inside=True, timestamp=t + 3.0)
        if event is not None:
            events.append(event)
        tracker.update("cam_01", 1, is_inside=False, timestamp=t + 3.0)
        t += 5.0
    # 累積進區時間每輪 +3 秒，第 3 輪 (累積到 9 秒) 跨過 8 秒門檻，剛好觸發一次；
    # 之後 alarmed_cumulative 已設起來，第 4 輪不會再重複觸發。
    assert len(events) == 1
    assert events[0].reason == "cumulative"
    assert tracker.is_alarmed("cam_01", 1)


def test_cumulative_rearms_after_sliding_out_of_window():
    """累積時間隨滑動窗口老化掉到門檻以下後，應該可以重新觸發一次累積警報。"""
    tracker = DwellTracker(
        dwell_threshold_sec=100.0, cumulative_threshold_sec=5.0, cumulative_window_sec=10.0,
        occlusion_grace_sec=0.0,
    )
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    event = tracker.update("cam_01", 1, is_inside=True, timestamp=5.5)  # 累積 5.5 秒，觸發
    assert event is not None
    assert event.reason == "cumulative"
    tracker.update("cam_01", 1, is_inside=False, timestamp=6.0)
    # t=20：10 秒窗口已經把 [0,6] 這段滑出窗口，累積時間歸零，alarmed_cumulative 應該重新允許觸發。
    tracker.update("cam_01", 1, is_inside=True, timestamp=20.0)
    event2 = tracker.update("cam_01", 1, is_inside=True, timestamp=25.5)
    assert event2 is not None
    assert event2.reason == "cumulative"


def test_cumulative_disabled_by_default():
    """cumulative_threshold_sec 預設 None 時，停用累積規則，只有連續規則會觸發。"""
    tracker = DwellTracker(dwell_threshold_sec=100.0, occlusion_grace_sec=0.0)
    t = 0.0
    for _ in range(20):
        tracker.update("cam_01", 1, is_inside=True, timestamp=t)
        event = tracker.update("cam_01", 1, is_inside=True, timestamp=t + 3.0)
        assert event is None
        tracker.update("cam_01", 1, is_inside=False, timestamp=t + 3.0)
        t += 5.0
    assert not tracker.is_alarmed("cam_01", 1)
