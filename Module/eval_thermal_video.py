#!/usr/bin/env python3
# 熱影像錄影檔驗證工具：把 AVI/MP4 錄影逐幀餵進專案「實際」的熱影像推論路徑
# (detector.BatchInferenceLoop._process_one_thermal + zone_loader.ZoneLoader + dwell.DwellTracker)，
# 依 camera_reader 的 8FPS 節流抽幀，輸出疊圖影片 + 警報 CSV + 警報快照。
#
# 用法 (在專案根目錄執行):
#   python Module/eval_thermal_video.py 熱像.avi
#   python Module/eval_thermal_video.py 熱像.avi --visible 可見光.avi --out-dir 結果
#   python Module/eval_thermal_video.py 熱像.avi --zone 0,0.4 1,0.4 1,1 0,1 --dwell-seconds 3
#   python Module/eval_thermal_video.py 熱像.avi --set hot_ratio=0.65 --set std_max=8
#
# --visible 指定同時段的可見光錄影時，輸出影片左右並排 (左熱像疊圖、右可見光)，方便人工比對有沒有
# 漏報/誤報；兩支檔案依幀數比例對齊。VMS 匯出的 AVI 常把 avg_frame_rate 寫錯 (例如 150)，
# 所以時間軸用 --source-fps (預設 30) 換算，不讀檔案 metadata。

from __future__ import annotations

import argparse
import csv
import json
import sys
import tempfile
import time
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from detector import BatchInferenceLoop  # noqa: E402
from zone_loader import ZoneLoader  # noqa: E402

CAM_ID = "eval-thermal-video"
TILE_W, TILE_H = 640, 480


def parse_zone(raw: list[str] | None) -> list[list[float]]:
    if not raw:
        return [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]
    return [[float(v) for v in item.split(",")] for item in raw]


def parse_overrides(raw: list[str] | None) -> dict:
    out = {}
    for item in raw or []:
        key, val = item.split("=", 1)
        out[key] = json.loads(val.lower()) if val.lower() in ("true", "false") else float(val)
    return out


def build_zone_file(path: Path, zone_points, dwell_seconds, cumulative, overrides) -> None:
    data = {
        CAM_ID: {
            "protocol": "rtsp",
            "points": zone_points,
            "line_color": [0, 255, 0],
            "line_width": 2,
            "dwell_seconds": dwell_seconds,
            "cumulative_seconds": cumulative,
            "object_size": {"min_w": 5, "min_h": 10, "max_w": 4000, "max_h": 4000},
            "modbus_address": None,
            "camera_type": "thermal",
            "thermal_detector": overrides,
        }
    }
    path.write_text(json.dumps(data), encoding="utf-8")


def fit(frame: np.ndarray) -> np.ndarray:
    h, w = frame.shape[:2]
    s = min(TILE_W / w, TILE_H / h)
    nw, nh = int(w * s), int(h * s)
    canvas = np.zeros((TILE_H, TILE_W, 3), np.uint8)
    x, y = (TILE_W - nw) // 2, (TILE_H - nh) // 2
    canvas[y:y + nh, x:x + nw] = cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_AREA)
    return canvas


def draw(frame, zone, tracks, ts_text, alarm_flash) -> np.ndarray:
    h, w = frame.shape[:2]
    sx, sy = TILE_W / w, TILE_H / h
    vis = cv2.resize(frame, (TILE_W, TILE_H), interpolation=cv2.INTER_AREA)
    poly = zone.polygon_px(TILE_W, TILE_H).astype(int).reshape(-1, 1, 2)
    cv2.polylines(vis, [poly], True, (0, 255, 0), 2)
    for t in tracks:
        x1, y1, x2, y2 = t.bbox
        x1, y1, x2, y2 = int(x1 * sx), int(y1 * sy), int(x2 * sx), int(y2 * sy)
        color = (0, 0, 255) if t.alarmed else (0, 165, 255) if t.inside else (255, 128, 0)
        cv2.rectangle(vis, (x1, y1), (x2, y2), color, 2)
        cv2.putText(vis, f"#{t.track_id} {t.dwell_time:.1f}s", (x1, max(12, y1 - 5)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2)
    cv2.rectangle(vis, (0, 0), (TILE_W, 22), (0, 0, 0), -1)
    cv2.putText(vis, ts_text, (5, 16), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1)
    if alarm_flash:
        cv2.rectangle(vis, (0, 0), (TILE_W - 1, TILE_H - 1), (0, 0, 255), 6)
        cv2.putText(vis, "ALARM", (TILE_W - 90, 16), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
    return vis


def write_person_snaps(person_best: dict[int, tuple], snap_dir: Path) -> None:
    snap_dir.mkdir(parents=True, exist_ok=True)
    thumbs = []
    for tid, (_, ts, fi, bbox, inside, frame, first_ts) in sorted(person_best.items(), key=lambda kv: kv[1][6]):
        h, w = frame.shape[:2]
        lw = max(2, w // 320)
        x1, y1, x2, y2 = map(int, bbox)
        vis = frame.copy()
        color = (0, 165, 255) if inside else (255, 128, 0)
        cv2.rectangle(vis, (x1, y1), (x2, y2), color, lw)
        mm, ss = divmod(ts, 60)
        label = f"#{tid}  {int(mm):02d}:{ss:05.2f}"
        cv2.putText(vis, label, (x1, max(20, y1 - 8)), cv2.FONT_HERSHEY_SIMPLEX, w / 1000, color, lw)
        name = f"person_{int(mm):02d}m{ss:05.2f}s_id{tid}.jpg"
        cv2.imencode(".jpg", vis)[1].tofile(str(snap_dir / name))

        pad_x, pad_y = (x2 - x1) // 2, (y2 - y1) // 4
        crop = vis[max(0, y1 - pad_y):min(h, y2 + pad_y), max(0, x1 - pad_x):min(w, x2 + pad_x)]
        tile = np.zeros((240, 320, 3), np.uint8)
        tile[:180, :240] = cv2.resize(vis, (240, 180), interpolation=cv2.INTER_AREA)
        ch, cw = crop.shape[:2]
        s = min(80 / max(cw, 1), 180 / max(ch, 1))
        cr = cv2.resize(crop, (max(1, int(cw * s)), max(1, int(ch * s))))
        tile[:cr.shape[0], 240:240 + cr.shape[1]] = cr
        cv2.putText(tile, label, (5, 215), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)
        thumbs.append(tile)
    if thumbs:
        cols = 4
        while len(thumbs) % cols:
            thumbs.append(np.zeros_like(thumbs[0]))
        sheet = np.vstack([np.hstack(thumbs[i:i + cols]) for i in range(0, len(thumbs), cols)])
        cv2.imencode(".jpg", sheet)[1].tofile(str(snap_dir / "_總覽.jpg"))
    print(f"人形擷圖: {len(person_best)} 張 -> {snap_dir}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("video", type=Path, help="熱影像錄影檔")
    p.add_argument("--visible", type=Path, help="同時段可見光錄影 (選填，並排輸出供人工比對)")
    p.add_argument("--zone", nargs="+", metavar="x,y", help="警戒多邊形正規化座標，不指定=整個畫面")
    p.add_argument("--dwell-seconds", type=float, default=3.0, help="連續停留觸發門檻秒數 (預設 3)")
    p.add_argument("--cumulative-seconds", type=float, default=None, help="累積停留門檻 (預設停用)")
    p.add_argument("--set", action="append", metavar="key=value",
                   help="覆寫 thermal_detector.DetectorConfig 參數，可重複，例如 --set hot_ratio=0.65")
    p.add_argument("--source-fps", type=float, default=30.0, help="錄影實際幀率 (預設 30)")
    p.add_argument("--target-fps", type=float, default=8.0, help="抽幀頻率，比照 camera_reader (預設 8)")
    p.add_argument("--speed", type=float, default=4.0, help="輸出影片播放倍速 (預設 4 倍)")
    p.add_argument("--start", type=float, default=0.0, help="從第幾秒開始")
    p.add_argument("--duration", type=float, default=None, help="只處理幾秒 (預設到結尾)")
    p.add_argument("--out-dir", type=Path, default=None, help="輸出目錄 (預設跟錄影檔同目錄)")
    p.add_argument("--person-snaps", action="store_true",
                   help="每個確認過的人形目標各存一張擷圖 (取框最大的那一幀，原始解析度) + 總覽拼圖")
    args = p.parse_args()

    out_dir = args.out_dir or args.video.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    snap_dir = out_dir / f"{args.video.stem}_alarms"
    snap_dir.mkdir(exist_ok=True)

    cap = cv2.VideoCapture(str(args.video))
    if not cap.isOpened():
        sys.exit(f"開不了錄影檔: {args.video}")
    n_total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    vcap = cv2.VideoCapture(str(args.visible)) if args.visible else None
    nv_total = int(vcap.get(cv2.CAP_PROP_FRAME_COUNT)) if vcap else 0

    step = max(1, round(args.source_fps / args.target_fps))
    first = int(args.start * args.source_fps)
    last = n_total if args.duration is None else min(n_total, first + int(args.duration * args.source_fps))

    with tempfile.TemporaryDirectory() as tmp:
        dwell_json = Path(tmp) / "DWell.json"
        build_zone_file(dwell_json, parse_zone(args.zone), args.dwell_seconds,
                        args.cumulative_seconds, parse_overrides(args.set))
        zone_loader = ZoneLoader(str(dwell_json))
        zone = zone_loader.get(CAM_ID)
        pipeline = BatchInferenceLoop(zone_loader, active_camera_ids=[CAM_ID], device="cpu")

    out_w = TILE_W * (2 if vcap else 1)
    out_video = out_dir / f"{args.video.stem}_result.mp4"
    writer = cv2.VideoWriter(str(out_video), cv2.VideoWriter_fourcc(*"mp4v"),
                             args.target_fps * args.speed, (out_w, TILE_H))
    csv_path = out_dir / f"{args.video.stem}_alarms.csv"
    csv_f = open(csv_path, "w", newline="", encoding="utf-8-sig")
    csv_w = csv.writer(csv_f)
    csv_w.writerow(["影片秒數", "幀號", "track_id", "觸發原因", "x1", "y1", "x2", "y2", "快照"])

    cap.set(cv2.CAP_PROP_POS_FRAMES, first)
    vpos = int(first * nv_total / n_total) if vcap else 0
    if vcap:
        vcap.set(cv2.CAP_PROP_POS_FRAMES, vpos)
    fi, n_events, n_det_frames, n_proc, flash_until = first, 0, 0, 0, -1.0
    person_best: dict[int, tuple] = {}
    t0 = time.time()
    while fi < last:
        ok, frame = cap.read()
        if not ok:
            break
        if (fi - first) % step:
            fi += 1
            continue
        ts = fi / args.source_fps
        events = pipeline._process_one_thermal(CAM_ID, timestamp=ts, frame=frame)
        tracks = pipeline.get_latest_tracks(CAM_ID)
        n_proc += 1
        n_det_frames += bool(tracks)
        if args.person_snaps:
            for t in tracks:
                x1, y1, x2, y2 = t.bbox
                area = (x2 - x1) * (y2 - y1)
                best = person_best.get(t.track_id)
                if best is None or area > best[0]:
                    person_best[t.track_id] = (area, ts, fi, t.bbox, t.inside, frame.copy(),
                                               best[6] if best else ts)
        if events:
            flash_until = ts + 2.0
        mm, ss = divmod(ts, 60)
        tile = draw(frame, zone, tracks, f"{int(mm):02d}:{ss:05.2f}  frame {fi}  tracks {len(tracks)}",
                    ts <= flash_until)
        for e in events:
            n_events += 1
            box = next((t.bbox for t in tracks if t.track_id == e.track_id), (0, 0, 0, 0))
            snap = snap_dir / f"alarm_{int(mm):02d}m{ss:05.2f}s_id{e.track_id}.jpg"
            cv2.imencode(".jpg", tile)[1].tofile(str(snap))
            csv_w.writerow([f"{ts:.2f}", fi, e.track_id, e.reason, *[int(v) for v in box], snap.name])
            print(f"  警報 {int(mm):02d}:{ss:05.2f} track_id={e.track_id} reason={e.reason}")
        if vcap:
            want = int(fi * nv_total / n_total)
            while vpos < want and vcap.grab():
                vpos += 1
            okv, vframe = vcap.read()
            vpos += 1
            tile = np.hstack([tile, fit(vframe) if okv else np.zeros_like(tile)])
        writer.write(tile)
        if n_proc % 400 == 0:
            print(f"  已處理到影片 {ts:.0f} 秒  (耗時 {time.time() - t0:.0f}s)")
        fi += 1

    writer.release()
    csv_f.close()
    if args.person_snaps:
        write_person_snaps(person_best, out_dir / f"{args.video.stem}_persons")
    print("=" * 60)
    print(f"處理幀數: {n_proc} (每 {step} 幀取 1，約 {args.target_fps} FPS)")
    print(f"有追蹤目標的幀數: {n_det_frames} ({100 * n_det_frames / max(1, n_proc):.1f}%)")
    print(f"觸發警報數: {n_events}")
    print(f"疊圖影片: {out_video}")
    print(f"警報 CSV: {csv_path}")
    print(f"警報快照: {snap_dir}")


if __name__ == "__main__":
    main()
