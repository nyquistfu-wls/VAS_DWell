# VAS_DWell — 電子圍籬人形駐留偵測系統

- 對 IP Camera 做即時人形偵測、判斷是否在警戒多邊形內連續停留達門檻秒數並觸發警報的系統。
- 2026-12-07 從 `Luxriot`（同層目錄 `..\Luxriot`，網路設備搜尋/Luxriot）這個專案獨立出來，
原本跟 Luxriot API 工具箱放在同一個 git repo 裡（程式碼互不 import，純粹共用資料夾與打包腳本），
現在是完全獨立的專案，各自演進、各自 commit。

## 跟 `..\Luxriot` 專案的歷史淵源（`..\Luxriot` 目錄準備移除，已非外部依賴）

`..\Luxriot` 目錄**準備移除**；本專案程式碼本來就不 import `..\Luxriot` 的任何東西，移除後對
`VAS_DWell.py` 的執行完全沒有影響。以下記錄的是純粹的歷史淵源，不是現在進行式的依賴關係：

1. **`DWell_Plot.py`**（電子圍籬多邊形點位標註 GUI，讀/寫本專案唯一設定檔 `DWell.json`）：原本只放在
   Luxriot 專案，2026-12-09 複製了一份到本專案根目錄。**`..\Luxriot` 移除後，本專案這份就是唯一
   版本**，不再有「要手動從 Luxriot 複製新版過來」這件事，之後的新功能/改格式都直接在本專案這份上
   做。`DWell.json` 本身是當初搬專案那天從 Luxriot 複製過來的最後一份資料，之後都由本專案自行維護。
2. **`VMS_Modbus.py`**（模擬 VMS 端 Modbus TCP server 的測試小工具，tkinter GUI，可手動切換 8 個
   bit）：跟本專案 `Module/modbus_server.py`（`ModbusAlarmServer`）是不同角色——`VMS_Modbus.py`
   是「模擬被讀取的 server」，本專案自己的 `modbus_server.py` 本身也是 server（給外部 PLC/SCADA 讀），
   所以 `VMS_Modbus.py` 目前只是參考/對照用，不是本專案 Modbus 功能的測試 client。同樣在 `..\Luxriot`
   移除後由本專案這份自行維護。
3. **`IP_RTSP2.txt`**：`DWell_Plot.py` 預設讀這個清單來選擇要新增標註的攝影機來源，內容是本專案
   目前 4 支攝影機的 substream RTSP URL（跟 `DWell.json` 現有 key 一致）。Luxriot 那邊原本有一份
   網段/mainstream 不同的 `IP_RTSP.txt` 測試清單，`..\Luxriot` 移除後會一併消失，不影響本專案；
   之後新增攝影機時直接把新的 RTSP URL 加進本專案這份清單即可。

## 需要套件

`pip install opencv-python ultralytics flask pymodbus pillow`（ultralytics 會一併裝 torch，預設是
CPU 版；`pillow` 是 `DWell_Plot.py` GUI 用的，主程式 `VAS_DWell.py` 不需要）。
開發機 (GTX 1660 Ti) 已另外裝 CUDA 版 torch：
```
pip install --index-url https://download.pytorch.org/whl/cu126 torch==2.13.0+cu126 torchvision==0.28.0+cu126
```
（驅動回報最高支援 CUDA 12.5，但 cu126 build 實測仍可正常跑；`torch.cuda.is_available()` 為 True）。
正式機换不同顯卡/驅動版本時，要重新確認對應的 cuXXX 版本可用。

## 目錄結構

- 專案根目錄：`VAS_DWell.py`（主程式）、`DWell.json`（唯一設定檔）、`yolov8n.pt`（模型權重）、
  `AlarmMonitor.py`（警報監看視窗，獨立 tkinter GUI，上方工具列有「重新載入設定」「結束所有程式」
  兩個按鈕（打 `mosaic_server.py` 的 `/reload`／`/shutdown`）；兩個分頁：「即時監看」當 HTTP client
  連去 `mosaic_server.py` 的 `/stream?grid=N` 顯示監看牆畫面（1x1/2x2/3x3 切換，另有「攝影機」下拉
  選單可指定 1x1 只看哪一支）；「警報記錄」輪詢 `log/`＋`SnapShot/` 顯示即時警報清單+最新快照縮圖。
  `VAS_DWell.py` 預設自動啟動為子行程，`--no-gui` 可關閉，`--no-mosaic` 時會自動傳 `--no-stream`
  停用即時監看分頁（工具列兩個按鈕也會因為打不到 `mosaic_server.py` 而跳錯誤訊息），也可獨立執行）、
  `DWell_Plot.py`／`VMS_Modbus.py`（獨立 GUI 小工具，原從 `..\Luxriot` 複製，該目錄已準備移除，
  見上方歷史淵源說明）、
  `IP_RTSP2.txt`（`DWell_Plot.py` 的攝影機來源清單，見上方外部依賴關係第 3 點）
- `Module/`：子功能模組 —— `camera_reader.py`、`detector.py`、`dwell.py`、`zone_loader.py`、
  `alarm.py`、`modbus_server.py`、`mosaic_server.py`、`test_dwell.py`
- `MarkDown/`：`VAS_DWell.md` 是**唯一**現行架構/規格總覽文件（2026-12-09 重整，含模組清單、
  `dwell.py` 核心規格、設定檔格式、待辦）；`archive/` 底下是開發前的原始研究稿與需求筆記
  （`電子圍籬分析.md`、`dwell_py_開發指導方針.md`、`VAS_DWell_Update.md`），內容已全部整合進
  `VAS_DWell.md`，只留作歷史參考、不再更新
- `SnapShot/`、`log/`：執行期輸出（警報快照、每日警報 log），gitignore，第一次執行自動建立

**所有腳本都要在專案根目錄下執行**，例如 `python VAS_DWell.py`。設定檔/模型檔路徑都是相對於執行時的
工作目錄，不是腳本檔案位置。

## 用法

```bash
python VAS_DWell.py                        # 讀 DWell.json，第一階段預設只取前 4 支攝影機
python VAS_DWell.py --max-cameras 32       # 正式規模
python VAS_DWell.py --no-mosaic            # 不啟動監看牆網頁
python VAS_DWell.py --no-modbus            # 不啟動 Modbus TCP Server
python VAS_DWell.py --modbus-port 5020     # 換 Modbus TCP 監聽埠號（預設 502）
python VAS_DWell.py --no-gui               # 不自動開啟警報監看視窗（AlarmMonitor.py）
```

本系統全程只用攝影機的 substream，不使用/不觸碰 mainstream（mainstream 是 Luxriot EVO 錄影專用，
跟本專案無關）。

## 模組說明

- `camera_reader.py`：每支攝影機一個執行緒讀 RTSP，8FPS 節流、斷線自動重連
- `detector.py`：YOLOv8n 批次偵測（`model.predict()`）+ 每支攝影機各自一個獨立 `BYTETracker` 實例——
  **沒有直接用 `model.track()`**，因為傳入解碼後的 numpy 影格清單時，ultralytics 只會建立一個共用
  tracker 給全部影格用，32 路的追蹤身分會混在一起；改成手動逐路呼叫 `BYTETracker.update()` 才正確
- `dwell.py`：純邏輯的停留計時判斷模組（`DwellTracker`），有 `Module/test_dwell.py` 完整 pytest 覆蓋
- `zone_loader.py`：讀 `DWell.json`，把正規化比例座標的多邊形點位換算回各攝影機實際解析度
- `alarm.py`：警報觸發時三件事都做——print + 寫入 `log/Alarm_log_{YYYY-MM-DD}.log`（依事件時間戳記
  自動每日換檔，`--log-dir` 可改目錄）；存一張快照到
  `SnapShot/Alarm_{camera_ip}_{YYYYMMDD_HHMMSS}.jpg`（`--snapshot-dir` 可改目錄，疊警戒多邊形+觸發者
  的 bounding box，畫在 `camera_reader` 最新一張原始影格的**複製品**上，不會動到原始影格；影格若剛好
  拿不到 (`frame=None`，例如攝影機正在重連) 就略過存檔，不算失敗）；呼叫
  `modbus_server.pulse_coil()`。目錄不存在都會自動建立。EVO 事件回寫還沒開發
- `modbus_server.py`：內建的 Modbus TCP **Server**（`ModbusAlarmServer`，用 `pymodbus`），供外部
  PLC/SCADA 連進來讀 coil 狀態；警報觸發時把該路攝影機對應的 coil address（讀 `DWell.json` 該路的
  `modbus_address` 欄位，未設定則不觸發 modbus）set `"1"`，1 秒後 (`threading.Timer`，非阻塞) 自動
  reset `"0"`。**`zero_mode=True`**：`modbus_address` 直接對應 protocol address（0-based），外部
  PLC/SCADA 讀取位址設定也要用同一套，不要套用傳統 Modicon 1-based 命名習慣多加 1。預設監聽
  `0.0.0.0:502`（`--modbus-host`/`--modbus-port` 可改，`--no-modbus` 關閉；埠號被佔用/沒權限會在
  啟動時就印警告並繼續跑，不會讓整個程式掛掉，只是警報不會觸發 modbus）
- `mosaic_server.py`：監看牆，每格 640x480（子碼流原始尺寸剛好相符時直接用，不 resize/不失真；尺寸
  不同才縮放），Flask + MJPEG，跟 AI 分析共用 `camera_reader` 抓到的畫面；疊圖警戒多邊形 + 每個追蹤中
  人形的即時停留秒數（讀 `BatchInferenceLoop.get_latest_tracks()`），上方另有 CPU/RAM/GPU 效能列
  （`psutil`+`pynvml`，兩者都隨 `ultralytics` 一併裝好，不用另外 `pip install`）；網頁上方下拉選單可
  切換 2x2~6x6 顯示方式（`/stream?grid=N`，`grid=1` 時另可加 `camera=<index>` 指定要看哪一支），選的
  格數超過目前 `--max-cameras` 啟動的攝影機數時多出來的格子畫空白，不是錯誤；另提供三個給
  `AlarmMonitor.py` 用的 endpoint——`/cameras`（GET，攝影機清單，只給 index+IP 不含帳密）、
  `/reload`（POST，觸發重新載入 `DWell.json`，實際動作留給 inference thread 做避免跨執行緒競態）、
  `/shutdown`（POST，設 `stop_event` 讓 `VAS_DWell.py` 走正常關閉流程）——這三個都定義在 Flask app
  裡，`--no-mosaic` 時不存在

## 已完成

- 電子圍籬人形駐留偵測系統第一階段（4 台攝影機），已用真實攝影機跑通端對端 pipeline
  （20 秒以上無例外，2 支攝影機有真人被正確偵測+追蹤），`dwell.py` 7 項 pytest 全過；警報現在會同時
  print + 寫 log + 存快照（`SnapShot/`）+ 觸發內建 Modbus TCP Server 的 coil（`modbus_server.py`，
  已用 `pymodbus.client` 端對端驗證 set/reset 行為）
- 2026-12-07：從 Luxriot 專案獨立出來，成為同層目錄的獨立專案
- 2026-12-09：建立 git repo（`github.com/nyquistfu-wls/VAS_DWell`）；移除尚未驗證過的
  `Build_Offline.py` 與 `Offline_Src/`/`Offline_VAS_DWell/`（原從 Luxriot 的 `Build_USB.py` 拆出改寫，
  但拆專案後還沒在新位置重跑驗證過）——先把核心功能全部做完、測過，才重新寫可攜式打包（portable）
  工具，避免邊做功能邊維護一支還會變動的打包腳本；另外把 `DWell_Plot.py`／`VMS_Modbus.py` 從
  `..\Luxriot` 複製一份到本專案方便就地測試（Luxriot 那邊仍是權威來源，見上方外部依賴關係）；
  建立 `IP_RTSP2.txt`；重整 `MarkDown/` 文件結構——`VAS_DWell.md` 整理成唯一現行總覽，開發前的
  原始研究稿/需求筆記移到 `MarkDown/archive/` 封存（程式碼架構審查後維持原狀，已是清晰的
  single-responsibility 模組劃分，不需要重構）
- 2026-12-10：新增 `AlarmMonitor.py`——獨立 tkinter 警報監看視窗，不用盯著命令列視窗也能監看觸發
  狀態；「警報記錄」分頁輪詢 `alarm.py` 寫出的 `log/Alarm_log_{date}.log` 跟 `SnapShot/` 快照顯示
  即時警報清單+最新快照縮圖；「即時監看」分頁當 HTTP client 接 `mosaic_server.py` 的
  `/stream?grid=N`（MJPEG），直接顯示監看牆已疊好的畫面（多邊形+追蹤框+停留秒數+警報閃爍），
  提供 1x1/2x2/3x3 切換（`mosaic_server.py` 的 `GRID_OPTIONS` 同步加了 `1`）。`VAS_DWell.py` 預設
  自動把它當子行程啟動（`--no-gui` 可關閉；`--no-mosaic` 時自動傳 `--no-stream` 停用即時監看分頁），
  也可完全獨立執行——不 import 本專案任何 Python 程式碼，只讀檔案+打 HTTP，用 FFD8/FFD9 JPEG
  標記直接切 multipart 串流，不用額外套件
- 2026-12-10（續）：強化 `VAS_DWell.py` 啟動/關閉流程——`SIGINT` handler 移到 `main()` 最前面（任何
  thread/process 啟動前）、把建立 `pool`/`pipeline`/`modbus`/推論執行緒/`mosaic` 執行緒/
  `AlarmMonitor.py` 子行程到進入主迴圈整段包進 `try/finally`，確保啟動期間任何中斷/例外都會執行
  `pool.stop()` + `gui_process.terminate()`，不會讓 Windows 上的 `AlarmMonitor.py` 子行程變孤兒
  視窗；`gui_process` 也改成排在 `mosaic_thread` 之後才啟動。另外幫 `AlarmMonitor.py` 加了跟主程式
  即時互動的管道：`mosaic_server.py` 新增 `/cameras`（攝影機清單）、`/reload`（觸發重新載入
  `DWell.json`）、`/shutdown`（讓主程式正常關閉）三個 endpoint，`AlarmMonitor.py` 對應新增「重新
  載入設定」「結束所有程式」工具列按鈕，「即時監看」分頁新增「攝影機」下拉選單可指定 1x1 只看
  哪一支；同時實測校正了 192.168.0.231 這路的 `object_size` 範圍（原本設太窄，偵測框全被當雜訊
  濾掉），確認校正後拿掉之前為了找實際尺寸暫時加的 debug print

## 離線安裝打包（在本專案目錄之外，上一層）

2026-12-09 起恢復可攜式打包，但刻意放在本專案 `VAS_DWell/` 子目錄**之外**（跟 `..\Luxriot` 同層的
`網路設備搜尋/` 目錄下），不進本專案的 git repo；`..\Luxriot` 目錄本身已準備移除，不影響這裡——
下面兩個打包用目錄一直都是獨立的，從來沒有共用過 Luxriot 的東西：

- `../Build_Offline_VAS_DWell.py`：打包腳本（取代舊的 `Build_Offline.py`，路徑改成從上一層讀
  `VAS_DWell/` 底下的程式）
- `../Offline_Src_VAS_DWell/`：打包素材（python.org embeddable 3.12.10 + wheels，獨立於原本
  `..\Luxriot\Offline_Src`，不共用——因為 pymodbus 刻意釘在 3.6.9，新版 3.16.3 會把
  `ModbusSlaveContext` 改名成 `ModbusDeviceContext` 導致 import 失敗）
- `../VAS_DWell_離線安裝/`：打包產出，`9_自我檢查.bat`（`_selftest.py`）15 項全過，用打包出來的
  可攜式 Python 實際跑過 `VAS_DWell.py --device cuda`，4 支真實攝影機中 2 支連線成功、
  **第一次實際觸發並驗證了一次真實 `DwellEvent` 警報**（print + log + 快照三者都正常寫入）
- 目前 wheels 裡的 torch 是 **CUDA cu126 版**（`torch==2.13.0+cu126`，跟開發機 GTX 1660 Ti
  驗證過的組合一致），不是原設計的 CPU 版——因為目標正式機是 RTX 4060 Ti，需要 GPU 推論；
  細節與「驅動版本跟開發機不同時要怎麼辦」見 `Offline_Src_VAS_DWell/README.txt`

## 待辦

- 尚未接過真實 PLC/SCADA、尚未在正式 GPU（4060 Ti）機器上測過 32 路全量負載，也還沒確認 4060 Ti
  那台機器實際的驅動版本是否跟 cu126 相容，詳見 `MarkDown/VAS_DWell.md`
- `VMS_Modbus.py` 目前只是原從 Luxriot 複製過來參考（`..\Luxriot` 已準備移除，本專案這份是唯一
  版本），還沒決定要不要／怎麼改成本專案 `modbus_server.py` 的對應測試 client
