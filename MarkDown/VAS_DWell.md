# VAS_DWell.py
## 電子圍籬人形駐留偵測系統

**狀態：第一階段（4 台攝影機）程式碼已完成初版，並用 `DWell.json` 裡的真實攝影機跑過端對端驗證**——
`camera_reader → frame_queue → 批次 YOLO 偵測 → 逐路 dwell 判斷 → alarm/mosaic` 整條 pipeline 連續跑
20 秒以上無例外，其中 2 支攝影機有真人被正確偵測並持續追蹤。開發機 (GTX 1660 Ti) 已裝 CUDA 版
torch，`--device cuda` 實測可正常用 GPU 跑推論。尚未驗證：真的觸發過一次 `DwellEvent` 警報（測試當下
沒人連續停留滿 5 秒在多邊形內）、正式 4060 Ti 機器上跟 EVO 同時運作的 GPU 資源競爭、32 路全量負載。
本文件整合 [電子圍籬分析.md](./電子圍籬分析.md)（整體架構）與 [dwell_py_開發指導方針.md](./dwell_py_開發指導方針.md)
（`dwell.py` 模組規格）兩份文件，作為本專案的總覽入口；細節規格與驗收用的 pytest 範例仍以那兩份文件為準。

**開發原則：先研究架構、經確認後才寫程式碼**；正式開發時**先以 4 台攝影機起步**驗證 dwell 邏輯與
串流穩定度，跑通後再逐步擴充到 32 路正式規模（見第八節）。

---

## 一、專案目標

利用 NVIDIA RTX 4060 Ti GPU 算力，對 **32 路 IP Camera** 進行即時人形偵測，判斷人形是否進入警戒
多邊形區域，**連續停留達 10 秒觸發警報**。與 Luxriot EVO VMS 同機部署，需避免資源衝突。

---

## 二、整體架構

```
32路 Camera (substream, 8FPS, ~640x360)
        │ ONVIF/RTSP 直接對 Camera 拉 substream（不經過 EVO 轉發）
        ▼
32個獨立執行緒 camera_reader
  - NVDEC 硬解、控制 8FPS、斷線重連（隨機延遲避免重連風暴）
        │ frame_queue（共用佇列）
        ▼
batch_inference_loop（單一 GPU worker 執行緒）
  - 收集 batch（最大 16 張或 125ms timeout）→ YOLOv8n model.predict()（純偵測）
  - 偵測結果逐路交給該路獨立的 BYTETracker（見第四節「實作發現」，不是 model.track()）
        │ 逐路解析結果
        ▼
dwell_tracker（每路獨立計時，key = camera_id + track_id）
  - 進入多邊形 → 記錄 enter_time
  - 停留 ≥10 秒 → 觸發 trigger_alarm（alarmed 旗標防重複）
  - 離開/消失 → 清除計時
        ▼
alarm.trigger()（print + 寫入 log/Alarm_log_{YYYY-MM-DD}.log 每日自動換檔 + 存快照
SnapShot/Alarm_{ip}_{YYYYMMDD_HHMMSS}.jpg + 呼叫 modbus_server.pulse_coil() 觸發 PLC/SCADA coil；
EVO 事件 API / 推播待補）

配置檔：DWell.json（每路多邊形座標，支援熱重載，沿用既有 DWell_Plot.py 輸出格式）
```

### 與 Luxriot EVO 共存策略（同機部署）

| 項目 | 決策 |
|---|---|
| 影像來源 | 直接 ONVIF 對 Camera 拉 **substream**，不經過 EVO 轉發；**本系統全程不使用主碼流(mainstream)**，mainstream 純粹是 Luxriot EVO 錄影專用的獨立串流，VAS_DWell 完全不觸碰 |
| 理由 | 避免「EVO 解碼→轉發→Python 再解碼」的雙重浪費；完全掌控 GPU 排程；不吃 EVO 的轉發負擔 |
| GPU 資源現況 | EVO 錄影 GPU 使用率 <30%（主要為 NVDEC/NVENC），與 YOLO 使用的 Compute 引擎理論上不衝突 |
| 風險 | 32 路 substream 額外拉流，需確認攝影機硬體是否支援雙串流同時輸出（mainstream 給 EVO + substream 給 Python） |
| 頻寬 | 同機/內網部署影響不大，主要壓力在攝影機端的雙串流編碼負擔 |
| 事件聯動 | 觸發警報後可呼叫 EVO API 寫入事件，達成雙邊整合（待補） |

### 核心運算資源估算

| 項目 | 估算值 |
|---|---|
| Substream 規格 | 640x360 或 704x480, H.264, ~512-1024kbps/路 |
| 總網路頻寬 | 32 路 × ~1Mbps ≈ 32Mbps |
| 總輸入幀率 | 32 路 × 8FPS = 256 frames/sec |
| YOLOv8n batch 推論(640輸入) | batch 16 張約 15-25ms（4060 Ti） |
| 理論處理上限 | 約 800 frames/sec，遠高於 256 frames/sec 需求 |
| 結論 | GPU 算力充足，瓶頸在 **32 路 RTSP 同時連線的解碼穩定度**，非推論本身 |

---

## 三、模組清單

| 檔案 | 職責 | 狀態 |
|---|---|---|
| `VAS_DWell.py`（專案根目錄） | 主程式：組裝以下模組、啟動 N 路（`--max-cameras` 控制，預設 4） | 已完成初版 |
| `Module/camera_reader.py` | 每路一個執行緒，抓幀、`CAP_PROP_BUFFERSIZE=1`、節流 FPS、斷線重連 | 已完成初版（已用真實攝影機驗證） |
| `Module/detector.py` | 批次 YOLO 偵測 + 每路獨立 `BYTETracker`（未用 `model.track()`，原因見下方新增小節） | 已完成初版（已用真實攝影機驗證） |
| `Module/dwell.py` | 停留計時判斷（核心邏輯，純邏輯不依賴 cv2/YOLO，見下方規格） | 已完成，7 個 pytest 全過 |
| `Module/zone_loader.py` | 讀取 `DWell.json`（key=RTSP URL），依實際 substream 解析度把正規化座標換算成像素座標，支援熱重載 | 已完成，已用真實 `DWell.json` 驗證 |
| `Module/alarm.py` | 警報通知：print + 寫入 `log/Alarm_log_{YYYY-MM-DD}.log`（`--log-dir` 可改目錄）+ 存快照到 `SnapShot/Alarm_{ip}_{YYYYMMDD_HHMMSS}.jpg`（`--snapshot-dir` 可改目錄，疊多邊形+觸發者 bbox）+ 呼叫 `modbus_server.pulse_coil()`，EVO 事件回寫留待之後 | 已完成（快照+modbus 版，2026-08-23 新增，尚未用真實觸發驗證） |
| `Module/modbus_server.py` | `VAS_DWell.py` 內建的 Modbus TCP Server（`pymodbus`），警報觸發時把該路 `modbus_address` 對應的 coil set 1、1 秒後自動 reset 0，供外部 PLC/SCADA 讀取 | 已完成（2026-08-23 新增，已用 `pymodbus.client` 端對端驗證 set/reset 行為，尚未接真實 PLC/SCADA） |
| `Module/mosaic_server.py` | 監看牆，每格 640x480（子碼流原始尺寸剛好相符時不 resize，避免失真；尺寸不同才縮放），網頁下拉選單可切換 2x2~6x6 顯示方式（`?grid=N` query string，超過目前啟動攝影機數的格子畫空白），疊圖警戒多邊形+即時停留秒數+警報時 45 度紅色網格閃爍，含 CPU/RAM/GPU 效能列，Flask + MJPEG，2FPS | 已完成（2026-08-23 依 `VAS_DWell_Update.md` 加下拉選單；格子尺寸一度改 320x240，同日依指示改回 640x480 並改成「原始尺寸相符就不 resize」，已用假資料驗證 2/3/6 格情境+Flask route+不同尺寸來源的 resize/copy 分支+確認不會污染 camera_reader 共用的原始影格緩衝區，尚未對實機多攝影機情境做視覺確認） |
| `Module/test_dwell.py` | `dwell.py` 的 pytest 單元測試 | 已完成，7 項全過 |
| `IP_RTSP2.txt`（專案根目錄） | **只有 `DWell_Plot.py` 用**，是畫多邊形時可選的攝影機清單；`VAS_DWell.py` 不會直接讀這個檔案 | 已存在 |
| `DWell.json`（專案根目錄） | **`VAS_DWell.py` 串流來源與警戒區資料的唯一來源**：key=RTSP URL 本身就是 camera_id 也是連線位址，value 含多邊形點位（正規化座標 0~1）/線條樣式/停留門檻/物件尺寸，沿用既有 `DWell_Plot.py` 輸出格式，不需要另一份獨立的攝影機清單 | 已有工具可產生（見第六節） |

**檔案配置**：跟 Luxriot API 那組腳本一樣的慣例——主程式 `VAS_DWell.py` 留在專案根目錄（跟
`VMS_Tools.py` 同一層），子功能模組都放進 `Module/`（`VAS_DWell.py` 開頭會把 `Module/` 加進
`sys.path` 再 import）。**`Module/` 目前同時裝著 Luxriot API 的 4 支腳本和 VAS_DWell 的 7 支模組**，
兩組互不 import、互不相關，只是共用同一個資料夾放子程式，命名不會衝突就沒特別分子目錄。設定檔
（`IP_RTSP2.txt`、`DWell.json`）跟其他專案設定檔一樣留在根目錄，執行時工作目錄要是根目錄。

其他規劃中的子模組：

- **抓幀模組**（`camera_reader`）：每個執行緒對應 `DWell.json` 一個 key（RTSP URL）；`cv2.CAP_PROP_BUFFERSIZE = 1` 避免累積延遲幀；斷線重連加 2-5 秒隨機延遲避免 32 路同時重連造成瞬間負載。若之後要自動探索攝影機 substream 網址（而非手動維護清單），可再評估沿用既有 ONVIF 模組（`ONVIFCamera_IP.py`），非第一階段必要項目。
- **監看牆**（`mosaic_server.py`，2026-08-23 依指示從原本規劃的 32 路 8x4 改成第一階段 2x2，同日再依
  `VAS_DWell_Update.md` 加上網格大小可選；格子尺寸一度改 320x240，同日稍後依指示改回 640x480 並改成
  「以子碼流不修改尺寸為主」）：畫面來源共用 `camera_reader` 已抓到的 frame（不新增額外 RTSP 連線），
  但**疊圖不是「純畫面監看」**——會讀 `zone_loader` 畫警戒多邊形、讀 `BatchInferenceLoop.get_latest_tracks()`
  幫每個追蹤中的人框選框並標示即時停留秒數（顏色隨接近門檻變化：綠→黃橘→紅=已觸發警報；框外的人只畫
  灰框、不顯示秒數）。每格固定 640x480，**子碼流原始尺寸剛好等於 640x480 時直接用該影格（`.copy()`，
  不 resize，不失真），只有原始尺寸不同時才 `cv2.resize` 縮放**——`.copy()` 是必要的：`frame` 是
  `camera_reader.latest_frame` 的參照，跟 `frame_queue` 裡還沒被 `batch_inference_loop` 消費的那份是
  同一個 numpy 陣列，若直接在上面畫多邊形/框線會污染到 YOLO 要拿去推論的那份影格（已用假資料測試
  驗證這個路徑不會動到原始緩衝區）。網頁上方有下拉選單可切換 2x2/3x3/4x4/5x5/6x6 顯示方式，選擇會
  改變 `<img>` 的 `src` 成 `/stream?grid=N`，讓 Flask 端重新用對應格數組 MJPEG（不用整頁重新整理）；
  `grid` 只決定要畫幾格，不影響 `camera_reader` 實際啟動了幾支攝影機（那由 `--max-cameras` 控制）——
  選的格數超過目前啟動的攝影機數時，多出來的格子畫純黑空格，不是錯誤。多邊形疊圖用正規化比例座標
  (`zone.polygon_px(CELL_W, CELL_H)`)，格子尺寸改變時比例自動維持，不需要另外換算。整體畫布尺寸隨
  `grid_n` 而變（例如 6x6 = 3840x(30+2880)，畫布相當大，需留意 2FPS 下的編碼負擔），上方狀態列寬度
  跟著畫布寬度延伸，顯示 CPU/RAM/GPU 使用率與 VRAM（`psutil` + `pynvml`，抓不到 GPU 時該欄顯示 N/A，
  不會讓頁面掛掉）。無訊號格（攝影機有設定但斷線）顯示「NO SIGNAL」；原始尺寸跟 640x480 不同時的
  `cv2.resize` 仍是直接縮放未做 letterbox，會扭曲長寬比（暫接受，見待辦）。
- **警報視覺提示**（2026-08-23 新增）：該路攝影機只要有任一追蹤中的人 `alarmed=True`，就在多邊形
  範圍內疊一層 45 度紅色交叉網格（間距 50px，`cv2.fillPoly` 算出多邊形遮罩、`bitwise_and` 跟網格線
  的遮罩取交集，只在多邊形內部畫，再用 `cv2.addWeighted` 半透明疊上去，不會擋住底下畫面內容、也不
  會動到 `camera_reader` 存的原始影格），每 0.5 秒閃爍一次（亮/暗各半秒，一次完整週期 1 秒）；同時
  在該格右上角顯示不閃爍的常駐「警報中」紅字，跟閃爍的網格互補（網格負責吸引注意力，常駐文字負責
  隨時能確認目前是否有警報）。**因為要讓 0.5 秒的閃爍週期真的看得出來在閃，`UPDATE_FPS` 從原本 32
  路構想的 1FPS 提高到 2FPS**——1 秒才更新一張的話，畫面只會隨機定格在亮或暗其中一種狀態，感覺不到
  閃爍。已注入假的 `alarmed=True` track 實測驗證：多邊形內網格正確裁切（不會畫出多邊形外）、blink
  開/關兩張畫面截圖比對確認網格會消失/出現、常駐文字維持不變。

---

## 四、dwell.py 模組規格（核心）

### 職責（單一職責原則）

**只負責一件事**：根據「某人是否在警戒區內」的狀態序列，判斷是否已連續停留達門檻秒數。不碰影像讀取、
YOLO 推論、多邊形頂點載入、幾何判斷、警報通知——這些都由呼叫端或其他模組處理，讓 `dwell.py` 可以純
邏輯做單元測試，不需要真的跑攝影機或 GPU。

### 對外介面

```python
class DwellTracker:
    def __init__(self, dwell_threshold_sec: float = 10.0): ...

    def update(
        self, camera_id: str, track_id: int, is_inside: bool, timestamp: float
    ) -> DwellEvent | None:
        """每次有新的偵測結果時呼叫一次，回傳 DwellEvent（剛好觸發）或 None。"""

    def cleanup_missing(self, camera_id: str, current_track_ids: set[int]) -> None:
        """每個 frame 處理完後呼叫，清除該路畫面中已消失的 track_id 計時。"""

    def get_dwell_time(self, camera_id: str, track_id: int, now: float) -> float:
        """查詢目前某人已停留秒數，供除錯/視覺化使用。"""
```

內部狀態一律用 **`(camera_id, track_id)` 複合 key**，不可只用 `track_id`——32 路混批推論時不同攝影機的
YOLO track_id 會重複編號。本專案的 `camera_id` 實際傳入值就是 `DWell.json` 的 key（RTSP URL 字串，
見第五、六節），不另外設計短代號。

### 核心資料結構

```python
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
```

### 狀態轉移規則

| 情境 | 預期行為 |
|---|---|
| 首次偵測到某人在區域內 | 建立新狀態，記錄 `enter_time`，`alarmed=False` |
| 持續在區域內，尚未達門檻 | 不觸發事件，狀態維持 |
| 持續在區域內，剛好達到/超過門檻，且尚未 alarmed | 觸發 `DwellEvent`，標記 `alarmed=True` |
| 已 alarmed，持續停留 | 不再重複觸發，狀態維持（`get_dwell_time` 仍可查詢正確累計秒數） |
| 從區域內離開 | **立即清除該 key 的狀態**（下次進入視為全新事件，重新計時） |
| track_id 消失（人離開畫面或追蹤中斷） | 清除該 key 的狀態 |
| 反覆「進入→離開→進入」 | 每次進入都是全新計時，不可延續前次 `enter_time` |

「離開」與「消失」都務必清空狀態，否則會有計時器洩漏（記憶體持續增長）或誤觸發（用舊的 `enter_time`
誤判已停留很久）——這是最容易寫錯的地方。

### 實作規範

1. **型別提示**全程使用（`-> DwellEvent | None` 等）。
2. **不做 I/O、不做 print**：只回傳 `DwellEvent`，由呼叫端（主程式或 `alarm.py`）決定要 print、寫入 EVO
   還是推播，保持模組單純、可測試。
3. **時間戳記差值**計算停留秒數（`time.time()`），不可用幀數累加——32 路 FPS 不穩定，幀數換算秒數會失準。
4. **Thread Safety**：`update()` 預期只被 `batch_inference_loop` 這單一執行緒呼叫，理論上不需額外加鎖；但
   狀態存取包成 private method，為未來若改成多個推論 worker 平行處理時方便加 `threading.Lock` 保留彈性。
5. **避免記憶體洩漏**：`cleanup_missing()` 必須在每個 camera 每次 frame 處理完都呼叫，傳入該 frame 實際
   偵測到的所有 track_id。

### 判斷點與整合方式

- 判斷點用 bounding box **重心（幾何中心點）**：`((x1+x2)/2, (y1+y2)/2)`。**2026-08-23 依需求調整**——
  原規格（電子圍籬分析.md、dwell_py_開發指導方針.md）用的是底部中心點（腳底座標），理由是比幾何中心
  更貼近人真正站立的位置；後來決定改用重心，只要重心一進到警戒區內就算數、立即開始計時，判定門檻
  更寬鬆一些（人還沒完全走進區域、身體重心已進入就算），`Module/detector.py` 目前是這個版本。
- 用 `cv2.pointPolygonTest` 判斷重心是否在多邊形內。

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
        center_point = ((x1 + x2) / 2, (y1 + y2) / 2)
        inside = cv2.pointPolygonTest(fence_polygon, center_point, False) >= 0

        event = dwell_tracker.update(camera_id, track_id, inside, timestamp)
        if event:
            alarm.trigger(event)

    dwell_tracker.cleanup_missing(camera_id, current_ids)
```

單元測試（`test_dwell.py`）至少須涵蓋：達門檻觸發、觸發後不重複、離開重置計時器、不同攝影機同
track_id 互不干擾、`cleanup_missing` 正確清除狀態。完整測試程式碼見
[dwell_py_開發指導方針.md](./dwell_py_開發指導方針.md#六單元測試指導建議用pytest)。

### 實作發現：為什麼 `detector.py` 沒有直接用 `model.track()`

規格原本設想「收集 batch → YOLO track」，但實作時實測發現：`ultralytics` 的 `model.track()` 傳入
一個 list of 已解碼 numpy 影格時，只有真正被辨識為「stream」來源（RTSP URL 字串、webcam index 等
`LoadStreams` 認得出來的來源）才會替 list 裡每個位置建立獨立的 tracker；直接傳解碼後的 frame list，
`predictor.dataset.mode` 不是 `"stream"`，ultralytics 內部只會建立**一個**共用 tracker 給全部影格用
（`predictor.trackers[0]`），32 路的人流會被混進同一個 tracker 的 ID 空間，dwell 判斷會整個錯亂。

因為 `camera_reader.py` 已經自己用 `cv2.VideoCapture` 處理 RTSP 連線（節流 FPS、斷線重連），不會把
RTSP URL 直接交給 ultralytics 的 `LoadStreams`，所以拿不到「自動幫每路建立 tracker」這個機制。

**改用的作法**：`model.predict()` 做純批次偵測（GPU 效率，這部分規格的初衷有保留），偵測結果依攝影機
拆開後，各自餵給**一個獨立的 `BYTETracker` 實例**（用 `dict[camera_id, BYTETracker]`，key 是
camera_id 不是 batch 裡的位置）手動呼叫 `tracker.update()`——這正是 ultralytics 內部
`on_predict_postprocess_end` 對單一 stream 做的事，只是改成逐路自己呼叫，確保攝影機之間的追蹤身分
不會互相污染。已用真實攝影機驗證：`BYTETracker` 從偵測到第一次「確認」track（`is_activated`）大約
需要 2 秒左右的連續偵測（ByteTrack 內部的關聯延遲），這個延遲遠小於 `dwell_seconds`（5~10 秒），
不影響 dwell 判斷的正確性。

---

## 五、配置檔格式

### DWell.json — 串流來源與警戒區資料的唯一來源

`VAS_DWell.py` **只讀這一個檔案**取得「要跑哪些攝影機」跟「每支攝影機的警戒區設定」，不再另外
讀一份獨立的攝影機清單（原本設想的 `rtsp.txt`/`zooms.txt` 都拿掉了，見第六節）。沿用既有
`DWell_Plot.py`（見第六節）產出的格式：key 是 RTSP URL，同時身兼「連線位址」與「camera_id」兩種
角色——`zone_loader.camera_ids()` 回傳的 key 清單，就是 `VAS_DWell.py` 拿去啟動 `camera_reader`
的攝影機清單，一份資料兩種用途。點位是正規化比例座標 (0~1)：

```json
{
  "rtsp://admin:password@192.168.0.231:554/Streaming/Channels/102": {
    "protocol": "rtsp",
    "points": [[0.231, 0.229], [0.692, 0.127], [0.870, 0.469], [0.455, 0.623], [0.238, 0.552]],
    "line_color": [255, 0, 0],
    "line_width": 5,
    "dwell_seconds": 5.0,
    "object_size": {"min_w": 20, "min_h": 20, "max_w": 300, "max_h": 300},
    "modbus_address": 1
  }
}
```

支援熱重載（檔案異動時自動重新載入，不需重啟程式）。因為座標是正規化比例，`zone_loader.py` 在載入時
只要乘上**當下實際拿到的 substream 影格寬高**就能還原成像素座標，天生就不受 `DWell_Plot.py` 標註時的
預覽解析度（640x480）與正式運行時 substream 解析度不同影響，不需要額外的解析度換算表。

`modbus_address`（2026-08-23 新增）：這支攝影機觸發警報時要 pulse 的 Modbus TCP coil address
（`modbus_server.py` 用 `zero_mode=True`，這裡填的值直接就是 protocol address，外部 PLC/SCADA 端設定
讀取位址也要用同一套 0-based，不要套用傳統 Modicon 1-based 命名習慣多加 1）。**預設值為 `1`**：
`DWell_Plot.py` 屬性設定面板的輸入欄位新攝影機/既有資料沒有這個欄位時都顯示 `1`，存檔時一律會寫入
這個欄位（不再是「留空 = 不啟用」）；輸入非整數或負數會被擋下不讓存檔。因為
預設值固定是 1，**多支攝影機沒個別修改的話會共用同一個 coil address**——`DWell_Plot.py` 存檔前的
完整性檢查會偵測到這種撞號並列在建議事項裡提醒使用者（見下方），但不會擋下存檔，使用者需自行決定
是否要為每支攝影機分配不同位址。`zone_loader.py` 讀取端仍保留「JSON 裡沒有這個 key 時視為 None，
`alarm.trigger()` 不觸發 modbus」的邏輯，只是 `DWell_Plot.py` 存檔後理論上不會再產生沒有這個 key
的資料（除非直接手動編輯 JSON 拿掉這個欄位）。

### IP_RTSP2.txt — 只有 DWell_Plot.py 用

`VAS_DWell.py` 不會讀這個檔案。它純粹是 `DWell_Plot.py` 開啟時「可選攝影機清單」的來源（見
`Camera_Dwell.md`）——要讓 `VAS_DWell.py` 多跑一支新攝影機，流程是：`DWell_Plot.py` 選一路新的
RTSP（可以來自 `IP_RTSP2.txt`，也可以按「選擇檔案」開別份清單，甚至手動輸入都行）畫好多邊形存檔，
新的 key 自動出現在 `DWell.json` 裡，`VAS_DWell.py` 熱重載後就會抓到。

---

## 六、與既有工具的關係（已整合）

`DWell_Plot.py`（專案根目錄）是先前做的獨立座標標註 GUI 工具，用滑鼠在 RTSP 畫面上框選多邊形，存成
`DWell.json`。**已決定 `DWell.json` 是 `VAS_DWell.py` 唯一要讀的設定檔**——串流來源清單跟警戒區
資料都在裡面，不再另外設計 `zooms.txt`/`rtsp.txt`，也不需要 `VAS_DWell.py` 自己再讀一份
`IP_RTSP2.txt`：`DWell_Plot.py` 標好的資料可以直接被 VAS_DWell 使用，兩邊完全不用對照 key。

- `zone_loader.camera_ids()` 回傳 `DWell.json` 目前所有 key（RTSP URL），`VAS_DWell.py` 直接拿這份
  清單去啟動 `camera_reader`；`--max-cameras` 只是從這份清單取前 N 個，不影響資料來源仍是同一個檔案。
- `dwell_seconds`、`object_size` 兩個欄位原本是為標註工具設計的，現在直接成為每路攝影機各自的停留
  門檻秒數與物件尺寸過濾範圍，順便解掉第七節待辦「門檻秒數是否需每路各自不同」。
- 截至 2026-08-23，`DWell.json` 裡已經用 `DWell_Plot.py` 實際標好 4 支攝影機的多邊形，第一階段
  `--max-cameras 4`（預設值）會直接全部啟動。

---

## 七、待確認 / 待辦

| # | 議題 | 說明 | 狀態 |
|---|---|---|---|
| 1 | GPU 資源競爭實測 | 用 `nvidia-smi` 分別測 EVO baseline 與疊加 YOLO 後的 VRAM/Compute 使用率 | 待測試 |
| 2 | Camera 雙串流支援確認 | 確認 32 台 Camera 是否都支援同時輸出 mainstream(給EVO)+substream(給Python)，部分低階機種可能有限制 | 待確認 |
| 3 | ~~座標系統換算~~ | ~~`zooms.txt` 座標是否需要對應 substream 與 mainstream 的解析度轉換~~ → 已解決：本系統全程只用 substream，不涉及 mainstream；`DWell.json` 又存正規化比例座標，`zone_loader.py` 用當下實際影格寬高換算即可，天生跟解析度無關 | 已解決 |
| 4 | Track ID 遮擋補償 | 人被遮擋或快速移動時 track_id 可能中斷重編，造成計時誤重置；是否需加入位置相近性補償邏輯 | 待評估 |
| 5 | EVO 事件回寫串接 | `trigger_alarm` 是否要串接 EVO API 寫入事件、推播通知（Modbus TCP coil 已完成，見第三節 `modbus_server.py`） | 待補開發 |
| 11 | ~~`DWell_Plot.py` 補 `modbus_address` UI~~ | ~~目前 `modbus_address` 只能手動編輯 `DWell.json`~~ → 已解決：`DWell_Plot.py` 屬性設定面板已加輸入欄位（留空=不啟用，非整數/負數會擋下），已測過存檔/讀檔往返、清空後正確從 JSON 移除該 key | 已解決 |
| 12 | Modbus 對實際 PLC/SCADA 驗證 | 目前只用 `pymodbus.client` 端對端驗證過 set/reset，還沒接過真實 PLC/SCADA 確認位址對應與時序符合對方需求 | 待測試 |
| 6 | IP_RTSP2.txt / DWell.json 帳密安全性 | 兩個檔案的 RTSP URL 都是明文帳密（`VAS_DWell.py` 現在直接讀 `DWell.json`，等於帳密也在裡面），需限制檔案權限、不可進版控 | 待落實 |
| 7 | 監看牆長寬比失真 | `cv2.resize` 直接縮放未保留原始比例，是否需改為 letterbox | 待評估 |
| 8 | ~~門檻秒數是否需每路 camera 各自不同~~ | ~~若需要，`DwellTracker.__init__` 改接受 `dict[camera_id, threshold]`~~ → 已解決：`DWell.json` 每路各自存 `dwell_seconds`，`zone_loader.py` 讀出後傳給對應那路的 `DwellTracker` | 已解決 |
| 9 | 「離開後短暫消失又出現」的容錯 | 目前規則是離開立即歸零；若要容錯需加 grace period，建議先跑通基本版再依實測誤報率決定 | 待評估 |
| 10 | ~~`DWell_Plot.py` 輸出格式對齊 `zooms.txt`~~ | ~~key/座標系統/檔案格式皆不同~~ → 已解決：直接採用 `DWell.json` 當 `zone_loader.py` 的設定來源，不再需要 `zooms.txt`，見第六節 | 已解決 |

---

## 八、建議測試順序（已定案：第一階段 4 台攝影機）

1. ~~先以 4 台攝影機跑通，驗證 dwell 計時邏輯正確、無誤報~~ → **初步完成**：2026-08-23 用
   `python VAS_DWell.py --max-cameras 4 --device cpu` 實際連線 4 支真實攝影機跑了 20 秒以上，
   pipeline 無例外、2 支攝影機有真人被正確偵測+追蹤；但**還沒真的等到一次 `DwellEvent` 觸發**
   （測試當下沒人連續停留滿 `dwell_seconds`），需要找時間站在鏡頭前實測觸發與 `alarm.py` 的 log 輸出
2. ~~用 `nvidia-smi` 監控 VRAM / Compute 使用率，抓 batch size 上限~~ → **部分完成**：開發機
   (GTX 1660 Ti) 已裝 CUDA 版 torch（`cu126` build；驅動回報最高支援 CUDA 12.5，實測 cu126 仍可正常
   跑，`torch.cuda.is_available()` 為 True），`python VAS_DWell.py --device cuda` 實測可用 GPU 跑
   推論（`nvidia-smi` 看得到 VRAM 用量、GPU 使用率上升）。**還沒做的**：batch size 上限測試、跟 EVO
   同時運作時的資源競爭實測，這些要在正式的 4060 Ti 機器上才有意義
3. 確認無誤後，逐步加到 16 路 → 32 路（`--max-cameras 32`），同時保持 EVO 錄影運作，確認 GPU 不爭用
4. 針對容易誤報場景（遮擋、多人交叉、track 中斷）調整補償邏輯
5. 串接 EVO 事件 API，完成警報回寫閉環（`alarm.py` 目前是 print + 每日 log 檔 + 快照 + Modbus TCP
   coil 觸發，EVO API 回寫仍待開發）；Modbus 部分還需要找時間接一次真實 PLC/SCADA 驗證

---

## 九、關鍵技術選型總結

| 用途 | 選用技術 |
|---|---|
| 物件偵測 + 追蹤 | Ultralytics YOLOv8n `model.predict()`（純偵測）+ 每路獨立 `BYTETracker` 實例（不用 `model.track()`，原因見第四節「實作發現」） |
| GPU 加速 | PyTorch CUDA (`device="cuda"`)，自動偵測、找不到 GPU 時 fallback CPU；開發機 (GTX 1660 Ti) 已裝 `torch==2.13.0+cu126`（驅動最高回報 CUDA 12.5，cu126 build 實測仍可用），正式機 (4060 Ti) 換機器時要重新確認對應的 cuXXX 版本 |
| 影像來源 | `cv2.VideoCapture` 直接對 Camera 拉 substream RTSP（`camera_reader.py` 自行處理連線，未串接 ONVIF 自動探索） |
| 多路管理 | 多執行緒抓幀（`CameraReaderPool`）+ 單一 worker batch inference（`BatchInferenceLoop`） |
| 警戒區判斷 | `cv2.pointPolygonTest`，以 bounding box 重心（幾何中心點）為判斷基準（2026-08-23 改自腳底中心點） |
| 配置管理 | `DWell.json`（`VAS_DWell.py` 唯一讀取的設定檔：串流來源+警戒區座標都在裡面，URL 即 camera_id，沿用 `DWell_Plot.py` 輸出，支援熱重載）；`IP_RTSP2.txt` 只有 `DWell_Plot.py` 用 |
| 監看牆 | Flask + MJPEG，2FPS 更新（配合警報網格 0.5 秒閃爍週期）；第一階段 2x2 網格（4 支攝影機），疊圖多邊形+即時停留秒數+警報時 45 度紅色網格閃爍，`psutil`+`pynvml` 顯示 CPU/RAM/GPU 效能 |
| 警報快照 | 存下觸發當下 `camera_reader.latest_frame` 的複製品（原始 substream 解析度，非監看牆縮圖），疊多邊形+觸發者 bbox，存到 `SnapShot/Alarm_{ip}_{YYYYMMDD_HHMMSS}.jpg` |
| PLC/SCADA 聯動 | `VAS_DWell.py` 內建 Modbus TCP **Server**（`pymodbus`，`ModbusAlarmServer`），警報觸發時把 `DWell.json` 該路 `modbus_address` 對應 coil set 1、1 秒後自動 reset 0；`zero_mode=True` 讓 `modbus_address` 直接對應 protocol address（0-based） |

---

## 十、相關文件

| 文件 | 內容 |
|---|---|
| [電子圍籬分析.md](./電子圍籬分析.md) | 完整架構分析原文（本文件第二節的來源） |
| [dwell_py_開發指導方針.md](./dwell_py_開發指導方針.md) | `dwell.py` 詳細規格原文，含完整 pytest 測試案例（本文件第四節的來源） |
| [Camera_Dwell.md](./Dwell_Plot.md) | `DWell_Plot.py` 座標標註工具的原始規格 |
