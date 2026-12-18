import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import ctypes
import math
import multiprocessing
from ctypes import wintypes
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk

from app_info import APP_VERSION
from app_settings import (load_settings, parse_joyrun_interval, save_settings,
                          validate_campus_settings)
from campus_runs import pace_to_speed, pick_route_for_distance, route_start, speed_to_pace
from session_control import STOP_FILE_ENV
from external_process import external_popen


BASE_DIR = Path(__file__).resolve().parent
APP_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else BASE_DIR
STOP_FLAG = Path(tempfile.gettempdir()) / "ios-realrun-stop.flag"
LOG_FILE = Path(tempfile.gettempdir()) / "ios-realrun-gui.log"
# 保持起点定位用的定位点文件（健悦校园流程：先选起点保持定位，再扫脸、点开始跑步）
HOLD_POINT_FILE = Path(tempfile.gettempdir()) / "kuaile-hold-point.json"
# 同进程保持 → 跑的开始信号文件（方案 B）：点“开始模拟”时主界面把本次
# 跑步参数（路线、配速、里程、时长、波动档位）写进这里，正在保持定位的
# worker 读到就直接转入路线播放——同一个进程、同一条定位连接，中间不
# 停止、不清除、不重连，定位全程不断。
START_SIGNAL_FILE = Path(tempfile.gettempdir()) / "kuaile-start-run.json"


def device_files(udid):
    """每台设备独立的定点/开始信号/停止标志文件（多设备版）。
    udid 为空时用旧版全局文件（没识别到设备时的兜底单机流程）。"""
    if not udid:
        return HOLD_POINT_FILE, START_SIGNAL_FILE, STOP_FLAG
    tag = hashlib.sha1(udid.encode()).hexdigest()[:10]
    base = Path(tempfile.gettempdir())
    return (base / f"kuaile-{tag}-hold.json",
            base / f"kuaile-{tag}-start.json",
            base / f"kuaile-{tag}-stop.flag")


def device_offset(index, udid):
    """第 index 台设备的自动错开参数：轨迹平移（米→度）、配速倍率、出发延迟。
    第 1 台不偏移；其余按黄金角散开 4~15 米，配速 ±1.6% 内抖动，延迟每台 +3 秒。"""
    if index <= 0:
        return 0.0, 0.0, 1.0, 0.0
    radius_m = min(15.0, 4.0 + 3.0 * index)
    angle = math.radians(index * 137.5)
    lat_off = radius_m * math.cos(angle) / 111320.0
    lng_off = radius_m * math.sin(angle) / 111320.0
    seed = int(hashlib.sha1((udid or str(index)).encode()).hexdigest()[:4], 16)
    speed_factor = 1.0 + ((seed % 5) - 2) * 0.008
    return lat_off, lng_off, speed_factor, float(index * 3)

WINDOW_TITLE = "快乐跑步"
SW_RESTORE = 9
ERROR_ALREADY_EXISTS = 183

VARIATION_PROFILES = {
    "匀速": "constant",
    "平稳": "steady",
    "业余跑者": "recreational",
    "波动较大": "variable",
}
# 快乐跑步只做 iPhone（健悦校园在 iPhone 上跑），不做 Android。
BACKENDS = {"iPhone / iPad（USB）": "ios"}

# 健悦校园操作顺序（开始跑步必须在定好起点之后点，否则轨迹会瞬移）
GUIDE_TEXT = (
    "健悦校园跑步顺序（请按顺序做）：\n"
    "1. 用数据线连 iPhone，解锁并点“信任此电脑”，再点“检查设备”。\n"
    "2. 点“选择起点”，在地图上选起点、画轨迹（也可以直接填公里数用校园路线）；每台设备行里也有“起点/轨迹”，可单独给那台选。\n"
    "3. 在地图里点“修改定位”，先把手机定位改到起点；去手机上打开高德地图或苹果地图，确认蓝点已经到了起点位置，再点“确定”。\n"
    "4. 打开微信 → 健悦校园小程序，点“开始跑步”，扫脸。\n"
    "5. 扫脸通过后，立刻回电脑点“开始模拟”，路线马上开始播放。\n"
    "6. 跑满后定位保持在终点：先在小程序里点“结束”并上传，再回电脑点“恢复”恢复真实定位（也可以先点“停止”停推送、再点“恢复”）。\n"
    "注意：一定先选好起点并保持定位，再点开始跑步，否则起点会瞬移，成绩可能无效。"
)


# 实时进度：worker 每推 10 个点（约 2 秒）打一行“进度：已推 X 米，用时 Y 秒”，
# 主界面解析这行更新进度显示。数据是 worker 真实推过的，不是猜的。
PROGRESS_RE = re.compile(r"进度：已推 ([\d.]+) 米，用时 ([\d.]+) 秒")


def parse_progress_line(text):
    """解析 worker 的进度日志行，返回 (已推米数, 已用秒数)，不是进度行返回 None。"""
    match = PROGRESS_RE.search(text)
    if not match:
        return None
    try:
        return (float(match.group(1)), float(match.group(2)))
    except (TypeError, ValueError):
        return None


def format_elapsed(seconds):
    """已用秒数 → MM:SS（超过 1 小时用 H:MM:SS）。"""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_pace(elapsed_s, pushed_m):
    """实时配速（分/公里）→ 4'31" 这种写法；还没推距离返回 --。"""
    if pushed_m <= 0 or elapsed_s < 0:
        return "--"
    per_km = elapsed_s / pushed_m * 1000.0
    return f"{int(per_km // 60)}'{int(per_km % 60):02d}\""


def format_progress(pushed_m, elapsed_s, target_m):
    """进度行文案：已推 X 公里 / 用时 MM:SS / 配速 M'SS" / 目标 Y 公里。"""
    target = f"{target_m / 1000:.2f} 公里" if target_m else "--"
    return (f"已推 {pushed_m / 1000:.2f} 公里 / 用时 {format_elapsed(elapsed_s)}"
            f" / 配速 {format_pace(elapsed_s, pushed_m)} / 目标 {target}")

ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
LOGGER_PREFIX = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}[^-]*-\s*)?"
    r"(?:BookOfSaturday\s+)?(?:[\w.]+\[\d+\]\s+)?"
    r"(?:INFO|WARNING|ERROR|DEBUG)\s*-\s*"
)

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.FindWindowW.restype = wintypes.HWND
    _user32.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
    _user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
    _user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateMutexW.restype = wintypes.HANDLE
    _kernel32.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL
else:
    _user32 = None
    _kernel32 = None

_gui_mutex = None


def _enable_dpi_awareness() -> None:
    """让 Windows 按每显示器 DPI 渲染，避免界面发虚。

    必须在创建 tk.Tk() 之前调用。失败就跳过，不影响启动。
    """
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


def acquire_gui_instance() -> bool:
    """Return False when another instance already owns the single-instance lock."""
    global _gui_mutex
    if _kernel32 is None:
        return True
    _gui_mutex = _kernel32.CreateMutexW(None, False, "Local\\KuailePaobuGui")
    if not _gui_mutex:
        return True
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        _kernel32.CloseHandle(_gui_mutex)
        _gui_mutex = None
        return False
    return True

def activate_existing_instance() -> bool:
    """Bring an existing 快乐跑步 window to the front.

    Returns True when a window already exists, in which case this process should exit.
    """
    if _user32 is None:
        return False
    hwnd = _user32.FindWindowW(None, WINDOW_TITLE)
    if not hwnd:
        return False
    _user32.ShowWindow(hwnd, SW_RESTORE)
    _user32.SetForegroundWindow(hwnd)
    return True


def request_stop() -> None:
    try:
        STOP_FLAG.write_text("stop", encoding="utf-8")
    except OSError:
        pass


def clear_stop_flag() -> None:
    try:
        STOP_FLAG.unlink(missing_ok=True)
    except OSError:
        pass


class RunnerApp:
    def __init__(self, root):
        self.root = root
        self.root.title(WINDOW_TITLE)
        self.root.geometry("1000x780")
        self.root.minsize(940, 680)
        self.root.configure(bg="#f2f4f7")
        self.output_queue = queue.Queue()
        self.process = None
        self.action_process = None
        self.settings = load_settings()
        self.task_name = ""
        self.stopping = False
        self.closing = False
        self.updating = False
        # 保持起点定位（hold）与开始模拟在同一个 worker 进程里（方案 B）：
        # 点“开始模拟”时主界面只写一个开始信号文件，worker 读到就直接在
        # 同一条定位连接里转入路线播放，中间不停止、不清除、不重连。
        self.hold_active = False
        # 同一个 worker 已从保持定位转入路线播放（收到开始信号之后）。
        self.run_active = False
        # 开始信号发出后等 worker 确认转入播放的截止时间（monotonic 秒数，
        # None 表示没在等）；超过 5 秒还没转入就明确警告，不静默卡住。
        self._start_watchdog_at = None
        # 定点文件的 revision：每写一次新起点就 +1，正在跑的保持定位 worker
        # 每 0.2 秒读一次文件，revision 变了就应用新起点——地图里点“修改定位”
        # 改起点时不用重启 worker，直接写新 revision 就行。
        self._hold_revision = 0
        # 保持定位的最新结果（地图里的“修改定位”轮询它）：
        # ("idle"|"pending"|"ok"|"failed", 附带信息)。
        self._hold_apply_state = ("idle", "")
        # 正在等“起点坐标已设置”的设备集合：全部回话才算 ok，
        # 一台成功不能替另一台报成功（2.4.4）。
        self._hold_pending = set()
        # 手画轨迹（None 表示没画，用校园路线）：{"file", "label", "distance_m"}。
        self.custom_route = None
        # 上次用过的起点（lat, lng），地图下次打开时居中到这里。
        self._last_start = self._settings_start()
        # 当前已固定住的起点（lat, lng），保持定位结束就清空；None 表示还没选。
        self._fixed_start = None
        # 已核对过的起点（lat, lng）：用户在手机地图上确认蓝点到了起点。
        self._verified_start = None
        # 核对时发现位置不对：停掉保持定位、等它退出后重新打开地图选起点。
        self._reselect_pending = False
        # 手机上可能正有模拟定位在生效（保持定位已启动、模拟中、跑满后终点
        # 保持、点了停止还没恢复）：这时“恢复真实定位”按钮要可点。只在
        # 一次成功的恢复（--clear-location 退出码 0）后清掉——跑满、点停止、
        # worker 正常退出时都不自动清除定位（2.2.3）。
        self._sim_active = False
        # 用户在有任务跑的时候点了“恢复”：先停掉 worker，等它退出后自动
        # 跑 --clear-location 清除定位（execute 拒绝在有任务时启动）。
        self._restore_pending = False
        self.controls = []
        # 多设备版：udid -> 设备状态 dict（进程、保持/播放、进度、偏移参数）。
        # 键 "" 表示还没识别到设备时的兜底单机流程。
        self.devices = {}
        self._device_order = []
        self._process_udid = {}
        self._polling_devices = False
        self.setup_style()
        self.build_ui()
        self.root.after(100, self.consume_output)
        self.root.after(500, self.poll_devices)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def setup_style(self):
        # 浅色主题：窗口底 #f2f4f7，白卡片面板，微软雅黑（Bahnschrift 没有中文字形，
        # 中文会回退渲染，是原来发虚的原因之一）。
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TFrame", background="#f2f4f7")
        style.configure("Panel.TFrame", background="#ffffff")
        style.configure("TLabel", background="#f2f4f7", foreground="#1a202c", font=("Microsoft YaHei", 10))
        style.configure("Panel.TLabel", background="#ffffff", foreground="#1a202c", font=("Microsoft YaHei", 10))
        style.configure("Title.TLabel", background="#f2f4f7", foreground="#1a202c", font=("Microsoft YaHei", 22, "bold"))
        style.configure("Muted.TLabel", background="#f2f4f7", foreground="#64748b", font=("Microsoft YaHei", 9))
        style.configure("Status.TLabel", background="#ffffff", foreground="#b45309", font=("Microsoft YaHei", 10, "bold"))
        # 普通按钮：白底、深灰字、浅灰边框，浅色主题下边框必须可见，否则会和白面板糊在一起。
        style.configure("TButton", background="#ffffff", foreground="#1a202c", borderwidth=1,
                        bordercolor="#cbd5e1", padding=(14, 8), font=("Microsoft YaHei", 10, "bold"))
        style.map("TButton", background=[("active", "#e2e8f0"), ("disabled", "#f1f5f9")],
                  foreground=[("disabled", "#94a3b8")],
                  bordercolor=[("active", "#94a3b8"), ("disabled", "#e2e8f0")])
        style.configure("Accent.TButton", background="#16a34a", foreground="#ffffff",
                        borderwidth=1, bordercolor="#15803d")
        style.map("Accent.TButton", background=[("active", "#15803d"), ("disabled", "#bbf7d0")],
                  foreground=[("disabled", "#ffffff")],
                  bordercolor=[("active", "#166534"), ("disabled", "#bbf7d0")])
        style.configure("Danger.TButton", background="#dc2626", foreground="#ffffff",
                        borderwidth=1, bordercolor="#b91c1c")
        style.map("Danger.TButton", background=[("active", "#b91c1c"), ("disabled", "#fecaca")],
                  foreground=[("disabled", "#ffffff")],
                  bordercolor=[("active", "#991b1b"), ("disabled", "#fecaca")])
        # “恢复真实定位”按钮：琥珀色，和红色的“停止”、绿色的“开始模拟”
        # 区分开——跑满/停止后要一眼找到它。
        style.configure("Warn.TButton", background="#d97706", foreground="#ffffff",
                        borderwidth=1, bordercolor="#b45309")
        style.map("Warn.TButton", background=[("active", "#b45309"), ("disabled", "#fde68a")],
                  foreground=[("disabled", "#ffffff")],
                  bordercolor=[("active", "#92400e"), ("disabled", "#fde68a")])
        # 实时进度行：白面板上大一号的粗体字，扫一眼能看清。
        style.configure("Progress.TLabel", background="#ffffff", foreground="#1a202c",
                        font=("Microsoft YaHei", 12, "bold"))
        style.configure("PanelMuted.TLabel", background="#ffffff", foreground="#64748b",
                        font=("Microsoft YaHei", 9))
        style.configure("TEntry", fieldbackground="#ffffff", foreground="#1a202c",
                        insertcolor="#16a34a", bordercolor="#cbd5e1")
        style.map("TEntry", fieldbackground=[("disabled", "#f1f5f9")],
                  foreground=[("disabled", "#94a3b8")])
        style.configure("TCombobox", fieldbackground="#ffffff", foreground="#1a202c", arrowsize=16)
        style.map("TCombobox", fieldbackground=[("readonly", "#ffffff"), ("disabled", "#f1f5f9")],
                  foreground=[("disabled", "#94a3b8")])

    def build_ui(self):
        header = ttk.Frame(self.root)
        header.pack(fill="x", padx=28, pady=(24, 12))
        ttk.Label(header, text="快乐跑步", style="Title.TLabel").pack(side="left")
        subtitle = ttk.Frame(header)
        subtitle.pack(side="left", padx=12)
        ttk.Label(subtitle, text="个人开发的跑步测试软件 · 禁止商用",
                  style="Muted.TLabel").pack(anchor="w")
        ttk.Label(subtitle, text="作者：息鹭", style="Muted.TLabel").pack(anchor="w")
        self.update_button = ttk.Button(header, text="检查更新", command=self.check_update)
        self.update_button.pack(side="right")
        ttk.Label(header, text=f"v{APP_VERSION}", style="Muted.TLabel").pack(side="right", padx=12)
        try:
            import activation as _activation
            _ok, _info = _activation.activation_status()
            _act_text = _activation.status_text(_info if _ok else None)
        except Exception:  # noqa: BLE001 - 状态显示失败不挡主界面
            _act_text = ""
        if _act_text:
            ttk.Label(header, text=_act_text, style="Muted.TLabel").pack(side="right", padx=4)

        backend_row = ttk.Frame(self.root)
        backend_row.pack(fill="x", padx=28)
        ttk.Label(backend_row, text="iPhone / iPad（USB）", style="Muted.TLabel").pack(side="left")
        self.backend_hint = ttk.Label(backend_row, text="连接已解锁并信任电脑的 iOS 设备（可多台，拓展坞也行）", style="Muted.TLabel")
        self.backend_hint.pack(side="left", padx=12)

        # 设备列表（多设备版）：自动识别插上的 iPhone，每台一行，
        # 单独开始/停止/恢复；拔掉自动消失。
        device_panel = ttk.Frame(self.root, style="Panel.TFrame", padding=(16, 8))
        device_panel.pack(fill="x", padx=28, pady=(8, 0))
        dev_head = ttk.Frame(device_panel, style="Panel.TFrame")
        dev_head.pack(fill="x")
        ttk.Label(dev_head, text="设备（自动识别）", style="Panel.TLabel").pack(side="left")
        self.device_summary = tk.StringVar(value="正在识别设备…")
        ttk.Label(dev_head, textvariable=self.device_summary, style="PanelMuted.TLabel").pack(side="left", padx=12)
        self.device_rows = ttk.Frame(device_panel, style="Panel.TFrame")
        self.device_rows.pack(fill="x", pady=(4, 0))
        self._row_widgets = {}

        panel = ttk.Frame(self.root, style="Panel.TFrame", padding=16)
        panel.pack(fill="x", padx=28, pady=8)
        panel.columnconfigure(1, weight=1)
        ttk.Label(panel, text="目标里程 (公里）", style="Panel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 16), pady=7)
        initial_distance = str(self.settings.get("distance_km", "5"))
        self.distance = tk.StringVar(value=initial_distance)
        distance_entry = ttk.Entry(panel, textvariable=self.distance)
        distance_entry.grid(row=0, column=1, sticky="ew", pady=7)
        self.controls.append((distance_entry, "normal"))
        distance_entry.bind("<FocusOut>", lambda _e: self.on_distance_changed())
        distance_entry.bind("<Return>", lambda _e: self.on_distance_changed())
        ttk.Label(panel, text="填 1~5 公里，支持小数，跑满后定位保持在终点", style="Panel.TLabel").grid(row=0, column=2, sticky="w", padx=(12, 0), pady=7)
        ttk.Label(panel, text="配速 (分/公里)", style="Panel.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 16), pady=7)
        initial_pace = f"{speed_to_pace(float(self.settings['speed'])):.2f}"
        self.pace = tk.StringVar(value=initial_pace)
        pace_entry = ttk.Entry(panel, textvariable=self.pace)
        pace_entry.grid(row=1, column=1, sticky="ew", pady=7)
        self.controls.append((pace_entry, "normal"))
        pace_entry.bind("<FocusOut>", lambda _e: self.refresh_run_info())
        ttk.Label(panel, text="健悦校园要求 4~15 分/公里", style="Panel.TLabel").grid(row=1, column=2, sticky="w", padx=(12, 0), pady=7)
        ttk.Label(panel, text="运行时长", style="Panel.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 16), pady=7)
        self.duration = tk.StringVar(value=self.settings["minutes"])
        duration_box = ttk.Combobox(panel, textvariable=self.duration, values=("10", "20", "30", "45", "60", "0"))
        duration_box.grid(row=2, column=1, sticky="ew", pady=7)
        self.controls.append((duration_box, "normal"))
        ttk.Label(panel, text="分钟，0 表示跑满目标里程就停", style="Panel.TLabel").grid(row=2, column=2, sticky="w", padx=(12, 0), pady=7)
        ttk.Label(panel, text="配速波动", style="Panel.TLabel").grid(row=3, column=0, sticky="w", padx=(0, 16), pady=7)
        self.profile = tk.StringVar(value=next(label for label, value in VARIATION_PROFILES.items() if value == self.settings["profile"]))
        profile_box = ttk.Combobox(panel, textvariable=self.profile, values=tuple(VARIATION_PROFILES), state="readonly")
        profile_box.grid(row=3, column=1, sticky="ew", pady=7)
        self.controls.append((profile_box, "readonly"))
        ttk.Label(panel, text="模拟真人速度起伏", style="Panel.TLabel").grid(row=3, column=2, sticky="w", padx=(12, 0), pady=7)
        ttk.Label(panel, text="悦跑圈模式", style="Panel.TLabel").grid(row=4, column=0, sticky="w", padx=(0, 16), pady=7)
        self.joyrun_mode = tk.BooleanVar(value=self.settings.get("joyrun_mode") == "1")
        joyrun_row = ttk.Frame(panel, style="Panel.TFrame")
        joyrun_row.grid(row=4, column=1, sticky="w", pady=7)
        joyrun_box = ttk.Checkbutton(joyrun_row, text="开启（测试）", variable=self.joyrun_mode,
                                     command=self.save_preferences)
        joyrun_box.pack(side="left")
        self.controls.append((joyrun_box, "normal"))
        ttk.Label(joyrun_row, text="间隔", style="Panel.TLabel").pack(side="left", padx=(12, 4))
        self.joyrun_interval = tk.StringVar(
            value=self.settings.get("joyrun_interval", "0.1"))
        joyrun_interval_entry = ttk.Entry(
            joyrun_row, textvariable=self.joyrun_interval, width=7)
        joyrun_interval_entry.pack(side="left")
        self.controls.append((joyrun_interval_entry, "normal"))
        joyrun_interval_entry.bind("<FocusOut>", self._joyrun_interval_focus_out)
        joyrun_interval_entry.bind("<Return>", self._joyrun_interval_focus_out)
        ttk.Label(joyrun_row, text="秒", style="Panel.TLabel").pack(side="left", padx=(4, 0))
        ttk.Label(panel, text="关=健悦校园模式；开=按右侧间隔推点，测悦跑圈采点", style="Panel.TLabel").grid(row=4, column=2, sticky="w", padx=(12, 0), pady=7)
        self.run_info = tk.StringVar(value="")
        ttk.Label(panel, textvariable=self.run_info, style="Panel.TLabel").grid(row=5, column=0, columnspan=3, sticky="w", pady=(8, 0))
        ttk.Label(panel, text="已固定起点", style="Panel.TLabel").grid(row=6, column=0, sticky="w", padx=(0, 16), pady=7)
        self.fixed_start = tk.StringVar(value="还没选起点")
        ttk.Label(panel, textvariable=self.fixed_start, style="Panel.TLabel").grid(row=6, column=1, columnspan=2, sticky="w", pady=7)

        actions = ttk.Frame(self.root)
        actions.pack(fill="x", padx=28, pady=(8, 4))
        self.check_button = ttk.Button(actions, text="检查设备", command=self.check_device)
        self.check_button.pack(side="left", padx=(0, 8))
        self.mount_button = ttk.Button(actions, text="挂载开发者镜像", command=self.mount_image)
        self.mount_button.pack(side="left", padx=8)
        self.hold_button = ttk.Button(actions, text="选择起点", command=self.choose_start)
        self.hold_button.pack(side="left", padx=8)
        self.verify_button = ttk.Button(actions, text="核对定位", command=self.verify_location, state="disabled")
        self.verify_button.pack(side="left", padx=8)
        self.start_button = ttk.Button(actions, text="全部开始", style="Accent.TButton", command=self.start_run)
        self.start_button.pack(side="right", padx=(8, 0))
        self.stop_button = ttk.Button(actions, text="全部停止", style="Danger.TButton", command=self.stop_run, state="disabled")
        self.stop_button.pack(side="right")
        # “恢复真实定位”放在“停止”旁边（以前藏在日志栏角落，很小还容易
        # 被忽略）：跑满/停止后要一眼找到它。琥珀色，和红“停止”、绿“开始模拟”区分开。
        self.restore_button = ttk.Button(actions, text="恢复真实定位", style="Warn.TButton", command=self.restore_location)
        self.restore_button.pack(side="right", padx=(8, 0))

        guide_frame = ttk.Frame(self.root, style="Panel.TFrame", padding=(16, 8))
        guide_frame.pack(fill="x", padx=28, pady=(8, 4))
        guide_label = tk.Label(guide_frame, text=GUIDE_TEXT, bg="#ffffff", fg="#1a202c",
                               font=("Microsoft YaHei", 10), justify="left", anchor="w")
        guide_label.pack(fill="x")

        # 实时进度（状态栏上方单独一行，字够大、扫一眼能看清）：显示的是
        # 电脑已推送的数据，不是手机收到的数据——旁边小字说明了对照方法。
        progress_panel = ttk.Frame(self.root, style="Panel.TFrame", padding=(16, 8))
        progress_panel.pack(fill="x", padx=28, pady=(8, 4))
        # 下面总进度按设备分行：有几台显示几条，每台自己的已推/用时/配速
        # + 进度条，不再共用一条互相覆盖（2.4.0，用户 2026-12-16 提出）。
        self.progress_rows = ttk.Frame(progress_panel, style="Panel.TFrame")
        self.progress_rows.pack(fill="x")
        self._progress_widgets = {}
        self._rebuild_progress_rows()
        ttk.Label(progress_panel,
                  text="电脑已推送，仅供对照手机数据；如果手机上的公里数比这里小很多，说明手机那边可能暂停了。",
                  style="PanelMuted.TLabel", wraplength=740).pack(fill="x")

        status_panel = ttk.Frame(self.root, style="Panel.TFrame", padding=(16, 10))
        status_panel.pack(fill="x", padx=28, pady=(8, 4))
        ttk.Label(status_panel, text="状态", style="Panel.TLabel").pack(side="left")
        self.status = tk.StringVar(value="等待设备")
        ttk.Label(status_panel, textvariable=self.status, style="Status.TLabel").pack(side="right")

        log_frame = ttk.Frame(self.root)
        log_frame.pack(fill="both", expand=True, padx=28, pady=(8, 24))
        log_header = ttk.Frame(log_frame)
        log_header.pack(fill="x", pady=(0, 6))
        ttk.Label(log_header, text="运行日志", style="Muted.TLabel").pack(side="left")
        ttk.Button(log_header, text="清空", command=self.clear_log).pack(side="right")
        self.log = scrolledtext.ScrolledText(log_frame, height=12, bg="#f8fafc", fg="#334155", insertbackground="#16a34a", relief="solid", borderwidth=1, font=("Microsoft YaHei", 10), padx=12, pady=10)
        self.log.pack(fill="both", expand=True)
        self.refresh_run_info()
        self.write_log("控制台已就绪。先连 iPhone 点“检查设备”，再填跑多少公里。")

    def parse_distance_km(self):
        """读目标里程输入框，返回公里数（float），无效返回 None。"""
        try:
            value = float(str(self.distance.get()).strip())
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value):
            return None
        return value

    def target_distance_m(self):
        """目标里程换算成米，无效返回 None。"""
        km = self.parse_distance_km()
        return None if km is None else km * 1000.0

    def selected_run(self):
        """当前用的路线：画了轨迹就用手画轨迹，否则按目标里程自动挑校园路线。
        优先挑刚好够长的那条，不够长就挑最长的；输入无效时返回 None。"""
        if self.custom_route is not None:
            return self.custom_route
        target_m = self.target_distance_m()
        if target_m is None:
            return None
        return pick_route_for_distance(target_m)

    def on_distance_changed(self, _event=None):
        self.refresh_run_info()
        self.save_preferences()

    def refresh_run_info(self):
        target_m = self.target_distance_m()
        if target_m is None:
            self.run_info.set("目标里程请填数字（公里），比如 3、4.5、5。")
            return
        try:
            pace = float(self.pace.get())
        except (TypeError, ValueError):
            self.run_info.set("配速请填数字（分/公里）。")
            return
        run = self.selected_run()
        if run is None:
            self.run_info.set("目标里程请填数字（公里），比如 3、4.5、5。")
            return
        try:
            ok, message = validate_campus_settings(run["file"], pace_to_speed(pace),
                                                   self.duration.get(), distance_m=target_m)
        except ValueError as error:
            # 配速 0 之类的输入以前会在这里抛错、从 FocusOut 回调里静默消失，
            # 现在直接把原因显示在信息行里。
            self.run_info.set(f"配置错误：{error}")
            return
        if self.custom_route is not None:
            where = f"目标 {target_m / 1000:.2f} 公里（手画轨迹）。"
        else:
            where = f"目标 {target_m / 1000:.2f} 公里（走 {run['label']} 路线）。"
        self.run_info.set(where + (message if ok else '⚠ ' + message))

    def _joyrun_interval_value(self):
        """当前间隔框的合法值；非法时回上次保存的合法值（开始前已拦截提示）。"""
        try:
            return parse_joyrun_interval(self.joyrun_interval.get())
        except ValueError:
            try:
                return parse_joyrun_interval(self.settings.get("joyrun_interval", "0.1"))
            except ValueError:
                return 0.1

    def _joyrun_interval_for_save(self):
        # 合法才存新值并记为上次合法值；非法保留旧值，坏值不落盘。
        try:
            value = parse_joyrun_interval(self.joyrun_interval.get())
        except ValueError:
            return self.settings.get("joyrun_interval", "0.1")
        self.settings["joyrun_interval"] = str(value)
        return str(value)

    def _joyrun_interval_focus_out(self, _event=None):
        try:
            value = parse_joyrun_interval(self.joyrun_interval.get())
        except ValueError as error:
            messagebox.showerror("配置错误", str(error))
            self.joyrun_interval.set(self.settings.get("joyrun_interval", "0.1"))
            return
        self.joyrun_interval.set(str(value))
        self.save_preferences()

    def save_preferences(self):
        try:
            # 存盘只存内置校园路线：手画轨迹只在本次运行有效，下次打开按里程重挑。
            target_m = self.target_distance_m()
            auto = pick_route_for_distance(target_m) if target_m is not None else None
            route_file = auto["file"] if auto else self.settings.get("route", "campus-1211.geojson")
            km = self.parse_distance_km()
            distance_value = str(km) if km is not None else self.settings.get("distance_km", "5")
            last_lat, last_lng = self._last_start or ("", "")
            save_settings({"backend": "ios", "route": route_file,
                           "distance_km": distance_value,
                           "speed": str(pace_to_speed(float(self.pace.get()))),
                           "minutes": self.duration.get(),
                           "profile": VARIATION_PROFILES[self.profile.get()],
                           "joyrun_mode": "1" if self.joyrun_mode.get() else "0",
                           "joyrun_interval": self._joyrun_interval_for_save(),
                           "sdk": "", "serial": "", "avd": "",
                           "last_lat": str(last_lat), "last_lng": str(last_lng)})
        except (OSError, ValueError, OverflowError):
            pass

    def worker_command(self, *args):
        if getattr(sys, "frozen", False):
            worker = APP_DIR / "快乐跑步-worker.exe"
            if worker.exists():
                return [str(worker), *args]
            raise RuntimeError("缺少 快乐跑步-worker.exe，请重新安装完整安装包。")
        return [sys.executable, str(BASE_DIR / "worker.py"), *args]

    @staticmethod
    def format_log_line(text):
        line = ANSI_ESCAPE.sub("", text).strip()
        if not line:
            return ""
        line = LOGGER_PREFIX.sub("", line)
        if "tunnel worker starting" in line:
            return "正在启动设备隧道..."
        if "tunnel command:" in line:
            return "隧道组件已启动"
        if "Tunnel started" in line:
            return "隧道进程已启动"
        if "tunnel created" in line:
            return "设备隧道已建立"
        if "RSD Address:" in line:
            return "隧道地址：" + line.split("RSD Address:", 1)[1].strip()
        if re.match(r"^[0-9a-f:]+\s+\d+$", line):
            address, port = line.rsplit(maxsplit=1)
            return f"隧道地址：{address}，端口：{port}"
        if "init done" in line:
            return "设备初始化完成"
        if "trying to start tunnel" in line:
            return "正在建立设备隧道..."
        if "got route from" in line:
            return "路线已加载：" + line.split("got route from", 1)[1].strip()
        if "Your system version is" in line:
            return "设备系统版本：" + line.split("Your system version is", 1)[1].strip()
        if "DTX reader exiting" in line:
            return "设备连接中断：" + line.split("DTX reader exiting", 1)[1].strip()
        if "Channel is closed" in line or "connection is closed" in line:
            return "设备连接已关闭，无法继续发送定位"
        if line.startswith("[进程结束，退出码 "):
            return line.replace("[进程结束，退出码 ", "任务结束，退出码 ").rstrip("]")
        return line

    def write_log(self, text):
        display_text = self.format_log_line(text)
        if not display_text:
            return
        self.log.insert("end", display_text + "\n")
        if int(self.log.index("end-1c").split(".")[0]) > 2000:
            self.log.delete("1.0", "101.0")
        self.log.see("end")
        try:
            if LOG_FILE.exists() and LOG_FILE.stat().st_size > 2 * 1024 * 1024:
                LOG_FILE.replace(LOG_FILE.with_suffix(".previous.log"))
            with LOG_FILE.open("a", encoding="utf-8") as handle:
                handle.write(f"[{time.strftime('%H:%M:%S')}] {display_text}\n")
        except OSError:
            pass

    def clear_log(self):
        self.log.delete("1.0", "end")
        self.write_log("日志已清空。")


    def active_process(self):
        for dev in self.devices.values():
            if dev.get("process") is not None:
                return dev["process"]
        return self.process or self.action_process

    def _any_hold_active(self):
        return any(d.get("hold_active") for d in self.devices.values()) or self.hold_active

    def _any_run_active(self):
        return any(d.get("run_active") for d in self.devices.values()) or self.run_active

    def _device(self, udid):
        dev = self.devices.get(udid)
        if dev is None:
            dev = {"udid": udid, "name": "", "version": "", "process": None,
                   "task": "", "hold_active": False, "run_active": False,
                   "stopping": False, "sim_active": False,
                   "restore_pending": False, "progress": "", "progress_m": 0.0,
                   "progress_s": 0.0, "progress_target_m": 0.0,
                   "route": None, "start": None, "finished": False, "pending_hold": None,
                   "hold_revision": 0, "index": len(self._device_order)}
            self.devices[udid] = dev
            if udid not in self._device_order:
                self._device_order.append(udid)
        return dev

    def _known_udids(self):
        return [u for u in self._device_order if u]

    def poll_devices(self):
        """定时枚举 USB 设备（worker --list-devices），插拔自动更新列表。"""
        if self.closing:
            return
        if not self._polling_devices:
            self._polling_devices = True
            threading.Thread(target=self._poll_devices_worker, daemon=True).start()
        self.root.after(4000, self.poll_devices)

    def _poll_devices_worker(self):
        found = []
        try:
            proc = subprocess.run(self.worker_command("--list-devices"),
                                  cwd=APP_DIR, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=25,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for line in (proc.stdout or "").splitlines():
                if line.startswith("DEVICE "):
                    try:
                        found.append(json.loads(line[7:]))
                    except ValueError:
                        pass
        except Exception:
            found = None
        self._polling_devices = False
        if found is not None:
            self.output_queue.put(("devices", None, found))

    def _on_devices_found(self, found):
        found_udids = []
        for info in found:
            udid = info.get("udid") or ""
            if not udid:
                continue
            found_udids.append(udid)
            dev = self._device(udid)
            dev["name"] = info.get("name") or dev["name"]
            dev["version"] = info.get("version") or dev["version"]
        # 拔掉的设备：没进程在跑就从列表移除；有进程的保留行显示已断开。
        for udid in list(self._device_order):
            if udid and udid not in found_udids:
                dev = self.devices.get(udid, {})
                if dev.get("process") is None:
                    self._device_order.remove(udid)
                    self.devices.pop(udid, None)
                else:
                    if "（已断开）" not in (dev.get("name") or ""):
                        dev["name"] = (dev.get("name") or "iPhone") + "（已断开）"
        for i, udid in enumerate(self._known_udids()):
            self.devices[udid]["index"] = i
        n = len(self._known_udids())
        self.device_summary.set(f"已识别 {n} 台" if n else "未识别到设备，插上 iPhone 后自动出现")
        # 设备没变化就不要重建行：以前每 4 秒轮询都销毁重建设备行和
        # 进度行，界面一直一闪一闪（2.4.2 用户反馈，2.4.3 修）。
        signature = tuple(
            (u, self.devices[u].get("name", ""), self.devices[u].get("version", ""))
            for u in self._known_udids())
        if signature != getattr(self, "_rows_signature", None):
            self._rows_signature = signature
            self._rebuild_device_rows()
            self._rebuild_progress_rows()
        self.refresh_buttons()

    def _rebuild_device_rows(self):
        for child in self.device_rows.winfo_children():
            child.destroy()
        self._row_widgets = {}
        udids = self._known_udids()
        if not udids:
            ttk.Label(self.device_rows, text="暂无设备：用数据线连接 iPhone，解锁并点“信任此电脑”。",
                      style="PanelMuted.TLabel").pack(anchor="w", pady=4)
            return
        for udid in udids:
            dev = self.devices[udid]
            row = ttk.Frame(self.device_rows, style="Panel.TFrame")
            row.pack(fill="x", pady=3)
            label = dev["name"] or "iPhone"
            if dev.get("version"):
                label += f" · iOS {dev['version']}"
            ttk.Label(row, text=label, style="Panel.TLabel", width=30).pack(side="left")
            status_var = tk.StringVar(value=self._device_status_text(dev))
            ttk.Label(row, textvariable=status_var, style="PanelMuted.TLabel", width=34).pack(side="left", padx=8)
            start_btn = ttk.Button(row, text="开始", style="Accent.TButton",
                                   command=lambda u=udid: self.start_device(u))
            start_btn.pack(side="right", padx=(8, 0))
            stop_btn = ttk.Button(row, text="停止", style="Danger.TButton",
                                  command=lambda u=udid: self.stop_device(u))
            stop_btn.pack(side="right")
            restore_btn = ttk.Button(row, text="恢复", style="Warn.TButton",
                                     command=lambda u=udid: self.restore_device(u))
            restore_btn.pack(side="right", padx=(8, 0))
            route_btn = ttk.Button(row, text="起点/轨迹",
                                   command=lambda u=udid: self.choose_start_device(u))
            route_btn.pack(side="right", padx=(8, 0))
            self._row_widgets[udid] = (status_var, start_btn, stop_btn, restore_btn, route_btn)
        self._refresh_device_rows()

    def _device_status_text(self, dev):
        if dev.get("finished"):
            return "已跑满，定位保持在终点，可重新选起点"
        if dev.get("run_active"):
            return dev.get("progress") or "模拟中"
        if dev.get("hold_active"):
            return "定位已固定在起点，待开始"
        if dev.get("process") is not None:
            return (dev.get("task") or "任务") + "中"
        if dev.get("sim_active"):
            return "已停止推送，定位未恢复"
        if dev.get("route"):
            return f"已连接 · {dev['route']['label']}"
        return "已连接"

    def _refresh_device_rows(self):
        for udid, widgets in self._row_widgets.items():
            status_var, start_btn, stop_btn, restore_btn = widgets[:4]
            route_btn = widgets[4] if len(widgets) > 4 else None
            dev = self.devices.get(udid)
            if dev is None:
                continue
            text = self._device_status_text(dev)
            if status_var.get() != text:
                status_var.set(text)
            busy = dev.get("process") is not None
            start_btn.configure(state="disabled" if (dev.get("run_active") or dev.get("stopping")
                                or (busy and not dev.get("hold_active"))
                                or self.updating or self.closing) else "normal")
            if route_btn is not None:
                route_btn.configure(state="disabled" if (dev.get("run_active")
                                    or self.updating or self.closing) else "normal")
            stop_btn.configure(state="normal" if (busy and not dev.get("stopping")) else "disabled")
            restore_btn.configure(state="disabled" if (self.updating or self.closing) else "normal")

    def execute_device(self, udid, args, name="模拟"):
        """给指定设备启动一个 worker 进程（每台独立停止标志文件）。"""
        dev = self._device(udid)
        if dev["process"] is not None or self.updating or self.closing:
            return False
        _hold, _signal, stop_file = device_files(udid)
        try:
            stop_file.unlink(missing_ok=True)
        except OSError:
            pass
        environment = os.environ.copy()
        environment["PYTHONIOENCODING"] = "utf-8"
        environment[STOP_FILE_ENV] = str(stop_file)
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        full_args = list(args)
        if udid:
            full_args += ["--udid", udid]
        try:
            process = subprocess.Popen(self.worker_command(*full_args), cwd=APP_DIR,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True,
                                       encoding="utf-8", errors="replace",
                                       env=environment, creationflags=flags)
        except (OSError, RuntimeError) as error:
            self.write_log(f"[{dev['name'] or udid}] 启动失败：{error}")
            return False
        dev["process"] = process
        dev["task"] = name
        dev["stopping"] = False
        self._process_udid[id(process)] = udid
        self.save_preferences()
        self.refresh_buttons()
        threading.Thread(target=self.read_process, args=(process,), daemon=True).start()
        return True

    def stop_device(self, udid):
        dev = self.devices.get(udid)
        if not dev or dev.get("process") is None or dev.get("stopping"):
            return
        dev["stopping"] = True
        _hold, _signal, stop_file = device_files(udid)
        try:
            stop_file.write_text("stop", encoding="utf-8")
        except OSError:
            pass
        self.write_log(f"[{dev['name'] or udid}] 正在停止，定位保持在当前位置…")
        process = dev["process"]

        def wait_for_stop():
            try:
                process.wait(timeout=25)
            except subprocess.TimeoutExpired:
                self.output_queue.put(("line", process, "任务未在超时内退出，强制结束进程。"))
                if sys.platform == "win32":
                    self.force_kill(process.pid)
                else:
                    process.kill()

        threading.Thread(target=wait_for_stop, daemon=True).start()
        self.refresh_buttons()

    def restore_device(self, udid):
        dev = self._device(udid)
        dev["pending_hold"] = None  # 恢复优先，别在恢复后又自动固定到新起点
        if dev.get("process") is not None:
            dev["restore_pending"] = True
            self.stop_device(udid)
            return
        self.write_log(f"[{dev['name'] or udid}] 正在恢复真实定位...")
        self.execute_device(udid, ("--clear-location",), name="恢复真实定位")

    def start_device(self, udid):
        """单台开始：已保持定位就写它自己的开始信号；否则直接开跑。"""
        params = self._validated_run_params()
        if params is None:
            return False
        run, pace, minutes, profile, target_m = params
        dev = self._device(udid)
        dev["finished"] = False
        lat_off, lng_off, speed_factor, delay = device_offset(dev["index"], udid)
        if dev.get("route"):
            # 这台单独选了起点/画了轨迹：用它自己的路线，不再自动平移错开。
            run = dev["route"]
            lat_off, lng_off = 0.0, 0.0
            ok, message = validate_campus_settings(
                run["file"], pace_to_speed(pace), minutes, distance_m=target_m)
            if not ok:
                messagebox.showerror("不符合健悦校园规则",
                                     f"[{dev['name'] or udid}] {message}")
                return False
        if dev.get("hold_active") and dev.get("process") is not None:
            from app_settings import write_start_signal
            _hold, signal_file, _stop = device_files(udid)
            payload = {"route": run["file"], "speed": pace_to_speed(pace),
                       "distance": target_m, "minutes": minutes, "profile": profile,
                       "lat_offset": lat_off, "lng_offset": lng_off,
                       "speed_factor": speed_factor, "start_delay": delay,
                       "joyrun_mode": bool(self.joyrun_mode.get()),
                       "joyrun_interval": self._joyrun_interval_value()}
            if write_start_signal(signal_file, payload):
                self.write_log(f"[{dev['name'] or udid}] 开始信号已发送。")
                dev["start_watchdog_at"] = time.monotonic()
                return True
            self.write_log(f"[{dev['name'] or udid}] 开始信号写入失败，请停止后重试。")
            return False
        if dev.get("process") is not None:
            self.write_log(f"[{dev['name'] or udid}] 正忙（{dev.get('task') or '任务'}中），这次没开始。")
            return False
        self._reset_progress(udid)
        mode_text = "悦跑圈模式" if self.joyrun_mode.get() else "健悦模式"
        self.write_log(f"[{dev['name'] or udid}] 开始模拟（{mode_text}）：目标 {target_m / 1000:.2f} 公里 / {pace:.2f} 分/公里")
        run_args = ("--run", "--route", run["file"],
                                      "--speed", str(pace_to_speed(pace)),
                                      "--distance", str(target_m),
                                      "--minutes", str(minutes), "--profile", profile,
                                      "--lat-offset", str(lat_off),
                                      "--lng-offset", str(lng_off),
                                      "--speed-factor", str(speed_factor),
                                      "--start-delay", str(delay))
        if self.joyrun_mode.get():
            run_args += ("--joyrun-mode", "--joyrun-interval",
                         str(self._joyrun_interval_value()))
        if self.execute_device(udid, run_args, name="模拟"):
            dev["sim_active"] = True
            dev["run_active"] = True
            self.refresh_buttons()
            return True
        return False

    def _validated_run_params(self):
        target_m = self.target_distance_m()
        if target_m is None:
            messagebox.showerror("配置错误", "目标里程请填数字（公里），比如 3、4.5、5。")
            return None
        run = self.selected_run()
        if run is None:
            messagebox.showerror("配置错误", "目标里程请填数字（公里），比如 3、4.5、5。")
            return None
        try:
            pace = float(self.pace.get())
            minutes = int(self.duration.get())
            if pace <= 0:
                raise ValueError("配速必须大于 0。")
            if minutes < 0:
                raise ValueError("时长不能为负数。")
            ok, message = validate_campus_settings(run["file"], pace_to_speed(pace), minutes, distance_m=target_m)
        except (TypeError, ValueError, OverflowError) as error:
            messagebox.showerror("配置错误", f"配速请填数字（分/公里），时长请填整数分钟。\n{error}")
            return None
        if not ok:
            messagebox.showerror("不符合健悦校园规则", message)
            self.status.set(message)
            return None
        if self.joyrun_mode.get():
            try:
                parse_joyrun_interval(self.joyrun_interval.get())
            except ValueError as error:
                messagebox.showerror("配置错误", str(error))
                return None
        profile = VARIATION_PROFILES.get(self.profile.get(), "recreational")
        return run, pace, minutes, profile, target_m


    def refresh_buttons(self):
        any_busy = self.active_process() is not None
        for button in (self.check_button, self.mount_button, self.hold_button):
            button.configure(state="disabled" if (any_busy or self.updating or self.closing) else "normal")
        # 检查更新：有定位在生效（保持/模拟/终点保持）时禁用。
        self.update_button.configure(
            state="disabled" if (any_busy or self.updating or self.closing) else "normal")
        self.restore_button.configure(
            state="disabled" if (self.updating or self.closing) else "normal")
        self.start_button.configure(
            state="disabled" if (self.updating or self.closing) else "normal")
        self.verify_button.configure(
            state="normal" if (self._fixed_start is not None and not self.closing) else "disabled")
        for widget, normal_state in self.controls:
            widget.configure(state="disabled" if (self._any_run_active() or self.updating) else normal_state)
        self.stop_button.configure(state="normal" if any_busy else "disabled")
        if hasattr(self, "_row_widgets"):
            self._refresh_device_rows()


    def execute(self, args, action=False, name="模拟"):
        """兼容旧单机调用：转到兜底设备（udid=""）。多设备流程走 execute_device。"""
        return self.execute_device("", args, name=name)

    def read_process(self, process):
        try:
            for line in process.stdout:
                self.output_queue.put(("line", process, line))
        finally:
            process.stdout.close()
            self.output_queue.put(("done", process, process.wait()))

    def _progress_label(self, udid):
        dev = self.devices.get(udid, {})
        name = dev.get("name") or "iPhone"
        if dev.get("version"):
            name += f" · iOS {dev['version']}"
        return name

    def _rebuild_progress_rows(self):
        """下面总进度：有几台设备显示几条；没设备时一条“等待开始模拟”。"""
        if not hasattr(self, "progress_rows"):
            return
        for child in self.progress_rows.winfo_children():
            child.destroy()
        self._progress_widgets = {}
        udids = self._known_udids() or [""]
        for udid in udids:
            dev = self.devices.get(udid, {})
            row = ttk.Frame(self.progress_rows, style="Panel.TFrame")
            row.pack(fill="x", pady=2)
            if udid:
                text = (f"{self._progress_label(udid)}："
                        + format_progress(dev.get("progress_m", 0.0),
                                          dev.get("progress_s", 0.0),
                                          dev.get("progress_target_m") or self.target_distance_m())
                        if dev.get("progress_m") else
                        f"{self._progress_label(udid)}：等待开始模拟")
            else:
                text = "等待开始模拟"
            var = tk.StringVar(value=text)
            ttk.Label(row, textvariable=var, style="Progress.TLabel").pack(fill="x")
            bar = ttk.Progressbar(row, maximum=100, value=0)
            bar.pack(fill="x", pady=(2, 2))
            target_m = dev.get("progress_target_m") or self.target_distance_m()
            if target_m and dev.get("progress_m"):
                bar.configure(value=min(100.0, dev["progress_m"] / target_m * 100.0))
            self._progress_widgets[udid] = (var, bar)

    def _reset_progress(self, udid=""):
        """某台新一轮开始模拟时，只清它自己那条进度。"""
        dev = self._device(udid) if udid else None
        if dev is not None:
            dev["progress_m"] = 0.0
            dev["progress_s"] = 0.0
            dev["progress_target_m"] = self.target_distance_m() or 0.0
        self._update_progress(udid, 0.0, 0.0)

    def _update_progress(self, udid, pushed_m, elapsed_s):
        """按 worker 的进度日志更新对应设备那条进度（数据是真实推过的）。"""
        target_m = self.target_distance_m()
        dev = self.devices.get(udid)
        if dev is not None:
            dev["progress_m"] = pushed_m
            dev["progress_s"] = elapsed_s
            if target_m:
                dev["progress_target_m"] = target_m
        widgets = self._progress_widgets.get(udid)
        if widgets is None:
            self._rebuild_progress_rows()
            widgets = self._progress_widgets.get(udid)
            if widgets is None:
                return
        var, bar = widgets
        prefix = f"{self._progress_label(udid)}：" if udid else ""
        var.set(prefix + format_progress(pushed_m, elapsed_s, target_m))
        if target_m:
            bar.configure(value=min(100.0, pushed_m / target_m * 100.0))


    def consume_output(self):
        while True:
            try:
                kind, source, value = self.output_queue.get_nowait()
            except queue.Empty:
                break
            try:
                self._consume_one(kind, source, value)
            except Exception as error:  # noqa: BLE001 - 一条坏消息不能停掉整个界面刷新
                try:
                    self.write_log(f"界面处理消息出错（已跳过）：{error}")
                except Exception:
                    pass
        # 开始信号看门狗（每台独立）：5 秒没确认就警告。
        for udid, dev in list(self.devices.items()):
            watchdog = dev.get("start_watchdog_at")
            if (watchdog is not None and time.monotonic() - watchdog > 5
                    and not dev.get("run_active")
                    and dev.get("process") is not None
                    and not dev.get("stopping")):
                dev["start_watchdog_at"] = None
                self.write_log(f"[{dev.get('name') or udid}] 开始信号 5 秒没确认："
                               "worker 没转入路线播放，请停止后重试。")
                self.status.set("开始信号未确认，请停止后重试")
        if not self.closing:
            self.root.after(100, self.consume_output)

    def _consume_one(self, kind, source, value):
            if kind == "devices":
                self._on_devices_found(value)
                return
            if kind == "line":
                udid = self._process_udid.get(id(source), "")
                dev = self.devices.get(udid, {})
                prefix = f"[{dev.get('name') or udid}] " if udid else ""
                self.write_log(prefix + str(value).strip())
                if "正在设置起点坐标" in value:
                    self.status.set("正在设置起点坐标…")
                elif "起点坐标已设置" in value:
                    self.status.set("定位已固定在起点")
                    self._hold_pending.discard(udid)
                    if not self._hold_pending:
                        self._hold_apply_state = ("ok", value.strip())
                elif "设置起点坐标失败" in value and "已重试" in value:
                    self._hold_pending.discard(udid)
                    self._hold_apply_state = ("failed", value.strip())
                elif value.strip().startswith("错误：") and self._hold_apply_state[0] == "pending":
                    self._hold_apply_state = ("failed", value.strip())
                elif "收到开始信号" in value:
                    if dev:
                        dev["run_active"] = True
                        dev["task"] = "模拟"
                        dev["start_watchdog_at"] = None
                    self.run_active = True
                    self._start_watchdog_at = None
                    self.status.set("模拟中")
                    self._reset_progress(udid)
                    self.refresh_buttons()
                elif "定位保持在" in value:
                    # 这台跑满了、定位保持在终点：标记完成，它自己的
                    # 「起点/轨迹」立刻解锁，不用等另一台跑完（2.4.2）。
                    if dev:
                        dev["finished"] = True
                        dev["run_active"] = False
                    self.status.set(value.strip())
                    self.refresh_buttons()
                else:
                    parsed = parse_progress_line(value)
                    if parsed is not None:
                        if dev:
                            dev["progress"] = format_progress(
                                parsed[0], parsed[1], self.target_distance_m())
                            self._refresh_device_rows()
                        self._update_progress(udid, parsed[0], parsed[1])
            elif kind == "done":
                udid = self._process_udid.pop(id(source), "")
                dev = self.devices.get(udid)
                self.write_log(f"任务结束，退出码 {value}")
                if dev is not None:
                    was_hold = dev.get("hold_active")
                    was_run = dev.get("run_active")
                    task = dev.get("task", "")
                    dev["process"] = None
                    dev["hold_active"] = False
                    dev["run_active"] = False
                    dev["finished"] = False
                    dev["progress"] = ""
                    if task == "恢复真实定位" and value == 0:
                        dev["sim_active"] = False
                    stopping = dev.get("stopping")
                    dev["stopping"] = False
                    _h, _sig, stop_file = device_files(udid)
                    try:
                        stop_file.unlink(missing_ok=True)
                    except OSError:
                        pass
                    if value != 0:
                        self.status.set("操作失败，请查看日志")
                    elif stopping and (was_run or was_hold):
                        self.status.set("已停止推送，定位仍在当前位置，请先在"
                                        "小程序里结束并上传，再点「恢复」恢复真实定位")
                    elif was_run:
                        self.status.set("模拟完成")
                    else:
                        self.status.set(task + "完成")
                    if dev.get("restore_pending"):
                        dev["restore_pending"] = False
                        self.restore_device(udid)
                    elif dev.get("pending_hold"):
                        # 跑完后重新选了起点：旧的终点保持进程已停，
                        # 现在把这台的定位固定到新起点。
                        lat, lng = dev.pop("pending_hold")
                        self.apply_hold_point_device(udid, lat, lng)
                    if was_hold and self._hold_apply_state[0] == "pending":
                        self._hold_apply_state = ("failed", "保持定位已结束，请检查日志。")
                    if was_hold and not self._any_hold_active():
                        self.hold_active = False
                        self._set_fixed_start(None)
                        if self._reselect_pending:
                            self._reselect_pending = False
                            self.root.after(200, self.choose_start)
                self.stopping = False
                if self.active_process() is None:
                    self.run_active = False
                    clear_stop_flag()
                self.refresh_buttons()
                if self.closing and self.active_process() is None:
                    self.root.destroy()
                    return
            elif kind == "update_checked":
                self.offer_update(value)
            elif kind == "update_error":
                self.updating = False
                self.update_button.configure(text="检查更新")
                self.refresh_buttons()
                self.write_log(f"更新失败：{value}")
                messagebox.showerror("更新失败", value)
            elif kind == "update_progress":
                self.update_button.configure(text=f"下载 {value}%")
            elif kind == "update_ready":
                self.finish_update(value)

    def restore_location(self):
        """全部恢复真实定位：每台单独走 restore_device。"""
        udids = self._known_udids() or [""]
        for udid in udids:
            self.restore_device(udid)

    def check_device(self):
        udids = self._known_udids() or [""]
        for udid in udids:
            dev = self._device(udid)
            self.write_log(f"[{dev['name'] or udid or '设备'}] 正在检查设备连接...")
            self.execute_device(udid, ("--check",), name="检查设备")


    def mount_image(self):
        udids = self._known_udids() or [""]
        for udid in udids:
            dev = self._device(udid)
            self.write_log(f"[{dev['name'] or udid or '设备'}] 正在挂载开发者镜像...")
            self.execute_device(udid, ("--mount",), name="挂载镜像")

    def _settings_start(self):
        """读保存的上次起点（lat, lng），没有返回 None。"""
        try:
            lat = float(self.settings.get("last_lat", ""))
            lng = float(self.settings.get("last_lng", ""))
        except (TypeError, ValueError):
            return None
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            return None
        return (lat, lng)

    def choose_start(self):
        """选择起点：弹地图，选起点、画轨迹（或直接用校园路线），再把定位固定在起点。

        地图里点过“修改定位”的，保持定位已经在跑了，点确定后不再重复启动；
        没点过的，点确定后按老流程启动一次保持定位。
        2.1.2 的教训：确定后保存轨迹、启动保持定位的任何一步抛异常，
        都会从 tkinter 回调里出来、无窗口应用直接吞掉，用户看到的就是
        “点确定没有任何反应”——这里整段包 try/except，出错一定弹窗+写日志。
        """
        if self._any_run_active():
            return
        try:
            pace = float(self.pace.get())
        except (TypeError, ValueError):
            messagebox.showerror("配置错误", "配速请填数字（分/公里）。")
            return
        from app_settings import custom_route_path
        from campus_runs import CAMPUS_CENTER, register_custom_route
        from map_picker import MapPickerDialog, save_custom_route
        # 地图初始中心：优先用上次起点，否则用校园中心。
        # pymobiledevice3 的 DVT 定位服务只有 set/clear，没有读手机真实定位的接口，
        # 所以这里取不到手机实时位置；用户在地图上拖动找到自己的位置再点。
        last_start = self._last_start
        if last_start is not None:
            center, center_label = last_start, "上次起点"
        else:
            center = (CAMPUS_CENTER["lat"], CAMPUS_CENTER["lng"])
            center_label = "校园中心"
        target_m = self.target_distance_m()
        auto_run = pick_route_for_distance(target_m) if target_m is not None else None
        auto_label = auto_run["label"] if auto_run else "校园路线"
        result = MapPickerDialog(self.root, center=center, center_label=center_label,
                                 pace_min_km=pace, auto_label=auto_label,
                                 campus_center=(CAMPUS_CENTER["lat"], CAMPUS_CENTER["lng"]),
                                 on_apply_location=self.apply_hold_point,
                                 get_apply_state=lambda: self._hold_apply_state).show()
        if result is None:
            return
        try:
            if result["mode"] == "auto":
                self.custom_route = None
                run = auto_run or self.selected_run()
                if run is None:
                    messagebox.showerror("配置错误", "目标里程请填数字（公里），比如 3、4.5、5。")
                    return
                lat, lng = route_start(BASE_DIR / run["file"])
                self.write_log(f"用校园路线 {run['label']}，把定位固定在起点（{lat:.5f}, {lng:.5f}）")
                hold_started = False
            else:
                points = result["points"]
                length_m = result["length_m"]
                # 手画轨迹写到用户数据目录，不是安装目录：安装目录是
                # Program Files，普通用户写不了，2.1.2 就是在这里抛
                # PermissionError、又被 tkinter 静默吞掉，才“点确定没反应”。
                route_path = custom_route_path()
                save_custom_route(route_path, points)
                self.custom_route = register_custom_route(length_m, path=route_path)
                lat, lng = points[0]
                self.distance.set(f"{length_m / 1000:.2f}")
                laps = result.get("laps", 1)
                if laps > 1:
                    self.write_log(f"手画轨迹单圈 {length_m / laps / 1000:.2f} 公里 × {laps} 圈 = "
                                   f"总计 {length_m / 1000:.2f} 公里已保存，起点（{lat:.5f}, {lng:.5f}）")
                else:
                    self.write_log(f"手画轨迹 {length_m / 1000:.2f} 公里已保存，起点（{lat:.5f}, {lng:.5f}）")
                hold_started = bool(result.get("hold_started"))
            self._last_start = (lat, lng)
            self.save_preferences()
            self.refresh_run_info()
            if hold_started:
                # 地图里已经点过“修改定位”，保持定位正在跑：不再重复启动。
                self.write_log("轨迹已确认，保持定位继续跑。")
                self._set_fixed_start((lat, lng))
            elif self.start_hold(lat, lng):
                self._set_fixed_start((lat, lng))
            else:
                self._set_fixed_start(None)
                messagebox.showerror("选起点失败", "定位没能固定在起点，请看日志，"
                                                    "确认手机连着再重试。先别扫脸。")
        except Exception as error:  # noqa: BLE001 - 确定后的任何失败都要报出来
            self.write_log(f"选起点失败：{error}")
            messagebox.showerror("选起点失败",
                                 f"没能把定位固定在起点：{error}\n请重试，或先点“检查设备”确认手机连着。")

    def _set_fixed_start(self, lat_lng):
        """更新主界面“已固定起点”显示和“核对定位”按钮。lat_lng 为 None 表示清除
        （保持定位结束、失败或被停掉时调用）。"""
        self._fixed_start = lat_lng
        if lat_lng is None:
            self._verified_start = None
            self.fixed_start.set("还没选起点")
            self.verify_button.configure(state="disabled")
        else:
            lat, lng = lat_lng
            self.fixed_start.set(f"（{lat:.5f}, {lng:.5f}）")
            self.verify_button.configure(state="normal")

    def verify_location(self):
        """核对定位：弹个小窗口，显示已固定的起点坐标，让用户在手机地图上
        肉眼确认蓝点到了起点。

        电脑读不到手机实时 GPS（pymobiledevice3 没有读定位的 API），所以这
        一步只能人工核对——这里不假装程序能自动读到手机位置，只做引导+确认。
        """
        if self._fixed_start is None:
            messagebox.showinfo("核对定位", "还没选起点。先点“选择起点”，等定位固定住再核对。")
            return
        lat, lng = self._fixed_start
        dialog = tk.Toplevel(self.root)
        dialog.title("核对定位")
        dialog.geometry("480x320")
        dialog.minsize(420, 280)
        dialog.configure(bg="#f2f4f7")
        try:
            dialog.transient(self.root)
            dialog.grab_set()
        except tk.TclError:
            pass
        tk.Label(dialog, text=f"起点坐标：{lat:.5f}, {lng:.5f}", bg="#f2f4f7",
                 fg="#1a202c", font=("Microsoft YaHei", 12, "bold")).pack(pady=(24, 8), padx=20)
        tk.Label(dialog, text="手机定位已固定在这个起点。\n请在手机上打开高德地图或苹果地图，\n确认蓝点已经到了起点位置。\n（电脑读不到手机的实时位置，只能你自己在手机上看。）",
                 bg="#f2f4f7", fg="#1a202c", font=("Microsoft YaHei", 10),
                 justify="left").pack(pady=8, padx=20)
        buttons = tk.Frame(dialog, bg="#f2f4f7")
        buttons.pack(pady=16)
        tk.Button(buttons, text="位置对了，继续", font=("Microsoft YaHei", 10, "bold"),
                  bg="#16a34a", fg="#ffffff",
                  command=lambda: self._verify_ok(dialog)).pack(side="left", padx=8)
        tk.Button(buttons, text="位置不对，重新选起点", font=("Microsoft YaHei", 10),
                  command=lambda: self._verify_reselect(dialog)).pack(side="left", padx=8)
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)

    def _verify_ok(self, dialog):
        """蓝点对了：关掉对话框，状态栏提示可以去开始跑步了。"""
        dialog.destroy()
        self._verified_start = self._fixed_start
        if self._fixed_start is not None:
            lat, lng = self._fixed_start
            self.write_log(f"定位已核对：手机蓝点已到起点（{lat:.5f}, {lng:.5f}），"
                           "可以去健悦校园开始跑步、扫脸了。")
        self.status.set("定位已核对，可以开始跑步")

    def _verify_reselect(self, dialog):
        """蓝点不对：关掉对话框，先停掉保持定位，等它退出后重新打开地图选起点。
        （保持定位还在跑时 choose_start 会直接返回，所以必须先停掉它。）"""
        dialog.destroy()
        hold_udids = [u for u, d in self.devices.items()
                      if d.get("hold_active") and d.get("process") is not None]
        if hold_udids:
            # 只停保持定位的设备，正在跑的另一台不受影响。
            self._reselect_pending = True
            for udid in hold_udids:
                self.stop_device(udid)
        elif self._any_run_active():
            messagebox.showinfo("核对定位", "有设备正在跑，等它跑完再重新选公共起点；"
                                            "单台重选可用设备行里的“起点/轨迹”。")
        else:
            self.choose_start()


    def apply_hold_point_device(self, udid, lat, lng):
        """只把这一台的定位改到它自己的起点（精确点，不做自动偏移）。"""
        from fixed_location import write_point
        dev = self._device(udid)
        hold_file, signal_file, _stop = device_files(udid)
        self._hold_apply_state = ("pending", "正在设置起点坐标…")
        try:
            dev["hold_revision"] += 1
            write_point(hold_file, {"revision": dev["hold_revision"],
                                    "latitude": lat, "longitude": lng})
        except OSError as error:
            return False, f"写定点文件失败：{error}"
        if dev.get("hold_active") and dev.get("process") is not None:
            self._hold_pending.add(udid)
            self.write_log(f"[{dev['name'] or udid}] 起点已更新，正在应用…")
        elif dev.get("process") is not None:
            if dev.get("finished"):
                # 已跑满、进程在保持终点：先停它，退出后自动固定到新起点，
                # 另一台还在跑也不受影响。
                dev["pending_hold"] = (lat, lng)
                self._hold_pending.add(udid)
                dev["start"] = (lat, lng)
                self.write_log(f"[{dev['name'] or udid}] 已跑满，正在切换到新起点…")
                self.stop_device(udid)
                return True, "正在切换到新起点…"
            self.write_log(f"[{dev['name'] or udid}] 有任务正在运行，跳过保持定位。")
            self._hold_apply_state = ("failed", "有任务正在运行。")
            return False, "有任务正在运行，先停止再选起点。"
        else:
            try:
                signal_file.unlink(missing_ok=True)
            except OSError:
                pass
            if not self.execute_device(
                    udid, ("--hold-and-run", "--hold-point", str(hold_file),
                           "--start-signal", str(signal_file)),
                    name="保持起点定位"):
                self._hold_apply_state = ("failed", "保持定位启动失败，请看日志。")
                return False, "保持定位启动失败，请看日志。"
            dev["hold_active"] = True
            dev["sim_active"] = True
            self._hold_pending.add(udid)
        dev["start"] = (lat, lng)
        self._sim_active = True
        self.refresh_buttons()
        return True, "正在设置起点坐标…"

    def choose_start_device(self, udid):
        """每台单独选起点/画轨迹：只影响这一台，其他设备照旧用公共设置。
        没单独选过的设备仍走公共起点+自动偏移（老行为不变）。"""
        dev = self._device(udid)
        if dev.get("run_active"):
            return
        try:
            pace = float(self.pace.get())
        except (TypeError, ValueError):
            messagebox.showerror("配置错误", "配速请填数字（分/公里）。")
            return
        from app_settings import custom_route_path
        from campus_runs import CAMPUS_CENTER, register_custom_route
        from map_picker import MapPickerDialog, save_custom_route
        center = dev.get("start") or self._last_start or (
            CAMPUS_CENTER["lat"], CAMPUS_CENTER["lng"])
        center_label = "这台的起点" if dev.get("start") else (
            "上次起点" if self._last_start else "校园中心")
        target_m = self.target_distance_m()
        auto_run = pick_route_for_distance(target_m) if target_m is not None else None
        auto_label = auto_run["label"] if auto_run else "校园路线"
        result = MapPickerDialog(
            self.root, center=center, center_label=center_label,
            pace_min_km=pace, auto_label=auto_label,
            campus_center=(CAMPUS_CENTER["lat"], CAMPUS_CENTER["lng"]),
            on_apply_location=lambda lat, lng: self.apply_hold_point_device(udid, lat, lng),
            get_apply_state=lambda: self._hold_apply_state).show()
        if result is None:
            return
        try:
            if result["mode"] == "auto":
                # 选校园路线 = 取消这台的单独轨迹，回到公共设置。
                dev["route"] = None
                run = auto_run or self.selected_run()
                if run is None:
                    messagebox.showerror("配置错误", "目标里程请填数字（公里），比如 3、4.5、5。")
                    return
                lat, lng = route_start(BASE_DIR / run["file"])
                hold_started = bool(result.get("hold_started"))
                self.write_log(f"[{dev['name'] or udid}] 用校园路线 {run['label']}，"
                               f"起点（{lat:.5f}, {lng:.5f}）")
            else:
                points = result["points"]
                length_m = result["length_m"]
                tag = hashlib.sha1(udid.encode()).hexdigest()[:10]
                route_path = custom_route_path().with_name(f"custom-route-{tag}.geojson")
                save_custom_route(route_path, points)
                run = register_custom_route(length_m, path=route_path)
                run = dict(run, label=f"单独轨迹 {length_m / 1000:.2f} 公里")
                dev["route"] = run
                lat, lng = points[0]
                hold_started = bool(result.get("hold_started"))
                self.write_log(f"[{dev['name'] or udid}] 单独轨迹 {length_m / 1000:.2f} 公里"
                               f"已保存，起点（{lat:.5f}, {lng:.5f}）；目标里程仍按上面填的跑。")
            dev["start"] = (lat, lng)
            if hold_started:
                self.write_log(f"[{dev['name'] or udid}] 轨迹已确认，保持定位继续跑。")
            else:
                ok, message = self.apply_hold_point_device(udid, lat, lng)
                if not ok:
                    self.write_log(f"[{dev['name'] or udid}] 保持定位启动失败：{message}")
                    messagebox.showerror("选起点失败",
                                         f"[{dev['name'] or udid}] 定位没能固定在起点：{message}"
                                         "\n轨迹已保存，确认手机连着再点一次“起点/轨迹”。先别扫脸。")
            self._refresh_device_rows()
            self.refresh_buttons()
        except Exception as error:  # noqa: BLE001
            self.write_log(f"选起点失败：{error}")
            messagebox.showerror("选起点失败",
                                 f"没能把定位固定在起点：{error}\n请重试，或先点“检查设备”确认手机连着。")

    def apply_hold_point(self, lat, lng):
        """把所有已识别设备的定位改到起点（每台按各自偏移错开几米）。
        返回 (ok, message) 供地图“修改定位”轮询。"""
        from fixed_location import write_point
        udids = self._known_udids() or [""]
        self._hold_apply_state = ("pending", "正在设置起点坐标…")
        started = 0
        skipped = 0
        errors = []
        for udid in udids:
            dev = self._device(udid)
            if dev.get("route"):
                # 单独选了起点/轨迹的设备不跟公共起点走，保持它自己的。
                # 跳过的不计入 started：全跳过时没人会回“已设置”，
                # 地图会无限等（2.4.4 修）。
                self.write_log(f"[{dev['name'] or udid}] 已单独选起点，公共起点不覆盖它。")
                skipped += 1
                continue
            lat_off, lng_off, _sf, _delay = device_offset(dev["index"], udid)
            hold_file, signal_file, _stop = device_files(udid)
            try:
                dev["hold_revision"] += 1
                write_point(hold_file, {"revision": dev["hold_revision"],
                                        "latitude": lat + lat_off,
                                        "longitude": lng + lng_off})
            except OSError as error:
                errors.append(f"[{dev['name'] or udid}] 写定点文件失败：{error}")
                continue
            if dev.get("hold_active") and dev.get("process") is not None:
                self.write_log(f"[{dev['name'] or udid}] 起点已更新，正在应用…")
                self._hold_pending.add(udid)
                started += 1
            elif dev.get("process") is not None:
                self.write_log(f"[{dev['name'] or udid}] 有任务正在运行，跳过保持定位。")
            else:
                try:
                    signal_file.unlink(missing_ok=True)
                except OSError:
                    pass
                if self.execute_device(
                        udid, ("--hold-and-run", "--hold-point", str(hold_file),
                               "--start-signal", str(signal_file)),
                        name="保持起点定位"):
                    dev["hold_active"] = True
                    dev["sim_active"] = True
                    self._hold_pending.add(udid)
                    started += 1
                else:
                    errors.append(f"[{dev['name'] or udid}] 保持定位启动失败")
        if errors:
            for line in errors:
                self.write_log(line)
            if not started:
                self._hold_apply_state = ("failed", "；".join(errors))
                return False, "；".join(errors)
        if not started:
            # 全是单独选过起点的设备：公共起点不覆盖它们，这就算完成，
            # 直接报 ok，地图不用等。
            self._hold_apply_state = ("ok", "已单独选起点的设备保持自己的起点。")
            self._last_start = (lat, lng)
            return True, "已单独选起点的设备保持自己的起点。"
        self._last_start = (lat, lng)
        self._sim_active = True
        self.hold_active = True
        self.refresh_buttons()
        return True, "正在设置起点坐标…"

    def _clear_start_signal():
        """删掉残留的开始信号文件（保持定位启动前、避免误触发）。失败不抛错。"""
        try:
            START_SIGNAL_FILE.unlink(missing_ok=True)
        except OSError:
            pass

    def start_hold(self, lat, lng):
        """把手机定位固定在起点上（健悦校园流程第 2 步）。返回是否启动成功。"""
        ok, message = self.apply_hold_point(lat, lng)
        if not ok:
            self.write_log(f"保持定位启动失败：{message}")
        return ok


    def start_run(self):
        """全部开始：每台设备单独开始（已保持定位的写各自信号）。"""
        if self._validated_run_params() is None:
            return
        udids = self._known_udids() or [""]
        started = [u for u in udids if self.start_device(u)]
        self.status.set("模拟中" if started else "没有设备开始，请看日志")


    def begin_run_worker(self):
        self.start_run()

    def force_kill(pid: int) -> None:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            pass


    def stop_run(self, wait_seconds: float = 25.0) -> None:
        """全部停止：只停推送，定位保持在最后位置，不自动清除。"""
        stopped_any = False
        for udid in list(self.devices):
            if self.devices[udid].get("process") is not None:
                self.stop_device(udid)
                stopped_any = True
        if stopped_any:
            self.status.set("正在停止")
            self.refresh_buttons()

    def check_update(self):
        if self.active_process() or self.updating:
            # 以前这里直接 return、什么也不说，用户点了没反应还以为按钮坏了。
            self.write_log("任务进行中，稍后再检查更新。")
            self.status.set("任务进行中，稍后再检查更新")
            return
        self.updating = True
        self.update_button.configure(text="正在检查")
        self.refresh_buttons()

        def check():
            from app_update import latest_update

            try:
                self.output_queue.put(("update_checked", None, latest_update()))
            except Exception as error:
                self.output_queue.put(("update_error", None, str(error)))

        threading.Thread(target=check, daemon=True).start()

    def offer_update(self, update):
        if update is None:
            self.updating = False
            self.update_button.configure(text="检查更新")
            self.refresh_buttons()
            messagebox.showinfo("检查更新", f"当前 v{APP_VERSION}，没有更新的正式版本。")
            return
        if not messagebox.askyesno("发现新版本", f"发现 v{update.version}（{update.size / 1024 / 1024:.1f} MB）。\n是否下载安装包？下载后将验证 SHA256。"):
            self.updating = False
            self.update_button.configure(text="检查更新")
            self.refresh_buttons()
            return
        self.update_button.configure(text="下载 0%")

        def download():
            from app_update import download_update

            try:
                path = download_update(update, progress=lambda done, total: self.output_queue.put(("update_progress", None, int(done * 100 / total))))
                self.output_queue.put(("update_ready", None, path))
            except Exception as error:
                self.output_queue.put(("update_error", None, str(error)))

        threading.Thread(target=download, daemon=True).start()

    def finish_update(self, path):
        self.updating = False
        self.update_button.configure(text="检查更新")
        self.refresh_buttons()
        self.write_log(f"安装包已下载并通过 SHA256 校验：{path}")
        if not getattr(sys, "frozen", False):
            messagebox.showinfo("下载完成", f"当前从源码运行，安装包已保存到：\n{path}")
            return
        if messagebox.askyesno("准备安装", "安装包已验证。现在关闭程序并启动新版安装向导吗？"):
            try:
                external_popen([str(path), f"/DIR={APP_DIR}", "/NORESTART"])
            except OSError as error:
                messagebox.showerror("启动安装失败", str(error))
                return
            self.save_preferences()
            self.root.destroy()

    def close(self):
        if self.closing:
            return
        if self.active_process():
            prompt = "任务仍在运行，退出前会停止任务，定位会保持在当前位置（下次打开点“恢复”可恢复真实定位）。确定退出吗？"
            if not messagebox.askyesno("确认退出", prompt):
                return
            self.closing = True
            self.stop_run()
            self.refresh_buttons()
            return
        self.save_preferences()
        clear_stop_flag()
        self.root.destroy()


def show_activation_gate(root):
    """未激活时先弹激活窗口。激活成功返回 True，关掉窗口返回 False。

    检查更新不设门槛：没激活也能点“检查更新”升到新版。
    """
    import activation

    result = {"ok": False}
    root.title("快乐跑步 · 激活")
    root.geometry("620x460")
    root.minsize(560, 420)
    root.configure(bg="#f2f4f7")
    frame = ttk.Frame(root, padding=28)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="快乐跑步", style="Title.TLabel").pack(anchor="w")
    ttk.Label(frame, text="个人开发的跑步测试软件 · 禁止商用 · 作者：息鹭",
              style="Muted.TLabel").pack(anchor="w", pady=(2, 16))
    ttk.Label(frame, text="第一次使用需要激活码。把下面的机器码发给作者，"
                          "作者会给你一个绑这台电脑的激活码，粘贴进来点“激活”就行。"
                          "激活一次以后，软件更新不用重新激活。",
              style="TLabel", wraplength=540, justify="left").pack(anchor="w")
    machine = activation.machine_code()
    row = ttk.Frame(frame)
    row.pack(fill="x", pady=(16, 8))
    ttk.Label(row, text="本机机器码", style="TLabel").pack(side="left")
    machine_var = tk.StringVar(value=machine)
    machine_entry = ttk.Entry(row, textvariable=machine_var, state="readonly",
                              font=("Consolas", 12, "bold"))
    machine_entry.pack(side="left", fill="x", expand=True, padx=12)

    def copy_machine():
        root.clipboard_clear()
        root.clipboard_append(machine)
        message.set("机器码已复制，发给作者就行。")

    ttk.Button(row, text="复制机器码", command=copy_machine).pack(side="right")
    ttk.Label(frame, text="激活码（整串粘贴）", style="TLabel").pack(anchor="w", pady=(10, 4))
    code_text = tk.Text(frame, height=4, wrap="word", font=("Consolas", 10),
                        bg="#ffffff", fg="#1a202c", relief="solid", borderwidth=1)
    code_text.pack(fill="x")
    message = tk.StringVar(value="")
    ttk.Label(frame, textvariable=message, style="Status.TLabel",
              wraplength=540, justify="left").pack(anchor="w", pady=(10, 0))
    buttons = ttk.Frame(frame)
    buttons.pack(fill="x", pady=(16, 0))

    def do_activate():
        code = code_text.get("1.0", "end").strip()
        if not code:
            message.set("先把激活码粘贴进来。")
            return
        ok, info = activation.save_activation(code)
        if not ok:
            message.set(str(info))
            return
        result["ok"] = True
        root.destroy()

    updating = {"busy": False}

    def do_update():
        if updating["busy"]:
            return
        updating["busy"] = True
        message.set("正在检查更新…")

        def check():
            try:
                from app_update import latest_update
                update = latest_update()
            except Exception as error:  # noqa: BLE001 - 界面提示即可
                updating["busy"] = False
                try:
                    root.after(0, lambda: message.set(f"检查更新失败：{error}"))
                except tk.TclError:
                    pass
                return
            if update is None:
                updating["busy"] = False
                try:
                    root.after(0, lambda: message.set(
                        f"当前 v{APP_VERSION}，没有更新的正式版本。"))
                except tk.TclError:
                    pass
                return

            def offer():
                if not messagebox.askyesno(
                        "发现新版本",
                        f"发现 v{update.version}（{update.size / 1024 / 1024:.1f} MB）。"
                        "\n是否下载安装包？下载后将验证 SHA256。"):
                    updating["busy"] = False
                    message.set("已取消更新。")
                    return
                message.set("正在下载更新…")
                threading.Thread(target=download, daemon=True).start()

            def download():
                try:
                    from app_update import download_update
                    path = download_update(update)
                except Exception as error:  # noqa: BLE001
                    updating["busy"] = False
                    try:
                        root.after(0, lambda: message.set(f"下载更新失败：{error}"))
                    except tk.TclError:
                        pass
                    return

                def finish():
                    if not getattr(sys, "frozen", False):
                        message.set(f"安装包已下载并通过校验：{path}")
                        return
                    if messagebox.askyesno(
                            "准备安装",
                            "安装包已验证。现在关闭程序并启动新版安装向导吗？"):
                        try:
                            external_popen([str(path), f"/DIR={APP_DIR}",
                                            "/NORESTART"])
                        except OSError as error:
                            message.set(f"启动安装失败：{error}")
                            return
                        root.destroy()

                updating["busy"] = False
                try:
                    root.after(0, finish)
                except tk.TclError:
                    pass

            try:
                root.after(0, offer)
            except tk.TclError:
                updating["busy"] = False

        threading.Thread(target=check, daemon=True).start()

    ttk.Button(buttons, text="检查更新", command=do_update).pack(side="left")
    ttk.Button(buttons, text="退出", command=root.destroy).pack(side="right", padx=(8, 0))
    ttk.Button(buttons, text="激活", style="Accent.TButton",
               command=do_activate).pack(side="right")
    root.mainloop()
    return result["ok"]


def main():
    _enable_dpi_awareness()
    multiprocessing.freeze_support()
    if activate_existing_instance():
        raise SystemExit
    if not acquire_gui_instance():
        activate_existing_instance()
        raise SystemExit
    import activation
    activated, _info = activation.activation_status()
    if not activated:
        gate_root = tk.Tk()
        # 激活窗口也要有主界面的样式（标题/按钮/状态色）。
        style = ttk.Style(gate_root)
        style.theme_use("clam")
        style.configure("TFrame", background="#f2f4f7")
        style.configure("TLabel", background="#f2f4f7", foreground="#1a202c",
                        font=("Microsoft YaHei", 10))
        style.configure("Title.TLabel", background="#f2f4f7", foreground="#1a202c",
                        font=("Microsoft YaHei", 22, "bold"))
        style.configure("Muted.TLabel", background="#f2f4f7", foreground="#64748b",
                        font=("Microsoft YaHei", 9))
        style.configure("Status.TLabel", background="#f2f4f7", foreground="#b45309",
                        font=("Microsoft YaHei", 10, "bold"))
        style.configure("TButton", background="#ffffff", foreground="#1a202c",
                        borderwidth=1, bordercolor="#cbd5e1", padding=(14, 8),
                        font=("Microsoft YaHei", 10, "bold"))
        style.configure("Accent.TButton", background="#16a34a", foreground="#ffffff",
                        borderwidth=1, bordercolor="#15803d")
        if not show_activation_gate(gate_root):
            raise SystemExit
    app_root = tk.Tk()
    RunnerApp(app_root)
    app_root.mainloop()


if __name__ == "__main__":
    main()
