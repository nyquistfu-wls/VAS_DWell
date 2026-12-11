# VAS_DWell.py
## 電子圍籬人形駐留偵測系統

**狀態：第一階段（4 台攝影機）已用真實攝影機跑通端對端 pipeline，且已實際觸發並驗證過一次真實
`DwellEvent` 警報**——`camera_reader → frame_queue → 批次 YOLO 偵測 → 逐路 dwell 判斷 →
alarm/mosaic` 整條 pipeline 連續跑無例外，2 支以上攝影機有真人被正確偵測並持續追蹤；`dwell.py`
7 項 pytest 全過；警報已驗證會同時 print + 寫 log + 存快照 + 觸發內建 Modbus TCP Server 的 coil。
開發機 (GTX 1660 Ti) 已裝 CUDA 版 torch，`--device cuda` 實測可正常用 GPU 跑推論；離線安裝可攜包
（見 `../CLAUDE.md`「離線安裝打包」一節）也已用這組 CUDA 版 torch 跑通 GPU 推論。

尚未驗證：正式 4060 Ti 機器上跟 EVO 同時運作的 GPU 資源競爭、32 路全量負載、真實 PLC/SCADA 讀取
Modbus coil、4060 Ti 正式機實際驅動版本是否跟目前釘住的 cu126 build 相容。詳見第七節待辦。

本文件是本專案的**唯一**架構總覽與現行規格文件。開發前的原始研究稿已移到
[archive/](./archive/) 保留作歷史參考，不再更新，內容差異（例如判斷點、追蹤器選型的調整）已在
下方各節註明。

**開發原則：先研究架構、經確認後才寫程式碼**；正式開發時**先以 4 台攝影機起步**驗證 dwell 邏輯與
串流穩定度，跑通後再逐步擴充到 32 路正式規模（見第八節）。

---

## 一、專案目標

利用 NVIDIA RTX 4060 Ti GPU 算力，對 **32 路 IP Camera** 進行即時人形偵測，判斷人形是否進入警戒
多邊形區域，**連續停留達門檻秒數觸發警報**（門檻每路攝影機各自設定，見第五節）。與 Luxriot EVO
VMS 同機部署，需避免資源衝突。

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
  - 停留 ≥門檻秒數 → 觸發 trigger_alarm（alarmed 旗標防重複）
  - 離開/消失 → 清除計時
        ▼
alarm.trigger()（print + 寫入 log/Alarm_log_{YYYY-MM-DD}.log 每日自動換檔 + 存快照
SnapShot/Alarm_{ip}_{YYYYMMDD_HHMMSS}.jpg + 呼叫 modbus_server.pulse_coil() 觸發 PLC/SCADA coil；
EVO 事件 API / 推播待補）

配置檔：DWell.json（每路多邊形座標，支援熱重載，由 DWell_Plot.py 產生）
```

### 與 Luxriot EVO 共存策略（同機部署）

| 項目 | 決策 |
|---|---|
| 影像來源 | 直接 ONVIF 對 Camera 拉 **substream**，不經過 EVO 轉發；**本系統全程不使用主碼流(mainstream)**，mainstream 純粹是 Luxriot EVO 錄影專用的獨立串流，VAS_DWell 完全不觸碰 |
| 理由 | 避免「EVO解碼→轉發→Python再解碼」的雙重浪費；完全掌控 GPU 排程；不吃 EVO 的轉發負擔 |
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

| 檔案 | 職責 |
|---|---|
| `VAS_DWell.py`（專案根目錄） | 主程式：組裝以下模組、啟動 N 路（`--max-cameras` 控制，預設 4） |
| `Module/camera_reader.py` | 每路一個執行緒，抓幀、`CAP_PROP_BUFFERSIZE=1`、節流 FPS、斷線重連 |
| `Module/detector.py` | 批次 YOLO 偵測 + 每路獨立 `BYTETracker`（未用 `model.track()`，原因見第四節）；運算資源可調（`--batch-size`/`--batch-timeout`/`--half`/`--max-vram-fraction`/`--cpu-threads`，見下方補充說明） |
| `Module/dwell.py` | 停留計時判斷（核心邏輯，純邏輯不依賴 cv2/YOLO，見第四節） |
| `Module/zone_loader.py` | 讀取 `DWell.json`（key=RTSP URL），依實際 substream 解析度把正規化座標換算成像素座標，支援熱重載 |
| `Module/alarm.py` | 警報通知：print + 寫 log + 存快照 + 呼叫 `modbus_server.pulse_coil()`，EVO 事件回寫留待之後 |
| `Module/modbus_server.py` | `VAS_DWell.py` 內建的 Modbus TCP Server（`pymodbus`），警報觸發時把對應 coil set 1、1 秒後自動 reset 0 |
| `Module/mosaic_server.py` | 監看牆，Flask + MJPEG，2x2~6x6 可選網格（`/stream?grid=N`，另可加 `camera=<index>` 指定 1x1 要看哪一支）+疊圖警戒多邊形+即時停留秒數+警報閃爍；另提供 `/cameras`（攝影機清單）、`/reload`、`/shutdown`、`/uptime`（主程式已執行秒數）四個給 `AlarmMonitor.py` 遠端控制/顯示用的 endpoint（見下方補充說明） |
| `Module/health_logger.py` | 背景執行緒，定時記 CPU/RAM/GPU/VRAM/全機網路流量/攝影機連線數/`frame_queue` 深度到每日 CSV（`--health-log-interval`/`--no-health-log`，見下方補充說明） |
| `Module/test_dwell.py` | `dwell.py` 的 pytest 單元測試（7 項全過） |
| `AlarmMonitor.py`（專案根目錄） | 警報監看視窗，獨立 tkinter GUI。上方工具列同一列由左到右放「顯示方式」「攝影機」下拉選單、「擷圖」按鈕（存到 `Capture/`）、「重新載入設定」「結束所有程式」兩個按鈕，最右側顯示主程式已連線運行時間；兩個分頁：即時監看（當 HTTP client 接 `mosaic_server.py` 的 `/stream?grid=N`，1x1/2x2/3x3 切換，可指定 1x1 只看哪一支）+ 警報記錄（輪詢 `log/`＋`SnapShot/` 顯示即時警報清單+最新快照縮圖，雙擊清單項目用系統預設看圖軟體開啟完整原圖）；`VAS_DWell.py` 預設自動當子行程啟動（`--no-gui` 關閉），不 import 本專案任何 Python 程式碼 |
| `DWell_Plot.py`（專案根目錄） | 電子圍籬多邊形點位標註 GUI，獨立執行，產生/編輯 `DWell.json`（見第六節） |
| `IP_RTSP2.txt`（專案根目錄） | **只有 `DWell_Plot.py` 用**，是畫多邊形時可選的攝影機清單；`VAS_DWell.py` 不會直接讀這個檔案 |
| `DWell.json`（專案根目錄） | **`VAS_DWell.py` 串流來源與警戒區資料的唯一來源**：key=RTSP URL 本身就是 camera_id 也是連線位址，value 含多邊形點位（正規化座標 0~1）/線條樣式/停留門檻/物件尺寸/選填 modbus_address |

**檔案配置**：主程式 `VAS_DWell.py` 留在專案根目錄，子功能模組放進 `Module/`（`VAS_DWell.py` 開頭
會把 `Module/` 加進 `sys.path` 再 import）。設定檔（`IP_RTSP2.txt`、`DWell.json`）也留在根目錄，
執行時工作目錄要是根目錄。

### 補充：各模組的非顯而易見設計細節

- **`VAS_DWell.py` 啟動/關閉流程**：`main()` 把 `signal.signal(SIGINT, ...)` 擺在任何 thread/process
  啟動之前就註冊好，接著把「建立 `pool`/`pipeline`/`modbus_server`/推論執行緒/`mosaic` 執行緒/
  `AlarmMonitor.py` 子行程」到「進入主迴圈」整段包進 `try/finally`——這樣不管是正常結束、Ctrl+C、
  還是啟動期間任何一步丟例外，`finally` 都一定會執行 `pool.stop()` + `gui_process.terminate()`。
  這是刻意的：`AlarmMonitor.py` 是真的子行程（不是 daemon thread），Windows 上父行程掛掉**不會**
  自動連帶砍掉子行程，若 SIGINT handler 註冊太晚、或啟動流程沒有 `finally` 保護，中斷/例外發生時
  已經開出來的 AlarmMonitor 視窗就會變孤兒行程繼續跑。`gui_process` 也刻意排在 `mosaic_thread`
  之後才啟動，讓 AlarmMonitor 的「即時監看」分頁第一次連線 `/stream` 時 mosaic 已經在跑，不用等
  它內建的 2 秒重試。
- **`camera_reader.py`**：每個執行緒對應 `DWell.json` 一個 key（RTSP URL）；`cv2.CAP_PROP_BUFFERSIZE = 1`
  避免累積延遲幀；斷線重連加 2-5 秒隨機延遲避免多路攝影機同時重連造成瞬間負載；佇列滿了就丟掉最舊的
  一筆再塞新的，維持近即時性。若之後要自動探索攝影機 substream 網址（而非手動維護清單），可評估沿用
  既有 ONVIF 模組，非必要項目。
- **`detector.py` 運算資源調校參數**（`BatchInferenceLoop` 建構子，對應 `VAS_DWell.py` 的
  `--batch-size`/`--batch-timeout`/`--half`/`--max-vram-fraction`/`--cpu-threads`，都是選填、不帶
  就維持原本行為）：`batch_size`/`batch_timeout` 控制每輪推論湊幾支攝影機的影格、最多等幾秒湊不滿就
  先跑，批次越大 GPU 吞吐量越高但延遲也越高；`half`（FP16）建構子裡強制
  `half and device != "cpu"`——CPU 推論用半精度反而會變慢/報錯，所以只有 `device` 是 cuda 時才會真的
  呼叫 `model.half()`；`max_vram_fraction` 用
  `torch.cuda.set_per_process_memory_fraction()`，限制的是**這個行程自己的 PyTorch allocator**
  最多能用該顯卡多少比例的 VRAM（例如同一張卡還有 Luxriot EVO 錄影或其他服務在跑時，避免被這支程式
  吃滿），不影響其他行程已經占用的部分，所以不是「保證剩多少給別人」而是「限制自己最多拿多少」；
  `cpu_threads` 用 `torch.set_num_threads()` + `cv2.setNumThreads()`，只有真的 `--device cpu` 時才
  套用，避免 CPU 模式下多路攝影機同時推論佔滿所有核心拖累同機其他程式；GPU 模式下完全不受這個參數
  影響。
- **`mosaic_server.py`**：畫面來源共用 `camera_reader` 已抓到的 frame（不新增額外 RTSP 連線），但
  疊圖**不是純畫面監看**——會讀 `zone_loader` 畫警戒多邊形、讀 `BatchInferenceLoop.get_latest_tracks()`
  幫每個追蹤中的人框選框並標示即時停留秒數（顏色隨接近門檻變化：綠→黃橘→紅=已觸發警報；框外的人只畫
  灰框、不顯示秒數）。每格固定 640x480，**子碼流原始尺寸剛好等於 640x480 時直接用該影格的
  `.copy()`（不 resize，不失真），只有原始尺寸不同時才 `cv2.resize` 縮放**——`.copy()` 是必要的：
  `frame` 是 `camera_reader.latest_frame` 的參照，跟 `frame_queue` 裡還沒被 `batch_inference_loop`
  消費的那份是同一個 numpy 陣列，若直接在上面畫多邊形/框線會污染到 YOLO 要拿去推論的那份影格。網頁
  上方下拉選單可切換 2x2/3x3/4x4/5x5/6x6 顯示方式，改變 `<img>` 的 `src` 成 `/stream?grid=N`
  （不用整頁重新整理）；`grid` 只決定要畫幾格，不影響實際啟動了幾支攝影機（那由 `--max-cameras`
  控制）——選的格數超過目前啟動的攝影機數時，多出來的格子畫純黑空格，不是錯誤。整體畫布尺寸隨
  `grid_n` 而變，上方狀態列顯示 CPU/RAM/GPU 使用率與 VRAM（`psutil` + `pynvml`，抓不到 GPU 時該欄
  顯示 N/A，不會讓頁面掛掉）。無訊號格（攝影機有設定但斷線）顯示「NO SIGNAL」；原始尺寸跟 640x480
  不同時的 `cv2.resize` 仍是直接縮放未做 letterbox，會扭曲長寬比（暫接受，見第七節待辦）。`grid=1`
  時額外支援 `camera=<index>` 參數，指定要看 `pool.readers` 裡第幾支（`grid>1` 時忽略這個參數，
  維持原本固定順序的多宮格，不支援自由挑選組合）。
- **`mosaic_server.py` 的遠端控制 endpoint**：`/cameras`（GET）回傳目前攝影機清單給
  `AlarmMonitor.py` 的「攝影機」下拉選單用，只給 `index` + 用 `_camera_label()` 抽出來的純 IP，
  不把 `camera_id`（完整 RTSP URL，可能含帳密）吐出去。`/reload`（POST）跟 `/shutdown`（POST）是
  `AlarmMonitor.py` 工具列「重新載入設定」「結束所有程式」兩個按鈕打的——兩者行為刻意不同：
  `/shutdown` 直接 `stop_event.set()`，因為 `threading.Event` 本身執行緒安全，讓 Flask 的 request
  執行緒直接設沒有風險；`/reload` 則只設 `reload_event`，實際的 `zone_loader.check_reload()` +
  `pipeline.sync_cameras()` 動作留到 `run_inference_loop`（唯一會動到 `_byte_trackers` 等 tracker
  字典的執行緒）下一輪自己做，避免 Flask 的 request 執行緒跟 inference 執行緒同時改到同一份字典
  產生競態。這兩個 endpoint 都定義在 `mosaic_server.create_app()`，所以**只在 `--no-mosaic` 沒有
  被加的時候才存在**——`AlarmMonitor.py` 打不到時會跳錯誤訊息，並提示改 `DWell.json`（最多等 60
  秒自動重載）或直接到主程式命令列按 Ctrl+C 這兩個替代方案。2026-12-11 新增 `/uptime`（GET），
  回傳 `VAS_DWell.py` `main()` 一開始（比 `mosaic_thread` 自己啟動還早一點，含攝影機/YOLO 模型
  載入時間）到現在經過的秒數，給 `AlarmMonitor.py` 工具列最右側顯示「已連線運行時間」用；
  `AlarmMonitor.py` 不會每秒打一次這個 endpoint，背景 `_UptimeFetcher` 每 15 秒同步一次基準值，
  畫面上每秒更新的數字是「上次同步的基準 + 本地經過時間」在前端自己累加，不是每次顯示更新都發
  HTTP request。跟其他三個 endpoint 一樣，同樣只在 `--no-mosaic` 沒加時才存在，沒有管道時工具列
  直接顯示「執行時間: --」（不會跳錯誤訊息，純粹是資訊顯示，跟 `/reload`/`/shutdown` 操作失敗時
  跳錯誤訊息的嚴重程度不同）。
- **`health_logger.py`**：獨立於 `mosaic_server.py` 之外（`--no-mosaic` 時也會繼續記），只依賴
  `CameraReaderPool`，不依賴 `BatchInferenceLoop`/`zone_loader`。CPU 用
  `psutil.cpu_percent(interval=None)`——每次呼叫回報的是「跟上次呼叫之間」那段時間的平均值而非
  瞬時值，第一次呼叫只是建立基準點要丟掉，剛好跟本模組固定 interval 取樣一次的節奏搭配，不需要
  額外阻塞 interval 秒做量測；網路流量同理，用 `psutil.net_io_counters()` 兩次取樣的差值除以經過
  時間換算成 KB/s（全機 NIC 總流量，不是單一路 RTSP 的頻寬，只能當系統整體負載參考）。背景執行緒
  迴圈用 `stop_event.wait(interval)` 而非 `time.sleep(interval)`，`stop()` 被呼叫時能立刻跳出迴圈
  結束，不用等到下一個完整 interval。輸出成 CSV（`{log_dir}/Health_log_{日期}.csv`，跟 `alarm.py`
  的 `Alarm_log` 共用同一個 `--log-dir`、同樣的日期換檔慣例），方便直接用 Excel 開分析長期趨勢，
  不需要另外寫轉檔腳本。
- **警報視覺提示**：該路攝影機只要有任一追蹤中的人 `alarmed=True`，就在多邊形範圍內疊一層 45 度
  紅色交叉網格（間距 50px，`cv2.fillPoly` 算出多邊形遮罩、`bitwise_and` 跟網格線的遮罩取交集，只在
  多邊形內部畫，`cv2.addWeighted` 半透明疊上去，不會動到 `camera_reader` 存的原始影格），每 0.5 秒
  閃爍一次；同時在該格右上角顯示不閃爍的常駐「警報中」紅字。因為要讓 0.5 秒的閃爍週期真的看得出來
  在閃，`mosaic_server` 的更新頻率是 2FPS（1 秒才更新一張的話，畫面只會隨機定格在亮或暗其中一種
  狀態，感覺不到閃爍）。
- **`AlarmMonitor.py`**：刻意設計成不 import `VAS_DWell.py`/`Module/` 任何 Python 程式碼，只透過
  「讀檔案」跟「打 HTTP」兩種方式間接耦合，所以才能用一般子行程（`subprocess.Popen`）啟動、也可以
  完全獨立執行（甚至在另一台機器上監看）：
  - **警報記錄分頁**：只讀 `alarm.py` 寫出的 log 文字格式（固定 regex 解析
    `[時間] 警報: {camera_id} track_id={id} (連續|累積)停留 {秒數} 秒`——2026-12-10 `alarm.py`
    改成依 `event.reason` 標示「連續」/「累積」後，這裡的 `_LOG_LINE_RE` 若沒跟著改會完全比對不到
    任何新格式的 log 行，警報記錄分頁因此整個停更，這是真的發生過的 bug，兩邊各自維護一份 regex
    就必須同步改，沒有共用程式碼可以強制一致）跟推算出來的快照檔名規則。用 1 秒
    輪詢（`root.after`）模擬 `tail -f`：記錄目前讀到的檔案 offset，每輪 seek 到該位置讀新增內容；
    log 檔每天自動換檔（檔名含日期）這點靠「每輪都重算今天應該讀哪個檔名、跟記住的不同就切換並
    重置 offset」來處理，不需要額外監聽檔案系統事件。啟動時會先讀今天已有的 log 內容回填清單
    （上限 500 筆），之後只接新增的行。清單用 `ttk.Treeview`，新事件永遠插在最上面；點選任一列會
    載入對應的快照縮圖（`PIL.Image.thumbnail` 等比例縮小），新事件自動選取並嘗試載入快照——若快照
    還沒寫完（跟 log 比，`alarm.trigger()` 是先寫 log 再存快照，有極短暫的時間差），會延遲 0.5 秒
    重試一次，還是沒有就顯示「找不到快照」而非報錯。跟 `alarm.py`/`mosaic_server.py` 同慣例：log
    裡的 `camera_id` 是完整 RTSP URL（可能含帳密），畫面上一律只顯示用 regex 抓出來的純 IP。
    清單項目雙擊（`<Double-1>`）會用 `os.startfile()` 叫系統預設看圖軟體開啟對應的完整原始快照
    （視窗內縮圖只是 `PIL.Image.thumbnail` 等比例縮小過的版本，雙擊才看得到原始解析度）；
    本專案只跑 Windows，`os.startfile` 不用考慮跨平台。
  - **即時監看分頁**：當一般 HTTP client 連去 `mosaic_server.py` 的 `/stream?grid=N`（MJPEG），
    直接顯示監看牆已經疊好警戒多邊形+追蹤框+停留秒數+警報閃爍的畫面，不重算、不重新推論，純粹是
    另一個顯示介面；提供 1x1/2x2/3x3 下拉切換（對應 `mosaic_server.py` 的 `GRID_OPTIONS`，該檔同步
    加了 `1` 這個選項，網頁版監看牆現在也能選 1x1）。背景執行緒持續讀 HTTP 回應的位元組流，用 JPEG
    SOI/EOI 標記（`\xff\xd8`...`\xff\xd9`）直接切出每一張畫面，不解析 multipart 的 boundary/
    Content-Type 標頭——這些標頭是純 ASCII 文字，不會剛好出現這兩個位元組序列，比自己刻一個完整
    multipart parser 簡單可靠；只保留「最新一張」，舊的直接丟棄，不會累積。主執行緒每 200ms 輪詢一次
    背景執行緒存的最新 JPEG bytes 來解碼+更新畫面（`ImageTk.PhotoImage` 等 Tk 物件一定要在主執行緒
    建立）。連線失敗或 `mosaic_server` 還沒啟動時會每 2 秒自動重試，不會讓視窗卡住或跳例外；
    `VAS_DWell.py` 用 `--no-mosaic` 關掉監看牆時會自動傳 `--no-stream` 給這支程式，直接停用整個
    分頁（顯示提示文字），不會白白重試連線。視窗關閉時（`WM_DELETE_WINDOW`）要先把背景執行緒停掉、
    設定「已關閉」旗標讓兩個分頁各自的輪詢迴圈都不再呼叫 `root.after()` 重新排程，否則 Tk 視窗
    銷毀後排程還在跑，`after` callback 觸發時會因為找不到底層 widget 而在 stderr 印出
    `invalid command name` 這種雜訊（不是例外、不會讓程式當掉，但很醜，所以才加這個旗標處理）。
  - **工具列（兩個分頁上方，隨時可見，全部擠在同一列，由左到右排列）**：`enable_stream` 為真時
    （沒加 `--no-mosaic`/`--no-stream`）最前面放「顯示方式」「攝影機」兩個下拉選單——這幾個控制
    元件原本放在「即時監看」分頁內部自己的一列，後來改放進最上面這個全域工具列，不管目前切到哪個
    分頁都看得到、都能操作：
    - 「顯示方式」下拉：1x1/2x2/3x3 切換（同即時監看分頁說明）。
    - 「攝影機」下拉：背景執行緒 `_CameraListFetcher` 對 `mosaic_server.py` 的 `/cameras` 做輪詢
      直到成功一次為止（攝影機清單執行期間不會變，成功一次就夠，不像畫面串流要一直接），選單值是
      `"{index}: {IP}"`；選了某一項會自動把「顯示方式」切到 1x1 並用
      `/stream?grid=1&camera=<index>` 重新連線，因為挑單一支攝影機只有在 1x1 單格檢視才有意義。

    接著是連線狀態文字，再隔一條分隔線後接「擷圖」按鈕——直接把 `_MjpegClient` 手上最新一張 JPEG
    bytes（已經是 `mosaic_server` 疊好多邊形/框線/停留秒數的畫面，1x1 時就是單一支的畫面、2x2/3x3
    時就是整個宮格畫面）原封不動寫進 `Capture/Capture_{顯示方式}_{YYYYMMDD_HHMMSS}.jpg`（目錄不存在
    會自動建立，`.gitignore` 已排除），不經過 PIL 重新編碼，省事也不會有二次壓縮的畫質損失。
    然後是「重新載入設定」「結束所有程式」兩個按鈕（這兩個按鈕不受 `enable_stream` 限制，一定會
    顯示），分別 POST `mosaic_server.py` 的 `/reload`／`/shutdown`（兩者都只在 `--no-mosaic` 沒加的
    時候才打得到；打不到時跳出錯誤訊息，並附上替代方案——改 `DWell.json` 等 60 秒自動重載、或到
    主程式命令列按 Ctrl+C）。「結束所有程式」會先跳確認對話框，POST 成功後呼叫跟視窗右上角叉叉
    一樣的 `_on_close()`（連動停止背景執行緒、關閉自己的視窗），讓 `VAS_DWell.py` 主程式照原本的
    `stop_event` 流程正常結束，不是用殺行程的方式強制關閉。操作回饋文字（`control_status_var`）
    緊接在這兩個按鈕後面顯示。最右側（`side="right"`，不受左側元件數量影響）固定顯示主程式已連線
    運行時間（`uptime_var`，`enable_stream` 為真時才有）。

---

## 四、dwell.py 模組規格（核心）

### 職責（單一職責原則）

**只負責一件事**：根據「某人是否在警戒區內」的狀態序列，判斷是否已達到停留門檻。不碰影像讀取、
YOLO 推論、多邊形頂點載入、幾何判斷、警報通知——這些都由呼叫端或其他模組處理，讓 `dwell.py` 可以純
邏輯做單元測試，不需要真的跑攝影機或 GPU。

**兩種互相獨立的觸發條件**（任一滿足就算警報，各自有自己的「已觸發」旗標）：

1. **連續（continuous）**：進入警戒區後不間斷停留達 `dwell_threshold_sec` 秒。
2. **累積（cumulative，選填，`cumulative_threshold_sec=None` 時停用）**：在最近
   `cumulative_window_sec` 秒的滑動窗口內，「在警戒區內」的時間總和達 `cumulative_threshold_sec` 秒，
   不要求連續——中途離開又回來、或人形被短暫遮擋，都還是算同一段累積。

2026-12-10 新增累積規則的動機：原本「離開/消失立即清空狀態」的設計對**追蹤中斷**零容忍——YOLO/
ByteTrack 某一輪完全沒回報某個 track_id（人被柱子/其他人短暫遮擋、或攝影機/網路瞬斷漏了幾幀）時，
`cleanup_missing()` 會在那一幀當下就把狀態整個刪掉，連續計時全部歸零，造成本來該觸發的停留反而
因為遮擋幾百毫秒就測不到（False Negative，比誤報更糟，不會留下任何記錄讓人發現漏抓）。因此除了新增
累積規則，也同時把「離開/消失」拆成兩種不同嚴重程度處理（見下方狀態轉移規則）。

### 對外介面

```python
class DwellTracker:
    def __init__(
        self,
        dwell_threshold_sec: float = 10.0,
        cumulative_threshold_sec: float | None = None,  # None = 停用累積規則，只看連續
        cumulative_window_sec: float = 60.0,
        occlusion_grace_sec: float = 3.0,
    ): ...

    def update(
        self, camera_id: str, track_id: int, is_inside: bool, timestamp: float
    ) -> DwellEvent | None:
        """每次有新的偵測結果時呼叫一次 (track 這一輪確實出現，不論在不在區內)，
        回傳剛好觸發的 DwellEvent (連續或累積兩者之一)，或 None。"""

    def cleanup_missing(self, camera_id: str, current_track_ids: set[int], now: float) -> None:
        """每個 frame 處理完後呼叫，清掉「真的已經消失超過 occlusion_grace_sec 容忍時間」的
        track 狀態；容忍期內的 track 不受影響 (不關閉連續計時、不更新 last_seen)。"""

    def get_dwell_time(self, camera_id: str, track_id: int, now: float) -> float:
        """查詢目前「連續」停留秒數，供除錯/視覺化使用；不在區內回傳 0.0。"""

    def is_alarmed(self, camera_id: str, track_id: int) -> bool:
        """查詢這個 track 目前是否處於警報狀態 (連續或累積任一已觸發)，供視覺化標示用。"""
```

內部狀態一律用 **`(camera_id, track_id)` 複合 key**，不可只用 `track_id`——多路混批推論時不同攝影機的
YOLO track_id 會重複編號。本專案的 `camera_id` 實際傳入值就是 `DWell.json` 的 key（RTSP URL 字串，
見第五、六節），不另外設計短代號。

### 核心資料結構

```python
@dataclass
class DwellState:
    current_segment_start: float | None = None  # 目前連續「在區內」這一段從何時開始，None=目前不在區內
    segments: list[tuple[float, float]] = field(default_factory=list)  # 已結束的「在區內」區段，供累積計算
    last_seen: float = 0.0  # 最後一次被看到的時間 (不論在不在區內)，給 occlusion 容忍期判斷用
    alarmed_continuous: bool = False
    alarmed_cumulative: bool = False

@dataclass
class DwellEvent:
    camera_id: str
    track_id: int
    dwell_time: float  # 連續觸發=連續秒數；累積觸發=窗口內累積秒數
    timestamp: float
    reason: str = "continuous"  # "continuous" 或 "cumulative"
```

### 狀態轉移規則

| 情境 | 預期行為 |
|---|---|
| 首次偵測到某人在區域內 | 開新的連續區段 `current_segment_start=timestamp` |
| 持續在區域內，尚未達任一門檻 | 不觸發事件，狀態維持 |
| 持續在區域內，連續秒數達 `dwell_threshold_sec`，且連續尚未 alarmed | 觸發 `DwellEvent(reason="continuous")` |
| 滑動窗口內累積秒數達 `cumulative_threshold_sec`，且累積尚未 alarmed（規則有啟用時） | 觸發 `DwellEvent(reason="cumulative")`；若同一輪連續也剛好觸發，只回報連續那一個，不疊兩次 |
| 已 alarmed（連續或累積），持續停留 | 不再重複觸發同一種；累積會隨窗口老化掉到門檻以下後自動重新允許觸發 |
| 從區域內離開（`is_inside=False`，track 仍有回報） | 關閉連續區段存進 `segments`（供累積計算用），**連續**計時與 `alarmed_continuous` 重置；`segments`/累積狀態不受影響 |
| track_id 這一輪完全沒被回報（人形遮擋/追蹤中斷/攝影機漏幀），且距上次出現 ≤ `occlusion_grace_sec` | **容忍**：狀態完全不變，`current_segment_start`/`last_seen` 都不動，等重新出現時從原本的 enter_time 繼續算 |
| track_id 消失超過 `occlusion_grace_sec`（真的離開視野太久） | 清除該 key 全部狀態（下次出現視為全新的人） |
| 反覆「進入→離開→進入」（每次間隔都遠大於容忍期） | 每次進入連續計時都是全新的，但累積規則仍會把各段時間加總進滑動窗口 |

容忍期設計把「短暫遮擋/斷線」跟「真的已經離開太久」分開處理，對應的正是上面累積規則新增的動機；
但也因為重新出現時用「現在的 timestamp」才把中斷的那一段補記成「在區內」，遮擋/斷線那幾百毫秒~幾秒
會被**保守地計入**連續/累積時間（寧可稍微提早觸發，也不要漏抓），`occlusion_grace_sec` 預設只給
3 秒，不會造成明顯誤差。

### 實作規範

1. **型別提示**全程使用（`-> DwellEvent | None` 等）。
2. **不做 I/O、不做 print**：只回傳 `DwellEvent`，由呼叫端（主程式或 `alarm.py`）決定要 print、寫入 EVO
   還是推播，保持模組單純、可測試。
3. **時間戳記差值**計算停留秒數（`time.time()`），不可用幀數累加——多路 FPS 不穩定，幀數換算秒數會失準。
4. **Thread Safety**：`update()` 預期只被 `batch_inference_loop` 這單一執行緒呼叫，理論上不需額外加鎖；但
   狀態存取包成 private method，為未來若改成多個推論 worker 平行處理時方便加 `threading.Lock` 保留彈性。
5. **避免記憶體洩漏**：`cleanup_missing()` 必須在每個 camera 每次 frame 處理完都呼叫，傳入該 frame 實際
   偵測到的所有 track_id 跟當下時間戳記（判斷是否超過容忍期）；`update()` 內部每次也會把 `segments`
   修剪成只保留滑動窗口內還有重疊的區段，避免長時間存在的 track 讓 `segments` 無限增長。

### 判斷點與整合方式

- 判斷點用 bounding box **重心（幾何中心點）**：`((x1+x2)/2, (y1+y2)/2)`。**與開發前原始規格不同**
  （見 [archive/電子圍籬分析.md](./archive/電子圍籬分析.md)、
  [archive/dwell_py_開發指導方針.md](./archive/dwell_py_開發指導方針.md)，原規格用底部中心點/腳底
  座標）：改用重心後只要重心一進到警戒區內就算數、立即開始計時，判定門檻更寬鬆一些（人還沒完全走進
  區域、身體重心已進入就算），`Module/detector.py` 目前是這個版本。
- 用 `cv2.pointPolygonTest` 判斷重心是否在多邊形內。

```python
from dwell import DwellTracker

dwell_tracker = DwellTracker(
    dwell_threshold_sec=zone.dwell_seconds,
    cumulative_threshold_sec=zone.cumulative_seconds,
    cumulative_window_sec=zone.cumulative_window_seconds,
    occlusion_grace_sec=zone.occlusion_grace_seconds,
)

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

    dwell_tracker.cleanup_missing(camera_id, current_ids, timestamp)
```

單元測試（`Module/test_dwell.py`，12 項全過）涵蓋：連續達門檻觸發、觸發後不重複、離開重置連續計時器、
不同攝影機同 track_id 互不干擾、`cleanup_missing` 容忍期內保留狀態/超過容忍期才清除、追蹤短暫中斷
在容忍期內會橋接連續計時（不會歸零）、超過容忍期才真正視為離開重新計時、累積規則在連續門檻永遠不會
達到的情況下仍能觸發、累積觸發隨滑動窗口老化後可以重新觸發、`cumulative_threshold_sec=None` 時累積
規則確實停用。

### 實作發現：為什麼 `detector.py` 沒有直接用 `model.track()`

規格原本設想「收集 batch → YOLO track」，但實作時實測發現：`ultralytics` 的 `model.track()` 傳入
一個 list of 已解碼 numpy 影格時，只有真正被辨識為「stream」來源（RTSP URL 字串、webcam index 等
`LoadStreams` 認得出來的來源）才會替 list 裡每個位置建立獨立的 tracker；直接傳解碼後的 frame list，
`predictor.dataset.mode` 不是 `"stream"`，ultralytics 內部只會建立**一個**共用 tracker 給全部影格用
（`predictor.trackers[0]`），多路的人流會被混進同一個 tracker 的 ID 空間，dwell 判斷會整個錯亂。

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
讀一份獨立的攝影機清單。沿用既有 `DWell_Plot.py`（見第六節）產出的格式：key 是 RTSP URL，同時身兼
「連線位址」與「camera_id」兩種角色——`zone_loader.camera_ids()` 回傳的 key 清單，就是
`VAS_DWell.py` 拿去啟動 `camera_reader` 的攝影機清單，一份資料兩種用途。點位是正規化比例座標 (0~1)：

```json
{
  "rtsp://admin:password@192.168.0.231:554/Streaming/Channels/102": {
    "protocol": "rtsp",
    "points": [[0.231, 0.229], [0.692, 0.127], [0.870, 0.469], [0.455, 0.623], [0.238, 0.552]],
    "line_color": [255, 0, 0],
    "line_width": 5,
    "dwell_seconds": 5.0,
    "object_size": {"min_w": 20, "min_h": 20, "max_w": 300, "max_h": 300},
    "modbus_address": 1,
    "cumulative_seconds": 8.0,
    "cumulative_window_seconds": 60.0,
    "occlusion_grace_seconds": 3.0
  }
}
```

支援熱重載（檔案異動時自動重新載入，不需重啟程式）。因為座標是正規化比例，`zone_loader.py` 在載入時
只要乘上**當下實際拿到的 substream 影格寬高**就能還原成像素座標，天生就不受 `DWell_Plot.py` 標註時的
預覽解析度（640x480）與正式運行時 substream 解析度不同影響，不需要額外的解析度換算表。

`modbus_address`：這支攝影機觸發警報時要 pulse 的 Modbus TCP coil address（`modbus_server.py` 用
`zero_mode=True`，這裡填的值直接就是 protocol address，外部 PLC/SCADA 端設定讀取位址也要用同一套
0-based，不要套用傳統 Modicon 1-based 命名習慣多加 1）。`DWell_Plot.py` 屬性設定面板的輸入欄位
預設值為 `1`，存檔時一律會寫入這個欄位；輸入非整數或負數會被擋下不讓存檔。因為預設值固定是 1，
**多支攝影機沒個別修改的話會共用同一個 coil address**——`DWell_Plot.py` 存檔前的完整性檢查會偵測到
這種撞號並列在建議事項裡提醒使用者，但不會擋下存檔，使用者需自行決定是否要為每支攝影機分配不同
位址。`zone_loader.py` 讀取端保留「JSON 裡沒有這個 key 時視為 None，`alarm.trigger()` 不觸發
modbus」的邏輯（手動編輯 JSON 拿掉這個欄位時仍適用）。

`cumulative_seconds`/`cumulative_window_seconds`/`occlusion_grace_seconds`：2026-12-10 新增，三個都
是選填欄位，`zone_loader.py` 沒讀到時分別預設 `None`（累積規則停用，只看連續）/`60.0`/`3.0`，**現有
4 支攝影機的 `DWell.json` 都還沒加這三個欄位**，所以目前都是停用累積規則、只用原本的連續規則。
細節見第四節的累積規則設計說明。`DWell_Plot.py` 屬性面板已補上對應的三個輸入欄位（「累積停留秒數
(留空=停用)」「累積窗口秒數」「遮擋容忍秒數」），留空 `cumulative_seconds` 會存成 JSON `null`（停用），
存檔前會檢查「累積停留秒數不可大於累積窗口秒數」（否則窗口內永遠不可能累積到門檻，等於沒設），
不合理但不算錯誤的情況走跟其他欄位一致的「軟性建議、使用者仍可選擇繼續儲存」流程；要啟用/調整這三
個參數也可以手動編輯 `DWell.json`（會被 `check_reload()` 偵測到 mtime 變動熱重載，不需重啟程式）。

### IP_RTSP2.txt — 只有 DWell_Plot.py 用

`VAS_DWell.py` 不會讀這個檔案。它純粹是 `DWell_Plot.py` 開啟時「可選攝影機清單」的來源——要讓
`VAS_DWell.py` 多跑一支新攝影機，流程是：`DWell_Plot.py` 選一路新的 RTSP（可以來自
`IP_RTSP2.txt`，也可以按「選擇檔案」開別份清單，甚至手動輸入都行）畫好多邊形存檔，新的 key 自動
出現在 `DWell.json` 裡，`VAS_DWell.py` 熱重載後就會抓到。

---

## 六、與 DWell_Plot.py 的關係

`DWell_Plot.py`（專案根目錄）是獨立執行的座標標註 GUI 工具，用滑鼠在 RTSP 畫面上框選多邊形，存成
`DWell.json`。**`DWell.json` 是 `VAS_DWell.py` 唯一要讀的設定檔**——串流來源清單跟警戒區資料都在
裡面，兩邊完全不用對照 key。

- `zone_loader.camera_ids()` 回傳 `DWell.json` 目前所有 key（RTSP URL），`VAS_DWell.py` 直接拿這份
  清單去啟動 `camera_reader`；`--max-cameras` 只是從這份清單取前 N 個，不影響資料來源仍是同一個檔案。
- `dwell_seconds`、`object_size` 兩個欄位原本是為標註工具設計的，現在直接成為每路攝影機各自的停留
  門檻秒數與物件尺寸過濾範圍；2026-12-10 起屬性面板另外補上 `cumulative_seconds`／
  `cumulative_window_seconds`／`occlusion_grace_seconds` 三個累積停留規則欄位（見第四、五節）。
- `DWell.json` 裡已經用 `DWell_Plot.py` 實際標好 4 支攝影機的多邊形，第一階段 `--max-cameras 4`
  （預設值）會直接全部啟動。

`DWell_Plot.py` 原本只放在同層目錄的 `Luxriot` 專案，獨立維護；2026-12-09 起複製了一份到本專案
根目錄方便就地測試，但 Luxriot 那邊的版本仍是權威來源（見 [../CLAUDE.md](../CLAUDE.md) 跨專案
依賴關係一節），更新時要手動同步，不會自動同步。

---

## 七、待確認 / 待辦

| # | 議題 | 說明 |
|---|---|---|
| 1 | GPU 資源競爭實測 | 用 `nvidia-smi` 分別測 EVO baseline 與疊加 YOLO 後的 VRAM/Compute 使用率（需正式 4060 Ti 機器） |
| 2 | Camera 雙串流支援確認 | 確認 32 台 Camera 是否都支援同時輸出 mainstream(給EVO)+substream(給Python)，部分低階機種可能有限制 |
| 3 | ~~Track ID 遮擋補償~~ | ~~人被遮擋或快速移動時 track_id 可能中斷重編，造成計時誤重置~~ → 已解決：2026-12-10 `dwell.py` 加入 `occlusion_grace_sec` 容忍期，track 短暫消失（遮擋/漏偵測）時不會立即清空狀態，見第四節 |
| 4 | EVO 事件回寫串接 | `trigger_alarm` 是否要串接 EVO API 寫入事件、推播通知（Modbus TCP coil 已完成） |
| 5 | Modbus 對實際 PLC/SCADA 驗證 | 目前只用 `pymodbus.client` 端對端驗證過 set/reset，還沒接過真實 PLC/SCADA 確認位址對應與時序符合對方需求 |
| 6 | `IP_RTSP2.txt` / `DWell.json` 帳密安全性 | 兩個檔案的 RTSP URL 都是明文帳密，需限制檔案權限、不可進版控（目前兩者皆已進版控，待檢討是否調整） |
| 7 | 監看牆長寬比失真 | `cv2.resize` 直接縮放未保留原始比例，是否需改為 letterbox |
| 8 | ~~「離開後短暫消失又出現」的容錯~~ | ~~目前規則是離開立即歸零；若要容錯需加 grace period~~ → 已解決：跟第 3 項同一次變更，見第四節 occlusion 容忍期設計 |
| 13 | ~~`DWell_Plot.py` 補上累積規則輸入欄位~~ | ~~`cumulative_seconds`/`cumulative_window_seconds`/`occlusion_grace_seconds` 目前只能手動編輯 `DWell.json` 設定~~ → 已解決：2026-12-10 屬性面板補上對應三個輸入欄位，見第五節 |
| 9 | ~~真實 `DwellEvent` 觸發驗證~~ | ~~尚未實際等到一次真人連續停留滿門檻秒數觸發警報~~ → 已解決：2026-12-09 用離線安裝可攜包實測時真的觸發了一次，print + log + 快照三者都正常寫入 |
| 10 | 32 路全量負載測試 | 尚未在正式 GPU（4060 Ti）機器上測過，見 [../CLAUDE.md](../CLAUDE.md) 待辦 |
| 11 | 4060 Ti 正式機驅動相容性 | 離線安裝包目前釘的是 cu126 build（跟開發機 GTX 1660 Ti 驗證過的組合一致），4060 Ti 正式機實際驅動版本還沒確認是否相容，見 `Offline_Src_VAS_DWell/README.txt` |
| 12 | `VMS_Modbus.py` 定位未定 | 目前只是從 Luxriot 複製過來參考（模擬 VMS 端 server，跟本專案 `modbus_server.py` 角色不同），還沒決定要不要／怎麼改成對應測試 client |

---

## 八、建議測試順序（第一階段 4 台攝影機）

1. ✅ 先以 4 台攝影機跑通，驗證 dwell 計時邏輯正確、無誤報——用
   `python VAS_DWell.py --max-cameras 4 --device cpu` 實際連線 4 支真實攝影機跑了 20 秒以上，
   pipeline 無例外、2 支攝影機有真人被正確偵測+追蹤；2026-12-09 用離線安裝可攜包（`--device cuda`）
   實測時真的等到一次 `DwellEvent` 觸發，`alarm.py` 的 print + log + 快照輸出都正常
2. ✅（部分）用 `nvidia-smi` 監控 VRAM / Compute 使用率，抓 batch size 上限——開發機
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
| 警戒區判斷 | `cv2.pointPolygonTest`，以 bounding box 重心（幾何中心點）為判斷基準 |
| 配置管理 | `DWell.json`（`VAS_DWell.py` 唯一讀取的設定檔：串流來源+警戒區座標都在裡面，URL 即 camera_id，沿用 `DWell_Plot.py` 輸出，支援熱重載）；`IP_RTSP2.txt` 只有 `DWell_Plot.py` 用 |
| 監看牆 | Flask + MJPEG，2FPS 更新（配合警報網格 0.5 秒閃爍週期）；2x2~6x6 可選網格，疊圖多邊形+即時停留秒數+警報時 45 度紅色網格閃爍，`psutil`+`pynvml` 顯示 CPU/RAM/GPU 效能 |
| 警報快照 | 存下觸發當下 `camera_reader.latest_frame` 的複製品（原始 substream 解析度，非監看牆縮圖），疊多邊形+觸發者 bbox，存到 `SnapShot/Alarm_{ip}_{YYYYMMDD_HHMMSS}.jpg` |
| PLC/SCADA 聯動 | `VAS_DWell.py` 內建 Modbus TCP **Server**（`pymodbus`，`ModbusAlarmServer`），警報觸發時把 `DWell.json` 該路 `modbus_address` 對應 coil set 1、1 秒後自動 reset 0；`zero_mode=True` 讓 `modbus_address` 直接對應 protocol address（0-based） |

---

## 十、相關文件

| 文件 | 內容 |
|---|---|
| [../CLAUDE.md](../CLAUDE.md) | 專案層級指南：套件安裝、目錄結構、用法、跟 `..\Luxriot` 的外部依賴關係、已完成/待辦總表 |
| [archive/電子圍籬分析.md](./archive/電子圍籬分析.md) | 開發前的原始架構研究稿（已封存，本文件第二節取代） |
| [archive/dwell_py_開發指導方針.md](./archive/dwell_py_開發指導方針.md) | 開發前的 `dwell.py` 原始規格稿（已封存，本文件第四節取代） |
| [archive/VAS_DWell_Update.md](./archive/VAS_DWell_Update.md) | 逐次追加的原始需求筆記（已封存，內容已全部實作並整合進本文件） |
