#!/usr/bin/env python3
# 打包「離線安裝版」可攜包 (Windows)
#
# 在有網路/有裝好環境的開發機上執行這支腳本，產出:
#
#   Offline_VAS_DWell/  <- 電子圍籬人形駐留偵測，不從隨身碟執行
#                          (需要 torch/ultralytics，要在目標機器先跑一次 0_安裝套件.bat)
#
# 版面:
#   根目錄 = 使用者會碰的東西 (啟動用 .bat、設定檔、輸出目錄)
#   app/   = 所有程式 (.py、內建可攜式 Python)，使用者不用進去
#
# 使用方式:
#   python Build_Offline.py                      # 打包
#   python Build_Offline.py --no-wheels          # 不複製 wheels/ (258MB，之後自己補)
#   python Build_Offline.py --overwrite-config   # 連根目錄的設定檔一起覆蓋 (預設保留目標既有設定)
#   python Build_Offline.py --out E:\VAS_DWell
#   python Build_Offline.py --dwell-plot "path\to\DWell_Plot.py"   # 覆蓋預設的 ../Luxriot/DWell_Plot.py
#
# 預設的素材來源 (都可用參數改，內容說明見 Offline_Src/README.txt):
#   內建 Python : Offline_Src/python     (python.org 的 embeddable package，只帶 pip/setuptools)
#   離線 wheels : Offline_Src/wheels     (pip download 下來的 .whl，給目標機器離線安裝)
#   tkinter     : 本機完整版 CPython 3.12 (--tk-from，embeddable package 不含 tkinter)
#   DWell_Plot.py : ../Luxriot/DWell_Plot.py (跨專案依賴，見 CLAUDE.md「跟 ..\Luxriot 專案的
#                   外部依賴關係」一節；找不到時印警告並略過，不中止打包)
#
# 重跑是安全的: app/ 會整個重建，但根目錄既有的設定檔與輸出資料夾 (SnapShot/、log/ 等) 不會被動到，
# 所以可以直接對著已經在用的目標機器重跑來更新程式。

import argparse
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# 要放進 app/ 的程式
# ---------------------------------------------------------------------------
APP_FILES = [
    ("VAS_DWell.py", "VAS_DWell.py"),
    ("Module/camera_reader.py", "Module/camera_reader.py"),
    ("Module/detector.py", "Module/detector.py"),
    ("Module/dwell.py", "Module/dwell.py"),
    ("Module/zone_loader.py", "Module/zone_loader.py"),
    ("Module/alarm.py", "Module/alarm.py"),
    ("Module/modbus_server.py", "Module/modbus_server.py"),
    ("Module/mosaic_server.py", "Module/mosaic_server.py"),
    ("Module/test_dwell.py", "Module/test_dwell.py"),
]

# 根目錄的設定檔/資料檔 (使用者要編輯的東西，預設不覆蓋目標既有的)
ROOT_FILES = ["DWell.json", "IP_RTSP2.txt", "yolov8n.pt"]

# 開發機上沒有這些檔案時，就在輸出目錄寫一份空白範本 (使用者照格式填)
ROOT_FILE_TEMPLATES = {
    "IP_RTSP2.txt": (
        "# 圍籬點位標註工具 (DWell_Plot.py) 的 RTSP 串流來源清單\n"
        "# 每行一個，# 開頭為註解。主程式 VAS_DWell.py 不讀這個檔，只讀 DWell.json\n"
        "# rtsp://admin:password@192.168.1.100:554/stream2\n"
    ),
    "DWell.json": "{}\n",
}

# 要補進 embeddable Python ._pth 的 import 路徑 (相對於 app/python/)
# ..     = app/        (VAS_DWell.py 所在)
# ..\Module = app/Module/ (被互相 import 的子模組所在)
EXTRA_SYS_PATHS = ["..", r"..\Module"]

# app/python/Lib/site-packages 只帶 pip/setuptools，其餘 (torch/ultralytics/opencv 等) 由目標機器
# 跑 0_安裝套件.bat 從 wheels/ 離線安裝
PACKAGES = ["pip", "setuptools", "_distutils_hack"]

# ---------------------------------------------------------------------------
# 啟動用 .bat
# ---------------------------------------------------------------------------
# app/_run.bat: 所有根目錄 .bat 共用的啟動器 (設定編碼、把工作目錄切到根目錄，再用內建 Python
# 執行 app/ 內的腳本)
RUN_BAT = r"""@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion

rem 共用啟動器 -- 由根目錄的各個 .bat 呼叫
rem   第一個參數 = 要執行的腳本，相對於 app\ 的路徑，例如 Module\camera_reader.py
rem   其餘參數   = 原封不動傳給該腳本

set "APP=%~dp0"
set "PY=%APP%python\python.exe"
set "SCRIPT=%APP%%~1"

if not exist "%PY%" (
    echo 錯誤: 找不到內建可攜式 Python ^(%PY%^)
    echo 這個資料夾可能複製不完整，請重新從開發機複製整個資料夾。
    pause
    exit /b 1
)
if not exist "%SCRIPT%" (
    echo 錯誤: 找不到程式 ^(%SCRIPT%^)
    pause
    exit /b 1
)

rem 把第一個參數之後的參數收集起來往下傳
shift
set "ARGS="
:collect
if "%~1"=="" goto ready
set "ARGS=!ARGS! "%~1""
shift
goto collect

:ready
rem 輸出一律走 UTF-8，中文不會變亂碼
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
rem 不要在目標機器寫 __pycache__
set "PYTHONDONTWRITEBYTECODE=1"
rem tkinter (圍籬標註工具的 GUI) 要找得到 Tcl/Tk 執行期資料，沒有帶 tcl 的包會自動略過
if exist "%APP%python\tcl\tcl8.6" set "TCL_LIBRARY=%APP%python\tcl\tcl8.6"
if exist "%APP%python\tcl\tk8.6" set "TK_LIBRARY=%APP%python\tcl\tk8.6"

rem 工作目錄固定在根目錄: 設定檔 (DWell.json 等) 與輸出目錄都在那裡
cd /d "%APP%.."

"%PY%" "%SCRIPT%"!ARGS!
set "exit_code=%errorlevel%"

echo.
pause
exit /b %exit_code%
"""


def root_bat(script_rel, extra_args=""):
    """產生一個根目錄 .bat，內容就是呼叫 app\\_run.bat 執行指定腳本。"""
    args = f" {extra_args}" if extra_args else ""
    return (
        "@echo off\r\n"
        f'call "%~dp0app\\_run.bat" "{script_rel}"{args} %*\r\n'
    )


BATS = {
    "1_VAS電子圍籬偵測.bat": "VAS_DWell.py",
    "2_圍籬點位標註工具.bat": "DWell_Plot.py",
    "9_自我檢查.bat": "_selftest.py",
}

# 第一次安裝用 .bat (在目標機器上把 wheels\ 內的套件裝進 app\python)
INSTALL_BAT = r"""@echo off
chcp 65001 >nul
setlocal

cd /d "%~dp0"

echo ============================================
echo  VAS_DWell 離線安裝 Python 套件
echo ============================================
echo.
echo 這支只在「目標機器第一次使用」或「wheels\ 更新後」需要執行一次，
echo 裝完之後直接雙擊 1_VAS電子圍籬偵測.bat / 2_圍籬點位標註工具.bat 即可。
echo.

set "PY=%~dp0app\python\python.exe"

if not exist "%PY%" (
    echo 錯誤: 找不到內建可攜式 Python ^(%PY%^)
    pause
    exit /b 1
)
if not exist "%~dp0wheels" (
    echo 錯誤: 找不到 wheels\ 目錄，無法離線安裝。
    echo 請從開發機把 wheels\ 整個複製進這個資料夾後再執行。
    pause
    exit /b 1
)

echo 從 wheels\ 離線安裝 (含 torch，檔案大、第一次可能要幾分鐘，請耐心等候)...
set "PYTHONUTF8=1"
"%PY%" -m pip install --no-index --find-links=wheels -r requirements.txt
if errorlevel 1 (
    echo.
    echo 安裝失敗，請檢查上面的錯誤訊息
    pause
    exit /b 1
)

echo.
echo ============================================
echo  安裝完成
echo ============================================
echo.
echo 注意: wheels\ 內的 torch 是 CPU 版 (任何機器都能跑)。若這台有 NVIDIA GPU 要用 GPU 加速，
echo 需另外連網安裝對應 CUDA 版 torch 到 app\python，詳見本專案 CLAUDE.md。
echo.
pause
"""

# app/_selftest.py: 在目標機器上檢查這包東西是不是完整可用 (離線現場最常用的除錯手段)
SELFTEST_PY = '''#!/usr/bin/env python3
# 自我檢查: 確認這個可攜包在這台機器上是完整可用的
# (由根目錄的「9_自我檢查.bat」呼叫，會經過 app/_run.bat 設定好的環境)

import os
import subprocess
import sys
from pathlib import Path

ok_count = 0
fail_count = 0


def check(name, ok, detail=""):
    global ok_count, fail_count
    mark = "OK  " if ok else "失敗"
    print(f"[{mark}] {name}" + (f"  -- {detail}" if detail else ""))
    if ok:
        ok_count += 1
    else:
        fail_count += 1


print("=" * 60)
print(" 可攜包自我檢查")
print("=" * 60)
print(f"工作目錄   : {os.getcwd()}")
print(f"直譯器     : {sys.executable}")
print()

check("內建 Python", sys.version_info[:2] == (3, 12), sys.version.split()[0])

app_dir = Path(__file__).resolve().parent
has_dwell_plot = (app_dir / "DWell_Plot.py").exists()
hint = " (請先執行 0_安裝套件)"
packages = ["cv2", "numpy", "torch", "ultralytics", "flask", "pymodbus", "psutil"]
if has_dwell_plot:
    packages += ["PIL"]

for mod in packages:
    try:
        m = __import__(mod)
        check(f"套件 {mod}", True, getattr(m, "__version__", "?"))
    except ImportError as e:
        check(f"套件 {mod}", False, f"{e}{hint}")

# Module/ 之間的 import (靠 ._pth 補的 sys.path)
if (app_dir / "Module" / "camera_reader.py").exists():
    try:
        import camera_reader  # noqa: F401
        check("Module/ 之間的 import", True, "camera_reader 可載入")
    except ImportError as e:
        check("Module/ 之間的 import", False, str(e))

if has_dwell_plot:
    try:
        import tkinter  # noqa: F401
        check("tkinter (標註工具 GUI)", True)
    except ImportError as e:
        check("tkinter (標註工具 GUI)", False, str(e))

for name in ("DWell.json", "IP_RTSP2.txt", "yolov8n.pt"):
    if Path(name).exists():
        check(f"設定檔/資料 {name}", True)

probe = Path("_write_test.tmp")
try:
    probe.write_text("test", encoding="utf-8")
    probe.unlink()
    check("目前目錄可寫入 (輸出檔才存得下來)", True)
except OSError as e:
    check("目前目錄可寫入 (輸出檔才存得下來)", False, f"{e} -- 可能是防寫或唯讀")

print()
print("=" * 60)
print(f" 通過 {ok_count} 項，失敗 {fail_count} 項")
print("=" * 60)
sys.exit(0 if fail_count == 0 else 1)
'''

README = """VAS_DWell -- 電子圍籬人形駐留偵測 (離線安裝版)
================================================

這套**不是**從隨身碟直接執行: 它要用 torch/ultralytics 做 AI 推論，必須先在目標機器安裝套件
(離線安裝，不用網路)。

安裝 (每台機器只要做一次)
-------------------------
1. 把整個資料夾複製到目標機器的硬碟 (不要留在隨身碟上跑，會很慢)
2. 雙擊 0_安裝套件(第一次執行).bat，等它跑完 (含 torch，可能要幾分鐘)

使用
----
  1_VAS電子圍籬偵測.bat        主程式: 讀 DWell.json，對各路攝影機做人形駐留偵測
  2_圍籬點位標註工具.bat        GUI: 在攝影機畫面上畫警戒多邊形，存進 DWell.json
  9_自我檢查.bat                檢查套件/模型/設定是否齊全 (裝完或出問題時先跑這支)

設定檔
------
  DWell.json      唯一設定檔，主程式讀這個 (串流來源 + 警戒區 + 停留秒數 + Modbus address)
                  用 2_圍籬點位標註工具.bat 編輯，不用手改
  IP_RTSP2.txt    只有標註工具用: 可選的 RTSP 來源清單，每行一個 rtsp://...
  yolov8n.pt      YOLOv8n 模型權重，已內含，不會連網下載

輸出
----
  log\\         警報記錄 Alarm_log_{日期}.log
  SnapShot\\    警報發生時的現場快照

資料夾結構
----------
  *.bat          啟動用，雙擊執行
  app\\           所有程式 (.py、內建可攜式 Python)
  wheels\\        離線安裝用的套件檔，裝完之後可以刪掉以節省空間
  requirements.txt

注意
----
* torch 是 CPU 版。要用 NVIDIA GPU 加速需另外連網安裝對應 CUDA 版 torch 到 app\\python，
  詳見開發機上的 CLAUDE.md / MarkDown/VAS_DWell.md。
* 監看牆網頁預設 http://localhost:5000 ，Modbus TCP Server 預設 502 埠。
* 2_圍籬點位標註工具.bat (DWell_Plot.py) 來自另一個獨立專案 (..\\Luxriot)，打包時從那邊複製過來；
  那個專案自己的隨身碟包裡也有一份同樣的標註工具，現場只是要畫點位的話可以直接用那份，
  畫完的 DWell.json 複製過來這裡即可，不用為了畫點位特地跑這裡的 0_安裝套件。
"""


# ---------------------------------------------------------------------------
# 工具函式
# ---------------------------------------------------------------------------
def say(msg):
    print(msg, flush=True)


def copy_file(src, dst, overwrite=True):
    src, dst = Path(src), Path(dst)
    if not src.exists():
        return False
    if dst.exists() and not overwrite:
        say(f"  保留既有: {dst.name} (沒有覆蓋)")
        return True
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return True


def write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # .bat 用 cp950 讀不到 UTF-8 BOM 會出問題，所以 .bat 寫 UTF-8 with BOM (chcp 65001 搭配)
    encoding = "utf-8-sig" if path.suffix.lower() == ".bat" else "utf-8"
    with open(path, "w", encoding=encoding, newline="\r\n") as f:
        f.write(text)


def dir_size_mb(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                pass
    return total / 1024 / 1024


def normalize_pkg(name):
    return name.lower().replace("-", "_").replace(".", "_")


def dist_base_name(entry_name):
    """site-packages 內的項目名 -> 套件名。
    'pip' -> 'pip'、'pip-24.0.dist-info' -> 'pip'
    """
    name = entry_name
    for suffix in (".dist-info", ".egg-info", ".data"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
            if "-" in name:
                name = name.rsplit("-", 1)[0]
            break
    return name


def copy_embedded_python(src_python, dst_python, packages):
    """複製內建可攜式 Python: 核心檔案全帶，site-packages 只帶指定的套件。"""
    src_python, dst_python = Path(src_python), Path(dst_python)
    if not (src_python / "python.exe").exists():
        raise FileNotFoundError(f"{src_python} 不是可攜式 Python 目錄 (找不到 python.exe)")

    if dst_python.exists():
        shutil.rmtree(dst_python)
    dst_python.mkdir(parents=True)

    for item in src_python.iterdir():
        if item.name in ("Lib", "Scripts", "share"):
            continue
        if item.is_dir():
            shutil.copytree(item, dst_python / item.name)
        else:
            shutil.copy2(item, dst_python / item.name)

    src_sp = src_python / "Lib" / "site-packages"
    dst_sp = dst_python / "Lib" / "site-packages"
    dst_sp.mkdir(parents=True)
    if not src_sp.exists():
        say(f"警告: {src_sp} 不存在，產出的 Python 沒有任何第三方套件")
        return []

    wanted = {normalize_pkg(p) for p in packages}
    copied = []
    for item in sorted(src_sp.iterdir()):
        if item.suffix.lower() == ".pth":
            if "setuptools" not in wanted:
                continue
        elif normalize_pkg(dist_base_name(item.name)) not in wanted:
            continue
        if item.is_dir():
            shutil.copytree(item, dst_sp / item.name)
        else:
            shutil.copy2(item, dst_sp / item.name)
        copied.append(item.name)
    return copied


def patch_pth(dst_python, extra_paths):
    """把額外的 import 路徑寫進 embeddable Python 的 ._pth (見 Build_Offline.py 檔頭說明)。"""
    dst_python = Path(dst_python)
    pth_files = list(dst_python.glob("python*._pth"))
    if not pth_files:
        say("  警告: 找不到 ._pth 檔，Module/ 之間的 import 可能會失敗")
        return False

    for pth in pth_files:
        lines = pth.read_text(encoding="utf-8").splitlines()
        body = [ln for ln in lines if ln.strip() != "import site"]
        for extra in extra_paths:
            if extra not in body:
                body.append(extra)
        body.append("import site")
        pth.write_text("\n".join(body) + "\n", encoding="utf-8")
    return True


def add_tkinter(src_full_python, dst_python):
    """把完整版 CPython 的 tkinter 支援 (DWell_Plot.py 的 GUI 需要) 搬進可攜式 Python。"""
    src = Path(src_full_python)
    dst = Path(dst_python)
    pyd = src / "DLLs" / "_tkinter.pyd"
    tk_lib = src / "Lib" / "tkinter"
    tcl_dir = src / "tcl"
    if not (pyd.exists() and tk_lib.is_dir() and tcl_dir.is_dir()):
        say(f"  警告: {src} 裡找不到完整的 tkinter 支援檔，略過 (DWell_Plot.py 的 GUI 會不能用)")
        return False

    if not (dst / "python312.dll").exists() or not (src / "python312.dll").exists():
        say("  警告: 可攜式 Python 與來源 Python 版本不一致 (非 3.12)，略過 tkinter")
        return False

    shutil.copy2(pyd, dst / pyd.name)
    for pattern in ("tcl*.dll", "tk*.dll", "zlib1.dll"):
        for dll in (src / "DLLs").glob(pattern):
            shutil.copy2(dll, dst / dll.name)
    shutil.copytree(tk_lib, dst / "Lib" / "site-packages" / "tkinter", dirs_exist_ok=True)
    shutil.copytree(tcl_dir, dst / "tcl", dirs_exist_ok=True)
    return True


# ---------------------------------------------------------------------------
# 打包
# ---------------------------------------------------------------------------
def build(args):
    out = Path(args.out).resolve()
    say(f"\n=== 打包 VAS_DWell (離線安裝版) -> {out} ===")
    app = out / "app"
    if app.exists():
        shutil.rmtree(app)
    app.mkdir(parents=True)

    say("複製程式到 app\\ ...")
    for src_rel, dst_rel in APP_FILES:
        if not copy_file(HERE / src_rel, app / dst_rel):
            say(f"  警告: 找不到 {src_rel}，略過")

    dwell_plot_src = Path(args.dwell_plot)
    if not copy_file(dwell_plot_src, app / "DWell_Plot.py"):
        say(f"  警告: 找不到 {dwell_plot_src} (跨專案依賴 ..\\Luxriot，見 CLAUDE.md)，"
            "略過圍籬點位標註工具")

    say("複製內建可攜式 Python 到 app\\python (只帶 pip，套件靠 install 從 wheels 裝) ...")
    copy_embedded_python(args.python_dir, app / "python", PACKAGES)
    patch_pth(app / "python", EXTRA_SYS_PATHS)

    say("加入 tkinter 支援 (圍籬點位標註工具 DWell_Plot.py 的 GUI 需要) ...")
    if add_tkinter(args.tk_from, app / "python"):
        say(f"  已從 {args.tk_from} 複製 tkinter + Tcl/Tk")

    say("產生啟動用 .bat ...")
    write_text(app / "_run.bat", RUN_BAT)
    write_text(app / "_selftest.py", SELFTEST_PY)
    for bat_name, script_rel in BATS.items():
        write_text(out / bat_name, root_bat(script_rel))
    write_text(out / "0_安裝套件(第一次執行).bat", INSTALL_BAT)

    req_src = Path(args.wheels_dir).parent / "requirements.txt"
    if not copy_file(req_src, out / "requirements.txt"):
        say(f"  警告: 找不到 {req_src}，請自己補一份 requirements.txt")

    if args.no_wheels:
        say("略過 wheels\\ 複製 (--no-wheels)")
        say(f"      離線安裝前請自己把 {args.wheels_dir} 複製成 {out / 'wheels'}")
    else:
        wheels_src = Path(args.wheels_dir)
        if wheels_src.is_dir():
            say(f"複製 wheels\\ ... ({dir_size_mb(wheels_src):.0f} MB，會花一點時間)")
            dst = out / "wheels"
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(wheels_src, dst)
        else:
            say(f"警告: 找不到 {wheels_src}，目標機器將無法離線安裝套件")

    say("複製設定檔/模型到根目錄 ...")
    for name in ROOT_FILES:
        src = HERE / name
        if name == "yolov8n.pt" and not src.exists():
            src = HERE / "Module" / "yolov8n.pt"
        if not copy_file(src, out / name, overwrite=args.overwrite_config):
            if (out / name).exists():
                say(f"  保留既有: {name} (開發機上沒有這個檔案)")
            elif name in ROOT_FILE_TEMPLATES:
                write_text(out / name, ROOT_FILE_TEMPLATES[name])
                say(f"  找不到 {name}，改寫入一份空白範本")
            else:
                say(f"  警告: 找不到 {name}，略過")

    write_text(out / "使用說明.txt", README)
    say(f"完成: {out}  ({dir_size_mb(out):.0f} MB)")
    return out


def main():
    parser = argparse.ArgumentParser(description="打包 VAS_DWell 的離線安裝版可攜包")
    parser.add_argument("--out", default="Offline_VAS_DWell", help="輸出目錄")
    parser.add_argument(
        "--python-dir", default="Offline_Src/python",
        help="可攜式 Python 來源目錄 (預設: Offline_Src/python)",
    )
    parser.add_argument(
        "--wheels-dir", default="Offline_Src/wheels",
        help="離線安裝用 wheels 來源目錄 (預設: Offline_Src/wheels)",
    )
    parser.add_argument(
        "--tk-from", default=sys.base_prefix,
        help="完整版 CPython 3.12 安裝目錄，用來補 embeddable package 缺少的 tkinter "
        "(預設: 目前這個直譯器的 base prefix)",
    )
    parser.add_argument(
        "--dwell-plot", default=str(HERE.parent / "Luxriot" / "DWell_Plot.py"),
        help="DWell_Plot.py 來源路徑 (預設: ../Luxriot/DWell_Plot.py，跨專案依賴)",
    )
    parser.add_argument(
        "--no-wheels", action="store_true", help="不複製 wheels/ (省 258MB 與複製時間)"
    )
    parser.add_argument(
        "--overwrite-config", action="store_true",
        help="連輸出目錄既有的設定檔 (DWell.json 等) 一起覆蓋",
    )
    args = parser.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

    try:
        out = build(args)
    except (OSError, FileNotFoundError) as e:
        print(f"\n錯誤: {e}", file=sys.stderr)
        sys.exit(1)

    say("\n===== 打包完成 =====")
    say(f"  {out}")
    say("Offline_VAS_DWell 請複製到目標機器硬碟，先執行 0_安裝套件(第一次執行).bat。")


if __name__ == "__main__":
    main()
