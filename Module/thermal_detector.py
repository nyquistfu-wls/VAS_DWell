#!/usr/bin/env python3
# 熱影像人形偵測（白熱 White-Hot 調色盤，黑熱 Black-Hot 設 DetectorConfig.invert=True）。
#
# 規格來源: thermal-person-detection skill（.claude/skills/thermal-person-detection/），
# 現場驗證見 MarkDown/熱影像攝影機人形偵測與警戒區入侵警報.md（Hanwha TNM-C4960TD，北門2 案場，
# 8/8 有人畫面偵測成功、無人畫面 0 誤報）。
#
# 不用 YOLOv8n 做熱影像人形偵測：COCO 是可見光訓練，熱影像紋理/色彩分佈差異大，實測會漏掉明顯的
# 白色人形、又把深色樹幹誤判成 person（見上述 .md 第 2.1 節），所以熱影像攝影機 (camera_type=
# "thermal"，見 zone_loader.Zone) 改用這個不吃 GPU、純 OpenCV/NumPy 的形狀特徵偵測器。
#
# 原理：人體在熱影像中呈現「高亮 + 表面平滑（局部標準差低）+ 直立外形」。
# 背景中的天空縫隙、葉片雖然也亮，但紋理雜亂（局部標準差大），可藉此排除。
#
# 流程：
#     1. 自適應亮度門檻：thr = max(abs_min, median + hot_ratio * (255 - median))，抗 AGC 自動增益
#     2. 局部標準差 < std_max（平滑區）
#     3. 形態學開/閉運算 → 連通元件
#     4. 垂直相鄰的碎塊合併（人體被欄杆、樹幹切斷時）
#     5. 外形篩選：面積、高寬比、填充率
#
# 偵測器本身保持無狀態 (SRP)：追蹤身分/警戒區/警報判斷是 thermal_tracker.py 跟
# Module/dwell.py、Module/zone_loader.py、Module/alarm.py 的事，這裡只管單一影格的人形框。
from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np


@dataclass
class DetectorConfig:
    # hot_ratio/std_max/merge_gap 依北門2 2026-12-17 白天錄影 (C01/C04) 調整：原 skill 預設
    # (0.55/10/20) 對近距離穿外套的人只框到腿或拆成頭+腿兩塊；放寬後增加的樹幹候選框由
    # thermal_tracker.SimpleTracker 的移動確認排除。
    hot_ratio: float = 0.45        # 亮度門檻比例（越大越嚴格）
    abs_min: int = 170             # 門檻下限（避免整體偏暗時門檻過低）
    std_max: float = 18.0          # 局部標準差上限（平滑度）
    std_win: int = 9               # 局部標準差視窗
    min_area: int = 500            # 最小面積（以 640x480 為基準，自動依解析度縮放）
    max_area_ratio: float = 0.25   # 最大面積佔畫面比例
    min_aspect: float = 1.0        # 高/寬 下限（半身入鏡約 1.2~1.5）
    max_aspect: float = 5.0        # 高/寬 上限
    min_fill: float = 0.35         # 元件像素 / 外框面積
    merge_gap: int = 60            # 垂直碎塊合併的最大間隙（px，640x480 基準）
    invert: bool = False           # 黑熱 Black-Hot 調色盤時設 True


@dataclass
class Detection:
    x1: int
    y1: int
    x2: int
    y2: int
    score: float                   # 0~1，綜合平滑度 / 亮度 / 外形

    @property
    def foot(self) -> tuple[int, int]:
        """腳點（框底中心），用於警戒區判斷，與電子圍籬既有設計一致（熱像下半身較冷時框常只到
        上半身，仍用腳點而非重心，詳見 MarkDown/熱影像攝影機人形偵測與警戒區入侵警報.md 第 4.2 節）。"""
        return (self.x1 + self.x2) // 2, self.y2

    @property
    def box(self) -> tuple[int, int, int, int]:
        return self.x1, self.y1, self.x2, self.y2


class ThermalPersonDetector:
    def __init__(self, cfg: DetectorConfig | None = None) -> None:
        self.cfg = cfg or DetectorConfig()
        self._k_open = np.ones((3, 3), np.uint8)
        self._k_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))

    # ---------- public ----------
    def detect(self, frame: np.ndarray) -> list[Detection]:
        gray = self._to_gray(frame)
        mask = self.hot_mask(gray)
        boxes = self._components(mask)
        boxes = self._merge_vertical(boxes, gray.shape)
        return [d for d in (self._score(b, mask, gray) for b in boxes) if d is not None]

    def hot_mask(self, gray: np.ndarray) -> np.ndarray:
        c = self.cfg
        med = float(np.median(gray))
        thr = max(c.abs_min, med + c.hot_ratio * (255.0 - med))
        gf = gray.astype(np.float32)
        w = (c.std_win, c.std_win)
        m = cv2.boxFilter(gf, -1, w)
        m2 = cv2.boxFilter(gf * gf, -1, w)
        sd = np.sqrt(np.maximum(m2 - m * m, 0))
        hot = cv2.GaussianBlur(gray, (5, 5), 0) >= thr
        mask = (hot & (sd < c.std_max)).astype(np.uint8) * 255
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, self._k_open)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, self._k_close)
        return mask

    # ---------- internal ----------
    def _to_gray(self, frame: np.ndarray) -> np.ndarray:
        g = frame if frame.ndim == 2 else cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        return 255 - g if self.cfg.invert else g

    def _scale(self, shape: tuple[int, ...]) -> float:
        return (shape[0] * shape[1]) / (640 * 480)

    def _components(self, mask: np.ndarray) -> list[list[int]]:
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        floor = max(30, int(self.cfg.min_area * self._scale(mask.shape) * 0.15))
        return [[x, y, x + w, y + h] for x, y, w, h, a in stats[1:] if a >= floor]

    def _merge_vertical(self, boxes: list[list[int]], shape: tuple[int, ...]) -> list[list[int]]:
        gap = int(self.cfg.merge_gap * (shape[0] / 480))
        merged = True
        while merged:
            merged = False
            for i in range(len(boxes)):
                for j in range(i + 1, len(boxes)):
                    a, b = boxes[i], boxes[j]
                    ov_x = min(a[2], b[2]) - max(a[0], b[0])
                    v_gap = max(a[1], b[1]) - min(a[3], b[3])
                    if ov_x > 0.5 * min(a[2] - a[0], b[2] - b[0]) and v_gap < gap:
                        boxes[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                        boxes.pop(j)
                        merged = True
                        break
                if merged:
                    break
        return boxes

    def _score(self, b: list[int], mask: np.ndarray, gray: np.ndarray) -> Detection | None:
        c = self.cfg
        x1, y1, x2, y2 = b
        w, h = x2 - x1, y2 - y1
        area_px = int(np.count_nonzero(mask[y1:y2, x1:x2]))
        s = self._scale(mask.shape)
        if area_px < c.min_area * s or w * h > c.max_area_ratio * mask.size:
            return None
        aspect = h / max(w, 1)
        fill = area_px / max(w * h, 1)
        if not (c.min_aspect <= aspect <= c.max_aspect) or fill < c.min_fill:
            return None
        # 分數：填充率 + 外形接近 2.5 + 亮度對比
        roi = gray[y1:y2, x1:x2][mask[y1:y2, x1:x2] > 0]
        contrast = (float(roi.mean()) - float(np.median(gray))) / 255.0
        shape_s = 1.0 - min(abs(aspect - 2.5) / 2.5, 1.0)
        score = float(np.clip(0.4 * fill + 0.3 * shape_s + 0.3 * contrast * 2, 0, 1))
        return Detection(x1, y1, x2, y2, round(score, 2))
