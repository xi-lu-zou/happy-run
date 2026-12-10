#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
快乐跑步 — 校园跑虚拟定位小工具（Windows）
=============================================
给重庆交通大学科学城校区健悦校园跑步用的小应用：
不用敲命令，点按钮就能完成一次虚拟定位跑步。

流程：连接手机 → 定到起点 → 手机上点开始跑步并扫脸
      → 点“开始跑步”播放路线 → 跑完点结束 → 点“恢复真实位置”

更新：点“检查更新”就能一键升到最新版（仓库已公开，直接从 GitHub 下载替换）。
      也可以勾上“启动时自动检查更新”，打开就自动查。

依赖（电脑上只需装一次）：
  1. iTunes（苹果官网版，装一次，装的是苹果的手机驱动）
  2. Python 3.10 以上（python.org，安装时勾选 Add to PATH）
     —— 如果用的是打包好的 快乐跑步.exe，这一步不用，Python 已打进去了
  3. pip install pymobiledevice3
     —— 打包版也不用，同样已打进去了
手机：iPhone（iOS 17.4 及以上），开开发者模式，用数据线连电脑。

本程序只是调用免费开源的 pymobiledevice3 来模拟定位，
路线文件在 gpx 文件夹里（test-1km.gpx 是测试用，run-01~10 是正式的）。

隐藏用法（打包/自测）：
  快乐跑步.exe --pymd <pymobiledevice3 的参数...>   # 以打包版身份跑 pymd 命令
  快乐跑步.exe --self-test                          # 自检（供打包流程验证）
"""

import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timezone
from tkinter import messagebox, scrolledtext, ttk

APP_NAME = "快乐跑步"
APP_VERSION = "1.1.0"
START_LAT = 29.42343          # 科学城校区中心纬度
START_LON = 106.31295         # 科学城校区中心经度
START_NAME = "科学城校区"
DONE_KM = 2.79                # 学期已完成里程
TARGET_KM = 50.0              # 学期目标里程
ITUNES_URL = "https://www.apple.com.cn/itunes/download/"
REPO_API_LATEST = "https://api.github.com/repos/xi-lu-zou/happy-run/releases/latest"
CONFIG_NAME = "快乐跑步_设置.json"

FROZEN = getattr(sys, "frozen", False)


def resource_path(rel):
    """取打包内资源（gpx 文件夹）：打包版走 _MEIPASS，否则走脚本所在目录。"""
    if FROZEN:
        base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, rel)


# ---------------------------------------------------------------- 工具函数


def haversine_m(lat1, lon1, lat2, lon2):
    """两点间地面距离（米）。"""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def parse_gpx(path):
    """解析 GPX，返回 dict(distance_m, duration_s, timeline, date_str)。

    timeline 是 [(秒, 累计米)]，用于跑步时估算已跑距离。
    """
    with open(path, encoding="utf-8") as f:
        text = f.read()
    pts = re.findall(
        r'<trkpt lat="([\d.\-]+)" lon="([\d.\-]+)">.*?<time>([^<]+)</time>',
        text, re.S)
    if len(pts) < 2:
        raise ValueError("GPX 文件里没有足够的轨迹点：%s" % path)
    times = [datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
             for _, _, t in pts]
    t0 = times[0]
    timeline = []
    dist = 0.0
    for i, (la, lo, _) in enumerate(pts):
        if i > 0:
            dist += haversine_m(float(pts[i - 1][0]), float(pts[i - 1][1]),
                                float(la), float(lo))
        timeline.append(((times[i] - t0).total_seconds(), dist))
    return {
        "distance_m": dist,
        "duration_s": (times[-1] - t0).total_seconds(),
        "timeline": timeline,
        "date_str": t0.strftime("%m-%d"),
    }


def dist_at(timeline, elapsed_s):
    """按时间在 timeline 里插值，返回已跑距离（米）。"""
    if elapsed_s <= 0:
        return 0.0
    if elapsed_s >= timeline[-1][0]:
        return timeline[-1][1]
    lo, hi = 0, len(timeline) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if timeline[mid][0] < elapsed_s:
            lo = mid + 1
        else:
            hi = mid
    t1, d1 = timeline[lo - 1]
    t2, d2 = timeline[lo]
    if t2 == t1:
        return d2
    return d1 + (d2 - d1) * (elapsed_s - t1) / (t2 - t1)


def fmt_mmss(seconds):
    seconds = max(0, int(seconds))
    return "%02d:%02d" % (seconds // 60, seconds % 60)


def find_pymd():
    """找到 pymobiledevice3 的调用方式。

    打包版：用自身 exe 以 --pymd 模式跑（Python 和 pymd 都打进去了）；
    源码版：优先找 pymobiledevice3 可执行文件，否则 python -m。
    """
    if FROZEN:
        return [sys.executable, "--pymd"]
    exe = shutil.which("pymobiledevice3")
    if exe:
        return [exe]
    return [sys.executable, "-m", "pymobiledevice3"]


def run_pymd_cli(argv):
    """以打包版身份执行 pymobiledevice3 命令（`exe --pymd ...` 的入口）。"""
    import runpy
    sys.argv = ["pymobiledevice3"] + argv
    runpy.run_module("pymobiledevice3", run_name="__main__", alter_sys=True)


def run_sync(pymd_cmd, args, timeout=30):
    """同步跑一条 pymobiledevice3 命令，返回 (returncode, 输出)。"""
    try:
        p = subprocess.run(
            pymd_cmd + args, capture_output=True, text=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return -1, "命令超时"
    except FileNotFoundError:
        return -1, "找不到 pymobiledevice3"
    except Exception as e:  # noqa: BLE001
        return -1, str(e)


def check_environment(pymd_cmd):
    """检查三项前置条件，返回 [(key, ok, detail)]。

    driver: 苹果驱动（iTunes）是否就绪 —— usbmux 能连上即就绪
    phone: 是否检测到 iPhone
    devmode: 开发者模式是否开启
    """
    results = []
    rc, out = run_sync(pymd_cmd, ["usbmux", "list"])
    if rc != 0 or "Failed to connect to usbmuxd" in out:
        results.append(("driver", False, "电脑连不上苹果服务：可能没装 iTunes。"))
        results.append(("phone", False, "先装好 iTunes 再检测手机。"))
        results.append(("devmode", False, "先装好 iTunes 再检测。"))
        return results
    results.append(("driver", True, "苹果驱动正常。"))
    if out.strip():
        m = re.search(r"([0-9A-Fa-f]{40}|[0-9A-Fa-f-]{36})", out)
        results.append(("phone", True, "已连接" + ("（%s…）" % m.group(1)[:8] if m else "")))
    else:
        results.append(("phone", False, "没检测到手机：检查数据线、解锁并点“信任此电脑”。"))
    rc2, out2 = run_sync(pymd_cmd, ["amfi", "developer-mode-status"])
    if rc2 == 0 and out2.strip().lower() == "true":
        results.append(("devmode", True, "开发者模式已开启。"))
    else:
        results.append(("devmode", False, "开发者模式未开启。"))
    return results


def self_test():
    """打包自检（不打开界面）：解析全部 GPX + 验证 pymd 命令能跑。

    结果同时写到 self-test-result.txt（打包版 exe 没有控制台输出，
    打包流程靠这个文件和退出码判断）。
    """
    lines = []
    ok = True
    gpx_dir = resource_path("gpx")
    files = sorted(f for f in os.listdir(gpx_dir) if f.lower().endswith(".gpx"))
    lines.append("GPX files: %d" % len(files))
    for fn in files:
        try:
            info = parse_gpx(os.path.join(gpx_dir, fn))
            lines.append("%s: %.2f km, %.0f s" % (fn, info["distance_m"] / 1000,
                                                  info["duration_s"]))
            if not (0.9 <= info["distance_m"] / 1000 <= 5.0):
                lines.append("  !! distance out of range")
                ok = False
        except Exception as e:  # noqa: BLE001
            lines.append("%s: FAILED %s" % (fn, e))
            ok = False
    pymd_cmd = find_pymd()
    rc, out = run_sync(pymd_cmd, ["--help"], timeout=30)
    lines.append("pymd --help rc=%d" % rc)
    if rc != 0:
        lines.append("  !! pymd help failed: %s" % out[:200])
        ok = False
    rc, out = run_sync(pymd_cmd, ["usbmux", "list"], timeout=30)
    lines.append("pymd usbmux list rc=%d (%s)" % (rc, "no device, expected" if rc != 0 else "ok"))
    # 没有手机时 usbmux list 本来就会失败，只要不是模块缺失就算过
    if "ModuleNotFoundError" in out or "No module named" in out:
        lines.append("  !! pymd module missing in bundle")
        ok = False
    lines.append("SELF-TEST %s" % ("PASS" if ok else "FAIL"))
    text = "\n".join(lines)
    print(text)
    try:
        with open("self-test-result.txt", "w", encoding="utf-8") as f:
            f.write(text + "\n")
    except Exception:
        pass
    return 0 if ok else 1


# ---------------------------------------------------------------- 一键更新

def config_path():
    """设置文件位置：打包版放 exe 旁边，源码版放脚本旁边。"""
    if FROZEN:
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, CONFIG_NAME)


def load_config():
    try:
        with open(config_path(), encoding="utf-8") as f:
            cfg = json.load(f)
            return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def save_config(cfg):
    try:
        with open(config_path(), "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def parse_version(tag):
    """'v1.1.0' -> (1, 1, 0)；解析失败返回 (0,)。"""
    tag = str(tag).strip().lstrip("vV")
    parts = []
    for p in tag.split("."):
        try:
            parts.append(int(p))
        except ValueError:
            break
    return tuple(parts) if parts else (0,)


def fetch_latest_release(timeout=15):
    """从 GitHub 取最新 Release（仓库已公开，不用登录）。"""
    req = urllib.request.Request(
        REPO_API_LATEST,
        headers={"User-Agent": "HappyRun/%s" % APP_VERSION,
                 "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def check_update_async(app, silent):
    """后台检查更新。silent=True 时只在有新版时弹窗，没新版不打扰。"""
    def _run():
        try:
            rel = fetch_latest_release()
        except Exception as e:  # noqa: BLE001 - 网络问题直接报给用户
            if not silent:
                app.after(0, lambda: messagebox.showerror(
                    APP_NAME, "检查更新失败：%s" % e))
            return
        tag = rel.get("tag_name", "")
        if parse_version(tag) <= parse_version(APP_VERSION):
            if not silent:
                app.after(0, lambda: messagebox.showinfo(
                    APP_NAME, "已经是最新版（v%s）。" % APP_VERSION))
            return
        asset_url = None
        for a in rel.get("assets", []):
            if a.get("name", "").lower().endswith(".exe"):
                asset_url = a.get("browser_download_url")
                break
        if not asset_url:
            if not silent:
                app.after(0, lambda: messagebox.showinfo(
                    APP_NAME, "发现新版本 %s，但没找到安装包。" % tag))
            return
        app.after(0, lambda: app.ask_update(tag, asset_url))
    threading.Thread(target=_run, daemon=True).start()


# ---------------------------------------------------------------- 设置向导

class SetupWizard(tk.Toplevel):
    """首次设置向导：一步步检测 iTunes 驱动 → 手机 → 开发者模式。"""

    STEPS = [
        ("driver", "① 安装 iTunes（苹果驱动）",
         "电脑和 iPhone 通话要靠苹果的驱动，装一次就行。\n点“下载 iTunes”去苹果官网下载安装，装好后点“重新检测”。"),
        ("phone", "② 连接手机",
         "用数据线把 iPhone 连到电脑，手机解锁，点“信任此电脑”。"),
        ("devmode", "③ 开启开发者模式",
         "手机：设置 → 隐私与安全 → 开发者模式，打开后重启手机。\n如果设置里没有这一项，点“显示开关”把它调出来。"),
    ]

    def __init__(self, parent, pymd_cmd, on_done=None):
        super().__init__(parent)
        self.title("首次设置 - %s" % APP_NAME)
        self.pymd_cmd = pymd_cmd
        self.on_done = on_done
        self.resizable(False, False)
        self.rows = {}
        tk.Label(self, text="第一次使用，先过三关",
                 font=("Microsoft YaHei", 14, "bold")).pack(padx=16, pady=(12, 4))
        tk.Label(self, text="全部打勾就能开始跑步了。随时可以关掉，以后在主界面点“设置向导”再打开。",
                 font=("Microsoft YaHei", 9)).pack(padx=16, pady=(0, 8))
        for key, title, help_text in self.STEPS:
            frame = ttk.LabelFrame(self, text=title)
            frame.pack(fill="x", padx=16, pady=5)
            var = tk.StringVar(value="检测中……")
            tk.Label(frame, textvariable=var, font=("Microsoft YaHei", 10),
                     anchor="w").pack(fill="x", padx=8, pady=2)
            tk.Label(frame, text=help_text, font=("Microsoft YaHei", 9),
                     anchor="w", justify="left").pack(fill="x", padx=8, pady=2)
            btn_row = ttk.Frame(frame)
            btn_row.pack(fill="x", padx=8, pady=4)
            if key == "driver":
                ttk.Button(btn_row, text="下载 iTunes",
                           command=lambda: webbrowser.open(ITUNES_URL)).pack(side="left")
            if key == "devmode":
                ttk.Button(btn_row, text="显示开关",
                           command=self._reveal).pack(side="left")
            self.rows[key] = var
        btns = ttk.Frame(self)
        btns.pack(fill="x", padx=16, pady=10)
        ttk.Button(btns, text="重新检测", command=self.run_checks).pack(side="left")
        ttk.Button(btns, text="进入主界面", command=self._close).pack(side="right")
        self.run_checks()

    def _reveal(self):
        threading.Thread(target=self._do_reveal, daemon=True).start()

    def _do_reveal(self):
        rc, out = run_sync(self.pymd_cmd, ["amfi", "reveal-developer-mode"])
        if rc == 0:
            self._set_status("devmode", "已发送指令：去手机设置里打开开发者模式，然后重启。")
        else:
            self._set_status("devmode", "显示开关失败：%s" % out)

    def _set_status(self, key, text):
        if key in self.rows:
            self.rows[key].set(text)

    def run_checks(self):
        for key in self.rows:
            self.rows[key].set("检测中……")
        threading.Thread(target=self._do_checks, daemon=True).start()

    def _do_checks(self):
        for key, ok, detail in check_environment(self.pymd_cmd):
            mark = "✓ " if ok else "✗ "
            self.after(0, self._set_status, key, mark + detail)

    def _close(self):
        if self.on_done:
            self.on_done()
        self.destroy()


# ---------------------------------------------------------------- 主程序

class HappyRunApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("%s %s" % (APP_NAME, APP_VERSION))
        self.geometry("560x660")
        self.resizable(True, True)

        self.pymd = find_pymd()
        self.pymd_ok = self._check_pymd()
        self.config = load_config()
        self.log_q = queue.Queue()
        self.set_proc = None       # 定到起点用的后台进程
        self.play_proc = None      # 播放路线用的后台进程
        self.running = False       # 是否正在跑步
        self.play_start = 0.0
        self.current_gpx = None    # 当前选中的路线 dict
        self.gpx_items = []        # [(label, path, info)]
        self.device_udid = ""
        self.wizard = None

        self._build_ui()
        self._load_gpx_list()
        self._pump_log()
        self._tick()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        if not self.pymd_ok:
            self._log("没有找到 pymobiledevice3。")
            if FROZEN:
                self._log("打包版里应该自带，请把这个情况发给肉嘟嘟。")
            else:
                self._log("请先在 cmd 里运行：pip install pymobiledevice3")
                self._log("装好后重新打开本程序。")
        else:
            self._log("就绪。先点“① 连接手机”，再按顺序往下走。")
        # 首次打开：自动跑一次环境检测，有没过的项就弹出设置向导
        self.after(800, self._maybe_show_wizard)
        # 启动时自动检查更新（默认开，可在界面上关掉）
        if self.config.get("auto_check_update", True):
            self.after(1500, lambda: check_update_async(self, silent=True))

    # ---------------------------------------------------------- 界面
    def _build_ui(self):
        pad = {"padx": 10, "pady": 4}
        tk.Label(self, text=APP_NAME, font=("Microsoft YaHei", 20, "bold")).pack(**pad)
        tk.Label(self, text="重庆交通大学 · 科学城校区 ｜ 学期目标 %.0f 公里，已完成 %.2f 公里"
                 % (TARGET_KM, DONE_KM), font=("Microsoft YaHei", 10)).pack()

        status = ttk.LabelFrame(self, text="状态")
        status.pack(fill="x", padx=10, pady=6)
        self.var_phone = tk.StringVar(value="手机：未连接")
        self.var_devmode = tk.StringVar(value="开发者模式：未知")
        self.var_loc = tk.StringVar(value="定位：真实位置")
        for v in (self.var_phone, self.var_devmode, self.var_loc):
            tk.Label(status, textvariable=v, font=("Microsoft YaHei", 10),
                     anchor="w").pack(fill="x", padx=8)

        btns = ttk.Frame(self)
        btns.pack(fill="x", padx=10, pady=4)
        self.btn_connect = ttk.Button(btns, text="① 连接手机", command=self.on_connect)
        self.btn_wizard = ttk.Button(btns, text="设置向导", command=self.open_wizard)
        self.btn_update = ttk.Button(btns, text="检查更新", command=self.on_check_update)
        self.btn_connect.pack(side="left", expand=True, fill="x", padx=3)
        self.btn_wizard.pack(side="left", expand=True, fill="x", padx=3)
        self.btn_update.pack(side="left", expand=True, fill="x", padx=3)

        btns2 = ttk.Frame(self)
        btns2.pack(fill="x", padx=10, pady=4)
        self.btn_pin = ttk.Button(btns2, text="② 定到起点（科学城校区）",
                                  command=self.on_pin, state="disabled")
        self.btn_clear = ttk.Button(btns2, text="恢复真实位置",
                                    command=self.on_clear)
        self.btn_pin.pack(side="left", expand=True, fill="x", padx=3)
        self.btn_clear.pack(side="left", expand=True, fill="x", padx=3)

        upd = ttk.Frame(self)
        upd.pack(fill="x", padx=10, pady=2)
        self.var_auto_update = tk.BooleanVar(
            value=self.config.get("auto_check_update", True))
        ttk.Checkbutton(upd, text="启动时自动检查更新",
                        variable=self.var_auto_update,
                        command=self._on_auto_update_toggle).pack(side="left")
        self.var_update = tk.StringVar(value="")
        tk.Label(upd, textvariable=self.var_update, font=("Microsoft YaHei", 9),
                 anchor="w").pack(side="left", padx=8)

        runbox = ttk.LabelFrame(self, text="跑步")
        runbox.pack(fill="x", padx=10, pady=6)
        row = ttk.Frame(runbox)
        row.pack(fill="x", padx=6, pady=4)
        tk.Label(row, text="选路线：", font=("Microsoft YaHei", 10)).pack(side="left")
        self.combo = ttk.Combobox(row, state="readonly", width=34,
                                  font=("Microsoft YaHei", 10))
        self.combo.pack(side="left", expand=True, fill="x", padx=4)
        self.combo.bind("<<ComboboxSelected>>", self._on_pick_run)
        self.var_after = tk.StringVar(value="")
        tk.Label(runbox, textvariable=self.var_after, font=("Microsoft YaHei", 10),
                 anchor="w").pack(fill="x", padx=8)
        row2 = ttk.Frame(runbox)
        row2.pack(fill="x", padx=6, pady=4)
        self.btn_start = ttk.Button(row2, text="③ 开始跑步", command=self.on_start,
                                    state="disabled")
        self.btn_stop = ttk.Button(row2, text="停止", command=self.on_stop,
                                   state="disabled")
        self.btn_start.pack(side="left", expand=True, fill="x", padx=3)
        self.btn_stop.pack(side="left", expand=True, fill="x", padx=3)

        prog = ttk.Frame(self)
        prog.pack(fill="x", padx=10, pady=2)
        self.var_prog = tk.StringVar(value="还没开始跑")
        tk.Label(prog, textvariable=self.var_prog, font=("Microsoft YaHei", 10),
                 anchor="w").pack(fill="x")
        self.bar = ttk.Progressbar(prog, maximum=100)
        self.bar.pack(fill="x", pady=2)

        tk.Label(self, text="日志", font=("Microsoft YaHei", 10), anchor="w").pack(
            fill="x", padx=10)
        self.log = scrolledtext.ScrolledText(self, height=11, state="disabled",
                                             font=("Consolas", 9))
        self.log.pack(fill="both", expand=True, padx=10, pady=4)

    # ---------------------------------------------------------- 日志
    def _log(self, msg):
        self.log_q.put(msg)

    def _pump_log(self):
        try:
            while True:
                msg = self.log_q.get_nowait()
                self.log.configure(state="normal")
                self.log.insert("end", msg + "\n")
                self.log.see("end")
                self.log.configure(state="disabled")
        except queue.Empty:
            pass
        self.after(150, self._pump_log)

    # ---------------------------------------------------------- 向导
    def _maybe_show_wizard(self):
        if not self.pymd_ok:
            return
        threading.Thread(target=self._auto_wizard_check, daemon=True).start()

    def _auto_wizard_check(self):
        results = dict((k, ok) for k, ok, _ in check_environment(self.pymd))
        if not all(results.values()):
            self.after(0, self.open_wizard)

    def open_wizard(self):
        if self.wizard is not None and self.wizard.winfo_exists():
            self.wizard.lift()
            return
        self.wizard = SetupWizard(self, self.pymd, on_done=self._wizard_done)

    def _wizard_done(self):
        self.wizard = None

    # ---------------------------------------------------------- 一键更新
    def on_check_update(self):
        self.var_update.set("正在检查更新……")
        check_update_async(self, silent=False)

    def _on_auto_update_toggle(self):
        self.config["auto_check_update"] = bool(self.var_auto_update.get())
        save_config(self.config)

    def ask_update(self, tag, url):
        if not messagebox.askyesno(
                APP_NAME,
                "发现新版本 %s（当前 v%s），要现在更新吗？\n下载完会自动替换并重新打开。"
                % (tag, APP_VERSION)):
            self.var_update.set("")
            return
        self.var_update.set("正在下载新版本……")
        threading.Thread(target=self._do_update, args=(url,), daemon=True).start()

    def _set_update_progress(self, pct, done, total):
        self.bar["value"] = pct
        self.var_update.set("正在下载更新：%.1f / %.1f MB（%.0f%%）" % (
            done / 1024 / 1024, total / 1024 / 1024, pct))
        self.var_prog.set("正在下载更新，请稍等……")

    def _do_update(self, url):
        # 源码版没有 exe 可替换，直接打开下载页
        if not FROZEN:
            self.after(0, lambda: webbrowser.open(
                "https://github.com/xi-lu-zou/happy-run/releases/latest"))
            self.after(0, lambda: self.var_update.set("源码版：已打开下载页。"))
            return
        exe_path = sys.executable
        exe_dir = os.path.dirname(exe_path)
        new_path = os.path.join(exe_dir, "快乐跑步_新版.exe")
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "HappyRun/%s" % APP_VERSION})
            with urllib.request.urlopen(req, timeout=120) as r:
                total = int(r.headers.get("Content-Length") or 0)
                done = 0
                with open(new_path, "wb") as f:
                    while True:
                        chunk = r.read(1024 * 256)
                        if not chunk:
                            break
                        f.write(chunk)
                        done += len(chunk)
                        if total:
                            pct = done / total * 100.0
                            self.after(0, lambda p=pct, d=done, t=total:
                                       self._set_update_progress(p, d, t))
            # 写一个更新脚本：等本程序退出后替换 exe、重新打开、再把自己删掉
            bat_path = os.path.join(exe_dir, "更新快乐跑步.bat")
            bat = ('@echo off\r\nchcp 65001 >nul\r\n'
                   'timeout /t 2 /nobreak >nul\r\n'
                   'move /y "%s" "%s"\r\n'
                   'start "" "%s"\r\n'
                   'del "%%~f0"\r\n' % (new_path, exe_path, exe_path))
            with open(bat_path, "w", encoding="utf-8") as f:
                f.write(bat)
            subprocess.Popen(
                [bat_path],
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.after(0, self._on_close)
        except Exception as e:  # noqa: BLE001 - 下载失败直接报给用户
            self.after(0, lambda: messagebox.showerror(
                APP_NAME, "更新失败：%s" % e))
            self.after(0, lambda: self.var_update.set(""))

    # ---------------------------------------------------------- 路线
    def _load_gpx_list(self):
        base = resource_path("gpx")
        if not os.path.isdir(base):
            base = os.path.dirname(os.path.abspath(__file__))
        files = sorted(f for f in os.listdir(base) if f.lower().endswith(".gpx"))
        items = []
        for fn in files:
            path = os.path.join(base, fn)
            try:
                info = parse_gpx(path)
            except Exception as e:  # noqa: BLE001 - 照常显示，跳过坏文件
                self._log("跳过损坏的路线文件 %s：%s" % (fn, e))
                continue
            km = info["distance_m"] / 1000.0
            mins = info["duration_s"] / 60.0
            if fn.startswith("test"):
                label = "测试 · %.1f 公里 · 约 %.0f 分钟" % (km, mins)
            else:
                m = re.search(r"(\d+)", fn)
                no = m.group(1) if m else "?"
                label = "第%s次 · %s · %.1f 公里 · 约 %.0f 分钟" % (
                    no, info["date_str"], km, mins)
            items.append((label, path, info, fn))
        # 测试放最前，其余按日期排
        items.sort(key=lambda x: (0 if x[3].startswith("test") else 1, x[2]["date_str"]))
        self.gpx_items = items
        self.combo["values"] = [it[0] for it in items]
        if items:
            # 默认选中今天对应的那一次，否则选第一个正式路线
            today = datetime.now().strftime("%m-%d")
            pick = 0
            for i, it in enumerate(items):
                if it[2]["date_str"] == today and not it[3].startswith("test"):
                    pick = i
                    break
            else:
                for i, it in enumerate(items):
                    if not it[3].startswith("test"):
                        pick = i
                        break
            self.combo.current(pick)
            self._on_pick_run()
        else:
            self._log("没有找到 GPX 路线文件，请把 run-*.gpx 放到 gpx 文件夹里。")

    def _on_pick_run(self, event=None):
        idx = self.combo.current()
        if idx < 0 or idx >= len(self.gpx_items):
            return
        label, path, info, fn = self.gpx_items[idx]
        self.current_gpx = {"label": label, "path": path, "info": info, "fn": fn}
        if fn.startswith("test"):
            self.var_after.set("测试路线，不计入 50 公里目标。")
        else:
            total = DONE_KM
            for it in self.gpx_items:
                if it[3].startswith("test"):
                    continue
                total += it[2]["distance_m"] / 1000.0
                if it[3] == fn:
                    break
            self.var_after.set("跑完这次后累计约 %.2f 公里（目标 %.0f 公里）。"
                               % (total, TARGET_KM))

    # ---------------------------------------------------------- 命令
    def _run_sync(self, args, timeout=30):
        return run_sync(self.pymd, args, timeout=timeout)

    def _check_pymd(self):
        rc, _ = self._run_sync(["--help"], timeout=15)
        return rc == 0

    def _start_bg(self, args):
        """启动一条长期运行的命令，返回 Popen 对象。"""
        return subprocess.Popen(
            self.pymd + args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def _drain_to_log(self, proc, prefix=""):
        def _reader():
            try:
                for line in proc.stdout:
                    line = line.rstrip()
                    if line:
                        self._log(prefix + line)
            except Exception:
                pass
        threading.Thread(target=_reader, daemon=True).start()

    def _stop_proc(self, proc):
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception:
            pass

    # ---------------------------------------------------------- 按钮
    def on_connect(self):
        if not self.pymd_ok:
            messagebox.showerror(APP_NAME, "没有找到 pymobiledevice3，\n请先运行：pip install pymobiledevice3")
            return
        self._log("正在检测手机……")
        threading.Thread(target=self._do_connect, daemon=True).start()

    def _do_connect(self):
        results = dict((k, (ok, detail)) for k, ok, detail in check_environment(self.pymd))
        ok_driver, detail_driver = results.get("driver", (False, ""))
        ok_phone, detail_phone = results.get("phone", (False, ""))
        ok_dev, detail_dev = results.get("devmode", (False, ""))
        if not ok_driver:
            self._log("驱动没就绪：%s" % detail_driver)
            self._log("点“设置向导”，按第一步装 iTunes。")
            return
        m = re.search(r"（(\w+)…）", detail_phone)
        self.device_udid = m.group(1) if m else ""
        self.var_phone.set("手机：" + detail_phone)
        self._log("驱动正常。" + detail_phone)
        if ok_dev:
            self.var_devmode.set("开发者模式：已开启")
            self._log("开发者模式已开启。")
        else:
            self.var_devmode.set("开发者模式：未开启")
            self._log("开发者模式未开启：点“设置向导”按第三步打开并重启。")
        self.btn_pin.configure(state="normal")

    def on_pin(self):
        if self.set_proc is not None and self.set_proc.poll() is None:
            self._log("已经定到起点了。")
            return
        self._log("正在把定位定到%s（%.5f, %.5f）……" % (START_NAME, START_LAT, START_LON))
        threading.Thread(target=self._do_pin, daemon=True).start()

    def _do_pin(self):
        self.set_proc = self._start_bg([
            "developer", "dvt", "simulate-location", "set", "--",
            str(START_LAT), str(START_LON)])
        self._drain_to_log(self.set_proc, prefix="[定点] ")
        time.sleep(3)
        if self.set_proc.poll() is not None:
            self._log("定到起点失败：请检查手机是否连接、开发者模式是否开启。")
            self.set_proc = None
            return
        self.var_loc.set("定位：已定到起点（%s）" % START_NAME)
        self._log("定位已定到起点。现在去手机上打开健悦校园，点开始跑步并扫脸，")
        self._log("然后回到这里选路线，点“③ 开始跑步”。")
        self.btn_start.configure(state="normal")

    def on_start(self):
        if self.running:
            return
        if self.current_gpx is None:
            messagebox.showwarning(APP_NAME, "请先选一条路线。")
            return
        if self.set_proc is None or self.set_proc.poll() is not None:
            messagebox.showwarning(APP_NAME, "请先点“② 定到起点”，再开始跑步。")
            return
        self.running = True
        self.play_start = time.time()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.btn_pin.configure(state="disabled")
        self._log("开始跑步：%s" % self.current_gpx["label"])
        self._log("路线跑完后，请先在手机上点“结束”上传成绩，再点“恢复真实位置”。")
        threading.Thread(target=self._do_play, daemon=True).start()

    def _do_play(self):
        gpx = self.current_gpx["path"]
        # 先启动播放路线；如果它立刻报错（比如抢不到定位会话），
        # 就先停掉“定到起点”的进程再重试一次。
        self.play_proc = self._start_bg([
            "developer", "dvt", "simulate-location", "play", gpx, "500"])
        self._drain_to_log(self.play_proc, prefix="[跑步] ")
        time.sleep(3)
        if self.play_proc.poll() is not None:
            self._log("播放路线失败，正在重试（先停掉定点进程）……")
            self._stop_proc(self.set_proc)
            self.set_proc = None
            self.play_proc = self._start_bg([
                "developer", "dvt", "simulate-location", "play", gpx, "500"])
            self._drain_to_log(self.play_proc, prefix="[跑步] ")
            time.sleep(3)
            if self.play_proc.poll() is not None:
                self._log("还是失败：请把日志发给肉嘟嘟帮忙看。")
                self._run_finished(failed=True)
                return
        # 播放已接管定位，停掉定点进程
        self._stop_proc(self.set_proc)
        self.set_proc = None
        self.var_loc.set("定位：跑步中（%s）" % self.current_gpx["label"])
        self._log("路线开始移动了，手机保持连接，别拔数据线。")

    def on_stop(self):
        if not self.running:
            return
        self._log("正在停止……")
        threading.Thread(target=self._do_stop, daemon=True).start()

    def _do_stop(self):
        self._stop_proc(self.play_proc)
        self.play_proc = None
        self._run_finished(failed=False)

    def _run_finished(self, failed=False):
        self.running = False
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.btn_pin.configure(state="normal")
        if failed:
            self.var_loc.set("定位：跑步失败，请看日志")
            self.var_prog.set("这次没跑成，检查日志后重试。")
        else:
            self.var_loc.set("定位：已停在终点，请点“恢复真实位置”")
            self.var_prog.set("路线跑完了。先在手机上点“结束”上传成绩，再点恢复真实位置。")

    def on_clear(self):
        threading.Thread(target=self._do_clear, daemon=True).start()

    def _do_clear(self):
        self._stop_proc(self.play_proc)
        self.play_proc = None
        self._stop_proc(self.set_proc)
        self.set_proc = None
        self.running = False
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="disabled")
        self.btn_pin.configure(state="normal")
        self.bar["value"] = 0
        self.var_prog.set("还没开始跑")
        rc, out = self._run_sync(["developer", "dvt", "simulate-location", "clear"])
        if rc == 0:
            self.var_loc.set("定位：真实位置（已恢复）")
            self._log("已恢复真实位置。")
        else:
            self.var_loc.set("定位：真实位置（进程已停）")
            self._log("已停掉模拟进程（clear 命令返回：%s）。" % (out or "无输出"))

    # ---------------------------------------------------------- 进度
    def _tick(self):
        if self.running and self.current_gpx is not None:
            info = self.current_gpx["info"]
            elapsed = time.time() - self.play_start
            total = info["duration_s"]
            done_m = dist_at(info["timeline"], elapsed)
            pct = min(100.0, elapsed / total * 100.0) if total > 0 else 0
            self.bar["value"] = pct
            self.var_prog.set("已跑 %.2f / %.2f 公里 · %s / %s" % (
                done_m / 1000.0, info["distance_m"] / 1000.0,
                fmt_mmss(elapsed), fmt_mmss(total)))
            if elapsed >= total and self.play_proc is not None:
                self.var_prog.set("路线已跑完（%.2f 公里）。先在手机上点“结束”上传成绩，"
                                  "再点“恢复真实位置”。" % (info["distance_m"] / 1000.0))
        self.after(500, self._tick)

    def _on_close(self):
        try:
            self._stop_proc(self.play_proc)
            self._stop_proc(self.set_proc)
        except Exception:
            pass
        self.destroy()


def main():
    # 打包版无控制台窗口时 stdout/stderr 可能是 None，先兜住避免 print 崩掉
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    # 打包版内部模式：替 pymobiledevice3 跑命令 / 自检，不开界面
    if len(sys.argv) > 1 and sys.argv[1] == "--pymd":
        try:
            run_pymd_cli(sys.argv[2:])
        except ModuleNotFoundError:
            print("找不到 pymobiledevice3，请先运行：pip install pymobiledevice3")
            sys.exit(2)
        return
    if len(sys.argv) > 1 and sys.argv[1] == "--self-test":
        try:
            sys.exit(self_test())
        except Exception as e:  # noqa: BLE001
            print("SELF-TEST FAIL: %s" % e)
            sys.exit(1)
    app = HappyRunApp()
    app.mainloop()


if __name__ == "__main__":
    main()
