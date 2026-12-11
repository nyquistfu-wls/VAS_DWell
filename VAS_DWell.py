#!/usr/bin/env python3
# 電子圍籬人形駐留偵測系統——主程式：組裝 camera_reader / detector / alarm / mosaic_server，啟動整套 pipeline。
#
# 規格來源: MarkDown/VAS_DWell.md（唯一現行架構總覽；開發前原始研究稿已封存於 MarkDown/archive/）
#
# 使用方式:
#   python VAS_DWell.py                          # 讀 DWell.json，第一階段預設只取前 4 支攝影機
#   python VAS_DWell.py --dwell-json X.json
#   python VAS_DWell.py --max-cameras 32          # 正式規模時解除 4 支的階段限制
#   python VAS_DWell.py --no-mosaic                # 不啟動監看牆
#   python VAS_DWell.py --device cuda              # 指定推論裝置 (預設自動偵測 GPU)
#   python VAS_DWell.py --half --max-vram-fraction 0.5   # GPU FP16 + 限制最多用一半 VRAM
#   python VAS_DWell.py --device cpu --cpu-threads 4     # CPU 模式限制執行緒數
#   python VAS_DWell.py --batch-size 8 --batch-timeout 0.25   # 調批次大小/等待逾時
#   python VAS_DWell.py --no-modbus                # 不啟動內建 Modbus TCP Server
#   python VAS_DWell.py --no-gui                    # 不自動開啟警報監看視窗 (AlarmMonitor.py)
#   python VAS_DWell.py --snapshot-dir X --log-dir Y --modbus-port 5020   # 改警報相關輸出位置
#   python VAS_DWell.py --health-log-interval 30   # 系統健康度 log 改每 30 秒記一筆 (預設 60 秒)
#   python VAS_DWell.py --no-health-log             # 不記錄系統健康度 log
#
# 預設會自動把 AlarmMonitor.py (專案根目錄，獨立 tkinter 視窗) 當子行程啟動，輪詢 log/快照目錄即時
# 顯示警報清單+最新快照縮圖，方便在 Windows 上不用盯著命令列視窗監看；--no-gui 可關閉這個行為。
#
# 需要套件: pip install opencv-python ultralytics flask pymodbus pillow (torch 由 ultralytics 一併安裝)
#
# 設定檔:
#   DWell.json    串流來源與警戒區資料的唯一來源 (DWell_Plot.py 產生)，key 是 RTSP URL (=camera_id)，
#                 value 含多邊形點位/停留門檻/物件尺寸/選填的 modbus_address；支援熱重載。
#                 要新增攝影機：用 DWell_Plot.py 開一路新的 RTSP (預設讀 IP_RTSP2.txt 清單) 畫好多邊形
#                 存檔即可，VAS_DWell.py 不需要另一份獨立的攝影機清單。
#
# 警報觸發時 (alarm.trigger()，見 Module/alarm.py) 會同時: print + 寫每日 log + 存快照 (SnapShot/) +
# 若該路攝影機在 DWell.json 設定了 modbus_address，pulse 內建 Modbus TCP Server 對應的 coil。
#
# 本系統全程只使用攝影機的 substream，不使用/不觸碰 mainstream (mainstream 是 Luxriot EVO 錄影專用)。
#
# 第一階段 (預設): 只啟動 DWell.json 裡前 4 支攝影機，驗證 dwell 邏輯與串流穩定度後，
# 再用 --max-cameras 逐步擴充到 32 路正式規模 (見 MarkDown/VAS_DWell.md 第八節)。

from __future__ import annotations

import argparse
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "Module"))

import alarm  # noqa: E402
import mosaic_server  # noqa: E402
from camera_reader import CameraReaderPool  # noqa: E402
from detector import BatchInferenceLoop  # noqa: E402
from health_logger import HealthLogger  # noqa: E402
from modbus_server import DEFAULT_HOST as MODBUS_DEFAULT_HOST  # noqa: E402
from modbus_server import DEFAULT_PORT as MODBUS_DEFAULT_PORT  # noqa: E402
from modbus_server import ModbusAlarmServer  # noqa: E402
from zone_loader import DWELL_JSON, ZoneLoader  # noqa: E402

DEFAULT_PHASE1_MAX_CAMERAS = 4
ZONE_RELOAD_INTERVAL = 60.0  # 秒，多久檢查一次 DWell.json 是否異動


def run_inference_loop(
    pipeline: BatchInferenceLoop,
    pool: CameraReaderPool,
    stop_event: threading.Event,
    log_dir: str,
    snapshot_dir: str,
    modbus_server: ModbusAlarmServer | None,
    reload_event: threading.Event,
) -> None:
    last_zone_check = time.monotonic()
    while not stop_event.is_set():
        # 這是背景執行緒的主迴圈：任何一輪例外若沒接住，整個偵測就會悄悄停掉但行程仍在跑，
        # 使用者只會看到監看牆卡住卻沒有任何錯誤訊息，所以每輪都接住例外、印出來、繼續跑下一輪。
        try:
            events = pipeline.run_once(pool.frame_queue)
            for event in events:
                reader = pool.readers.get(event.camera_id)
                frame = reader.latest_frame if reader is not None else None
                zone = pipeline.zone_loader.get(event.camera_id)
                bbox = next(
                    (
                        snap.bbox
                        for snap in pipeline.get_latest_tracks(event.camera_id)
                        if snap.track_id == event.track_id
                    ),
                    None,
                )
                alarm.trigger(
                    event,
                    log_dir=log_dir,
                    snapshot_dir=snapshot_dir,
                    frame=frame,
                    zone=zone,
                    bbox=bbox,
                    modbus_server=modbus_server,
                )

            # object_size/dwell_seconds 等調過的設定每 60 秒會自動檢查一次 mtime 撿起來；
            # AlarmMonitor.py 的「重新載入設定」按鈕打 mosaic_server 的 /reload 把這個 event 設起來，
            # 不用等到下一次自動檢查，但實際重新載入動作仍然留在這個 (唯一會動 tracker 字典的)
            # inference thread 裡做，避免跟 Flask 的 request thread 同時改到同一份字典。
            if reload_event.is_set():
                reload_event.clear()
                if pipeline.zone_loader.check_reload():
                    pipeline.sync_cameras()
                    print("[VAS_DWell] 手動觸發重新載入：DWell.json 已重新載入", flush=True)
                else:
                    print("[VAS_DWell] 手動觸發重新載入：DWell.json 沒有異動，略過", flush=True)
                last_zone_check = time.monotonic()

            now = time.monotonic()
            if now - last_zone_check >= ZONE_RELOAD_INTERVAL:
                if pipeline.zone_loader.check_reload():
                    pipeline.sync_cameras()
                    print("[VAS_DWell] DWell.json 有異動，已重新載入警戒區設定", flush=True)
                last_zone_check = now
        except Exception as e:
            print(f"[VAS_DWell] 推論迴圈發生例外，略過這一輪並繼續: {e}", file=sys.stderr, flush=True)


def main() -> None:
    start_time = time.monotonic()  # 給 mosaic_server 的 /uptime 用，量的是主程式從這裡開始算的執行時間
    parser = argparse.ArgumentParser(description="電子圍籬人形駐留偵測系統")
    parser.add_argument(
        "--dwell-json", default=DWELL_JSON, help=f"串流來源+警戒區設定檔 (預設: {DWELL_JSON})"
    )
    parser.add_argument(
        "--max-cameras",
        type=int,
        default=DEFAULT_PHASE1_MAX_CAMERAS,
        help=f"最多啟動幾支攝影機 (預設: {DEFAULT_PHASE1_MAX_CAMERAS}，第一階段驗證用；正式上線改成 32)",
    )
    parser.add_argument("--device", default=None, help="推論裝置，預設自動偵測 (cuda 優先，否則 cpu)")
    parser.add_argument(
        "--batch-size", type=int, default=16, help="每輪推論最多湊幾支攝影機的影格一起跑 (預設: 16)"
    )
    parser.add_argument(
        "--batch-timeout",
        type=float,
        default=0.125,
        help="湊 batch 最多等幾秒，影格不夠時逾時就先跑 (預設: 0.125)",
    )
    parser.add_argument(
        "--half", action="store_true", help="GPU 推論用 FP16 半精度，省顯存、通常也較快 (僅 cuda 裝置有效)"
    )
    parser.add_argument(
        "--max-vram-fraction",
        type=float,
        default=None,
        help="限制這個行程最多用該顯卡多少比例的 VRAM，例如 0.5 代表最多一半 (僅 cuda 裝置有效，預設不限制)",
    )
    parser.add_argument(
        "--cpu-threads",
        type=int,
        default=None,
        help="限制 CPU 推論用的執行緒數，避免佔滿所有核心 (僅 --device cpu 時有效，預設不限制)",
    )
    parser.add_argument("--target-fps", type=float, default=8.0, help="每路攝影機抓幀節流 FPS (預設: 8)")
    parser.add_argument("--no-mosaic", action="store_true", help="不啟動監看牆 (Flask + MJPEG)")
    parser.add_argument("--mosaic-port", type=int, default=5000, help="監看牆網頁埠號 (預設: 5000)")
    parser.add_argument(
        "--log-dir", default=alarm.LOG_DIR, help=f"警報 log 存放目錄 (預設: ./{alarm.LOG_DIR})"
    )
    parser.add_argument(
        "--snapshot-dir",
        default=alarm.SNAPSHOT_DIR,
        help=f"警報快照存放目錄 (預設: ./{alarm.SNAPSHOT_DIR})",
    )
    parser.add_argument(
        "--modbus-host", default=MODBUS_DEFAULT_HOST, help=f"Modbus TCP Server 監聽位址 (預設: {MODBUS_DEFAULT_HOST})"
    )
    parser.add_argument(
        "--modbus-port",
        type=int,
        default=MODBUS_DEFAULT_PORT,
        help=f"Modbus TCP Server 監聽埠號 (預設: {MODBUS_DEFAULT_PORT})",
    )
    parser.add_argument(
        "--no-modbus", action="store_true", help="不啟動 Modbus TCP Server (警報只印出+存log+存快照)"
    )
    parser.add_argument(
        "--no-gui", action="store_true", help="不自動開啟警報監看視窗 (AlarmMonitor.py)"
    )
    parser.add_argument(
        "--health-log-interval",
        type=float,
        default=60.0,
        help="系統健康度 (CPU/RAM/GPU/VRAM/網路流量/攝影機連線數) 記錄間隔秒數 (預設: 60)",
    )
    parser.add_argument(
        "--no-health-log", action="store_true", help="不記錄系統健康度 log (log/Health_log_{日期}.csv)"
    )
    args = parser.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

    if args.target_fps <= 0:
        print(f"錯誤: --target-fps 必須大於 0，收到 {args.target_fps}", file=sys.stderr)
        sys.exit(1)

    if args.max_vram_fraction is not None and not (0.0 < args.max_vram_fraction <= 1.0):
        print(f"錯誤: --max-vram-fraction 必須在 0~1 之間，收到 {args.max_vram_fraction}", file=sys.stderr)
        sys.exit(1)

    if args.health_log_interval <= 0:
        print(f"錯誤: --health-log-interval 必須大於 0，收到 {args.health_log_interval}", file=sys.stderr)
        sys.exit(1)

    try:
        zone_loader = ZoneLoader(args.dwell_json)
    except (OSError, ValueError) as e:
        print(f"錯誤: 無法讀取 {args.dwell_json}: {e}", file=sys.stderr)
        sys.exit(1)

    all_camera_ids = zone_loader.camera_ids()
    if not all_camera_ids:
        print(
            f"錯誤: {args.dwell_json} 內沒有任何攝影機資料，請先用 DWell_Plot.py 畫好警戒區並存檔",
            file=sys.stderr,
        )
        sys.exit(1)

    camera_ids = all_camera_ids[: args.max_cameras]
    print(
        f"[VAS_DWell] 讀取 {args.dwell_json}，共 {len(all_camera_ids)} 支攝影機（串流位址+警戒區都在這），"
        f"本次啟動 {len(camera_ids)} 支"
    )

    # SIGINT handler 要在任何 thread/process 啟動前就註冊好：萬一啟動期間 (下面的 try 區塊內)
    # 使用者就按 Ctrl+C，若還沒註冊，Python 預設行為是直接丟 KeyboardInterrupt 往外炸，會跳過
    # 下面 finally 的清理，讓已經啟動的 gui_process (真子行程，Windows 上不會跟著父行程自動死掉)
    # 變成孤兒視窗。
    stop_event = threading.Event()
    reload_event = threading.Event()

    def handle_sigint(_sig, _frame):
        print("\n[VAS_DWell] 收到中斷訊號，準備關閉...")
        stop_event.set()

    signal.signal(signal.SIGINT, handle_sigint)

    pool = None
    gui_process = None
    health_logger = None
    try:
        pool = CameraReaderPool(camera_ids, target_fps=args.target_fps)
        pool.start()

        if not args.no_health_log:
            health_logger = HealthLogger(pool, log_dir=args.log_dir, interval=args.health_log_interval)
            health_logger.start()
            print(f"[VAS_DWell] 系統健康度 log 每 {args.health_log_interval:.0f} 秒記一筆: {args.log_dir}/Health_log_*.csv")

        pipeline = BatchInferenceLoop(
            zone_loader,
            active_camera_ids=camera_ids,
            device=args.device,
            batch_size=args.batch_size,
            batch_timeout=args.batch_timeout,
            half=args.half,
            max_vram_fraction=args.max_vram_fraction,
            cpu_threads=args.cpu_threads,
        )
        print(
            f"[VAS_DWell] 推論裝置: {pipeline.device}"
            f"（batch_size={args.batch_size}, half={pipeline.half}"
            + (f", max_vram_fraction={args.max_vram_fraction}" if args.max_vram_fraction is not None else "")
            + (f", cpu_threads={args.cpu_threads}" if args.cpu_threads is not None else "")
            + "）"
        )

        modbus_server = None
        if not args.no_modbus:
            modbus_server = ModbusAlarmServer(host=args.modbus_host, port=args.modbus_port)
            try:
                modbus_server.start()
                print(f"[VAS_DWell] Modbus TCP Server: {args.modbus_host}:{args.modbus_port}")
            except OSError as e:
                print(f"警告: Modbus TCP Server 啟動失敗 ({e})，警報仍會印出+存log+存快照", flush=True)
                modbus_server = None

        inference_thread = threading.Thread(
            target=run_inference_loop,
            args=(pipeline, pool, stop_event, args.log_dir, args.snapshot_dir, modbus_server, reload_event),
            daemon=True,
            name="batch_inference_loop",
        )
        inference_thread.start()

        if not args.no_mosaic:
            mosaic_thread = threading.Thread(
                target=mosaic_server.run,
                args=(pool, zone_loader, pipeline, "0.0.0.0", args.mosaic_port),
                kwargs={"stop_event": stop_event, "reload_event": reload_event, "start_time": start_time},
                daemon=True,
                name="mosaic_server",
            )
            mosaic_thread.start()
            print(f"[VAS_DWell] 監看牆: http://localhost:{args.mosaic_port}/")

        # 最後才啟動 AlarmMonitor.py 子行程：它的「即時監看」分頁一開視窗就會去連
        # mosaic_server 的 /stream，排在 mosaic_thread 之後才能讓第一次連線就接得上，
        # 不用等它內建的 2 秒重試。
        if not args.no_gui:
            gui_script = Path(__file__).resolve().parent / "AlarmMonitor.py"
            gui_args = [
                sys.executable, str(gui_script),
                "--log-dir", args.log_dir,
                "--snapshot-dir", args.snapshot_dir,
                "--mosaic-port", str(args.mosaic_port),
            ]
            if args.no_mosaic:
                gui_args.append("--no-stream")
            try:
                gui_process = subprocess.Popen(gui_args)
                print("[VAS_DWell] 已啟動警報監看視窗 (AlarmMonitor.py)")
            except OSError as e:
                print(f"警告: 警報監看視窗啟動失敗 ({e})，警報仍會印出+存log+存快照", flush=True)
                gui_process = None

        print("[VAS_DWell] 系統已啟動，按 Ctrl+C 結束")
        while not stop_event.is_set():
            time.sleep(1.0)
    except KeyboardInterrupt:
        stop_event.set()
    finally:
        print("[VAS_DWell] 停止攝影機執行緒...")
        if health_logger is not None:
            health_logger.stop()
        if pool is not None:
            pool.stop()
        if gui_process is not None and gui_process.poll() is None:
            gui_process.terminate()
        print("[VAS_DWell] 結束")


if __name__ == "__main__":
    main()
