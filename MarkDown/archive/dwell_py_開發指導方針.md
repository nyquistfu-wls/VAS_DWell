> **已封存**：本文件是 `dwell.py` 開發前的原始規格稿，內容已整合進
> [../VAS_DWell.md](../VAS_DWell.md) 第四節並隨實作調整（例如判斷點改成重心、不是腳底中心點）。
> `Module/dwell.py` 與 `Module/test_dwell.py` 是實際程式碼與測試，優先以那兩個檔案為準。
> 僅保留作歷史參考，不再更新。

# dwell.py 開發指導方針

本文件定義 `dwell.py`（停留計時判斷模組）的職責範圍、介面設計、資料結構與實作規範，
確保此模組可獨立開發、獨立測試，並能無縫嵌入 32 路電子圍籬分析主程式。

---

## 一、模組職責（單一職責原則）

`dwell.py` **只負責一件事**：根據「某人是否在警戒區內」的狀態序列，判斷是否已連續停留達門檻秒數。

**不屬於本模組職責（由其他模組處理）：**

| 職責 | 對應模組 |
|---|---|
| 影像讀取、解碼 | `camera_reader.py` |
| YOLO推論、取得bounding box | `detector.py` / batch_inference模組 |
| 多邊形頂點載入 | `zone_loader.py`（讀取 zooms.txt） |
| 幾何判斷（點是否在多邊形內） | `geometry.py` 或直接用 `cv2.pointPolygonTest` |
| 警報通知、EVO事件回寫 | `alarm.py` |

這樣切分的好處：`dwell.py` 不依賴 cv2、不依賴 YOLO、不依賴任何影像處理套件，**可以純邏輯做單元測試**，不需要真的跑攝影機或GPU。

---

## 二、對外介面設計

### 建議的類別介面

```python
class DwellTracker:
    def __init__(self, dwell_threshold_sec: float = 10.0):
        ...

    def update(self, camera_id: str, track_id: int, is_inside: bool, timestamp: float) -> DwellEvent | None:
        """
        每次有新的偵測結果時呼叫一次。
        回傳 DwellEvent（若剛好觸發警報）或 None（尚未觸發）。
        """
        ...

    def cleanup_missing(self, camera_id: str, current_track_ids: set[int]) -> None:
        """
        每個frame處理完後呼叫，清除該路畫面中已消失的track_id計時。
        """
        ...

    def get_dwell_time(self, camera_id: str, track_id: int, now: float) -> float:
        """查詢目前某人已停留秒數，供除錯/視覺化使用"""
        ...
```

### 為什麼用「複合Key」而非單一track_id

32路混批推論時，不同攝影機的YOLO track_id **會重複編號**（例如cam_01和cam_02都可能出現track_id=3）。

**規範：內部儲存一律用 `(camera_id, track_id)` 作為key**，不可只用track_id。

```python
# 內部狀態結構
self._state: dict[tuple[str, int], DwellState] = {}
```

---

## 三、核心資料結構

```python
from dataclasses import dataclass

@dataclass
class DwellState:
    enter_time: float      # 進入警戒區的時間戳記
    alarmed: bool = False  # 是否已觸發過警報（防重複）

@dataclass
class DwellEvent:
    camera_id: str
    track_id: int
    dwell_time: float      # 觸發當下的停留秒數
    timestamp: float       # 觸發時間戳記
```

**規範重點：**
- 一律用 `time.time()` 時間戳記差值計算停留秒數，**不可用幀數累加**（32路FPS不穩定，幀數換算秒數會失準）
- `DwellEvent` 只回傳「剛好跨過門檻的那一刻」，不要每個frame都重複回傳同一個事件（由 `alarmed` 旗標控制）

---

## 四、狀態轉移規則（務必逐一實作＋測試）

| 情境 | 預期行為 |
|---|---|
| 首次偵測到某人在區域內 | 建立新狀態，記錄 `enter_time`，`alarmed=False` |
| 持續在區域內，尚未達門檻 | 不觸發事件，狀態維持 |
| 持續在區域內，剛好達到/超過門檻，且尚未alarmed | 觸發`DwellEvent`，標記 `alarmed=True` |
| 已alarmed，持續停留 | 不再重複觸發，狀態維持 |
| 從區域內離開 | **立即清除該key的狀態**（下次進入視為全新事件，重新計時） |
| track_id消失（人離開畫面或追蹤中斷） | 清除該key的狀態 |
| 同一人反覆「進入→離開→進入」 | 每次進入都是全新計時，不可延續前次的enter_time |

**這是最容易寫錯的地方**：務必確保「離開」與「消失」都會清空狀態，否則會有計時器洩漏（記憶體持續增長）或誤觸發（用舊的enter_time誤判已停留很久）。

---

## 五、實作規範

### 1. 型別提示（Type Hints）

依你既有的Python開發風格（模組化、SRP、type hints），`dwell.py` 全程使用型別提示：

```python
def update(
    self,
    camera_id: str,
    track_id: int,
    is_inside: bool,
    timestamp: float
) -> DwellEvent | None:
```

### 2. 不做I/O、不做print

`dwell.py` 內部**不應該直接print警報訊息或呼叫通知API**。應該只回傳 `DwellEvent`，由呼叫端（主程式或`alarm.py`）決定要怎麼處理（print、寫入EVO、推播等）。這樣才能保持模組單純、可測試。

### 3. Thread Safety（因應32路多執行緒環境）

主程式架構是「32個camera_reader執行緒 + 單一batch_inference_loop」，但 `dwell.py` 的 `update()` 預期只會被 **batch_inference_loop這單一執行緒**呼叫（因為停留判斷是在解析YOLO batch結果時做的），理論上不需要額外加鎖。

**但仍建議**：若未來架構改成多個推論worker平行處理不同camera group，`DwellTracker`內部字典操作需要加 `threading.Lock`，先在設計上保留這個彈性（例如把狀態存取包成private method，方便之後包鎖）。

### 4. 避免記憶體洩漏

`cleanup_missing()` 必須在**每個camera每次frame處理完**都呼叫，傳入該frame實際偵測到的所有track_id，讓DwellTracker自動清除已消失的人。這是長時間運行（7x24監控）不會累積記憶體垃圾的關鍵。

---

## 六、單元測試指導（建議用pytest）

`dwell.py` 因為不依賴cv2/YOLO，應該要能寫完整的純邏輯單元測試。建議至少涵蓋：

```python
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
    event2 = tracker.update("cam_01", 1, is_inside=True, timestamp=15.5)
    assert event2.dwell_time < 10.5  # 應該是從timestamp=6.0重新算，非0.0

def test_different_cameras_same_track_id_isolated():
    tracker = DwellTracker(dwell_threshold_sec=10.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    tracker.update("cam_02", 1, is_inside=True, timestamp=0.0)  # 不同路，同track_id
    event1 = tracker.update("cam_01", 1, is_inside=True, timestamp=10.5)
    assert event1 is not None
    # cam_02的計時應完全獨立，此時查詢應各自正確

def test_cleanup_missing_removes_stale_state():
    tracker = DwellTracker(dwell_threshold_sec=10.0)
    tracker.update("cam_01", 1, is_inside=True, timestamp=0.0)
    tracker.cleanup_missing("cam_01", current_track_ids=set())  # track_id=1已消失
    assert tracker.get_dwell_time("cam_01", 1, now=20.0) == 0.0  # 狀態應已清除
```

---

## 七、與主程式的整合方式（呼叫端範例）

```python
from dwell import DwellTracker

dwell_tracker = DwellTracker(dwell_threshold_sec=10.0)

def process_camera_result(camera_id, boxes, timestamp, fence_polygon):
    current_ids = set()
    for i in range(len(boxes)):
        if int(boxes.cls[i]) != 0:
            continue
        track_id = int(boxes.id[i])
        current_ids.add(track_id)

        x1, y1, x2, y2 = boxes.xyxy[i].tolist()
        foot_point = ((x1 + x2) / 2, y2)
        inside = cv2.pointPolygonTest(fence_polygon, foot_point, False) >= 0

        event = dwell_tracker.update(camera_id, track_id, inside, timestamp)
        if event:
            alarm.trigger(event)  # 交給alarm.py處理通知

    dwell_tracker.cleanup_missing(camera_id, current_ids)
```

---

## 八、待確認事項

| # | 問題 | 建議 |
|---|---|---|
| 1 | 門檻秒數是否需要每路camera可各自不同 | 若需要，`DwellTracker.__init__` 改為接受 `dict[camera_id, threshold]`，或在`update()`時傳入該路的threshold |
| 2 | 是否需要「離開後短暫消失又出現」的容錯（例如遮擋0.5秒不算離開） | 目前規則是「離開立即歸零」，若要容錯需加入"grace period"邏輯，建議先跑通基本版，再依實測誤報率決定是否加這層 |
| 3 | DwellEvent觸發後，狀態要不要保留（避免同一人一直停留卻查不到已停留多久） | 目前規範是觸發後仍保留狀態（`alarmed=True`但enter_time不變），讓`get_dwell_time`仍可查詢正確累計秒數 |

---

## 九、檔案清單建議

```
project/
├── dwell.py          # 本文件規範的核心模組
├── test_dwell.py      # 對應的pytest單元測試
├── zone_loader.py     # 讀取zooms.txt
├── camera_reader.py   # 抓幀執行緒
├── detector.py        # YOLO batch inference
├── alarm.py           # 警報通知/EVO事件回寫
└── main.py            # 組裝以上模組，啟動32路
```
