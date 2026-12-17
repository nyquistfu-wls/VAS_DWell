#!/usr/bin/env python3
# 雙光譜攝影機示範程式 (獨立於 VAS_DWell.py 主程式，互不影響)
#
# 用北門2 Hanwha 雙光譜攝影機的錄影檔 (熱像通道 + 可見光通道各一支 AVI) 模擬即時串流：
#   - 熱像跑 ThermalPersonDetector + SimpleTracker，可見光跑 YOLOv8n + BYTETracker
#     (直接呼叫 Module/detector.py 的 BatchInferenceLoop，不修改 Module/ 任何程式)
#   - 同一台攝影機的兩個通道合成一格：左熱像、右可見光，各自疊警戒區/人形框/停留秒數/ALARM
#   - 每台攝影機輸出一路 RTSP 串流 (FFmpeg 編碼 H.264 → MediaMTX 轉發)，
#     Luxriot EVO S 新增「通用 RTSP」攝影機即可當一個影像來源：rtsp://<本機IP>:8554/C01
#
# 跟主程式隔離的資源：設定檔 Demo_DualSpectrum.json (不是 DWell.json)、RTSP 埠 8554
# (主程式監看牆 5000、Modbus 502 都不碰)、輸出目錄 Demo_Output/ (不是 log/、SnapShot/)。
#
# 用法 (在專案根目錄執行，需要 torch/ultralytics 的 Python，例如離線安裝包的可攜式 Python):
#   python Demo_DualSpectrum.py
#   python Demo_DualSpectrum.py --preview          # 另開本機預覽視窗
#   python Demo_DualSpectrum.py --no-rtsp          # 不推 RTSP，只做本機預覽 (自動帶 --preview)
#
# 外部程式：ffmpeg (PATH 上或 tools/ffmpeg/ffmpeg.exe)、MediaMTX (tools/mediamtx/mediamtx.exe)。

from __future__ import annotations

import argparse
import csv
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "Module"))
from detector import PERSON_CLASS_ID, TRACK_INPUT_CONF, BatchInferenceLoop  # noqa: E402
from zone_loader import ZoneLoader  # noqa: E402

DEFAULT_CONFIG = ROOT / "Demo_DualSpectrum.json"
MEDIAMTX_EXE = ROOT / "tools" / "mediamtx" / "mediamtx.exe"
MEDIAMTX_CFG = ROOT / "Demo_DualSpectrum_mediamtx.yml"
OUTPUT_DIR = ROOT / "Demo_Output"

TILE_W, TILE_H = 640, 480            # 每個通道在合成畫面中的大小
VISIBLE_PROC_W, VISIBLE_PROC_H = 1280, 720  # 可見光 4K 先縮到這個大小再丟 YOLO/疊圖，省記憶體
FULL_ZONE = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]

COLOR_IDLE = (255, 128, 0)
COLOR_INSIDE = (0, 165, 255)
COLOR_ALARM = (0, 0, 255)


# ---------------------------------------------------------------- 設定 / 偵測管線

def load_config(path: Path) -> dict:
    cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg.setdefault("fps", 8)
    cfg.setdefault("source_fps", 30)
    cfg.setdefault("rtsp_port", 8554)
    cfg.setdefault("bitrate", "2M")
    cfg.setdefault("loop", True)
    cfg.setdefault("device", None)
    for cam in cfg["cameras"]:
        for key in ("thermal", "visible"):
            p = Path(cam[key])
            cam[key] = p if p.is_absolute() else Path(cfg.get("video_dir", ".")) / p
    return cfg


def build_zone_file(path: Path, cfg: dict) -> None:
    """把示範設定轉成 zone_loader 讀得懂的 DWell.json 格式 (暫存檔，不碰專案的 DWell.json)。"""
    alarm = cfg.get("alarm", {})
    common = {
        "protocol": "rtsp",
        "line_width": 2,
        "dwell_seconds": alarm.get("dwell_seconds", 3),
        "cumulative_seconds": alarm.get("cumulative_seconds", 5),
        "cumulative_window_seconds": alarm.get("cumulative_window_seconds", 60),
        "occlusion_grace_seconds": alarm.get("occlusion_grace_seconds", 1),
        "clear_seconds": alarm.get("clear_seconds", 10),
        "modbus_address": None,
    }
    data = {}
    for cam in cfg["cameras"]:
        data[f"{cam['name']}_thermal"] = {
            **common,
            "points": cam.get("thermal_zone", FULL_ZONE),
            "line_color": [255, 128, 0],
            "object_size": {"min_w": 10, "min_h": 20, "max_w": 4000, "max_h": 4000},
            "camera_type": "thermal",
            "thermal_detector": cam.get("thermal_detector", {}),
        }
        data[f"{cam['name']}_visible"] = {
            **common,
            "points": cam.get("visible_zone", FULL_ZONE),
            "line_color": [0, 255, 0],
            "object_size": {"min_w": 8, "min_h": 16, "max_w": 4000, "max_h": 4000},
            "camera_type": "color",
        }
    path.write_text(json.dumps(data), encoding="utf-8")


class Analyzer:
    """包一層 BatchInferenceLoop，讓多個攝影機執行緒共用同一個 YOLO 模型 (用鎖序列化)。"""

    def __init__(self, cfg: dict):
        with tempfile.TemporaryDirectory() as tmp:
            zone_json = Path(tmp) / "DWell.json"
            build_zone_file(zone_json, cfg)
            self.zones = ZoneLoader(str(zone_json))
        self.pipeline = BatchInferenceLoop(self.zones, device=cfg["device"])
        self.lock = threading.Lock()
        print(f"[Demo] 推論裝置: {self.pipeline.device}", flush=True)

    def thermal(self, cid: str, ts: float, frame: np.ndarray):
        with self.lock:
            events = self.pipeline._process_one_thermal(cid, ts, frame)
            return events, self.pipeline.get_latest_tracks(cid)

    def visible(self, cid: str, ts: float, frame: np.ndarray):
        with self.lock:
            result = self.pipeline.model.predict(
                frame, classes=[PERSON_CLASS_ID], conf=TRACK_INPUT_CONF,
                device=self.pipeline.device, verbose=False,
            )[0]
            events = self.pipeline._process_one(cid, ts, result)
            return events, self.pipeline.get_latest_tracks(cid)


# ---------------------------------------------------------------- 疊圖 / 合成

def letterbox(frame: np.ndarray, w: int, h: int) -> tuple[np.ndarray, float, int, int]:
    fh, fw = frame.shape[:2]
    s = min(w / fw, h / fh)
    nw, nh = int(fw * s), int(fh * s)
    canvas = np.zeros((h, w, 3), np.uint8)
    ox, oy = (w - nw) // 2, (h - nh) // 2
    canvas[oy:oy + nh, ox:ox + nw] = cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_AREA)
    return canvas, s, ox, oy


def draw_channel(frame, zone, tracks, label: str, alarm_on: bool) -> np.ndarray:
    fh, fw = frame.shape[:2]
    tile, s, ox, oy = letterbox(frame, TILE_W, TILE_H)
    poly = (zone.polygon_px(fw, fh) * s + (ox, oy)).astype(int).reshape(-1, 1, 2)
    cv2.polylines(tile, [poly], True, tuple(int(c) for c in zone.line_color[::-1]), 2)
    for t in tracks:
        x1, y1, x2, y2 = (int(v * s) for v in t.bbox)
        x1, x2, y1, y2 = x1 + ox, x2 + ox, y1 + oy, y2 + oy
        color = COLOR_ALARM if t.alarmed else COLOR_INSIDE if t.inside else COLOR_IDLE
        cv2.rectangle(tile, (x1, y1), (x2, y2), color, 2)
        txt = f"{t.dwell_time:.1f}s" if t.inside else ""
        cv2.putText(tile, txt, (x1, max(40, y1 - 5)), cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 2)
    cv2.rectangle(tile, (0, 0), (TILE_W, 24), (0, 0, 0), -1)
    cv2.putText(tile, label, (6, 17), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1)
    if alarm_on:
        cv2.rectangle(tile, (0, 0), (TILE_W - 1, TILE_H - 1), COLOR_ALARM, 6)
        cv2.putText(tile, "ALARM", (TILE_W - 95, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.65, COLOR_ALARM, 2)
    return tile


# ---------------------------------------------------------------- RTSP 輸出

def find_ffmpeg(cfg: dict) -> str:
    for cand in (cfg.get("ffmpeg"), str(ROOT / "tools" / "ffmpeg" / "ffmpeg.exe"), shutil.which("ffmpeg")):
        if cand and Path(cand).exists():
            return cand
    sys.exit("[Demo] 找不到 ffmpeg：請放到 tools/ffmpeg/ffmpeg.exe、加進 PATH，或在設定檔指定 \"ffmpeg\"")


class RtspPublisher:
    """把 BGR 影格經 ffmpeg (H.264) 推到 MediaMTX 的 rtsp://127.0.0.1:<port>/<path>；斷掉自動重開。"""

    def __init__(self, ffmpeg: str, url: str, size: tuple[int, int], fps: float, bitrate: str):
        self.cmd = [
            ffmpeg, "-loglevel", "error", "-nostdin",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{size[0]}x{size[1]}", "-r", str(fps), "-i", "-",
            "-an", "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
            "-profile:v", "main", "-pix_fmt", "yuv420p", "-g", str(int(fps * 2)), "-bf", "0",
            "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", bitrate,
            "-f", "rtsp", "-rtsp_transport", "tcp", url,
        ]
        self.url = url
        self.proc: subprocess.Popen | None = None
        self.next_retry = 0.0

    def write(self, frame: np.ndarray) -> None:
        if self.proc is None or self.proc.poll() is not None:
            if time.monotonic() < self.next_retry:
                return
            self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE)
        try:
            self.proc.stdin.write(frame.tobytes())
        except (BrokenPipeError, OSError):
            print(f"[Demo] RTSP 推流中斷，3 秒後重試: {self.url}", flush=True)
            self.close()
            self.next_retry = time.monotonic() + 3

    def close(self) -> None:
        if self.proc is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None


def start_mediamtx(port: int) -> subprocess.Popen:
    if not MEDIAMTX_EXE.exists():
        sys.exit(f"[Demo] 找不到 MediaMTX: {MEDIAMTX_EXE}\n"
                 "       請從 https://github.com/bluenviron/mediamtx/releases 下載 windows_amd64 版解壓到該目錄")
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", port)) == 0:
            sys.exit(f"[Demo] 埠 {port} 已被佔用 (可能已有另一個 MediaMTX/示範程式在跑)")
    cfg_text = MEDIAMTX_CFG.read_text(encoding="utf-8").replace(":8554", f":{port}")
    run_cfg = OUTPUT_DIR / "mediamtx_run.yml"
    run_cfg.write_text(cfg_text, encoding="utf-8")
    proc = subprocess.Popen([str(MEDIAMTX_EXE), str(run_cfg)], cwd=str(MEDIAMTX_EXE.parent))
    for _ in range(50):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return proc
        if proc.poll() is not None:
            sys.exit("[Demo] MediaMTX 啟動失敗，請看上方錯誤訊息")
        time.sleep(0.1)
    return proc


def lan_ips() -> list[str]:
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except socket.gaierror:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127."))


# ---------------------------------------------------------------- 每台攝影機一個執行緒

class AlarmLog:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        self.f = open(path, "a", newline="", encoding="utf-8-sig")
        self.w = csv.writer(self.f)
        if new:
            self.w.writerow(["時間", "攝影機", "通道", "影片秒數", "觸發原因", "停留秒數", "快照"])
        self.lock = threading.Lock()

    def write(self, *row) -> None:
        with self.lock:
            self.w.writerow(row)
            self.f.flush()


class CameraWorker(threading.Thread):
    def __init__(self, cam: dict, cfg: dict, analyzer: Analyzer, publisher: RtspPublisher | None,
                 alarm_log: AlarmLog, stop: threading.Event):
        super().__init__(daemon=True, name=f"cam-{cam['name']}")
        self.cam, self.cfg, self.analyzer, self.publisher = cam, cfg, analyzer, publisher
        self.alarm_log, self.stop = alarm_log, stop
        self.name_ = cam["name"]
        self.tid, self.vid = f"{self.name_}_thermal", f"{self.name_}_visible"
        self.latest: np.ndarray | None = None
        self.flash_until = {self.tid: -1.0, self.vid: -1.0}

    def _open(self):
        tcap = cv2.VideoCapture(str(self.cam["thermal"]))
        vcap = cv2.VideoCapture(str(self.cam["visible"]))
        if not tcap.isOpened() or not vcap.isOpened():
            raise RuntimeError(f"開不了錄影檔: {self.cam['thermal']} / {self.cam['visible']}")
        nt = int(tcap.get(cv2.CAP_PROP_FRAME_COUNT)) or 1
        nv = int(vcap.get(cv2.CAP_PROP_FRAME_COUNT)) or nt
        return tcap, vcap, nv / nt

    def run(self) -> None:
        try:
            self._run()
        except Exception as e:  # noqa: BLE001 - 示範程式：印出原因後讓這一路停掉，不拖垮其他路
            print(f"[Demo] {self.name_} 停止: {e}", flush=True)

    def _run(self) -> None:
        fps, src_fps = float(self.cfg["fps"]), float(self.cfg["source_fps"])
        period = 1.0 / fps
        loop_offset = 0.0  # 影片循環播放時時間軸繼續往前，dwell 計時才不會倒退
        while not self.stop.is_set():
            tcap, vcap, ratio = self._open()
            tpos = vpos = 0
            k = 0
            next_t = time.perf_counter()
            while not self.stop.is_set():
                want_t = round(k * src_fps / fps)
                while tpos < want_t and tcap.grab():
                    tpos += 1
                ok_t, tframe = tcap.read()
                tpos += 1
                if not ok_t:
                    break
                want_v = int(want_t * ratio)
                while vpos < want_v and vcap.grab():
                    vpos += 1
                ok_v, vframe = vcap.read()
                vpos += 1
                video_ts = want_t / src_fps
                ts = loop_offset + video_ts

                t_events, t_tracks = self.analyzer.thermal(self.tid, ts, tframe)
                if ok_v:
                    vframe = cv2.resize(vframe, (VISIBLE_PROC_W, VISIBLE_PROC_H), interpolation=cv2.INTER_AREA)
                    v_events, v_tracks = self.analyzer.visible(self.vid, ts, vframe)
                else:
                    vframe = np.zeros((VISIBLE_PROC_H, VISIBLE_PROC_W, 3), np.uint8)
                    v_events, v_tracks = [], []

                mm, ss = divmod(video_ts, 60)
                clock = f"{int(mm):02d}:{ss:04.1f}"
                if t_events:
                    self.flash_until[self.tid] = ts + 3.0
                if v_events:
                    self.flash_until[self.vid] = ts + 3.0
                combined = np.hstack([
                    draw_channel(tframe, self.analyzer.zones.get(self.tid), t_tracks,
                                 f"{self.name_}  THERMAL  {clock}", ts <= self.flash_until[self.tid]),
                    draw_channel(vframe, self.analyzer.zones.get(self.vid), v_tracks,
                                 f"{self.name_}  VISIBLE  {clock}", ts <= self.flash_until[self.vid]),
                ])
                for e in t_events:
                    self._on_alarm(e, "熱像", clock, combined)
                for e in v_events:
                    self._on_alarm(e, "可見光", clock, combined)

                self.latest = combined
                if self.publisher:
                    self.publisher.write(combined)

                k += 1
                next_t += period
                delay = next_t - time.perf_counter()
                if delay > 0:
                    time.sleep(delay)
                else:
                    next_t = time.perf_counter()  # 跟不上就不追幀，避免爆衝
            tcap.release()
            vcap.release()
            loop_offset += (tpos / src_fps) + 30.0  # 循環間隔 30 秒，讓 dwell 狀態自然淨空
            if not self.cfg["loop"]:
                break
            print(f"[Demo] {self.name_} 錄影播完，從頭循環播放", flush=True)

    def _on_alarm(self, e, channel: str, clock: str, frame: np.ndarray) -> None:
        reason = "連續停留" if e.reason == "continuous" else "累積停留"
        now = datetime.now()
        snap = OUTPUT_DIR / "SnapShot" / f"Alarm_{self.name_}_{now:%Y%m%d_%H%M%S}.jpg"
        snap.parent.mkdir(parents=True, exist_ok=True)
        cv2.imencode(".jpg", frame)[1].tofile(str(snap))
        print(f"[Demo] 警報 {self.name_} {channel} 影片 {clock} {reason} {e.dwell_time:.1f}s", flush=True)
        self.alarm_log.write(f"{now:%Y-%m-%d %H:%M:%S}", self.name_, channel, clock, reason,
                             f"{e.dwell_time:.1f}", snap.name)


# ---------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description="雙光譜攝影機示範：錄影檔 → 熱像+可見光並排 → RTSP")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="設定檔 (預設 Demo_DualSpectrum.json)")
    ap.add_argument("--preview", action="store_true", help="另開本機預覽視窗 (按 q 結束)")
    ap.add_argument("--no-rtsp", action="store_true", help="不推 RTSP，只做本機預覽")
    ap.add_argument("--external-rtsp-server", action="store_true",
                    help="不自動啟動 MediaMTX (已另外開好 RTSP server 時使用)")
    args = ap.parse_args()
    if args.no_rtsp:
        args.preview = True

    cfg = load_config(args.config)
    OUTPUT_DIR.mkdir(exist_ok=True)
    for cam in cfg["cameras"]:
        for key in ("thermal", "visible"):
            if not cam[key].exists():
                sys.exit(f"[Demo] 找不到錄影檔 ({cam['name']} {key}): {cam[key]}")

    stop = threading.Event()
    mediamtx = None
    publishers: dict[str, RtspPublisher] = {}
    workers: list[CameraWorker] = []
    try:
        if not args.no_rtsp:
            ffmpeg = find_ffmpeg(cfg)
            port = int(cfg["rtsp_port"])
            if not args.external_rtsp_server:
                mediamtx = start_mediamtx(port)
            for cam in cfg["cameras"]:
                path = cam.get("rtsp_path", cam["name"])
                publishers[cam["name"]] = RtspPublisher(
                    ffmpeg, f"rtsp://127.0.0.1:{port}/{path}", (TILE_W * 2, TILE_H), cfg["fps"], cfg["bitrate"])

        analyzer = Analyzer(cfg)
        alarm_log = AlarmLog(OUTPUT_DIR / f"Alarm_{datetime.now():%Y-%m-%d}.csv")
        for cam in cfg["cameras"]:
            w = CameraWorker(cam, cfg, analyzer, publishers.get(cam["name"]), alarm_log, stop)
            w.start()
            workers.append(w)

        if publishers:
            print("=" * 64)
            print("RTSP 串流 (Luxriot EVO S 新增「通用 RTSP」攝影機，填下列網址，免帳密):")
            hosts = lan_ips() or ["<本機IP>"]
            for cam in cfg["cameras"]:
                path = cam.get("rtsp_path", cam["name"])
                for h in hosts:
                    print(f"  {cam['name']}: rtsp://{h}:{cfg['rtsp_port']}/{path}")
            print("解析度 1280x480 (左熱像、右可見光)，H.264，"
                  f"{cfg['fps']} FPS。Ctrl+C 結束。")
            print("=" * 64, flush=True)

        while any(w.is_alive() for w in workers):
            if args.preview:
                frames = [w.latest for w in workers if w.latest is not None]
                if frames:
                    cv2.imshow("Demo_DualSpectrum", np.vstack(frames))
                if cv2.waitKey(100) & 0xFF == ord("q"):
                    break
            else:
                time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        for w in workers:
            w.join(timeout=5)
        for p in publishers.values():
            p.close()
        if mediamtx is not None:
            mediamtx.terminate()
        if args.preview:
            cv2.destroyAllWindows()
        print("[Demo] 已結束", flush=True)


if __name__ == "__main__":
    main()
