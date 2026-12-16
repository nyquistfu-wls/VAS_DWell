# 整合到既有應用程式（電子圍籬 / 32 路監控）

既有架構（整合前請先讀專案程式確認實際名稱）：
- ONVIF 子碼流直拉、8 FPS、640x360、YOLOv8n + ByteTrack（`model.track()`）batch 推論
- `rtsp_loader.py`（`split(":", 1)` 處理密碼含冒號）、`rtsp.txt`、`zooms.txt`（多邊形、熱重載）
- `dwell.py`：`DwellTracker`，鍵為 `(camera_id, track_id)`，`alarmed` 旗標去重，純邏輯無 cv2
- `mosaic_server.py`：Flask MJPEG 8x4 馬賽克

## 建議整合方式
1. **攝影機類型標記**：在 `rtsp.txt`（或設定檔）為每路加 `type=thermal|visible`，
   或啟動時抽一幀用 `run_thermal.is_thermal()` 自動判斷（灰階飽和度 < 15）。
2. **推論分流**：可見光照舊進 YOLO batch；熱像通道改呼叫
   `ThermalPersonDetector.detect(frame)`（CPU、每幀約數毫秒，不佔 GPU batch）。
3. **追蹤**：熱像用 `SimpleTracker` 產生 track_id；輸出轉成與 YOLO 相同的結構
   `(camera_id, track_id, box, cls="person")`，後續共用同一套 `DwellTracker` 與警戒區邏輯。
   - 此時 `thermal_alarm.AlarmManager` 可不用，改由既有警報路徑處理；
     或保留它的快照 / CSV 功能作為熱像專屬紀錄。
4. **座標系**：熱像縮到 640x480 處理；`zooms.txt` 中熱像通道的多邊形需以 640x480 標註
   （與可見光 640x360 不同），或在載入時依各路實際解析度換算。
5. **馬賽克顯示**：熱像幀灰階轉 BGR 後 resize 進格子；疊框用 `thermal_alarm.draw()` 或既有繪圖函式。
6. **警報輸出**：`on_alarm(cam, track, zone)` callback 接既有 DO / 蜂鳴器 / EVO 事件。
7. **測試**：`tests/test_thermal_detector.py` 併入專案 pytest；
   新增案例時以現場截圖存成 fixture。

## 最小整合範例
```python
from thermal_detector import ThermalPersonDetector, DetectorConfig
from thermal_alarm import SimpleTracker

det = ThermalPersonDetector(DetectorConfig())
trackers: dict[str, SimpleTracker] = {}

def process_thermal(cam_id: str, frame) -> list[tuple[str, int, tuple[int, int, int, int]]]:
    frame = cv2.resize(frame, (640, 480), interpolation=cv2.INTER_AREA)
    trk = trackers.setdefault(cam_id, SimpleTracker(confirm_frames=3))
    tracks = trk.update(det.detect(frame))
    return [(cam_id, t.tid, t.det.box) for t in tracks]   # 交給 DwellTracker / 區域判斷
```

## 注意
- track_id 命名空間：熱像 SimpleTracker 的 id 從 1 起算，與 ByteTrack 可能重疊，
  但 `DwellTracker` 以 `(camera_id, track_id)` 為鍵，不同攝影機不衝突。
- 熱像通道 FPS 可能較低（9 FPS 常見），`confirm_frames` / `max_miss` 依實際 FPS 調整。
