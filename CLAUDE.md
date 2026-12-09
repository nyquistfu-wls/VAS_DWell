# VAS_DWell — 電子圍籬人形駐留偵測系統

對 IP Camera 做即時人形偵測、判斷是否在警戒多邊形內連續停留達門檻秒數並觸發警報的系統。
2026-12-07 從 `Luxriot`（同層目錄 `..\Luxriot`，網路設備搜尋/Luxriot）這個專案獨立出來，
原本跟 Luxriot API 工具箱放在同一個 git repo 裡（程式碼互不 import，純粹共用資料夾與打包腳本），
現在是完全獨立的專案，各自演進、各自 commit。

## 跟 `..\Luxriot` 專案的外部依賴關係

本專案程式碼不 import `..\Luxriot` 的任何東西，但有兩個**人工**的跨專案依賴，拆專案後要自己留意：

1. **`DWell.json`**（警戒區設定，本專案唯一設定檔）的格式是由 `..\Luxriot\DWell_Plot.py`
   （電子圍籬多邊形點位標註 GUI 工具，留在 Luxriot 專案，獨立維護）定義並寫出的。本專案目前這份
   `DWell.json` 是搬專案當天從 Luxriot 複製過來的最後一份資料；之後如果要用 `DWell_Plot.py`
   重新畫圍籬點位，一樣是在 `..\Luxriot` 那邊畫完存檔，再把 `DWell.json` 複製覆蓋到這裡。
2. **可攜式打包工具（原 `Build_Offline.py`，已移除，見下方待辦）**：之後重寫時，打包離線安裝版會
   順便把 `DWell_Plot.py`（圍籬點位標註 GUI，讓現場人員能就地調整警戒區，不用回開發機）一起打進產出
   目錄。這支程式的原始碼不在本專案裡，要從 `../Luxriot/DWell_Plot.py` 讀取。

## 需要套件

`pip install opencv-python ultralytics flask pymodbus`（ultralytics 會一併裝 torch，預設是 CPU 版）。
開發機 (GTX 1660 Ti) 已另外裝 CUDA 版 torch：
```
pip install --index-url https://download.pytorch.org/whl/cu126 torch==2.13.0+cu126 torchvision==0.28.0+cu126
```
（驅動回報最高支援 CUDA 12.5，但 cu126 build 實測仍可正常跑；`torch.cuda.is_available()` 為 True）。
正式機换不同顯卡/驅動版本時，要重新確認對應的 cuXXX 版本可用。

## 目錄結構

- 專案根目錄：`VAS_DWell.py`（主程式）、`DWell.json`（唯一設定檔）、`yolov8n.pt`（模型權重）
- `Module/`：子功能模組 —— `camera_reader.py`、`detector.py`、`dwell.py`、`zone_loader.py`、
  `alarm.py`、`modbus_server.py`、`mosaic_server.py`、`test_dwell.py`
- `MarkDown/`：`VAS_DWell.md`（總覽，含完整架構/規格/決策紀錄）、`VAS_DWell_Update.md`（逐次追加的
  需求清單）、`電子圍籬分析.md`（最初的整體架構規格原文）、`dwell_py_開發指導方針.md`（`dwell.py`
  的詳細規格原文）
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
  切換 2x2~6x6 顯示方式（`/stream?grid=N`），選的格數超過目前 `--max-cameras` 啟動的攝影機數時多出來
  的格子畫空白，不是錯誤

## 已完成

- 電子圍籬人形駐留偵測系統第一階段（4 台攝影機），已用真實攝影機跑通端對端 pipeline
  （20 秒以上無例外，2 支攝影機有真人被正確偵測+追蹤），`dwell.py` 7 項 pytest 全過；警報現在會同時
  print + 寫 log + 存快照（`SnapShot/`）+ 觸發內建 Modbus TCP Server 的 coil（`modbus_server.py`，
  已用 `pymodbus.client` 端對端驗證 set/reset 行為）
- 2026-12-07：從 Luxriot 專案獨立出來，成為同層目錄的獨立專案
- 2026-12-09：建立 git repo（`github.com/nyquistfu-wls/VAS_DWell`）；移除尚未驗證過的
  `Build_Offline.py` 與 `Offline_Src/`/`Offline_VAS_DWell/`（原從 Luxriot 的 `Build_USB.py` 拆出改寫，
  但拆專案後還沒在新位置重跑驗證過）——先把核心功能全部做完、測過，才重新寫可攜式打包（portable）
  工具，避免邊做功能邊維護一支還會變動的打包腳本

## 待辦

- 尚未實際驗證觸發過一次真實 `DwellEvent` 警報、尚未接過真實 PLC/SCADA、尚未在正式 GPU（4060 Ti）
  機器上測過 32 路全量負載，詳見 `MarkDown/VAS_DWell.md`
- 等上述核心功能都做完、測過，再重新寫可攜式打包工具（取代舊的 `Build_Offline.py`）：產出離線安裝
  可攜包、打包時從 `../Luxriot/DWell_Plot.py` 帶入圍籬點位標註 GUI，細節可參考本檔案舊版本的
  「Build_Offline.py」章節（git log 裡找）
