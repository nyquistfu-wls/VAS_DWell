#!/usr/bin/env python3
# dwell.py 的 pytest 單元測試。純邏輯測試，不需要攝影機/GPU。
#
# 執行: python -m pytest test_dwell.py -v

from dwell import DwellTracker

STEP = 0.125  # 8 FPS


def _feed(tracker, start, end, present, track_id=1):
    """從 start 到 end (不含) 每 STEP 秒餵一次同樣的 present，回傳期間觸發的所有事件。"""
    events, t = [], start
    while t < end - 1e-9:
        e = tracker.update(present, t, track_id if present else None)
        if e:
            events.append(e)
        t += STEP
    return events


def test_continuous_presence_triggers_at_threshold():
    tr = DwellTracker("cam", dwell_threshold_sec=3.0, cumulative_threshold_sec=None)
    events = _feed(tr, 0.0, 4.0, True)
    assert len(events) == 1
    assert events[0].reason == "continuous"
    assert 3.0 <= events[0].dwell_time < 3.2
    assert events[0].camera_id == "cam"


def test_short_presence_does_not_trigger():
    tr = DwellTracker("cam", dwell_threshold_sec=3.0, cumulative_threshold_sec=5.0)
    assert _feed(tr, 0.0, 2.5, True) == []
    assert _feed(tr, 2.5, 20.0, False) == []


def test_different_track_ids_count_as_same_presence():
    # 熱影像同一個人被拆成多個 track：track_id 一直換，仍是同一段連續有人
    tr = DwellTracker("cam", dwell_threshold_sec=3.0, cumulative_threshold_sec=None)
    events = []
    for i, t in enumerate(x * STEP for x in range(32)):
        e = tr.update(True, t, track_id=i // 4)
        if e:
            events.append(e)
    assert len(events) == 1 and events[0].reason == "continuous"


def test_brief_gap_within_grace_keeps_continuous():
    tr = DwellTracker("cam", dwell_threshold_sec=3.0, cumulative_threshold_sec=None, occlusion_grace_sec=1.0)
    assert _feed(tr, 0.0, 2.0, True) == []
    assert _feed(tr, 2.0, 2.75, False) == []  # 漏偵測 0.75 秒
    events = _feed(tr, 2.75, 3.5, True)
    assert len(events) == 1 and events[0].reason == "continuous"


def test_gap_longer_than_grace_restarts_continuous():
    tr = DwellTracker("cam", dwell_threshold_sec=3.0, cumulative_threshold_sec=None, occlusion_grace_sec=1.0)
    _feed(tr, 0.0, 2.0, True)
    _feed(tr, 2.0, 4.0, False)
    assert _feed(tr, 4.0, 6.0, True) == []  # 重新從 4 秒起算，2 秒不夠


def test_cumulative_triggers_across_separate_visits():
    tr = DwellTracker("cam", dwell_threshold_sec=3.0, cumulative_threshold_sec=5.0, cumulative_window_sec=60.0)
    events = []
    for k in range(3):  # 每次出現 2 秒、離開 5 秒
        events += _feed(tr, k * 7.0, k * 7.0 + 2.0, True)
        events += _feed(tr, k * 7.0 + 2.0, k * 7.0 + 7.0, False)
    assert len(events) == 1
    assert events[0].reason == "cumulative"
    assert events[0].dwell_time >= 5.0


def test_cumulative_window_ages_out_old_presence():
    tr = DwellTracker("cam", dwell_threshold_sec=3.0, cumulative_threshold_sec=5.0, cumulative_window_sec=10.0)
    events = []
    for k in range(4):  # 每 8 秒出現 2 秒：10 秒窗口內最多約 4 秒，永遠到不了 5 秒
        events += _feed(tr, k * 8.0, k * 8.0 + 2.0, True)
        events += _feed(tr, k * 8.0 + 2.0, k * 8.0 + 8.0, False)
    assert events == []


def test_cumulative_can_be_disabled():
    tr = DwellTracker("cam", dwell_threshold_sec=3.0, cumulative_threshold_sec=None)
    events = []
    for k in range(5):
        events += _feed(tr, k * 4.0, k * 4.0 + 2.0, True)
        events += _feed(tr, k * 4.0 + 2.0, k * 4.0 + 4.0, False)
    assert events == []


def test_continuous_and_cumulative_report_one_event():
    # 一直有人：3 秒連續觸發後，累積到 5 秒也不再報第二次
    tr = DwellTracker("cam", dwell_threshold_sec=3.0, cumulative_threshold_sec=5.0)
    events = _feed(tr, 0.0, 30.0, True)
    assert len(events) == 1 and events[0].reason == "continuous"
    assert tr.alarmed


def test_event_ends_after_clear_then_new_alarm():
    tr = DwellTracker("cam", dwell_threshold_sec=3.0, cumulative_threshold_sec=5.0, clear_sec=10.0)
    assert len(_feed(tr, 0.0, 4.0, True)) == 1
    assert _feed(tr, 4.0, 9.0, False) == []  # 淨空 5 秒，事件尚未結束
    assert _feed(tr, 9.0, 13.0, True) == []  # 同一事件，不再報
    assert _feed(tr, 13.0, 24.0, False) == []  # 淨空 11 秒，事件結束
    assert not tr.alarmed
    events = _feed(tr, 24.0, 28.0, True)
    assert len(events) == 1 and events[0].reason == "continuous"  # 新事件


def test_cumulative_reset_after_event_ends():
    tr = DwellTracker("cam", dwell_threshold_sec=3.0, cumulative_threshold_sec=5.0, clear_sec=10.0)
    _feed(tr, 0.0, 4.0, True)  # 觸發
    _feed(tr, 4.0, 15.0, False)  # 事件結束，累積清空
    assert _feed(tr, 15.0, 17.0, True) == []  # 若沒清空，4+2=6 秒會馬上觸發累積


def test_continuous_time_reports_current_presence():
    tr = DwellTracker("cam", dwell_threshold_sec=3.0)
    _feed(tr, 0.0, 2.0, True)
    assert 1.8 <= tr.continuous_time(1.875) <= 1.9
    _feed(tr, 2.0, 5.0, False)
    assert tr.continuous_time(5.0) == 0.0


def test_event_carries_representative_track_id():
    tr = DwellTracker("cam", dwell_threshold_sec=3.0)
    events = _feed(tr, 0.0, 4.0, True, track_id=7)
    assert events[0].track_id == 7
