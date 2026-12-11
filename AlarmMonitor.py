#!/usr/bin/env python3
# 警報監看視窗——獨立執行的 tkinter GUI，不 import VAS_DWell.py 或 Module/ 底下任何 Python 程式碼，
# 只有兩個外部依賴來源：
#   1. 警報記錄分頁：輪詢 alarm.py 寫出的 log 檔（log/Alarm_log_{YYYY-MM-DD}.log）跟快照
#      （SnapShot/Alarm_{ip}_{timestamp}.jpg），用輪詢檔案（tail -f 的概念）顯示即時警報清單 +
#      最新一筆快照縮圖。
#   2. 即時監看分頁：當一般 HTTP client 連去 mosaic_server.py 的 /stream?grid=N（MJPEG），直接把
#      監看牆（已經疊好警戒多邊形+追蹤框+停留秒數+警報閃爍）顯示在視窗裡，並提供 1x1/2x2/3x3 切換——
#      跟 Module/mosaic_server.py 的網頁版共用同一份疊圖邏輯，這裡不重算、不重新推論，純粹是另一個
#      顯示介面。VAS_DWell.py 用 --no-mosaic 關掉監看牆時，會傳 --no-stream 讓這個分頁停用，不會
#      一直重試連線。
#
# 方便在 Windows 上不用盯著命令列視窗、也不用另外開瀏覽器，就能監看警報觸發狀態+即時畫面。
#
# VAS_DWell.py 預設會自動把這支程式當獨立子行程啟動（--no-gui 可關閉，見 VAS_DWell.py），
# 也可以完全獨立執行（例如要在另一台機器上監看同一份 log/快照目錄+監看牆）：
#   python AlarmMonitor.py --log-dir log --snapshot-dir SnapShot --mosaic-port 5000
#
# 跟 alarm.py 的耦合只有「log 檔一行一個事件的文字格式」跟「快照檔名規則」，兩邊都各自保留一份
# 對應的 regex（_LOG_LINE_RE / _IP_RE），沒有共用程式碼——跟專案裡 alarm.py / mosaic_server.py
# 各自保留一份 _IP_RE 的慣例一致。log 訊息裡的 camera_id 是完整 RTSP URL（可能含帳密），顯示時一律
# 只取 IP，不把原始字串印到畫面上。

from __future__ import annotations

import argparse
import datetime
import io
import json
import os
import re
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
from pathlib import Path
from tkinter import messagebox, ttk

from PIL import Image, ImageTk

LOG_DIR = "log"
SNAPSHOT_DIR = "SnapShot"
CAPTURE_DIR = "Capture"
POLL_INTERVAL_MS = 1000
MAX_ROWS = 500
THUMB_MAX_W = 480
THUMB_MAX_H = 360

DEFAULT_MOSAIC_HOST = "localhost"
DEFAULT_MOSAIC_PORT = 5000
GRID_CHOICES = ("1x1", "2x2", "3x3")
DEFAULT_GRID_CHOICE = "2x2"
STREAM_MAX_W = 960
STREAM_MAX_H = 720
STREAM_POLL_MS = 200
STREAM_RECONNECT_DELAY = 2.0
STREAM_READ_CHUNK = 4096
STREAM_BUF_LIMIT = 2_000_000  # 連續讀不到完整 JPEG 時的緩衝區安全上限，避免壞資料流讓它無限長大
UPTIME_POLL_INTERVAL_SEC = 15.0  # 多久跟 mosaic_server 的 /uptime 同步一次基準值
UPTIME_DISPLAY_INTERVAL_MS = 1000  # 工具列上的「已執行時間」文字多久在地端重新整理一次

_LOG_LINE_RE = re.compile(
    r"^\[(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] 警報: (?P<camera_id>.+?) "
    r"track_id=(?P<track_id>\d+) (?:連續|累積)停留 (?P<dwell>[\d.]+) 秒$"
)
_IP_RE = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")


def _camera_ip(camera_id: str) -> str:
    m = _IP_RE.search(camera_id)
    return m.group(0) if m else "unknown"


class _MjpegClient:
    """背景執行緒：持續連線 mosaic_server 的 /stream?grid=N，只保留「最新一張」解碼前的 JPEG bytes。

    用 JPEG SOI/EOI (FFD8...FFD9) 標記直接在原始位元組流裡找畫面邊界，不解析 multipart 的
    boundary/Content-Type 標頭——mosaic_server.py 的 generate() 本來就是這樣組出串流的，標頭
    文字不會剛好出現 FFD8/FFD9 這種位元組序列，用標記切割比自己刻 multipart parser 簡單可靠。
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self._lock = threading.Lock()
        self._latest: bytes | None = None
        self._status = "連線中..."
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def latest_jpeg(self) -> bytes | None:
        with self._lock:
            return self._latest

    def status(self) -> str:
        with self._lock:
            return self._status

    def _set_status(self, text: str) -> None:
        with self._lock:
            self._status = text

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                with urllib.request.urlopen(self.url, timeout=5) as resp:
                    self._set_status("連線中")
                    buf = b""
                    while not self._stop_event.is_set():
                        chunk = resp.read(STREAM_READ_CHUNK)
                        if not chunk:
                            break
                        buf += chunk
                        start = buf.find(b"\xff\xd8")
                        end = buf.find(b"\xff\xd9")
                        if start != -1 and end != -1 and end > start:
                            with self._lock:
                                self._latest = buf[start : end + 2]
                            buf = buf[end + 2 :]
                        elif len(buf) > STREAM_BUF_LIMIT:
                            buf = b""
            except Exception as e:  # noqa: BLE001 - 背景連線執行緒，任何例外都不該讓它整個停掉
                self._set_status(f"連線失敗，{STREAM_RECONNECT_DELAY:.0f} 秒後重試: {e}")
            if not self._stop_event.is_set():
                time.sleep(STREAM_RECONNECT_DELAY)


class _CameraListFetcher:
    """背景執行緒：對 mosaic_server 的 /cameras 做輪詢直到成功一次為止。攝影機清單在一次執行期間
    不會變動 (VAS_DWell.py 啟動時就固定)，不像 _MjpegClient 的畫面串流要一直接，成功一次就夠。"""

    def __init__(self, url: str) -> None:
        self.url = url
        self._lock = threading.Lock()
        self._cameras: list[dict] | None = None
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def result(self) -> list[dict] | None:
        with self._lock:
            return self._cameras

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                with urllib.request.urlopen(self.url, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                with self._lock:
                    self._cameras = data.get("cameras", [])
                return
            except Exception:  # noqa: BLE001 - 背景執行緒，任何例外都只是繼續重試
                pass
            if not self._stop_event.is_set():
                time.sleep(STREAM_RECONNECT_DELAY)


class _UptimeFetcher:
    """背景執行緒：定期打 mosaic_server 的 /uptime，取得主程式 (VAS_DWell.py) 已執行秒數。

    跟 _MjpegClient 一樣持續重試 (不像 _CameraListFetcher 只抓一次就停)，因為執行秒數本身會一直
    變動；但不用像畫面串流一樣每秒打一次，每隔 UPTIME_POLL_INTERVAL_SEC 打一次就夠——畫面上顯示的
    秒數用「上次成功抓到的基準值 + 本地經過時間」換算，不用每次顯示更新都重新發 HTTP request。
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self._lock = threading.Lock()
        self._base_uptime: float | None = None  # 上次成功取得的 uptime_sec
        self._base_monotonic: float | None = None  # 對應的本地 time.monotonic() 時間點
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def current_uptime(self) -> float | None:
        """估算目前主程式已執行秒數；從未成功抓到過 (或 --no-mosaic) 回傳 None。"""
        with self._lock:
            if self._base_uptime is None:
                return None
            return self._base_uptime + (time.monotonic() - self._base_monotonic)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                with urllib.request.urlopen(self.url, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                with self._lock:
                    self._base_uptime = float(data["uptime_sec"])
                    self._base_monotonic = time.monotonic()
            except Exception:  # noqa: BLE001 - 背景執行緒，任何例外都只是繼續重試
                pass
            if self._stop_event.wait(UPTIME_POLL_INTERVAL_SEC):
                break


def _format_uptime(seconds: float) -> str:
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}天 {hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


class AlarmMonitor:
    def __init__(
        self,
        root: tk.Tk,
        log_dir: str,
        snapshot_dir: str,
        mosaic_host: str,
        mosaic_port: int,
        enable_stream: bool,
    ):
        self.root = root
        self.log_dir = Path(log_dir)
        self.snapshot_dir = Path(snapshot_dir)
        self.mosaic_host = mosaic_host
        self.mosaic_port = mosaic_port
        self.enable_stream = enable_stream

        self._log_path: Path | None = None
        self._offset = 0
        self._thumb_image: ImageTk.PhotoImage | None = None
        self._snapshot_by_row: dict[str, Path] = {}
        self._stream_image: ImageTk.PhotoImage | None = None
        self._mjpeg_client: _MjpegClient | None = None
        self._camera_fetcher: _CameraListFetcher | None = None
        self._cameras: list[dict] = []
        self._cameras_loaded = False
        self._uptime_fetcher: _UptimeFetcher | None = None
        self._closed = False

        root.title("VAS_DWell 警報監看")
        root.geometry("980x760")
        root.protocol("WM_DELETE_WINDOW", self._on_close)

        toolbar = ttk.Frame(root)
        toolbar.pack(fill="x", padx=8, pady=(8, 0))

        if self.enable_stream:
            ttk.Label(toolbar, text="顯示方式:").pack(side="left")
            self.grid_var = tk.StringVar(value=DEFAULT_GRID_CHOICE)
            grid_combo = ttk.Combobox(
                toolbar, textvariable=self.grid_var, values=GRID_CHOICES, state="readonly", width=6
            )
            grid_combo.pack(side="left", padx=(4, 12))
            grid_combo.bind("<<ComboboxSelected>>", lambda _e: self._start_stream(self.grid_var.get()))

            ttk.Label(toolbar, text="攝影機:").pack(side="left")
            self.camera_var = tk.StringVar(value="(讀取中...)")
            self.camera_combo = ttk.Combobox(
                toolbar, textvariable=self.camera_var, values=["(讀取中...)"], state="readonly", width=18
            )
            self.camera_combo.pack(side="left", padx=(4, 12))
            self.camera_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_camera_change())

            self.stream_status_var = tk.StringVar(value="連線中...")
            ttk.Label(toolbar, textvariable=self.stream_status_var).pack(side="left", padx=(0, 12))

            ttk.Separator(toolbar, orient="vertical").pack(side="left", fill="y", padx=10)

            ttk.Button(toolbar, text="擷圖", command=self._on_capture_clicked).pack(side="left")

        ttk.Button(toolbar, text="重新載入設定", command=self._on_reload_clicked).pack(
            side="left", padx=(8, 0)
        )
        ttk.Button(toolbar, text="結束所有程式", command=self._on_shutdown_clicked).pack(
            side="left", padx=(8, 0)
        )

        self.control_status_var = tk.StringVar(value="")
        ttk.Label(toolbar, textvariable=self.control_status_var, foreground="#666").pack(
            side="left", padx=(12, 0)
        )

        if self.enable_stream:
            # 工具列最右側：主程式 (VAS_DWell.py) 已連線運行的時間，跟其他控制元件一樣不管切到
            # 哪個分頁都看得到；用 side="right" 固定貼右邊，不受左側元件數量變動影響。
            self.uptime_var = tk.StringVar(value="執行時間: --")
            ttk.Label(toolbar, textvariable=self.uptime_var, foreground="#666").pack(
                side="right", padx=(0, 4)
            )

        notebook = ttk.Notebook(root)
        notebook.pack(fill="both", expand=True)

        stream_tab = ttk.Frame(notebook)
        alarm_tab = ttk.Frame(notebook)
        notebook.add(stream_tab, text="即時監看")
        notebook.add(alarm_tab, text="警報記錄")

        self._build_stream_tab(stream_tab)
        self._build_alarm_tab(alarm_tab)

        self._load_initial()
        self._poll_log()
        if self.enable_stream:
            self._start_stream(DEFAULT_GRID_CHOICE)
            self._poll_stream()
            self._start_camera_fetch()
            self._poll_camera_list()
            self._start_uptime_fetch()
            self._poll_uptime()

    def _on_close(self) -> None:
        self._closed = True
        if self._mjpeg_client is not None:
            self._mjpeg_client.stop()
        if self._camera_fetcher is not None:
            self._camera_fetcher.stop()
        if self._uptime_fetcher is not None:
            self._uptime_fetcher.stop()
        self.root.destroy()

    # ---------------------------------------------------------------- 全域控制 (重新載入/結束)

    def _post(self, path: str) -> None:
        url = f"http://{self.mosaic_host}:{self.mosaic_port}{path}"
        req = urllib.request.Request(url, data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=5):
            pass

    def _on_reload_clicked(self) -> None:
        try:
            self._post("/reload")
        except Exception as e:
            messagebox.showerror(
                "重新載入設定失敗",
                f"無法連線到 VAS_DWell.py 的監看牆服務：{e}\n\n"
                "（若啟動時加了 --no-mosaic，這個功能就沒有管道可以用，"
                "請直接改 DWell.json，最多等 60 秒會自動重新載入。）",
            )
            return
        self.control_status_var.set("已送出重新載入設定請求")
        self.root.after(4000, lambda: self.control_status_var.set(""))

    def _on_shutdown_clicked(self) -> None:
        if not messagebox.askyesno(
            "結束所有程式",
            "確定要結束整個 VAS_DWell 系統嗎？\n（偵測、監看牆、Modbus TCP Server 都會一起停止）",
        ):
            return
        try:
            self._post("/shutdown")
        except Exception as e:
            messagebox.showerror(
                "結束失敗",
                f"無法連線到 VAS_DWell.py 的監看牆服務：{e}\n\n"
                "（若啟動時加了 --no-mosaic，這個視窗沒有管道可以遠端結束主程式，"
                "請直接到主程式的命令列視窗按 Ctrl+C。）",
            )
            return
        self._on_close()

    # ---------------------------------------------------------------- 即時監看分頁

    def _build_stream_tab(self, parent: ttk.Frame) -> None:
        if not self.enable_stream:
            ttk.Label(
                parent,
                text="監看牆未啟用（VAS_DWell.py 加了 --no-mosaic）",
                anchor="center",
            ).pack(fill="both", expand=True, padx=8, pady=8)
            return

        # 顯示方式/攝影機下拉選單、擷圖按鈕都在 __init__ 裡跟工具列的「重新載入設定」「結束所有
        # 程式」放同一列（不管目前切到哪個分頁都看得到），這裡只放實際顯示畫面的區域。
        self.stream_label = ttk.Label(parent, anchor="center", background="black")
        self.stream_label.pack(fill="both", expand=True, padx=8, pady=8)

    def _stream_url(self, grid_choice: str) -> str:
        grid_n = grid_choice.split("x")[0]
        url = f"http://{self.mosaic_host}:{self.mosaic_port}/stream?grid={grid_n}"
        if grid_n == "1":
            camera_index = self._selected_camera_index()
            if camera_index is not None:
                url += f"&camera={camera_index}"
        return url

    def _start_stream(self, grid_choice: str) -> None:
        if self._mjpeg_client is not None:
            self._mjpeg_client.stop()
        self._mjpeg_client = _MjpegClient(self._stream_url(grid_choice))
        self._mjpeg_client.start()

    def _camera_list_url(self) -> str:
        return f"http://{self.mosaic_host}:{self.mosaic_port}/cameras"

    def _start_camera_fetch(self) -> None:
        self._camera_fetcher = _CameraListFetcher(self._camera_list_url())
        self._camera_fetcher.start()

    def _poll_camera_list(self) -> None:
        if self._closed:
            return
        if not self._cameras_loaded and self._camera_fetcher is not None:
            result = self._camera_fetcher.result()
            if result is not None:
                self._cameras = result
                self._cameras_loaded = True
                values = [f"{c['index']}: {c['label']}" for c in self._cameras]
                self.camera_combo.configure(values=values or ["(無攝影機)"])
                if values:
                    self.camera_var.set(values[0])
        self.root.after(1000, self._poll_camera_list)

    def _uptime_url(self) -> str:
        return f"http://{self.mosaic_host}:{self.mosaic_port}/uptime"

    def _start_uptime_fetch(self) -> None:
        self._uptime_fetcher = _UptimeFetcher(self._uptime_url())
        self._uptime_fetcher.start()

    def _poll_uptime(self) -> None:
        if self._closed:
            return
        uptime = None if self._uptime_fetcher is None else self._uptime_fetcher.current_uptime()
        self.uptime_var.set("執行時間: --" if uptime is None else f"執行時間: {_format_uptime(uptime)}")
        self.root.after(UPTIME_DISPLAY_INTERVAL_MS, self._poll_uptime)

    def _selected_camera_index(self) -> int | None:
        value = self.camera_var.get()
        if ":" not in value:
            return None
        try:
            return int(value.split(":", 1)[0])
        except ValueError:
            return None

    def _on_camera_change(self) -> None:
        # 選了特定攝影機就直接切到 1x1，選單一支攝影機時看多宮格沒有意義。
        self.grid_var.set("1x1")
        self._start_stream("1x1")

    def _on_capture_clicked(self) -> None:
        # 直接存 _MjpegClient 收到的原始 JPEG bytes（已經是 mosaic_server 疊好多邊形/框線/停留秒數
        # 的畫面），不經過 PIL 重新編碼，省事也不會有二次壓縮的畫質損失。
        client = self._mjpeg_client
        jpg = client.latest_jpeg() if client is not None else None
        if jpg is None:
            messagebox.showwarning("擷圖", "目前沒有收到任何監看畫面，請稍後再試一次。")
            return
        capture_dir = Path(CAPTURE_DIR)
        try:
            capture_dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            messagebox.showerror("擷圖失敗", f"無法建立 {capture_dir}：{e}")
            return
        filename = f"Capture_{self.grid_var.get()}_{datetime.datetime.now():%Y%m%d_%H%M%S}.jpg"
        path = capture_dir / filename
        try:
            path.write_bytes(jpg)
        except OSError as e:
            messagebox.showerror("擷圖失敗", f"無法寫入 {path}：{e}")
            return
        self.control_status_var.set(f"已擷圖: {path}")
        self.root.after(4000, lambda: self.control_status_var.set(""))

    def _poll_stream(self) -> None:
        if self._closed:
            return
        client = self._mjpeg_client
        if client is not None:
            jpg = client.latest_jpeg()
            if jpg is not None:
                try:
                    img = Image.open(io.BytesIO(jpg))
                    img.thumbnail((STREAM_MAX_W, STREAM_MAX_H))
                    self._stream_image = ImageTk.PhotoImage(img)
                    self.stream_label.configure(image=self._stream_image)
                except OSError:
                    pass
            self.stream_status_var.set(client.status())
        self.root.after(STREAM_POLL_MS, self._poll_stream)

    # ---------------------------------------------------------------- 警報記錄分頁

    def _build_alarm_tab(self, parent: ttk.Frame) -> None:
        columns = ("time", "camera", "track_id", "dwell")
        self.tree = ttk.Treeview(parent, columns=columns, show="headings", height=14)
        self.tree.heading("time", text="時間")
        self.tree.heading("camera", text="攝影機")
        self.tree.heading("track_id", text="Track ID")
        self.tree.heading("dwell", text="停留秒數")
        self.tree.column("time", width=150)
        self.tree.column("camera", width=140)
        self.tree.column("track_id", width=80, anchor="center")
        self.tree.column("dwell", width=90, anchor="center")
        self.tree.pack(fill="x", padx=8, pady=(8, 4))
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Double-1>", self._on_row_double_click)

        ttk.Label(parent, text="雙擊清單項目可用系統預設看圖軟體開啟完整原圖", foreground="#888").pack(
            anchor="w", padx=8
        )

        self.thumb_label = ttk.Label(parent, text="（尚無警報）", anchor="center")
        self.thumb_label.pack(fill="both", expand=True, padx=8, pady=(4, 8))

    def _expected_log_path(self, dt: datetime.datetime) -> Path:
        return self.log_dir / f"Alarm_log_{dt:%Y-%m-%d}.log"

    def _load_initial(self) -> None:
        today_path = self._expected_log_path(datetime.datetime.now())
        if not today_path.exists():
            return
        text = today_path.read_text(encoding="utf-8", errors="replace")
        self._log_path = today_path
        self._offset = len(text.encode("utf-8"))
        for line in text.splitlines()[-MAX_ROWS:]:
            self._handle_line(line)
        self._select_latest()

    def _poll_log(self) -> None:
        if self._closed:
            return
        try:
            self._check_rollover_and_read()
        except OSError:
            pass
        self.root.after(POLL_INTERVAL_MS, self._poll_log)

    def _check_rollover_and_read(self) -> None:
        expected = self._expected_log_path(datetime.datetime.now())
        if self._log_path != expected:
            self._log_path = expected
            self._offset = 0
        if not self._log_path.exists():
            return
        with open(self._log_path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(self._offset)
            new_text = f.read()
            self._offset = f.tell()
        if not new_text:
            return
        appended = False
        for line in new_text.splitlines():
            if line.strip():
                self._handle_line(line)
                appended = True
        if appended:
            self._select_latest()

    def _handle_line(self, line: str) -> None:
        m = _LOG_LINE_RE.match(line.strip())
        if not m:
            return
        ts = m.group("ts")
        ip = _camera_ip(m.group("camera_id"))
        track_id = m.group("track_id")
        dwell = m.group("dwell")

        dt = datetime.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        snapshot_path = self.snapshot_dir / f"Alarm_{ip}_{dt:%Y%m%d_%H%M%S}.jpg"

        row_id = self.tree.insert("", 0, values=(ts, ip, track_id, f"{dwell} 秒"))
        self._snapshot_by_row[row_id] = snapshot_path

        children = self.tree.get_children()
        for extra in children[MAX_ROWS:]:
            self.tree.delete(extra)
            self._snapshot_by_row.pop(extra, None)

    def _select_latest(self) -> None:
        children = self.tree.get_children()
        if not children:
            return
        first = children[0]
        self.tree.selection_set(first)
        self._show_thumbnail(self._snapshot_by_row.get(first, Path()))

    def _on_select(self, _event) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        self._show_thumbnail(self._snapshot_by_row.get(selected[0], Path()))

    def _on_row_double_click(self, _event) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        path = self._snapshot_by_row.get(selected[0])
        if path is None or not path.exists():
            messagebox.showwarning("開啟照片", "找不到對應的快照檔案。")
            return
        try:
            os.startfile(path)  # noqa: S606 - 本專案只跑在 Windows，直接用系統關聯程式開啟
        except OSError as e:
            messagebox.showerror("開啟照片失敗", f"無法開啟 {path}：{e}")

    def _show_thumbnail(self, path: Path, _retried: bool = False) -> None:
        if self._closed:
            return
        if not path.exists():
            if not _retried:
                self.root.after(500, lambda: self._show_thumbnail(path, True))
            else:
                self._thumb_image = None
                self.thumb_label.configure(image="", text=f"（找不到快照: {path.name}）")
            return
        try:
            img = Image.open(path)
            img.thumbnail((THUMB_MAX_W, THUMB_MAX_H))
            self._thumb_image = ImageTk.PhotoImage(img)
            self.thumb_label.configure(image=self._thumb_image, text="")
        except OSError:
            self._thumb_image = None
            self.thumb_label.configure(image="", text=f"（無法讀取快照: {path.name}）")


def main() -> None:
    parser = argparse.ArgumentParser(description="VAS_DWell 警報監看視窗")
    parser.add_argument("--log-dir", default=LOG_DIR, help=f"警報 log 目錄 (預設: {LOG_DIR})")
    parser.add_argument(
        "--snapshot-dir", default=SNAPSHOT_DIR, help=f"警報快照目錄 (預設: {SNAPSHOT_DIR})"
    )
    parser.add_argument(
        "--mosaic-host", default=DEFAULT_MOSAIC_HOST, help=f"監看牆主機 (預設: {DEFAULT_MOSAIC_HOST})"
    )
    parser.add_argument(
        "--mosaic-port", type=int, default=DEFAULT_MOSAIC_PORT, help=f"監看牆埠號 (預設: {DEFAULT_MOSAIC_PORT})"
    )
    parser.add_argument(
        "--no-stream", action="store_true", help="不啟用即時監看分頁 (VAS_DWell.py 加了 --no-mosaic 時會自動傳這個參數)"
    )
    args = parser.parse_args()

    root = tk.Tk()
    AlarmMonitor(
        root,
        args.log_dir,
        args.snapshot_dir,
        args.mosaic_host,
        args.mosaic_port,
        enable_stream=not args.no_stream,
    )
    root.mainloop()


if __name__ == "__main__":
    main()
