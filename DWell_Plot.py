#!/usr/bin/env python3
# 電子圍籬多邊形點位標註工具：在 RTSP 即時串流畫面上手動框選 dwell zone，存成 DWell.json
#
# 使用方式:
#   python DWell_Plot.py
#   python DWell_Plot.py --source-file other_source.txt --thermal-source-file other_thermal.txt
#
# 需要套件: pip install opencv-python pillow
#
# 設定檔:
#   IP_RTSP2.txt         彩色攝影機串流來源清單 (預設)，每行一個 rtsp:// URL，# 開頭為註解
#   IP_RTSP_Thermal.txt  熱影像攝影機串流來源清單 (預設)，格式同上
#   DWell.json           多邊形資料儲存檔，以 RTSP URL 為 key，啟動時自動讀取既有資料，
#                        每次儲存只更新目前這一路攝影機的區塊 (含 camera_type 欄位記錄彩色/熱影像)，
#                        其他攝影機資料不動
#
# 點位座標一律以 640x480 預覽畫面的像素值輸入/顯示，存檔時換算成 0~1 正規化比例，
# 不受攝影機原始串流解析度影響。
# 滑鼠移到已畫的點位附近會出現提示 (座標文字加註+游標變成移動符號)，按住左鍵拖曳可移動該點，
# 放開左鍵即為新定位點；點外空白處按下左鍵仍是新增點位。

import argparse
import json
import os
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, ttk

import cv2
import numpy as np
from PIL import Image, ImageTk

VIDEO_W, VIDEO_H = 640, 480
POINT_HIT_RADIUS = 8  # 像素，滑鼠與已存在點位的命中容許距離 (拖曳移動點位用)
DEFAULT_MODBUS_ADDRESS = 1
DEFAULT_SOURCE_FILE_COLOR = "IP_RTSP2.txt"
DEFAULT_SOURCE_FILE_THERMAL = "IP_RTSP_Thermal.txt"
DWELL_JSON = "DWell.json"
# 攝影機來源分成彩色 (可見光) / 熱影像兩種，各自一份串流來源清單 (見 IP_RTSP2.txt /
# IP_RTSP_Thermal.txt)；存進 DWell.json 的 camera_type 欄位給 Module/detector.py 依類型
# 套用不同的偵測信心門檻 (見 Module/detector.py 的 TRACKER_THRESHOLD_PROFILES)。
CAMERA_TYPE_LABELS = {"color": "彩色", "thermal": "熱影像"}
DEFAULT_CAMERA_TYPE = "color"
DEFAULT_LINE_COLOR = (0, 255, 0)  # RGB，存檔與色彩選擇器都用 RGB
DEFAULT_LINE_WIDTH = 2
DEFAULT_DWELL_SECONDS = 3.0
DEFAULT_OBJECT_SIZE = {"min_w": 20, "min_h": 20, "max_w": 300, "max_h": 300}
DEFAULT_CUMULATIVE_SECONDS = 5.0
DEFAULT_CUMULATIVE_WINDOW_SECONDS = 60.0
DEFAULT_OCCLUSION_GRACE_SECONDS = 1.0
DEFAULT_CLEAR_SECONDS = 10.0

os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")


def load_sources(path):
    sources = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            sources.append(line)
    return sources


def load_dwell_data(path):
    p = Path(path)
    if not p.exists():
        return {}
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def save_dwell_data(path, data):
    """先寫到暫存檔再原子性地替換正式檔，避免其他行程 (VAS_DWell.py 熱重載) 讀到寫一半的殘缺 JSON。"""
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


class VideoStream:
    """背景執行緒持續讀取 RTSP 影格，避免網路延遲卡住主視窗畫面。"""

    def __init__(self, url):
        self.url = url
        self._frame = None
        self._lock = threading.Lock()
        self._running = False
        self._thread = None
        self._error = "連線中..."

    def start(self):
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        # 外層重連迴圈：斷線或根本連不上都要整個重開 cv2.VideoCapture 才有機會恢復，單純對同一個
        # 已經失效的 cap 物件重複呼叫 read() 通常不會自己好 (跟 Module/camera_reader.py 同樣的教訓)。
        while self._running:
            cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
            if not cap.isOpened():
                self._error = "無法開啟串流"
                cap.release()
                time.sleep(2.0)
                continue

            while self._running:
                ok, frame = cap.read()
                if not ok:
                    self._error = "讀取影格失敗，重新連線中..."
                    break
                self._error = None
                with self._lock:
                    self._frame = frame

            cap.release()
            if self._running:
                time.sleep(2.0)

    def get_frame(self):
        with self._lock:
            return None if self._frame is None else self._frame.copy()

    def get_error(self):
        return self._error

    def stop(self):
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)


class PointDialog(tk.Toplevel):
    """輸入/編輯單一點位座標的小視窗。"""

    def __init__(self, parent, title, initial=(VIDEO_W // 2, VIDEO_H // 2)):
        super().__init__(parent)
        self.title(title)
        self.resizable(False, False)
        self.transient(parent)
        self.result = None

        tk.Label(self, text=f"X (0~{VIDEO_W - 1}):").grid(row=0, column=0, padx=8, pady=8, sticky="e")
        self.var_x = tk.StringVar(value=str(initial[0]))
        tk.Entry(self, textvariable=self.var_x, width=10).grid(row=0, column=1, padx=8, pady=8)

        tk.Label(self, text=f"Y (0~{VIDEO_H - 1}):").grid(row=1, column=0, padx=8, pady=8, sticky="e")
        self.var_y = tk.StringVar(value=str(initial[1]))
        tk.Entry(self, textvariable=self.var_y, width=10).grid(row=1, column=1, padx=8, pady=8)

        btn_frame = tk.Frame(self)
        btn_frame.grid(row=2, column=0, columnspan=2, pady=8)
        tk.Button(btn_frame, text="確定", width=8, command=self._on_ok).pack(side="left", padx=4)
        tk.Button(btn_frame, text="取消", width=8, command=self.destroy).pack(side="left", padx=4)

        self.grab_set()
        self.wait_window(self)

    def _on_ok(self):
        try:
            x = int(self.var_x.get())
            y = int(self.var_y.get())
        except ValueError:
            messagebox.showerror("輸入錯誤", "座標請輸入整數", parent=self)
            return
        if not (0 <= x < VIDEO_W and 0 <= y < VIDEO_H):
            messagebox.showerror("輸入錯誤", f"座標超出範圍 (0~{VIDEO_W - 1}, 0~{VIDEO_H - 1})", parent=self)
            return
        self.result = (x, y)
        self.destroy()


class DWellApp:
    def __init__(self, root, source_file_color, source_file_thermal):
        self.root = root
        root.title("DWell_Plot - 電子圍籬編輯器")
        root.geometry("1280x720")
        root.resizable(False, False)

        # 每種攝影機類型各自記得自己目前用的來源清單路徑 (「選擇檔案」可個別覆寫)。
        self._source_file_by_type = {"color": source_file_color, "thermal": source_file_thermal}
        self.var_camera_type = tk.StringVar(value=DEFAULT_CAMERA_TYPE)
        self.source_file = source_file_color
        self.sources = []
        self.stream = None
        self.current_url = None
        self.points = []  # [(x, y)] 像素座標，對應 640x480 預覽
        self.line_color = DEFAULT_LINE_COLOR
        self.dwell_data = load_dwell_data(DWELL_JSON)
        self._photo = None

        # 人形大小範圍：滑鼠拖曳模式。mode="point" 正常點位模式；"size_min"/"size_max" 拖曳框選
        # 最小/最大人形尺寸中；drag_start/drag_current 是拖曳中的暫存座標，只在拖曳模式下有效。
        self.mode = "point"
        self.drag_start = None
        self.drag_current = None
        self._size_min_sample = None  # (w, h)，拖完第一個框後暫存，等第二個框畫完才一起換算 min/max
        self.dragging_point_index = None  # 正在被滑鼠拖曳移動的點位索引，None 表示目前沒有在拖點位

        self._build_ui()
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.bind("<Escape>", self._on_escape)

        self._load_source_file(source_file_color, initial=True)
        self._tick()

    # ---------- UI 建構 ----------

    def _build_ui(self):
        video_frame = tk.Frame(self.root, width=VIDEO_W, height=VIDEO_H)
        video_frame.grid(row=0, column=0)
        video_frame.grid_propagate(False)

        self.canvas = tk.Canvas(video_frame, width=VIDEO_W, height=VIDEO_H, bg="black", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas_image_id = self.canvas.create_image(0, 0, anchor="nw")
        self.coord_text_id = self.canvas.create_text(
            8, 8, anchor="nw", fill="yellow", font=("Consolas", 10, "bold"), text=""
        )
        self.canvas.bind("<Motion>", self._on_mouse_move)
        self.canvas.bind("<Leave>", self._on_mouse_leave)
        self.canvas.bind("<ButtonPress-1>", self._on_mouse_down)
        self.canvas.bind("<B1-Motion>", self._on_mouse_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_mouse_up)

        source_frame = tk.LabelFrame(self.root, text="串流來源", width=VIDEO_W, height=self.root.winfo_reqheight())
        source_frame.grid(row=1, column=0, sticky="nsew")
        source_frame.grid_propagate(False)
        self._build_source_panel(source_frame)

        list_frame = tk.LabelFrame(self.root, text="點位清單 (雙擊編輯)")
        list_frame.grid(row=0, column=1, sticky="nsew")
        self._build_list_panel(list_frame)

        form_frame = tk.LabelFrame(self.root, text="屬性設定")
        form_frame.grid(row=1, column=1, sticky="nsew")
        self._build_form_panel(form_frame)

        self.root.grid_rowconfigure(0, minsize=VIDEO_H)
        self.root.grid_rowconfigure(1, minsize=720 - VIDEO_H)
        self.root.grid_columnconfigure(0, minsize=VIDEO_W)
        self.root.grid_columnconfigure(1, minsize=1280 - VIDEO_W)

    def _build_source_panel(self, parent):
        row0 = tk.Frame(parent)
        row0.pack(fill="x", padx=8, pady=(8, 4))
        tk.Label(row0, text="攝影機類型:").pack(side="left")
        for value, label in CAMERA_TYPE_LABELS.items():
            tk.Radiobutton(
                row0, text=label, value=value, variable=self.var_camera_type,
                command=self._on_camera_type_changed,
            ).pack(side="left", padx=(6, 0))

        row1 = tk.Frame(parent)
        row1.pack(fill="x", padx=8, pady=4)
        self.var_source_path = tk.StringVar(value=self.source_file)
        tk.Entry(row1, textvariable=self.var_source_path, state="readonly").pack(
            side="left", fill="x", expand=True
        )
        tk.Button(row1, text="選擇檔案", command=self._on_pick_source_file).pack(side="left", padx=(6, 0))

        row2 = tk.Frame(parent)
        row2.pack(fill="x", padx=8, pady=4)
        tk.Label(row2, text="攝影機:").pack(side="left")
        self.var_camera = tk.StringVar()
        self.combo_camera = ttk.Combobox(row2, textvariable=self.var_camera, state="readonly")
        self.combo_camera.pack(side="left", fill="x", expand=True, padx=(6, 0))
        self.combo_camera.bind("<<ComboboxSelected>>", lambda e: self._on_source_selected(self.var_camera.get()))

        self.var_status = tk.StringVar(value="尚未選擇串流來源")
        tk.Label(parent, textvariable=self.var_status, fg="#555555").pack(fill="x", padx=8, pady=(4, 8), anchor="w")

    def _build_list_panel(self, parent):
        self.listbox = tk.Listbox(parent, font=("Consolas", 10))
        self.listbox.pack(fill="both", expand=True, padx=8, pady=8)
        self.listbox.bind("<Double-Button-1>", self._on_edit_point)

        btn_row = tk.Frame(parent)
        btn_row.pack(fill="x", padx=8, pady=(0, 8))
        tk.Button(btn_row, text="新增", width=8, command=self._on_add_point).pack(side="left")
        tk.Button(btn_row, text="刪除", width=8, command=self._on_delete_point).pack(side="left", padx=(6, 0))
        tk.Button(btn_row, text="清除", width=8, command=self._on_clear_points).pack(side="left", padx=(6, 0))

    def _build_form_panel(self, parent):
        grid = tk.Frame(parent)
        grid.pack(fill="x", padx=8, pady=8)

        tk.Label(grid, text="線寬:").grid(row=0, column=0, sticky="e", pady=3)
        self.var_line_width = tk.IntVar(value=DEFAULT_LINE_WIDTH)
        tk.Spinbox(grid, from_=1, to=10, width=6, textvariable=self.var_line_width).grid(
            row=0, column=1, sticky="w", padx=(6, 0)
        )

        tk.Label(grid, text="線色:").grid(row=0, column=2, sticky="e", padx=(16, 0))
        self.btn_color = tk.Button(grid, text="  ", width=6, command=self._on_pick_color)
        self.btn_color.grid(row=0, column=3, sticky="w", padx=(6, 0))
        self._update_color_swatch()

        tk.Label(grid, text="停留秒數:").grid(row=1, column=0, sticky="e", pady=3)
        self.var_dwell_seconds = tk.StringVar(value=str(DEFAULT_DWELL_SECONDS))
        tk.Entry(grid, width=8, textvariable=self.var_dwell_seconds).grid(row=1, column=1, sticky="w", padx=(6, 0))

        tk.Label(grid, text="物件尺寸下限 (寬x高):").grid(row=2, column=0, sticky="e", pady=3)
        self.var_min_w = tk.StringVar(value=str(DEFAULT_OBJECT_SIZE["min_w"]))
        self.var_min_h = tk.StringVar(value=str(DEFAULT_OBJECT_SIZE["min_h"]))
        min_row = tk.Frame(grid)
        min_row.grid(row=2, column=1, columnspan=3, sticky="w", padx=(6, 0))
        tk.Entry(min_row, width=6, textvariable=self.var_min_w).pack(side="left")
        tk.Label(min_row, text=" x ").pack(side="left")
        tk.Entry(min_row, width=6, textvariable=self.var_min_h).pack(side="left")

        tk.Label(grid, text="物件尺寸上限 (寬x高):").grid(row=3, column=0, sticky="e", pady=3)
        self.var_max_w = tk.StringVar(value=str(DEFAULT_OBJECT_SIZE["max_w"]))
        self.var_max_h = tk.StringVar(value=str(DEFAULT_OBJECT_SIZE["max_h"]))
        max_row = tk.Frame(grid)
        max_row.grid(row=3, column=1, columnspan=3, sticky="w", padx=(6, 0))
        tk.Entry(max_row, width=6, textvariable=self.var_max_w).pack(side="left")
        tk.Label(max_row, text=" x ").pack(side="left")
        tk.Entry(max_row, width=6, textvariable=self.var_max_h).pack(side="left")

        tk.Label(grid, text="Modbus Address:").grid(row=4, column=0, sticky="e", pady=3)
        self.var_modbus_address = tk.StringVar(value=str(DEFAULT_MODBUS_ADDRESS))
        tk.Entry(grid, width=8, textvariable=self.var_modbus_address).grid(
            row=4, column=1, sticky="w", padx=(6, 0)
        )

        # 停留判斷以攝影機為單位 (警戒區內有任一人形就算「有人」，見 Module/dwell.py)：連續停留秒數或
        # 累積窗口內累積停留秒數任一達標即為一次警報；累積留空=停用。
        tk.Label(grid, text="累積停留秒數 (留空=停用):").grid(row=5, column=0, sticky="e", pady=3)
        self.var_cumulative_seconds = tk.StringVar(value=str(DEFAULT_CUMULATIVE_SECONDS))
        tk.Entry(grid, width=8, textvariable=self.var_cumulative_seconds).grid(
            row=5, column=1, sticky="w", padx=(6, 0)
        )

        tk.Label(grid, text="累積窗口秒數:").grid(row=6, column=0, sticky="e", pady=3)
        self.var_cumulative_window_seconds = tk.StringVar(value=str(DEFAULT_CUMULATIVE_WINDOW_SECONDS))
        tk.Entry(grid, width=8, textvariable=self.var_cumulative_window_seconds).grid(
            row=6, column=1, sticky="w", padx=(6, 0)
        )

        tk.Label(grid, text="遮擋容忍秒數:").grid(row=7, column=0, sticky="e", pady=3)
        self.var_occlusion_grace_seconds = tk.StringVar(value=str(DEFAULT_OCCLUSION_GRACE_SECONDS))
        tk.Entry(grid, width=8, textvariable=self.var_occlusion_grace_seconds).grid(
            row=7, column=1, sticky="w", padx=(6, 0)
        )

        tk.Label(grid, text="警報解除淨空秒數:").grid(row=8, column=0, sticky="e", pady=3)
        self.var_clear_seconds = tk.StringVar(value=str(DEFAULT_CLEAR_SECONDS))
        tk.Entry(grid, width=8, textvariable=self.var_clear_seconds).grid(
            row=8, column=1, sticky="w", padx=(6, 0)
        )

        self.btn_drag_size = tk.Button(grid, text="用滑鼠拖曳設定大小範圍", command=self._on_toggle_size_drag)
        self.btn_drag_size.grid(row=9, column=0, columnspan=4, sticky="we", pady=(6, 0))

        btn_row = tk.Frame(parent)
        btn_row.pack(fill="x", padx=8, pady=(0, 8))
        tk.Button(btn_row, text="讀取", width=10, command=self._on_load_current).pack(side="left")
        tk.Button(btn_row, text="儲存", width=10, command=self._on_save_current).pack(side="left", padx=(6, 0))

    # ---------- 串流來源 ----------

    def _load_source_file(self, path, initial=False):
        try:
            sources = load_sources(path)
        except OSError as e:
            if initial:
                self.var_status.set(f"找不到來源清單: {path}，請按「選擇檔案」")
                sources = []
            else:
                messagebox.showerror("讀取失敗", f"無法讀取 {path}\n{e}")
                return

        self.source_file = path
        self._source_file_by_type[self.var_camera_type.get()] = path
        self.sources = sources
        self.var_source_path.set(path)
        self.combo_camera["values"] = sources

        if sources:
            self.var_camera.set(sources[0])
            self._on_source_selected(sources[0])
        else:
            self.var_camera.set("")
            if not initial:
                messagebox.showwarning("清單為空", f"{path} 內沒有任何串流來源")

    def _on_pick_source_file(self):
        path = filedialog.askopenfilename(
            title="選擇串流來源清單", filetypes=[("Text files", "*.txt"), ("All files", "*.*")]
        )
        if path:
            self._load_source_file(path)

    def _on_camera_type_changed(self):
        """切換「攝影機類型」單選鈕：改讀該類型自己的來源清單 (彩色/熱影像各一份，見
        IP_RTSP2.txt / IP_RTSP_Thermal.txt)，不影響已存在攝影機各自存檔好的 camera_type。"""
        path = self._source_file_by_type[self.var_camera_type.get()]
        self._load_source_file(path)

    def _on_source_selected(self, url):
        if not url:
            return
        if self.stream is not None:
            self.stream.stop()
        self.current_url = url
        self.stream = VideoStream(url)
        self.stream.start()
        if self.mode != "point":  # 切換攝影機時中止未完成的拖曳，避免狀態錯亂
            self.mode = "point"
            self.drag_start = None
            self.drag_current = None
            self._size_min_sample = None
            self.btn_drag_size.config(text="用滑鼠拖曳設定大小範圍")
        self.dragging_point_index = None  # 切換攝影機時中止未完成的點位拖曳
        self.var_status.set(f"連線中: {url}")
        self._load_camera_data(url)

    # ---------- 攝影機資料讀寫 ----------

    def _load_camera_data(self, url):
        entry = self.dwell_data.get(url)
        if entry:
            self.points = [
                (round(px * VIDEO_W), round(py * VIDEO_H)) for px, py in entry.get("points", [])
            ]
            self.line_color = tuple(entry.get("line_color", DEFAULT_LINE_COLOR))
            self.var_line_width.set(entry.get("line_width", DEFAULT_LINE_WIDTH))
            self.var_dwell_seconds.set(str(entry.get("dwell_seconds", DEFAULT_DWELL_SECONDS)))
            obj = entry.get("object_size", DEFAULT_OBJECT_SIZE)
            self.var_min_w.set(str(obj.get("min_w", DEFAULT_OBJECT_SIZE["min_w"])))
            self.var_min_h.set(str(obj.get("min_h", DEFAULT_OBJECT_SIZE["min_h"])))
            self.var_max_w.set(str(obj.get("max_w", DEFAULT_OBJECT_SIZE["max_w"])))
            self.var_max_h.set(str(obj.get("max_h", DEFAULT_OBJECT_SIZE["max_h"])))
            modbus_address = entry.get("modbus_address", DEFAULT_MODBUS_ADDRESS)
            self.var_modbus_address.set(str(modbus_address))
            cumulative_seconds = entry.get("cumulative_seconds", DEFAULT_CUMULATIVE_SECONDS)
            self.var_cumulative_seconds.set("" if cumulative_seconds is None else str(cumulative_seconds))
            self.var_cumulative_window_seconds.set(
                str(entry.get("cumulative_window_seconds", DEFAULT_CUMULATIVE_WINDOW_SECONDS))
            )
            self.var_occlusion_grace_seconds.set(
                str(entry.get("occlusion_grace_seconds", DEFAULT_OCCLUSION_GRACE_SECONDS))
            )
            self.var_clear_seconds.set(str(entry.get("clear_seconds", DEFAULT_CLEAR_SECONDS)))
            # 反映這支攝影機實際存檔的類型 (不觸發 _on_camera_type_changed，純粹更新顯示用的選取狀態，
            # 不重新載入來源清單)，跟目前「攝影機類型」單選鈕選的清單可能不同也沒關係。
            self.var_camera_type.set(entry.get("camera_type", DEFAULT_CAMERA_TYPE))
        else:
            self.points = []
            self.line_color = DEFAULT_LINE_COLOR
            self.var_line_width.set(DEFAULT_LINE_WIDTH)
            self.var_dwell_seconds.set(str(DEFAULT_DWELL_SECONDS))
            self.var_min_w.set(str(DEFAULT_OBJECT_SIZE["min_w"]))
            self.var_min_h.set(str(DEFAULT_OBJECT_SIZE["min_h"]))
            self.var_max_w.set(str(DEFAULT_OBJECT_SIZE["max_w"]))
            self.var_max_h.set(str(DEFAULT_OBJECT_SIZE["max_h"]))
            self.var_modbus_address.set(str(DEFAULT_MODBUS_ADDRESS))
            self.var_cumulative_seconds.set(str(DEFAULT_CUMULATIVE_SECONDS))
            self.var_cumulative_window_seconds.set(str(DEFAULT_CUMULATIVE_WINDOW_SECONDS))
            self.var_occlusion_grace_seconds.set(str(DEFAULT_OCCLUSION_GRACE_SECONDS))
            self.var_clear_seconds.set(str(DEFAULT_CLEAR_SECONDS))
        self._update_color_swatch()
        self._refresh_listbox()

    def _on_load_current(self):
        if not self.current_url:
            messagebox.showinfo("提示", "請先選擇串流來源")
            return
        self._load_camera_data(self.current_url)

    def _on_save_current(self):
        if not self.current_url:
            messagebox.showinfo("提示", "請先選擇串流來源")
            return

        # 硬性驗證：格式錯誤直接擋下，不讓殘缺/錯誤資料寫進 DWell.json。
        try:
            line_width = int(self.var_line_width.get())
            dwell_seconds = float(self.var_dwell_seconds.get())
            min_w = int(self.var_min_w.get())
            min_h = int(self.var_min_h.get())
            max_w = int(self.var_max_w.get())
            max_h = int(self.var_max_h.get())
        except (ValueError, tk.TclError):
            messagebox.showerror("輸入錯誤", "線寬/停留秒數/物件尺寸請輸入數字")
            return
        if min_w > max_w or min_h > max_h:
            messagebox.showerror("輸入錯誤", "物件尺寸下限不可大於上限")
            return

        raw_modbus = self.var_modbus_address.get().strip()
        try:
            modbus_address = int(raw_modbus) if raw_modbus else DEFAULT_MODBUS_ADDRESS
        except ValueError:
            messagebox.showerror("輸入錯誤", "Modbus Address 請輸入整數")
            return
        if modbus_address < 0:
            messagebox.showerror("輸入錯誤", "Modbus Address 不可為負數")
            return

        # 累積停留規則：留空=停用 (寫入 null，zone_loader.py 讀到 None 視為停用，只用連續規則)。
        raw_cumulative = self.var_cumulative_seconds.get().strip()
        try:
            cumulative_seconds = float(raw_cumulative) if raw_cumulative else None
            cumulative_window_seconds = float(self.var_cumulative_window_seconds.get())
            occlusion_grace_seconds = float(self.var_occlusion_grace_seconds.get())
            clear_seconds = float(self.var_clear_seconds.get())
        except (ValueError, tk.TclError):
            messagebox.showerror(
                "輸入錯誤", "累積停留秒數/累積窗口秒數/遮擋容忍秒數/警報解除淨空秒數請輸入數字，累積停留秒數可留空"
            )
            return
        if clear_seconds < 0:
            messagebox.showerror("輸入錯誤", "警報解除淨空秒數不可為負數")
            return
        if cumulative_seconds is not None and cumulative_seconds <= 0:
            messagebox.showerror("輸入錯誤", "累積停留秒數必須大於 0，或留空停用")
            return
        if cumulative_window_seconds <= 0:
            messagebox.showerror("輸入錯誤", "累積窗口秒數必須大於 0")
            return
        if occlusion_grace_seconds < 0:
            messagebox.showerror("輸入錯誤", "遮擋容忍秒數不可為負數")
            return

        # 軟性檢查：資料格式沒錯，但可能不完整/不合理，列出建議讓使用者自行決定是否仍要儲存。
        suggestions = self._collect_save_suggestions(
            dwell_seconds, min_w, min_h, modbus_address, cumulative_seconds, cumulative_window_seconds
        )
        if suggestions:
            msg = "發現以下建議事項：\n\n" + "\n".join(f"• {s}" for s in suggestions) + "\n\n仍要儲存嗎？"
            if not messagebox.askyesno("儲存前檢查", msg):
                return

        # 合併更新：保留 GUI 沒有輸入框的欄位 (例如熱影像的 thermal_detector 調參)，不整筆覆蓋。
        self.dwell_data[self.current_url] = {
            **self.dwell_data.get(self.current_url, {}),
            "protocol": self.current_url.split("://", 1)[0] if "://" in self.current_url else "rtsp",
            "points": [[x / VIDEO_W, y / VIDEO_H] for x, y in self.points],
            "line_color": list(self.line_color),
            "line_width": line_width,
            "dwell_seconds": dwell_seconds,
            "object_size": {"min_w": min_w, "min_h": min_h, "max_w": max_w, "max_h": max_h},
            "modbus_address": modbus_address,
            "cumulative_seconds": cumulative_seconds,
            "cumulative_window_seconds": cumulative_window_seconds,
            "occlusion_grace_seconds": occlusion_grace_seconds,
            "clear_seconds": clear_seconds,
            "camera_type": self.var_camera_type.get(),
        }
        try:
            save_dwell_data(DWELL_JSON, self.dwell_data)
        except OSError as e:
            messagebox.showerror("儲存失敗", str(e))
            return
        messagebox.showinfo("儲存成功", f"已更新 {self.current_url} 的資料\n寫入 {DWELL_JSON}")

    def _collect_save_suggestions(
        self, dwell_seconds, min_w, min_h, modbus_address, cumulative_seconds, cumulative_window_seconds
    ):
        """存檔前的完整性/合理性檢查，回傳建議文字清單 (格式錯誤已在呼叫端擋下，這裡只挑不合理但
        不算錯誤的情況，例如點位不足、秒數為 0、物件尺寸下限為 0、modbus address 跟其他攝影機撞號)。"""
        suggestions = []
        if len(self.points) < 3:
            suggestions.append("少於 3 個點位，無法構成封閉多邊形")
        if dwell_seconds <= 0:
            suggestions.append(f"停留秒數為 {dwell_seconds}，建議設定大於 0 的數值")
        if min_w <= 0 or min_h <= 0:
            suggestions.append("物件尺寸下限含 0，可能把雜訊誤判成人形，建議設定合理下限")
        if cumulative_seconds is not None and cumulative_seconds > cumulative_window_seconds:
            suggestions.append(
                f"累積停留秒數 ({cumulative_seconds}) 大於累積窗口秒數 ({cumulative_window_seconds})，"
                "窗口內永遠不可能累積到這麼多，累積規則實質上等於永遠不會觸發"
            )

        dup_cameras = [
            url
            for url, entry in self.dwell_data.items()
            if url != self.current_url and entry.get("modbus_address") == modbus_address
        ]
        if dup_cameras:
            suggestions.append(
                f"Modbus Address {modbus_address} 已被其他攝影機使用 ({', '.join(dup_cameras)})，"
                "建議改用不同位址避免警報訊號互相覆蓋"
            )
        return suggestions

    # ---------- 點位編輯 ----------

    def _refresh_listbox(self):
        self.listbox.delete(0, tk.END)
        for i, (x, y) in enumerate(self.points, 1):
            self.listbox.insert(tk.END, f"{i}: ({x}, {y})")

    def _clamp_xy(self, event):
        x = max(0, min(VIDEO_W - 1, event.x))
        y = max(0, min(VIDEO_H - 1, event.y))
        return x, y

    def _find_point_near(self, x, y):
        """找出滑鼠座標附近 (POINT_HIT_RADIUS 內) 最近的既有點位索引，找不到回傳 None。"""
        for idx, (px, py) in enumerate(self.points):
            if (px - x) ** 2 + (py - y) ** 2 <= POINT_HIT_RADIUS ** 2:
                return idx
        return None

    def _on_mouse_move(self, event):
        x, y = self._clamp_xy(event)
        hint = ""
        near_idx = None
        if self.mode == "point" and self.dragging_point_index is None:
            near_idx = self._find_point_near(x, y)
            if near_idx is not None:
                hint = f"  (按住可移動點 {near_idx + 1})"
        self.canvas.config(cursor="fleur" if near_idx is not None else "")
        self.canvas.itemconfig(self.coord_text_id, text=f"X: {x}  Y: {y}{hint}")

    def _on_mouse_leave(self, _event):
        self.canvas.itemconfig(self.coord_text_id, text="")
        self.canvas.config(cursor="")

    def _on_mouse_down(self, event):
        if not self.current_url:
            messagebox.showinfo("提示", "請先選擇串流來源")
            return
        x, y = self._clamp_xy(event)
        if self.mode == "point":
            idx = self._find_point_near(x, y)
            if idx is not None:
                self.dragging_point_index = idx
                self.var_status.set(f"正在移動點位 {idx + 1}")
            else:
                self.points.append((x, y))
                self._refresh_listbox()
        else:  # size_min / size_max：開始拖曳框選
            self.drag_start = (x, y)
            self.drag_current = (x, y)

    def _on_mouse_drag(self, event):
        x, y = self._clamp_xy(event)
        self.canvas.itemconfig(self.coord_text_id, text=f"X: {x}  Y: {y}")
        if self.mode == "point" and self.dragging_point_index is not None:
            self.points[self.dragging_point_index] = (x, y)
            self._refresh_listbox()
        elif self.mode != "point" and self.drag_start is not None:
            self.drag_current = (x, y)

    def _on_mouse_up(self, event):
        if self.mode == "point":
            if self.dragging_point_index is not None:
                x, y = self._clamp_xy(event)
                self.points[self.dragging_point_index] = (x, y)
                self.var_status.set(f"點位 {self.dragging_point_index + 1} 已移至 ({x}, {y})")
                self._refresh_listbox()
                self.dragging_point_index = None
            return
        if self.drag_start is None:
            return
        x, y = self._clamp_xy(event)
        x0, y0 = self.drag_start
        w, h = abs(x - x0), abs(y - y0)
        self.drag_start = None
        self.drag_current = None

        if w < 2 or h < 2:
            self.var_status.set("框選範圍太小，請重新拖曳")
            return

        if self.mode == "size_min":
            self._size_min_sample = (w, h)
            self.mode = "size_max"
            self.var_status.set(f"最小尺寸已記錄 ({w} x {h})，請再拖曳框出「最大」人形大小")
        else:  # size_max
            w0, h0 = self._size_min_sample
            min_w, max_w = sorted((w0, w))
            min_h, max_h = sorted((h0, h))
            self.var_min_w.set(str(min_w))
            self.var_min_h.set(str(min_h))
            self.var_max_w.set(str(max_w))
            self.var_max_h.set(str(max_h))
            self._finish_size_drag(f"人形大小範圍已設定：{min_w}x{min_h} ~ {max_w}x{max_h}")

    def _on_add_point(self):
        dlg = PointDialog(self.root, "新增點位")
        if dlg.result:
            self.points.append(dlg.result)
            self._refresh_listbox()

    def _on_delete_point(self):
        sel = self.listbox.curselection()
        if not sel:
            messagebox.showinfo("提示", "請先在清單中選擇一個點位")
            return
        del self.points[sel[0]]
        self._refresh_listbox()

    def _on_clear_points(self):
        if not self.points:
            return
        if messagebox.askyesno("清除點位", f"確定要移除全部 {len(self.points)} 個點位嗎？"):
            self.points = []
            self._refresh_listbox()

    def _on_edit_point(self, _event):
        sel = self.listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        dlg = PointDialog(self.root, "編輯點位", initial=self.points[idx])
        if dlg.result:
            self.points[idx] = dlg.result
            self._refresh_listbox()

    # ---------- 人形大小範圍 (滑鼠拖曳) ----------

    def _on_toggle_size_drag(self):
        if self.mode != "point":
            self._cancel_size_drag("已取消")
            return
        if not self.current_url:
            messagebox.showinfo("提示", "請先選擇串流來源")
            return
        self.mode = "size_min"
        self.btn_drag_size.config(text="取消拖曳 (Esc)")
        self.var_status.set("請在畫面上拖曳框出「最小」人形大小")

    def _finish_size_drag(self, message):
        self.mode = "point"
        self._size_min_sample = None
        self.btn_drag_size.config(text="用滑鼠拖曳設定大小範圍")
        self.var_status.set(message)

    def _cancel_size_drag(self, message="已取消拖曳"):
        self.drag_start = None
        self.drag_current = None
        self._finish_size_drag(message)

    def _on_escape(self, _event):
        if self.mode != "point":
            self._cancel_size_drag()

    # ---------- 線條顏色 ----------

    def _on_pick_color(self):
        r, g, b = self.line_color
        _, hex_color = colorchooser.askcolor(color=f"#{r:02x}{g:02x}{b:02x}", title="選擇線條顏色")
        if hex_color:
            r = int(hex_color[1:3], 16)
            g = int(hex_color[3:5], 16)
            b = int(hex_color[5:7], 16)
            self.line_color = (r, g, b)
            self._update_color_swatch()

    def _update_color_swatch(self):
        r, g, b = self.line_color
        self.btn_color.configure(bg=f"#{r:02x}{g:02x}{b:02x}")

    # ---------- 影像更新迴圈 ----------

    def _tick(self):
        # _tick 是每 33ms 自我重排程一次的畫面更新迴圈：body 裡任何一步 (例如使用者把線寬 Spinbox
        # 清空到空字串，IntVar.get() 會丟 TclError) 若沒接住，下面的 after() 重排程就永遠不會執行，
        # 整個預覽畫面會直接卡死。用 try/finally 確保不管 body 有沒有出錯，都一定會排下一次 tick。
        try:
            self._render_frame()
        except Exception as e:
            print(f"警告: 畫面更新發生例外 ({e})", flush=True)
        finally:
            self.root.after(33, self._tick)

    def _render_frame(self):
        frame = self.stream.get_frame() if self.stream else None

        if frame is None:
            frame = np.zeros((VIDEO_H, VIDEO_W, 3), dtype=np.uint8)
            msg = self.var_status.get() if not self.current_url else (self.stream.get_error() or "連線中...")
            cv2.putText(
                frame, msg, (16, VIDEO_H // 2), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (180, 180, 180), 1, cv2.LINE_AA
            )
        else:
            frame = cv2.resize(frame, (VIDEO_W, VIDEO_H))
            if self.current_url:
                self.var_status.set(f"已連線: {self.current_url}")

        if len(self.points) >= 1:
            bgr = (self.line_color[2], self.line_color[1], self.line_color[0])
            try:
                width = self.var_line_width.get()
            except tk.TclError:
                width = DEFAULT_LINE_WIDTH  # Spinbox 清空/輸入中導致 IntVar 暫時不是合法整數
            if len(self.points) >= 2:
                pts = np.array(self.points, dtype=np.int32).reshape(-1, 1, 2)
                cv2.polylines(frame, [pts], isClosed=len(self.points) >= 3, color=bgr, thickness=width)
            for idx, (x, y) in enumerate(self.points):
                if idx == self.dragging_point_index:
                    cv2.circle(frame, (x, y), 6, (0, 255, 255), -1)  # 拖曳中的點位特別標示
                else:
                    cv2.circle(frame, (x, y), 3, bgr, -1)

        if self.mode != "point":
            label = "最小" if self.mode == "size_min" else "最大"
            cv2.putText(
                frame, f"拖曳框出「{label}」人形大小 (Esc 取消)", (10, VIDEO_H - 10),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1, cv2.LINE_AA,
            )
            if self.drag_start is not None and self.drag_current is not None:
                x0, y0 = self.drag_start
                x1, y1 = self.drag_current
                cv2.rectangle(frame, (x0, y0), (x1, y1), (0, 255, 255), 2)
                w, h = abs(x1 - x0), abs(y1 - y0)
                cv2.putText(
                    frame, f"{w} x {h}", (min(x0, x1), max(0, min(y0, y1) - 6)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1, cv2.LINE_AA,
                )

        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        image = Image.fromarray(rgb)
        self._photo = ImageTk.PhotoImage(image=image)
        self.canvas.itemconfig(self.canvas_image_id, image=self._photo)

    # ---------- 關閉 ----------

    def _on_close(self):
        if self.stream is not None:
            self.stream.stop()
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description="電子圍籬多邊形點位標註工具")
    parser.add_argument(
        "--source-file", default=DEFAULT_SOURCE_FILE_COLOR,
        help=f"彩色攝影機串流來源清單路徑 (預設: {DEFAULT_SOURCE_FILE_COLOR})",
    )
    parser.add_argument(
        "--thermal-source-file", default=DEFAULT_SOURCE_FILE_THERMAL,
        help=f"熱影像攝影機串流來源清單路徑 (預設: {DEFAULT_SOURCE_FILE_THERMAL})",
    )
    args = parser.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

    root = tk.Tk()
    DWellApp(root, args.source_file, args.thermal_source_file)
    root.mainloop()


if __name__ == "__main__":
    main()
