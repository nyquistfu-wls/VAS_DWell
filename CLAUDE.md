# VAS_DWell — 電子圍籬人形駐留偵測系統

對 IP Camera 做即時人形偵測、判斷是否在警戒多邊形內連續停留達門檻秒數並觸發警報的系統。
2026-12-07 從 `Luxriot`（同層目錄 `..\Luxriot`，網路設備搜尋/Luxriot）這個專案獨立出來，
原本跟 Luxriot API 工具箱放在同一個 git repo 裡（程式碼互不 import，純粹共用資料夾與打包腳本），
現在是完全獨立的專案，各自演進、各自 commit。

## 跟 `..\Luxriot` 專案的外部依賴關係

本專案程式碼不 import `..\Luxriot` 的任何東西。`DWell_Plot.py`、`VMS_Modbus.py` 這兩支獨立執行的
GUI 小工具原本只放在 Luxriot 專案，2026-12-09 起**複製**了一份到本專案根目錄方便就地測試，但
Luxriot 那邊的版本仍是**權威來源 (source of truth)**，獨立維護、往後也會繼續演進：

1. **`DWell_Plot.py`**（電子圍籬多邊形點位標註 GUI，讀/寫本專案唯一設定檔 `DWell.json`）：Luxriot
   那邊若有更新（新功能、改格式），要手動把新版複製過來覆蓋本專案這份，兩邊不會自動同步。
   `DWell.json` 本身目前是搬專案當天從 Luxriot 複製過來的最後一份資料。
2. **`VMS_Modbus.py`**（模擬 VMS 端 Modbus TCP server 的測試小工具，tkinter GUI，可手動切換 8 個
   bit）：跟本專案 `Module/modbus_server.py`（`ModbusAlarmServer`）是不同角色——`VMS_Modbus.py`
   是「模擬被讀取的 server」，本專案自己的 `modbus_server.py` 本身也是 server（給外部 PLC/SCADA 讀），
   所以 `VMS_Modbus.py` 目前只是參考/對照用，不是本專案 Modbus 功能的測試 client。
3. **`IP_RTSP2.txt`**：`DWell_Plot.py` 預設讀這個清單來選擇要新增標註的攝影機來源，內容是本專案
   目前 4 支攝影機的 substream RTSP URL（跟 `DWell.json` 現有 key 一致）。Luxriot 那邊的
   `IP_RTSP.txt` 是不同網段/mainstream 的測試清單，不能直接複製套用；之後新增攝影機時要手動把
   新的 RTSP URL 加進這份清單。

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
  `DWell_Plot.py`／`VMS_Modbus.py`（獨立 GUI 小工具，從 `..\Luxriot` 複製，見上方外部依賴關係）、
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
  工具，避免邊做功能邊維護一支還會變動的打包腳本；另外把 `DWell_Plot.py`／`VMS_Modbus.py` 從
  `..\Luxriot` 複製一份到本專案方便就地測試（Luxriot 那邊仍是權威來源，見上方外部依賴關係）；
  建立 `IP_RTSP2.txt`；重整 `MarkDown/` 文件結構——`VAS_DWell.md` 整理成唯一現行總覽，開發前的
  原始研究稿/需求筆記移到 `MarkDown/archive/` 封存（程式碼架構審查後維持原狀，已是清晰的
  single-responsibility 模組劃分，不需要重構）

## 離線安裝打包（在本專案目錄之外，上一層）

2026-12-09 起恢復可攜式打包，但刻意放在本專案 `VAS_DWell/` 子目錄**之外**，跟
`D:\Qsync\Python\網路設備搜尋\Luxriot` 同一層，不進本專案的 git repo：

- `../Build_Offline_VAS_DWell.py`：打包腳本（取代舊的 `Build_Offline.py`，路徑改成從上一層讀
  `VAS_DWell/` 底下的程式）
- `../Offline_Src_VAS_DWell/`：打包素材（python.org embeddable 3.12.10 + wheels，獨立於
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
- `VMS_Modbus.py` 目前只是從 Luxriot 複製過來參考，還沒決定要不要／怎麼改成本專案
  `modbus_server.py` 的對應測試 client
