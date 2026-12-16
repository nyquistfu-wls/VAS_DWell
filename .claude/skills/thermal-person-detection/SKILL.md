---
name: thermal-person-detection
description: 熱影像攝影機（白熱/黑熱調色盤，如 Hanwha TNM-C4960TD）人形偵測與警戒區入侵警報：不需 GPU 的高亮低紋理人形偵測、多幀確認追蹤、腳點多邊形警戒、快照與 CSV 警報。用於熱像人形偵測、thermal person detection、熱像周界警戒，或把熱像偵測整合進電子圍籬／監控應用程式。
---

# 熱影像人形偵測與警戒

## 何時用
- 熱像攝影機（灰階白熱或黑熱）要偵測人形並對警戒區發報
- 把熱像通道整合進既有的電子圍籬／32 路監控程式（YOLO + ByteTrack + DwellTracker 架構）
- 調整熱像誤報／漏報

## 核心結論（已在北門2 現場截圖驗證）
- **不要直接用 COCO YOLOv8 偵測熱像人形**：實測漏掉明顯的白色人形，且把暗色樹幹誤判為 person。
- 有效特徵：人在白熱畫面是「**高亮 + 表面平滑（局部標準差低）+ 直立外形**」。
  葉縫天空、樹冠雖亮但紋理雜亂，以局部標準差排除。
- 亮度門檻用自適應：`thr = max(abs_min, median + hot_ratio*(255-median))`，抗 AGC 自動增益。
- 實測：8/8 張有人畫面偵測成功，無人畫面 0 誤報；殘留誤報為上方葉縫小塊 → **以警戒區排除天空/樹冠**。
- 下半身較冷時框只到上半身，腳點會偏高（例：352 圖），警戒區下緣要留餘裕。

## 檔案（scripts/）
| 檔案 | 職責 |
|---|---|
| `thermal_detector.py` | `ThermalPersonDetector.detect(frame) -> list[Detection]`，純 OpenCV/NumPy |
| `thermal_alarm.py` | `SimpleTracker`（IoU、連續 N 幀確認）、`Zone`/`load_zones`、`AlarmManager`（停留秒數、冷卻、快照、CSV、callback）、`draw` |
| `run_thermal.py` | CLI：RTSP 即時或圖片資料夾測試，`is_thermal()` 自動略過可見光畫面 |
| `zones_th.txt` | 警戒區範例（640x480 座標，`名稱;x,y x,y ...`） |

處理流程固定縮放到 **640×480**（熱像原生解析度），所有座標、面積參數以此為基準。

## 使用步驟
1. 取得熱像串流：Hanwha Wisenet 通常 `rtsp://user:pass@IP/<ch>/profile<N>/media.smp`，
   雙感測器機種熱像通道 profile 需在相機網頁確認（不要猜，先用 ffprobe/VLC 驗證）。
2. 先用截圖或錄影跑離線測試：
   `python scripts/run_thermal.py --source <資料夾> --crop x,y,w,h --zones zones.txt --out 測試結果`
   （網頁截圖需 `--crop` 裁出影像區；直接存的熱像畫面不用）
3. 看 `測試結果/*_result.jpg` 調參與畫警戒區，參見 `references/tuning.md`。
4. 即時：`python scripts/run_thermal.py --source "<rtsp>" --cam TH01 --zones zones.txt --dwell 1 --confirm 3 --show`
5. 整合到應用程式：依 `references/integration.md`。
6. 修改偵測邏輯後跑 `pytest tests/`。

## 規則
- 偵測器保持無狀態、不依賴 YOLO/GPU；追蹤與警報邏輯與 cv2 繪圖分離（SRP）。
- 位置判斷一律用腳點（框底中心）+ `cv2.pointPolygonTest`，與電子圍籬一致。
- 熱像與可見光共用一套 YOLO batch 時，熱像通道不要送進 YOLO，改走本偵測器。
- 中文路徑讀寫用 `cv2.imdecode(np.fromfile(...))` / `cv2.imencode(...).tofile(...)`。
- 帳密不要寫死在程式裡，沿用專案 `rtsp.txt` 或環境變數。
