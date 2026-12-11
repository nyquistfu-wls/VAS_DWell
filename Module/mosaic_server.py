#!/usr/bin/env python3
# 監看牆：跟 mosaic 原始構想（32 路純畫面監看、不佔用 GPU）不同，這版會疊圖警戒多邊形 + 每個追蹤中
# 人形的即時停留秒數（讀 detector.py 的 BatchInferenceLoop 最新結果，不重新跑推論），並在頁面上方
# 顯示 CPU/RAM/GPU 即時效能，方便邊看畫面邊確認資源負載。
#
# 規格來源: MarkDown/VAS_DWell.md 第三節——網頁上有下拉選單切換 2x2~6x6 顯示方式；格子固定
# 640x480，以「不修改子碼流尺寸」為原則——子碼流原始尺寸剛好是 640x480 時直接使用，不 resize。
#
# 網格大小是每次請求 /stream 時才決定 (query string ?grid=N)，不影響 camera_reader 實際啟動了幾支
# 攝影機 (那由 VAS_DWell.py --max-cameras 控制)——選的格數超過目前啟動的攝影機數時，多出來的格子
# 畫空白 (_empty_cell)，不是錯誤。多邊形疊圖用的是正規化比例座標 (zone.polygon_px)，格子尺寸改變時
# 比例自動維持，不需要另外換算。

from __future__ import annotations

import re
import threading
import time

import cv2
import numpy as np
import psutil
from flask import Flask, Response, request

from camera_reader import CameraReaderPool
from detector import BatchInferenceLoop
from zone_loader import ZoneLoader

try:
    import pynvml

    pynvml.nvmlInit()
    _GPU_HANDLE = pynvml.nvmlDeviceGetHandleByIndex(0)
except Exception:
    pynvml = None
    _GPU_HANDLE = None

CELL_W = 640
CELL_H = 480
STATUS_BAR_H = 30
GRID_OPTIONS = (1, 2, 3, 4, 5, 6)
DEFAULT_GRID_N = 2
# 警報網格要用 0.5 秒為週期閃爍，畫面更新速度至少要跟閃爍週期一樣快才「看得到」在閃——
# 原本 32 路純監看只給 1FPS 就夠 (見 VAS_DWell.md 第三節)，但一旦要疊圖閃爍效果，1 秒一張只會隨機
# 定格在亮或暗其中一格，感覺不到閃爍，所以第一階段這版改成 2FPS，剛好對上 0.5 秒的閃爍相位切換。
UPDATE_FPS = 2.0

_IP_RE = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")

# 停留秒數超過門檻幾成，框線/文字顏色就轉換 (BGR)：綠→黃橘→紅(已觸發警報)
COLOR_NORMAL = (0, 200, 0)
COLOR_APPROACHING = (0, 165, 255)
COLOR_ALARMED = (0, 0, 255)
COLOR_OUTSIDE = (150, 150, 150)

# 警報中：多邊形內疊加 45 度紅色網格，0.5 秒閃爍一次；用透明混合疊在畫面上，不覆蓋、不修改原始影格
# (每次都是畫在 cv2.resize() 產生的新陣列上，camera_reader 裡存的原始影格完全不會被動到)。
ALARM_HATCH_SPACING = 50
ALARM_HATCH_COLOR = (0, 0, 255)
ALARM_HATCH_ALPHA = 0.5
ALARM_BLINK_PERIOD = 0.5


def _camera_label(camera_id: str) -> str:
    m = _IP_RE.search(camera_id)
    return m.group(0) if m else camera_id[:24]


def _gpu_stats() -> dict | None:
    if _GPU_HANDLE is None:
        return None
    try:
        util = pynvml.nvmlDeviceGetUtilizationRates(_GPU_HANDLE)
        mem = pynvml.nvmlDeviceGetMemoryInfo(_GPU_HANDLE)
        return {
            "util": util.gpu,
            "mem_used_mb": mem.used // (1024 * 1024),
            "mem_total_mb": mem.total // (1024 * 1024),
        }
    except Exception:
        return None


def _draw_status_bar(canvas: np.ndarray, width: int, device: str) -> None:
    cpu = psutil.cpu_percent(interval=None)
    ram = psutil.virtual_memory().percent
    gpu = _gpu_stats()

    parts = [f"CPU {cpu:4.0f}%", f"RAM {ram:4.0f}%"]
    if gpu is not None:
        parts.append(f"GPU {gpu['util']:3d}%  VRAM {gpu['mem_used_mb']}/{gpu['mem_total_mb']}MiB")
    else:
        parts.append("GPU N/A")
    parts.append(f"推論裝置: {device}")
    text = "    ".join(parts)

    cv2.rectangle(canvas, (0, 0), (width, STATUS_BAR_H), (25, 25, 25), -1)
    cv2.putText(
        canvas, text, (10, STATUS_BAR_H - 9), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (230, 230, 230), 1, cv2.LINE_AA
    )


def _no_signal_cell(label: str) -> np.ndarray:
    cell = np.zeros((CELL_H, CELL_W, 3), dtype=np.uint8)
    text = "NO SIGNAL"
    size, _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.7, 1)
    origin = ((CELL_W - size[0]) // 2, (CELL_H + size[1]) // 2)
    cv2.putText(cell, text, origin, cv2.FONT_HERSHEY_SIMPLEX, 0.7, (110, 110, 110), 1, cv2.LINE_AA)
    _draw_camera_label(cell, label)
    return cell


def _empty_cell() -> np.ndarray:
    """網格格數超過目前啟動的攝影機數時，多出來的格子用這個 (純黑，不畫任何文字)。"""
    return np.zeros((CELL_H, CELL_W, 3), dtype=np.uint8)


def _draw_camera_label(cell: np.ndarray, label: str) -> None:
    w = min(CELL_W, 12 + len(label) * 9)
    cv2.rectangle(cell, (0, 0), (w, 20), (20, 20, 20), -1)
    cv2.putText(cell, label, (4, 15), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)


def _draw_zone(cell: np.ndarray, zone) -> None:
    polygon = zone.polygon_px(CELL_W, CELL_H).astype(np.int32).reshape(-1, 1, 2)
    bgr = tuple(reversed(zone.line_color))
    cv2.polylines(cell, [polygon], True, bgr, max(1, zone.line_width // 2), cv2.LINE_AA)


def _blink_on(period: float = ALARM_BLINK_PERIOD) -> bool:
    return int(time.time() / period) % 2 == 0


def _draw_alarm_hatch(cell: np.ndarray, zone) -> None:
    """警報中：在多邊形範圍內畫 45 度紅色網格，透明混合疊上去，不擋住底下的畫面內容。"""
    h, w = cell.shape[:2]
    polygon = zone.polygon_px(w, h).astype(np.int32).reshape(-1, 1, 2)

    zone_mask = np.zeros((h, w), dtype=np.uint8)
    cv2.fillPoly(zone_mask, [polygon], 255)

    hatch_mask = np.zeros((h, w), dtype=np.uint8)
    for c in range(-h, w, ALARM_HATCH_SPACING):  # 45 度：左上→右下
        cv2.line(hatch_mask, (c, 0), (c + h, h), 255, 1, cv2.LINE_AA)
    for c in range(0, w + h, ALARM_HATCH_SPACING):  # 135 度：右上→左下，兩組交叉成網格
        cv2.line(hatch_mask, (c, 0), (c - h, h), 255, 1, cv2.LINE_AA)

    hatch_in_zone = cv2.bitwise_and(zone_mask, hatch_mask) > 0
    if not hatch_in_zone.any():
        return

    overlay = cell.copy()
    overlay[hatch_in_zone] = ALARM_HATCH_COLOR
    cv2.addWeighted(overlay, ALARM_HATCH_ALPHA, cell, 1 - ALARM_HATCH_ALPHA, 0, dst=cell)


def _draw_tracks(cell: np.ndarray, tracks, src_w: int, src_h: int, dwell_seconds: float) -> None:
    sx, sy = CELL_W / src_w, CELL_H / src_h
    for snap in tracks:
        x1, y1, x2, y2 = snap.bbox
        pt1 = (int(x1 * sx), int(y1 * sy))
        pt2 = (int(x2 * sx), int(y2 * sy))

        if not snap.inside:
            cv2.rectangle(cell, pt1, pt2, COLOR_OUTSIDE, 1)
            continue

        if snap.alarmed:
            color = COLOR_ALARMED
        elif dwell_seconds > 0 and snap.dwell_time >= dwell_seconds * 0.7:
            color = COLOR_APPROACHING
        else:
            color = COLOR_NORMAL

        cv2.rectangle(cell, pt1, pt2, color, 2)
        label = f"{snap.dwell_time:.1f}s" + (" ALARM" if snap.alarmed else "")
        label_y = max(14, pt1[1] - 6)
        cv2.putText(cell, label, (pt1[0], label_y), cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1, cv2.LINE_AA)


def build_mosaic(
    pool: CameraReaderPool,
    zone_loader: ZoneLoader,
    pipeline: BatchInferenceLoop,
    grid_n: int = DEFAULT_GRID_N,
    camera_index: int | None = None,
) -> np.ndarray:
    canvas_w = CELL_W * grid_n
    canvas_h = STATUS_BAR_H + CELL_H * grid_n
    canvas = np.zeros((canvas_h, canvas_w, 3), dtype=np.uint8)
    _draw_status_bar(canvas, canvas_w, pipeline.device)

    all_ids = list(pool.readers.keys())
    # 單一格 (1x1) 時才支援指定攝影機 (AlarmMonitor.py 的「攝影機」下拉選單)；2x2 以上維持固定順序
    # 顯示前 N*N 支，不支援自由挑選組合，避免跟原本的網格邏輯混在一起。
    if grid_n == 1 and camera_index is not None and 0 <= camera_index < len(all_ids):
        camera_ids = [all_ids[camera_index]]
    else:
        camera_ids = all_ids[: grid_n * grid_n]
    for idx in range(grid_n * grid_n):
        row, col = divmod(idx, grid_n)

        if idx >= len(camera_ids):
            cell = _empty_cell()
        else:
            cid = camera_ids[idx]
            reader = pool.readers[cid]
            frame = reader.latest_frame
            label = _camera_label(cid)

            if frame is None or not reader.connected:
                cell = _no_signal_cell(label)
            else:
                src_h, src_w = frame.shape[:2]
                if (src_w, src_h) == (CELL_W, CELL_H):
                    # 子碼流原始尺寸剛好等於格子尺寸：直接用，不做 resize (不縮放、不失真)。
                    # 一定要 .copy()——frame 是 camera_reader.latest_frame 的參照，跟 frame_queue
                    # 裡還沒被 batch_inference_loop 消費的那份是同一個 numpy 陣列，直接在上面畫
                    # 多邊形/框線會污染到 YOLO 要拿去推論的那份影格。
                    cell = frame.copy()
                else:
                    cell = cv2.resize(frame, (CELL_W, CELL_H))

                zone = zone_loader.get(cid)
                if zone is not None:
                    tracks = pipeline.get_latest_tracks(cid)
                    _draw_zone(cell, zone)
                    _draw_tracks(cell, tracks, src_w, src_h, zone.dwell_seconds)

                    if any(t.alarmed for t in tracks):
                        if _blink_on():
                            _draw_alarm_hatch(cell, zone)
                        cv2.putText(
                            cell, "警報中", (CELL_W - 90, 18), cv2.FONT_HERSHEY_SIMPLEX,
                            0.6, COLOR_ALARMED, 2, cv2.LINE_AA,
                        )

                _draw_camera_label(cell, label)

        y0 = STATUS_BAR_H + row * CELL_H
        x0 = col * CELL_W
        canvas[y0 : y0 + CELL_H, x0 : x0 + CELL_W] = cell

    return canvas


def _parse_grid_n(raw: str | None) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_GRID_N
    return n if n in GRID_OPTIONS else DEFAULT_GRID_N


def _parse_camera_index(raw: str | None) -> int | None:
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def create_app(
    pool: CameraReaderPool,
    zone_loader: ZoneLoader,
    pipeline: BatchInferenceLoop,
    stop_event: threading.Event | None = None,
    reload_event: threading.Event | None = None,
    start_time: float | None = None,
) -> Flask:
    app = Flask(__name__)

    @app.route("/")
    def index():
        options = "".join(f'<option value="{n}">{n}x{n}</option>' for n in GRID_OPTIONS)
        return (
            "<html><body style='margin:0;background:#000;color:#ddd;font-family:sans-serif'>"
            "<div style='padding:6px 10px'>顯示方式: "
            "<select onchange=\"document.getElementById('mosaic').src='/stream?grid='+this.value\">"
            f"{options}</select></div>"
            f"<img id='mosaic' src='/stream?grid={DEFAULT_GRID_N}' style='width:100%;display:block'>"
            "</body></html>"
        )

    @app.route("/cameras")
    def cameras():
        # 給 AlarmMonitor.py 的「攝影機」下拉選單用：camera_id 本身是 RTSP URL (可能含帳密)，
        # 這裡只回傳 index + 用來定位 /stream?camera=<index> 的純 IP 標籤，不把完整 URL 吐出去。
        ids = list(pool.readers.keys())
        return {"cameras": [{"index": i, "label": _camera_label(cid)} for i, cid in enumerate(ids)]}

    @app.route("/stream")
    def stream():
        grid_n = _parse_grid_n(request.args.get("grid"))
        camera_index = _parse_camera_index(request.args.get("camera"))

        def generate():
            interval = 1.0 / UPDATE_FPS
            while True:
                start = time.monotonic()
                canvas = build_mosaic(pool, zone_loader, pipeline, grid_n=grid_n, camera_index=camera_index)
                ok, jpeg = cv2.imencode(".jpg", canvas, [cv2.IMWRITE_JPEG_QUALITY, 85])
                if ok:
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg.tobytes() + b"\r\n"
                elapsed = time.monotonic() - start
                time.sleep(max(0.0, interval - elapsed))

        return Response(generate(), mimetype="multipart/x-mixed-replace; boundary=frame")

    @app.route("/reload", methods=["POST"])
    def reload_config():
        # 實際重新載入的動作故意不在這個 Flask request 執行緒裡做：zone_loader/pipeline 的
        # tracker 字典平常只有 VAS_DWell.py 的 inference thread 會動，這裡只負責把 reload_event
        # 設起來，交給 inference thread 下一輪自己 check_reload()，避免兩個執行緒同時改到
        # 同一份 tracker 字典 (AlarmMonitor.py 的「重新載入設定」按鈕打這支)。
        if reload_event is None:
            return {"error": "此次啟動未提供 reload_event，無法觸發重新載入"}, 501
        reload_event.set()
        return {"queued": True}

    @app.route("/shutdown", methods=["POST"])
    def shutdown():
        # threading.Event.set() 本身就是執行緒安全的，不像 /reload 需要繞到 inference thread 做，
        # 直接在這個 request 執行緒設 stop_event 讓 VAS_DWell.py 主迴圈退出即可
        # (AlarmMonitor.py 的「結束所有程式」按鈕打這支)。
        if stop_event is None:
            return {"error": "此次啟動未提供 stop_event，無法遠端結束"}, 501
        stop_event.set()
        return {"ok": True}

    @app.route("/uptime")
    def uptime():
        # 給 AlarmMonitor.py 工具列顯示「已連線運行時間」用：量的是 VAS_DWell.py 主程式 main()
        # 一開始 (比 mosaic_server 自己啟動還早一點，含攝影機/YOLO 模型載入時間) 到現在經過的秒數，
        # 不是這個 Flask request 或 mosaic_thread 自己的存活時間。
        if start_time is None:
            return {"error": "此次啟動未提供 start_time，無法回報執行時間"}, 501
        return {"uptime_sec": time.monotonic() - start_time}

    return app


def run(
    pool: CameraReaderPool,
    zone_loader: ZoneLoader,
    pipeline: BatchInferenceLoop,
    host: str = "0.0.0.0",
    port: int = 5000,
    stop_event: threading.Event | None = None,
    reload_event: threading.Event | None = None,
    start_time: float | None = None,
) -> None:
    app = create_app(
        pool, zone_loader, pipeline, stop_event=stop_event, reload_event=reload_event, start_time=start_time
    )
    app.run(host=host, port=port, threaded=True)
