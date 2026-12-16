#!/usr/bin/env python3
# 熱影像照片/截圖驗證工具：把靜態圖片餵進專案「實際」的熱影像推論路徑
# (detector.BatchInferenceLoop._process_one_thermal + zone_loader.ZoneLoader + dwell.DwellTracker)，
# 不是只測 thermal_detector.py 單一模組——用來在還沒有即時 RTSP 串流可接時，用現場截圖/靜態照片
# 評估整條熱影像通道（偵測＋追蹤＋警戒區判斷＋停留計時）的真實行為。
#
# 用法 (在 Module/ 目錄下執行):
#   python eval_thermal_photo.py 照片.png
#   python eval_thermal_photo.py 照片.png --zone 0.05,0.0 1.0,0.0 1.0,1.0 0.05,1.0
#   python eval_thermal_photo.py 照片1.png 照片2.png --dwell-seconds 1.0 --frames 10 --out-dir 結果
#
# 每張照片連續餵 --frames 次 (模擬即時串流對同一畫面持續看到同樣目標)，印出追蹤結果與是否觸發
# DwellEvent，並存一張疊好警戒區/框線的結果圖到 --out-dir (預設跟輸入照片同目錄，檔名加 _result)。

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

import cv2

from detector import BatchInferenceLoop
from zone_loader import ZoneLoader

CAM_ID = "eval-thermal-photo"

# 預設警戒區：整個畫面，但排除左邊緣 5% 寬度 (現場驗證過的已知限制：葉縫天空／樹冠在左邊緣
# 偶爾會被誤判成人形，見 MarkDown/熱影像攝影機人形偵測與警戒區入侵警報.md)
DEFAULT_ZONE = [(0.05, 0.0), (1.0, 0.0), (1.0, 1.0), (0.05, 1.0)]


def parse_zone(raw: list[str] | None) -> list[list[float]]:
    if not raw:
        return [list(p) for p in DEFAULT_ZONE]
    points = []
    for item in raw:
        x_str, y_str = item.split(",")
        points.append([float(x_str), float(y_str)])
    return points


def build_zone_file(path: Path, zone_points: list[list[float]], dwell_seconds: float) -> None:
    data = {
        CAM_ID: {
            "protocol": "rtsp",
            "points": zone_points,
            "line_color": [0, 255, 0],
            "line_width": 2,
            "dwell_seconds": dwell_seconds,
            "object_size": {"min_w": 5, "min_h": 10, "max_w": 2000, "max_h": 2000},
            "modbus_address": None,
            "camera_type": "thermal",
        }
    }
    path.write_text(json.dumps(data), encoding="utf-8")


def evaluate(
    image_path: Path,
    zone_points: list[list[float]],
    dwell_seconds: float,
    frames: int,
    out_dir: Path | None,
) -> None:
    print("=" * 70)
    print(f"照片: {image_path}")
    print("=" * 70)

    frame = cv2.imread(str(image_path))
    if frame is None:
        print("  讀取失敗 (路徑錯誤或非圖片檔)")
        return
    h, w = frame.shape[:2]
    print(f"  原生解析度: {w}x{h}")

    with tempfile.TemporaryDirectory() as tmp:
        dwell_json = Path(tmp) / "DWell.json"
        build_zone_file(dwell_json, zone_points, dwell_seconds)
        zone_loader = ZoneLoader(str(dwell_json))
        zone = zone_loader.get(CAM_ID)
        pipeline = BatchInferenceLoop(zone_loader, active_camera_ids=[CAM_ID], device="cpu")

        all_events = []
        for i in range(frames):
            all_events.extend(
                pipeline._process_one_thermal(CAM_ID, timestamp=float(i) * 0.2, frame=frame)
            )
        tracks = pipeline.get_latest_tracks(CAM_ID)

    print(f"  追蹤中的目標數: {len(tracks)}")
    for t in tracks:
        print(
            f"    track_id={t.track_id} bbox={tuple(round(v, 1) for v in t.bbox)} "
            f"inside={t.inside} alarmed={t.alarmed} dwell_time={t.dwell_time:.2f}s"
        )
    print(f"  觸發的 DwellEvent 數: {len(all_events)}")
    for e in all_events:
        print(f"    track_id={e.track_id} reason={e.reason}")

    out_dir = out_dir or image_path.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{image_path.stem}_result{image_path.suffix}"

    vis = frame.copy()
    poly = zone.polygon_px(w, h).astype(int).reshape(-1, 1, 2)
    cv2.polylines(vis, [poly], True, (0, 255, 0), 2)
    for t in tracks:
        x1, y1, x2, y2 = map(int, t.bbox)
        color = (0, 0, 255) if t.alarmed else (0, 165, 255) if t.inside else (255, 0, 0)
        cv2.rectangle(vis, (x1, y1), (x2, y2), color, 3)
        label = f"id={t.track_id} inside={t.inside} alarmed={t.alarmed}"
        cv2.putText(vis, label, (x1, max(0, y1 - 10)), cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
    cv2.imencode(image_path.suffix, vis)[1].tofile(str(out_path))
    print(f"  疊圖結果: {out_path}")
    print()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("images", nargs="+", help="要評估的熱影像照片路徑 (可多張)")
    parser.add_argument(
        "--zone", nargs="+", metavar="x,y",
        help="警戒多邊形正規化座標 (0~1)，依序列點，例如 0,0 1,0 1,1 0,1；"
        "不指定則用預設 (整個畫面排除左邊緣 5%%)",
    )
    parser.add_argument("--dwell-seconds", type=float, default=1.0, help="連續停留觸發門檻秒數")
    parser.add_argument("--frames", type=int, default=10, help="同一張照片要連續餵幾幀 (預設 10)")
    parser.add_argument("--out-dir", type=Path, default=None, help="疊圖結果輸出目錄 (預設同輸入照片目錄)")
    args = parser.parse_args()

    zone_points = parse_zone(args.zone)
    for image in args.images:
        evaluate(Path(image), zone_points, args.dwell_seconds, args.frames, args.out_dir)


if __name__ == "__main__":
    main()
