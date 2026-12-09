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
    assert event.dwell_time >= 10.0


def test_alarm_not_repeated_after_triggered():
    tracker = DwellTracker(dwell_threshold_sec=10.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=10.5)  # 觸發
    event = tracker.update("cam_01", 1, is_inside=True, timestamp=15.0)
    assert event is None  # 不應重複觸發


def test_leaving_zone_resets_timer():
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


def test_cleanup_missing_removes_stale_state():
    tracker = DwellTracker(dwell_threshold_sec=10.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    tracker.cleanup_missing("cam_01", current_track_ids=set())  # track_id=1 已消失
    assert tracker.get_dwell_time("cam_01", 1, now=20.0) == 0.0  # 狀態應已清除


def test_cleanup_missing_keeps_other_cameras():
    tracker = DwellTracker(dwell_threshold_sec=10.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    tracker.update("cam_02", 1, is_inside=True, timestamp=0.0)
    tracker.cleanup_missing("cam_01", current_track_ids=set())
    assert tracker.get_dwell_time("cam_01", 1, now=5.0) == 0.0
    assert tracker.get_dwell_time("cam_02", 1, now=5.0) == 5.0  # cam_02 不受影響


def test_repeated_enter_leave_each_starts_fresh():
    tracker = DwellTracker(dwell_threshold_sec=10.0)
    for start in (0.0, 20.0, 40.0):
        tracker.update("cam_01", 1, is_inside=True, timestamp=start)
        event = tracker.update("cam_01", 1, is_inside=True, timestamp=start + 5.0)  # 未達門檻
        assert event is None
        tracker.update("cam_01", 1, is_inside=False, timestamp=start + 6.0)  # 離開，重置
