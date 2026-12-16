# -*- coding: utf-8 -*-
"""地图选起点 + 手画轨迹（快乐跑步 2.1.3）。

点“选择起点”后弹出的地图窗口：瓦片做底图（tkinter Canvas +
PhotoImage，不依赖 PIL），运行时联网拉取，本地缓存；
没网也能打开，只是看不到底图，点选和画轨迹照常用。

底图两种：默认卫星图（Esri World Imagery，真实俯拍，能看清操场跑道），
可一切到街道图（OpenStreetMap）；两种底图共用同一套交互，缓存分开存。

重复圈数：沿操场画一圈（比如 0.44 公里），设“重复圈数”N 圈就按这圈
跑 N 次，不用把每一圈都手画出来；总里程 = 单圈 × 圈数，按总里程
校验 1~5 公里（0.44 公里 ×3 圈 = 1.32 公里就有效）。

地图里改定位：窗口里有“修改定位”按钮，点了立刻把手机定位改到当前
选好的起点（走主界面的保持定位机制），再在手机地图上确认蓝点位置，
对了再点“确定”。核对放在地图框里才有用——选完起点、关掉地图窗口
再去外面核对，万一定位没改上还得重新进来；在这里改，当场就能看、
当场就能调。

注意：pymobiledevice3 的 DVT 定位服务只有 set/clear，没有读手机真实定位的
接口，所以地图初始中心取不到手机实时位置——默认用校园中心（29.42343,
106.31295），或上次用过的起点；用户在地图上拖动、缩放找到自己的位置再点。
"""

import base64
import json
import math
import os
import threading
import tkinter as tk
from io import BytesIO
from pathlib import Path
from tkinter import messagebox
from urllib.error import URLError
from urllib.request import Request, urlopen

from telemetry import distance_metres

from app_info import APP_VERSION

try:
    # Esri 卫星图是 JPEG，tkinter 自带的 PhotoImage 解不了 JPEG（只认
    # PNG/GIF），必须用 Pillow 转一次。Pillow 在 requirements.txt 里。
    from PIL import Image, ImageTk
    _PIL_AVAILABLE = True
except ImportError:
    Image = ImageTk = None
    _PIL_AVAILABLE = False


def _decode_tile_image(data):
    """瓦片 bytes → tk.PhotoImage。

    有 Pillow 就用它解（JPEG/PNG 都行）；Pillow 万一没装上（打包漏了），
    PNG 瓦片（街道图）仍走原生 PhotoImage，JPEG 瓦片显示灰底占位、不崩溃。
    """
    if _PIL_AVAILABLE:
        try:
            with Image.open(BytesIO(data)) as image:
                return ImageTk.PhotoImage(image.convert("RGB"))
        except Exception:
            return None
    try:
        return tk.PhotoImage(data=base64.b64encode(data).decode("ascii"))
    except tk.TclError:
        return None

TILE_PROVIDERS = {
    # Esri World Imagery：免费、无需 key，缩放可到 19 级，真实俯拍能看清操场跑道。
    # 注意 ArcGIS 的模板顺序是 tile/{z}/{y}/{x}（y 在 x 前面）。
    "satellite": {
        "label": "卫星图",
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    },
    "street": {
        "label": "街道图",
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
    },
}
DEFAULT_BASEMAP = "satellite"
TILE_SIZE = 256
MIN_ZOOM, MAX_ZOOM, DEFAULT_ZOOM = 13, 19, 15
TILE_TIMEOUT_S = 8
USER_AGENT = (f"KuailePaobu/{APP_VERSION} "
              "(campus running tool; +https://github.com/xi-lu-zou/happy-run)")
RESAMPLE_STEP_M = 5.0
DIST_MIN_M = 1000
DIST_MAX_M = 5000
LAPS_MIN, LAPS_MAX, LAPS_DEFAULT = 1, 15, 1


def tile_cache_dir():
    """瓦片本地缓存目录（和应用设置放一起，长期有效）。"""
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / ".local" / "share"
    return root / "iOSRealRun" / "tiles"


TILE_CACHE_MAX_BYTES = 200 * 1024 * 1024
TILE_CACHE_TARGET_BYTES = 150 * 1024 * 1024


def prune_tile_cache(cache_dir=None, max_bytes=TILE_CACHE_MAX_BYTES,
                     target_bytes=TILE_CACHE_TARGET_BYTES):
    """瓦片缓存超过上限时删最旧的文件，直到回到目标大小。

    瓦片以前是只存不删：常在地图上拖来拖去，卫星图一张几十 KB，
    几周就能攒几百 MB。打开地图时调一次，删的都是最旧的、且只在
    超过上限时才删，常用区域的瓦片不受影响。返回删掉的文件数。
    """
    root = Path(cache_dir) if cache_dir else tile_cache_dir()
    try:
        files = [(path, path.stat()) for path in root.rglob("*") if path.is_file()]
    except OSError:
        return 0
    total = sum(stat.st_size for _, stat in files)
    if total <= max_bytes:
        return 0
    files.sort(key=lambda item: item[1].st_mtime)
    removed = 0
    for path, stat in files:
        if total <= target_bytes:
            break
        try:
            path.unlink()
            total -= stat.st_size
            removed += 1
        except OSError:
            continue
    return removed


def project(lat, lng, zoom):
    """经纬度 → 指定缩放级别的世界像素坐标（Web Mercator，OSM 标准算法）。"""
    n = 2.0 ** zoom
    x = (lng + 180.0) / 360.0 * n * TILE_SIZE
    lat_r = math.radians(lat)
    y = (1.0 - math.log(math.tan(lat_r) + 1.0 / math.cos(lat_r)) / math.pi) / 2.0 * n * TILE_SIZE
    return x, y


def unproject(x, y, zoom):
    """世界像素坐标 → 经纬度。"""
    n = 2.0 ** zoom
    lng = x / (n * TILE_SIZE) * 360.0 - 180.0
    lat_r = math.atan(math.sinh(math.pi * (1.0 - 2.0 * y / (n * TILE_SIZE))))
    return math.degrees(lat_r), lng


def resample_points(points, step_m=RESAMPLE_STEP_M):
    """沿折线每 step_m 米插一个点（线性插值，不加任何噪声）。

    手画轨迹本身就是平滑点，插值只补点间距，不引入随机偏移——
    之前修过的逐点噪声 bug（里程虚增约 30%）就是加噪声惹的，这里不加。
    """
    points = [(float(lat), float(lng)) for lat, lng in points]
    if len(points) < 2:
        return points
    out = [points[0]]
    for a, b in zip(points, points[1:]):
        seg = distance_metres(a, b)
        if seg < 0.001:
            continue
        steps = max(1, int(round(seg / step_m)))
        for j in range(1, steps + 1):
            f = j / steps
            out.append((a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f))
    return out


def closed_length_m(points):
    """闭合环路总长，算法与 run.MetricRoute 完全一致。

    先去掉相邻重复点（间距 <1 毫米），再把起点补到末尾（首尾相接），
    各段按 haversine 求和。这样对话框里显示的长度就是实际跑的长度。
    """
    pts = []
    for p in points:
        if not pts or distance_metres(pts[-1], p) > 0.001:
            pts.append((float(p[0]), float(p[1])))
    if len(pts) < 2:
        return 0.0
    if distance_metres(pts[0], pts[-1]) >= 0.001:
        pts.append(pts[0])
    return sum(distance_metres(a, b) for a, b in zip(pts, pts[1:]))


def repeat_loop_points(points, laps):
    """单圈点序列重复 laps 次，拼成完整路线。

    先把单圈闭合（末尾补上起点），再直接拼接：每圈结束点就是下一圈
    的起点，拼接时跳过重复的起点，避免出现相邻重复点。总长 = 单圈
    闭合长度 × laps；拼出来的路线仍是普通折线，run.MetricRoute
    会像原来一样把环路闭合、按 haversine 求和，长度一致。
    """
    laps = max(1, int(laps))
    pts = [(float(lat), float(lng)) for lat, lng in points]
    if len(pts) < 2:
        return pts
    if distance_metres(pts[0], pts[-1]) >= 0.001:
        pts.append(pts[0])
    if laps <= 1:
        return pts
    out = list(pts)
    for _ in range(laps - 1):
        out.extend(pts[1:])
    return out


def points_to_geojson(points):
    """手画轨迹点 → RealRun 能读的 GeoJSON LineString（WGS84，[经度, 纬度]）。"""
    return {
        "type": "Feature",
        "geometry": {
            "type": "LineString",
            "coordinates": [[round(lng, 6), round(lat, 6)] for lat, lng in points],
        },
        "properties": {"name": "手画轨迹"},
    }


def save_custom_route(path, points):
    """把插值后的轨迹点写成 custom-route.geojson（供 worker 的 load_route 读）。

    2.1.3 起写到用户数据目录（不是安装目录）：父目录不存在就先建出来，
    和 save_settings 一个做法——否则第一次画轨迹时数据目录还没建好，
    write_text 会直接抛 FileNotFoundError。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(points_to_geojson(points), ensure_ascii=False), encoding="utf-8")


def validate_custom_points(points, pace_min_km, laps=1):
    """校验手画轨迹。返回 (是否有效, 提示信息, 总长米数)。

    laps>1 时按总长 = 单圈 × 圈数校验：单圈 0.44 公里 ×3 圈 = 1.32 公里
    就有效；单圈 0.44 公里 ×12 圈 = 5.28 公里就超了。
    """
    laps = max(1, int(laps))
    single_m = closed_length_m(points)
    # 总长取到厘米：haversine 构造的标称 1000.0 米环路实测会低约 1e-9 米，
    # 不取整会把“正好 1.00 公里”误判成不足——厘米以下的都是测量噪声。
    length_m = round(single_m * laps, 2)
    if len(points) < 2:
        return False, "请先画轨迹：先点一下选起点，再继续点至少一个轨迹点。", length_m
    if not (DIST_MIN_M <= length_m <= DIST_MAX_M):
        if laps > 1:
            detail = (f"单圈 {single_m / 1000:.2f} 公里 × {laps} 圈 = "
                      f"总计 {length_m / 1000:.2f} 公里，超出有效范围（1~5 公里），"
                      "请改圈数或重画。")
        else:
            detail = (f"轨迹 {length_m / 1000:.2f} 公里超出有效范围（1~5 公里）。"
                      "请多画几段或清空重画。")
        return False, detail, length_m
    pace = round(float(pace_min_km), 2)
    if not (4.0 <= pace <= 15.0):
        return False, f"配速 {pace:.2f} 分/公里超出有效范围（4~15 分/公里）。", length_m
    minutes = length_m / (1000.0 / (pace * 60.0)) / 60.0
    if minutes * 60 > 150 * 60:
        return False, f"预计用时 {minutes:.0f} 分钟超过 150 分钟上限，请加快配速或缩短轨迹。", length_m
    if laps > 1:
        ok_message = (f"符合健悦校园规则：单圈 {single_m / 1000:.2f} 公里 × {laps} 圈 = "
                      f"总计 {length_m / 1000:.2f} 公里，配速 {pace:.2f} 分/公里，"
                      f"预计 {minutes:.0f} 分钟。")
    else:
        ok_message = (f"符合健悦校园规则：{length_m / 1000:.2f} 公里，"
                      f"配速 {pace:.2f} 分/公里，预计 {minutes:.0f} 分钟。")
    return True, ok_message, length_m


class TileProvider:
    """瓦片：先读本地缓存，没有再联网拉，拉不到就返回 None（不崩溃）。

    底图类型（satellite / street）决定 URL 模板和缓存子目录，两种底图的
    瓦片分开存，不会互相覆盖。
    """

    def __init__(self, basemap=DEFAULT_BASEMAP, cache_dir=None):
        if basemap not in TILE_PROVIDERS:
            raise ValueError(f"未知底图类型：{basemap}")
        self.basemap = basemap
        self.url_template = TILE_PROVIDERS[basemap]["url"]
        self.cache_dir = Path(cache_dir) if cache_dir else tile_cache_dir()
        self._fetching = set()
        self._failed = set()
        self._lock = threading.Lock()

    def _path(self, z, x, y):
        return self.cache_dir / self.basemap / str(z) / str(x) / f"{y}.png"

    def get_cached(self, z, x, y):
        """读缓存，命中返回 bytes，否则返回 None。"""
        try:
            return self._path(z, x, y).read_bytes()
        except OSError:
            return None

    def fetch_async(self, z, x, y, on_done):
        """后台线程拉一张瓦片；完成后在调用方给的 on_done 里回调（由调用方切回 UI 线程）。"""
        key = (z, x, y)
        with self._lock:
            if key in self._fetching or key in self._failed:
                return
            self._fetching.add(key)

        def _work():
            data = None
            try:
                request = Request(self.url_template.format(z=z, x=x, y=y),
                                  headers={"User-Agent": USER_AGENT})
                with urlopen(request, timeout=TILE_TIMEOUT_S) as response:
                    data = response.read()
                if data:
                    path = self._path(z, x, y)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
            except (URLError, OSError, ValueError):
                with self._lock:
                    self._failed.add(key)
            finally:
                with self._lock:
                    self._fetching.discard(key)
            on_done(z, x, y, data)

        threading.Thread(target=_work, daemon=True).start()


class MapPickerDialog:
    """地图选起点 + 手画轨迹的弹出窗口。

    show() 以模态方式打开，返回：
      {"mode": "custom", "points": [(lat, lng), ...], "length_m": float,
       "laps": int, "hold_started": bool}（画了轨迹；points 是单圈重复
       laps 次拼成的完整路线，length_m 是总里程，launcher 直接拿它填目标
       里程、保存 GeoJSON；hold_started 表示地图里已经点过“修改定位”、
       保持定位正在跑，launcher 点确定后不用再启动一次）
      {"mode": "auto"}（点了“用校园路线”，不画轨迹，圈数对它没影响）
      None（取消 / 直接关掉）

    on_apply_location(lat, lng)：把手机定位改到起点的回调（主界面提供），
    返回 (ok, message)——ok 表示保持定位已启动（或已在跑、定点文件已更新），
    message 是失败原因或进度说明。get_apply_state()：读主界面保持定位的
    最新状态，返回 ("idle"|"pending"|"ok"|"failed", message)，对话框轮询它
    来显示“定位已改到起点”还是“修改失败”。两个回调都不传时，“修改定位”
    按钮禁用（老单测直接建对话框的场景）。
    """

    def __init__(self, parent, center, center_label, pace_min_km, auto_label,
                 campus_center, on_apply_location=None, get_apply_state=None):
        self.pace = float(pace_min_km)
        self.auto_label = auto_label
        self.campus_center = (float(campus_center[0]), float(campus_center[1]))
        self.center_label = center_label
        self.points = []
        self.result = None
        self.on_apply_location = on_apply_location
        self.get_apply_state = get_apply_state
        # 已经在地图里改过定位的起点（lat, lng）：和当前 points[0] 一致时，
        # 点“确定”不用再启动一次保持定位；起点变了就清掉、重新改。
        self._applied_point = None
        self._apply_poll_token = 0
        self.zoom = DEFAULT_ZOOM
        self.cx, self.cy = project(float(center[0]), float(center[1]), self.zoom)
        # 默认卫星图（用户要真实俯拍找操场）；一切换到街道图。
        self.basemap = DEFAULT_BASEMAP
        self.tiles = TileProvider(basemap=self.basemap)
        self._images = {}
        self._press = None
        self._tile_failed_notice = False
        # 新瓦片到货的脏位：_schedule_refresh 每秒只在脏了才重画。
        self._tiles_dirty = False
        # 打开地图时顺手清一次瓦片缓存：超过 200MB 才删最旧的，常用区域不受影响。
        prune_tile_cache()

        self.top = tk.Toplevel(parent)
        self.top.title("选择起点 · 手画轨迹")
        self.top.geometry("920x700")
        self.top.minsize(760, 560)
        self.top.configure(bg="#f2f4f7")
        try:
            self.top.transient(parent)
            self.top.grab_set()
        except tk.TclError:
            pass

        hint = tk.Label(self.top, text="点一下设起点，再继续点画轨迹；拖动平移地图，滚轮缩放。默认卫星图，可切换街道图。",
                        bg="#f2f4f7", fg="#64748b", font=("Microsoft YaHei", 10))
        hint.pack(fill="x", padx=16, pady=(12, 4))
        self.info = tk.StringVar(value="在地图上点一下选起点。")
        self.info_label = tk.Label(self.top, textvariable=self.info, bg="#f2f4f7",
                                   fg="#1a202c", font=("Microsoft YaHei", 10, "bold"))
        self.info_label.pack(fill="x", padx=16, pady=(0, 4))

        # 重复圈数：画一圈，跑 N 圈。圈数一改就实时重算总里程和预计用时。
        laps_row = tk.Frame(self.top, bg="#f2f4f7")
        laps_row.pack(fill="x", padx=16, pady=(0, 8))
        tk.Label(laps_row, text="重复圈数：", bg="#f2f4f7", fg="#1a202c",
                 font=("Microsoft YaHei", 10)).pack(side="left")
        self.laps_var = tk.StringVar(value=str(LAPS_DEFAULT))
        self.laps_spin = tk.Spinbox(laps_row, from_=LAPS_MIN, to=LAPS_MAX, width=4,
                                    textvariable=self.laps_var,
                                    font=("Microsoft YaHei", 10),
                                    command=self._on_laps_change)
        self.laps_spin.pack(side="left")
        tk.Label(laps_row, text="圈（沿操场画一圈，跑 N 圈）", bg="#f2f4f7",
                 fg="#64748b", font=("Microsoft YaHei", 10)).pack(side="left", padx=(6, 0))
        self.laps_spin.bind("<FocusOut>", lambda _e: self._on_laps_change())
        self.laps_spin.bind("<Return>", lambda _e: self._on_laps_change())

        # 地图里改定位的状态行：点“修改定位”后这里显示进度和结果，用户在
        # 手机地图上确认蓝点，对了再点“确定”。
        self.apply_info = tk.StringVar(
            value="还没修改定位：点“修改定位”把手机定位改到起点，再在手机地图上确认蓝点。")
        self.apply_label = tk.Label(self.top, textvariable=self.apply_info,
                                    bg="#f2f4f7", fg="#64748b",
                                    font=("Microsoft YaHei", 10))
        self.apply_label.pack(fill="x", padx=16, pady=(0, 8))

        self.canvas = tk.Canvas(self.top, bg="#dbe3ea", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True, padx=16)
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Button-4>", lambda e: self._zoom_at(e.x, e.y, 1))
        self.canvas.bind("<Button-5>", lambda e: self._zoom_at(e.x, e.y, -1))
        self.canvas.bind("<Configure>", lambda _e: self._redraw_all())

        buttons = tk.Frame(self.top, bg="#f2f4f7")
        buttons.pack(fill="x", padx=16, pady=12)
        tk.Button(buttons, text="撤销上一点", font=("Microsoft YaHei", 10),
                  command=self._undo).pack(side="left", padx=(0, 8))
        tk.Button(buttons, text="清空重画", font=("Microsoft YaHei", 10),
                  command=self._clear).pack(side="left", padx=8)
        tk.Button(buttons, text="回到校园中心", font=("Microsoft YaHei", 10),
                  command=self._recenter).pack(side="left", padx=8)
        self.basemap_button = tk.Button(buttons, text="切换到街道图",
                                        font=("Microsoft YaHei", 10),
                                        command=self._toggle_basemap)
        self.basemap_button.pack(side="left", padx=8)
        tk.Button(buttons, text="确定", font=("Microsoft YaHei", 10, "bold"),
                  bg="#16a34a", fg="#ffffff", command=self._on_ok).pack(side="right", padx=(8, 0))
        # 地图里改定位：点了立刻把手机定位改到当前起点，改完在手机地图上
        # 确认蓝点，对了再点“确定”。放在“确定”左边，显眼一点。
        # 回调没传（老单测直接建对话框）时禁用，不影响旧流程。
        self.apply_button = tk.Button(buttons, text="修改定位",
                                      font=("Microsoft YaHei", 10, "bold"),
                                      bg="#16a34a", fg="#ffffff",
                                      command=self._on_apply_location,
                                      state="disabled")
        self.apply_button.pack(side="right", padx=8)
        tk.Button(buttons, text="取消", font=("Microsoft YaHei", 10),
                  command=self._on_cancel).pack(side="right", padx=8)
        tk.Button(buttons, text="用校园路线", font=("Microsoft YaHei", 10),
                  command=self._on_auto).pack(side="right", padx=8)
        self.top.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self._redraw_all()
        self._schedule_refresh()

    def show(self):
        self.top.wait_window()
        return self.result

    # -- 坐标换算 ---------------------------------------------------------
    def _to_canvas(self, lat, lng):
        wx, wy = project(lat, lng, self.zoom)
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        return wx - self.cx + w / 2.0, wy - self.cy + h / 2.0

    def _from_canvas(self, x, y):
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        return unproject(x + self.cx - w / 2.0, y + self.cy - h / 2.0, self.zoom)

    # -- 瓦片 -------------------------------------------------------------
    def _visible_tiles(self):
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        if w <= 1 or h <= 1:
            return []
        max_tile = 2 ** self.zoom - 1
        # 先把范围钳制到 [0, max_tile] 再展开：以前是每块瓦片单独钳制，
        # 地图拖到边缘时同一块瓦片会在列表里出现好几次，白白重复拉取和绘制。
        x0 = max(0, int((self.cx - w / 2.0) // TILE_SIZE))
        x1 = min(max_tile, int((self.cx + w / 2.0) // TILE_SIZE))
        y0 = max(0, int((self.cy - h / 2.0) // TILE_SIZE))
        y1 = min(max_tile, int((self.cy + h / 2.0) // TILE_SIZE))
        return [(self.zoom, x, y)
                for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]

    def _tile_screen_xy(self, z, x, y):
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        return x * TILE_SIZE - self.cx + w / 2.0, y * TILE_SIZE - self.cy + h / 2.0

    def _redraw_tiles(self):
        if not self.top.winfo_exists():
            return
        self.canvas.delete("tile")
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        if w <= 1 or h <= 1:
            return
        for z, x, y in self._visible_tiles():
            sx, sy = self._tile_screen_xy(z, x, y)
            image = self._images.get((z, x, y))
            if image is None:
                data = self.tiles.get_cached(z, x, y)
                if data:
                    image = _decode_tile_image(data)
                    if image is not None:
                        self._images[(z, x, y)] = image
                elif (z, x, y) not in self.tiles._failed:
                    self.tiles.fetch_async(z, x, y, self._on_tile_fetched)
            if image is not None:
                self.canvas.create_image(sx, sy, image=image, anchor="nw", tags="tile")
            else:
                self.canvas.create_rectangle(sx, sy, sx + TILE_SIZE, sy + TILE_SIZE,
                                             fill="#e8edf2", outline="#d3dce5", tags="tile")
        # 瓦片是后创建的，会盖住已画好的轨迹/标记：把 overlay 抬到最上层。
        self.canvas.tag_raise("ov")
        # 内存里的瓦片图只留最近在看的：一直拖动地图会攒下几百张
        # PhotoImage（每张约几百 KB），超过上限就把当前看不见的清掉。
        if len(self._images) > 400:
            visible = set(self._visible_tiles())
            for key in [k for k in self._images if k not in visible]:
                del self._images[key]
                if len(self._images) <= 300:
                    break
        if self.tiles._failed and not self._tile_failed_notice:
            self._tile_failed_notice = True
            self.info.set(self.info.get() + "（地图瓦片加载失败，请检查网络；仍可点选位置）")

    def _on_tile_fetched(self, z, x, y, data):
        # 后台线程回调：切回 UI 线程再画；窗口已关掉就不用画了。
        # 注意：tkinter 的 after 从后台线程调偶尔会抛 RuntimeError
        # （main thread is not in main loop），必须接住——瓦片文件已经
        # 落盘，定时重画（_schedule_refresh）会把它显示出来。
        self._tiles_dirty = True
        try:
            if self.top.winfo_exists():
                self.top.after(0, self._redraw_tiles)
        except Exception:  # noqa: BLE001 - 后台线程调 after 偶发失败，定时重画兜底
            pass

    def _schedule_refresh(self):
        """每秒看一次有没有新瓦片到货，有才重画。

        以前是不管有没有新瓦片，每秒都把整张画布删了重画一次，白白耗 CPU；
        现在只有 _on_tile_fetched 置了脏位才重画。拖动/缩放/切换底图走
        _redraw_all，本来就是按需画的，不受影响。
        """
        if not self.top.winfo_exists():
            return
        if self._tiles_dirty:
            self._tiles_dirty = False
            self._redraw_tiles()
        self.top.after(1000, self._schedule_refresh)

    def _redraw_all(self):
        self._redraw_tiles()
        self._redraw_overlay()

    # -- 轨迹与标记 ---------------------------------------------------------
    def _redraw_overlay(self):
        self.canvas.delete("ov")
        # 参考点（校园中心 / 上次起点）：蓝色圆点 + 文字，帮用户找位置。
        rx, ry = self._to_canvas(self.campus_center[0], self.campus_center[1])
        self.canvas.create_oval(rx - 6, ry - 6, rx + 6, ry + 6,
                                fill="#2563eb", outline="#ffffff", width=2, tags="ov")
        self.canvas.create_text(rx + 10, ry - 10, text=self.center_label, anchor="sw",
                                font=("Microsoft YaHei", 9, "bold"), fill="#1e40af", tags="ov")
        if not self.points:
            return
        # 轨迹折线：白底红线，卫星图（深色）上也看得清；再加每个点击点。
        coords = []
        for lat, lng in self.points:
            coords.extend(self._to_canvas(lat, lng))
        if len(self.points) >= 2:
            self.canvas.create_line(*coords, fill="#ffffff", width=6, tags="ov")
            self.canvas.create_line(*coords, fill="#dc2626", width=3, tags="ov")
        for index, (lat, lng) in enumerate(self.points):
            x, y = self._to_canvas(lat, lng)
            color = "#16a34a" if index == 0 else "#dc2626"
            self.canvas.create_oval(x - 5, y - 5, x + 5, y + 5,
                                    fill=color, outline="#ffffff", width=2, tags="ov")
        sx, sy = self._to_canvas(*self.points[0])
        self.canvas.create_text(sx + 10, sy - 10, text="起点", anchor="sw",
                                font=("Microsoft YaHei", 9, "bold"), fill="#15803d", tags="ov")

    def get_laps(self):
        """读圈数输入：非数字或越界时夹到 1~15（不抛错、不卡住）。"""
        try:
            laps = int(float(self.laps_var.get()))
        except (TypeError, ValueError):
            laps = LAPS_DEFAULT
        return max(LAPS_MIN, min(LAPS_MAX, laps))

    def _on_laps_change(self):
        """圈数一改就实时重算总里程和预计用时（同时把输入夹到合法范围）。"""
        laps = self.get_laps()
        if str(laps) != self.laps_var.get():
            self.laps_var.set(str(laps))
        self._refresh_info()

    def _set_info_color(self, color):
        if self.info_label.winfo_exists():
            self.info_label.configure(fg=color)

    def _refresh_info(self):
        # “修改定位”只在有起点、且主界面给了回调时能点：没选起点就没东西可改。
        if hasattr(self, "apply_button") and self.apply_button.winfo_exists():
            self.apply_button.configure(
                state="normal" if (self.points and self.on_apply_location is not None)
                else "disabled")
        if not self.points:
            self.info.set("在地图上点一下选起点。")
            self._set_info_color("#1a202c")
            return
        if len(self.points) == 1:
            lat, lng = self.points[0]
            self.info.set(f"起点已定（{lat:.5f}, {lng:.5f}），继续点画轨迹。")
            self._set_info_color("#1a202c")
            return
        laps = self.get_laps()
        single_m = closed_length_m(self.points)
        total_m = round(single_m * laps, 2)
        minutes = total_m / (1000.0 / (self.pace * 60.0)) / 60.0
        if laps > 1:
            text = (f"单圈 {single_m / 1000:.2f} 公里 × {laps} 圈 = "
                    f"总计 {total_m / 1000:.2f} 公里，预计约 {minutes:.0f} 分钟"
                    f"（配速 {self.pace:.2f} 分/公里）。")
        else:
            text = (f"轨迹 {single_m / 1000:.2f} 公里（含回起点），"
                    f"预计约 {minutes:.0f} 分钟（配速 {self.pace:.2f} 分/公里）。")
        if not (DIST_MIN_M <= total_m <= DIST_MAX_M):
            if total_m < DIST_MIN_M:
                if single_m <= 0:
                    hint = "总计不足 1 公里，请再画长一点。"
                else:
                    need = math.ceil(DIST_MIN_M / single_m)
                    if need <= LAPS_MAX:
                        hint = (f"总计不足 1 公里：把圈数改到 {need} 圈"
                                f"（总计约 {single_m * need / 1000:.2f} 公里）或再画长一点。")
                    else:
                        hint = "单圈太短，就算 15 圈也不到 1 公里，请把圈画大一点。"
            else:
                if single_m > DIST_MAX_M:
                    hint = "单圈已超过 5 公里，请把圈画小一点。"
                else:
                    max_laps = max(1, int(DIST_MAX_M // single_m))
                    hint = (f"总计超过 5 公里：把圈数改到 {max_laps} 圈以内"
                            f"（总计约 {single_m * max_laps / 1000:.2f} 公里）或画短一点。")
            self.info.set(text + hint)
            self._set_info_color("#dc2626")
        else:
            self.info.set(text)
            self._set_info_color("#1a202c")

    # -- 地图里改定位 ---------------------------------------------------------
    def _set_apply_status(self, state, text):
        """改定位状态行的文字和颜色：idle 灰、pending  amber、ok 绿、failed 红。"""
        colors = {"idle": "#64748b", "pending": "#b45309",
                  "ok": "#15803d", "failed": "#dc2626"}
        if self.apply_label.winfo_exists():
            self.apply_info.set(text)
            self.apply_label.configure(fg=colors.get(state, "#1a202c"))

    def _sync_applied_state(self):
        """起点变了就清掉“已改定位”的记录：之前改的是旧起点，点了新起点
        必须再点一次“修改定位”，否则点“确定”会以为定位已经改好了。"""
        if self._applied_point is None:
            return
        if not self.points or self.points[0] != self._applied_point:
            self._applied_point = None
            self._set_apply_status(
                "idle", "起点变了，请再点“修改定位”把定位改到新起点。")

    def _on_apply_location(self):
        """“修改定位”：立刻把手机定位改到当前选好的起点。

        回调（主界面提供）只负责写定点文件、启动/更新保持定位，马上返回；
        真正“起点坐标已设置”的结果稍后才从 worker 日志里回来，这里用
        after 轮询 get_apply_state() 显示出来。失败也在状态行红字显示，
        不悄悄过去——用户要的就是当场看到定位改没改上。
        """
        if not self.points:
            self._set_apply_status("failed", "请先在地图上点一下选起点。")
            return
        if self.on_apply_location is None:
            self._set_apply_status("failed", "当前版本不支持在地图里改定位。")
            return
        lat, lng = self.points[0]
        self._applied_point = None
        self._apply_poll_token += 1
        self._apply_poll_count = 0
        self._set_apply_status(
            "pending", f"正在把定位改到起点（{lat:.5f}, {lng:.5f}）…")
        try:
            ok, message = self.on_apply_location(lat, lng)
        except Exception as error:  # noqa: BLE001 - 回调里的任何异常都要显示出来
            self._set_apply_status("failed", f"修改定位失败：{error}")
            return
        if not ok:
            self._set_apply_status("failed", message or "修改定位失败，请重试。")
            return
        self._applied_point = (lat, lng)
        if self.get_apply_state is None:
            # 没有状态回调就按“已发送”算：主界面日志里能看到设置进度。
            self._set_apply_status(
                "ok", f"定位修改已发送到起点（{lat:.5f}, {lng:.5f}），"
                      "请在手机地图上确认蓝点位置。")
            return
        self._poll_apply_result(self._apply_poll_token)

    def _poll_apply_result(self, token):
        """轮询主界面的保持定位状态，直到“已设置”或“失败”才停。

        窗口关了、或者用户又点了一次“修改定位”（token 变了），就停掉这一轮。
        """
        if not self.top.winfo_exists() or token != self._apply_poll_token:
            return
        if self.get_apply_state is None:
            return
        state, message = self.get_apply_state()
        if state == "ok":
            lat, lng = self._applied_point or self.points[0]
            self._set_apply_status(
                "ok", f"定位已改到起点（{lat:.5f}, {lng:.5f}），"
                      "请在手机地图上确认蓝点位置，对了再点“确定”。")
            return
        if state == "failed":
            self._applied_point = None
            self._set_apply_status(
                "failed", (message or "修改定位失败，请重试。") +
                "（可以调整起点再点“修改定位”，或直接点“确定”重试一次。）")
            return
        # pending：继续等（每 0.5 秒看一次），但最多等 60 秒，
        # 不无限转圈（worker 没回话时明确报失败）。
        self._apply_poll_count = getattr(self, "_apply_poll_count", 0) + 1
        if self._apply_poll_count > 120:
            self._applied_point = None
            self._set_apply_status(
                "failed", "等了 60 秒定位还没改上，请检查手机连接后重试。")
            return
        self.top.after(500, lambda: self._poll_apply_result(token))

    # -- 鼠标交互：点一下是选点，拖动是平移 ----------------------------------
    def _on_press(self, event):
        self._press = (event.x, event.y, False)

    def _on_drag(self, event):
        if self._press is None:
            return
        px, py, _moved = self._press
        if abs(event.x - px) > 5 or abs(event.y - py) > 5:
            self.cx -= event.x - px
            self.cy -= event.y - py
            self._press = (event.x, event.y, True)
            self._redraw_all()

    def _on_release(self, event):
        if self._press is None:
            return
        _px, _py, moved = self._press
        self._press = None
        if moved:
            return
        lat, lng = self._from_canvas(event.x, event.y)
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            return
        self.points.append((lat, lng))
        self._redraw_overlay()
        self._refresh_info()
        self._sync_applied_state()

    def _zoom_at(self, x, y, direction):
        new_zoom = max(MIN_ZOOM, min(MAX_ZOOM, self.zoom + direction))
        if new_zoom == self.zoom:
            return
        lat, lng = self._from_canvas(x, y)
        self.zoom = new_zoom
        wx, wy = project(lat, lng, self.zoom)
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        self.cx, self.cy = wx - x + w / 2.0, wy - y + h / 2.0
        self._images = {}
        self._redraw_all()

    def _on_wheel(self, event):
        direction = 1 if event.delta > 0 else -1
        self._zoom_at(event.x, event.y, direction)

    # -- 按钮 ---------------------------------------------------------------
    def _undo(self):
        if self.points:
            self.points.pop()
            self._redraw_overlay()
            self._refresh_info()
            self._sync_applied_state()

    def _clear(self):
        self.points = []
        self._redraw_overlay()
        self._refresh_info()
        self._sync_applied_state()

    def _recenter(self):
        self.cx, self.cy = project(self.campus_center[0], self.campus_center[1], self.zoom)
        self._redraw_all()

    def _toggle_basemap(self):
        """卫星图 ↔ 街道图切换：换 URL 模板和缓存子目录，内存里的瓦片图清掉重拉。"""
        other = "street" if self.basemap == "satellite" else "satellite"
        self.basemap = other
        self.tiles = TileProvider(basemap=self.basemap)
        self._images = {}
        self._tile_failed_notice = False
        # 按钮文案永远写“切到另一个底图”。
        other_label = TILE_PROVIDERS["street" if self.basemap == "satellite"
                                    else "satellite"]["label"]
        self.basemap_button.configure(text=f"切换到{other_label}")
        self._redraw_all()

    def _on_ok(self):
        # 2.1.2 的教训：点“确定”后主界面保存轨迹抛了 PermissionError，
        # 异常从 tkinter 回调里出来、无窗口应用直接吞掉，用户看到的就是
        # “点确定没有任何反应”。这里的任何异常都要在对话框里红字报出来，
        # 再也不许静默。
        try:
            laps = self.get_laps()
            ok, message, _length_m = validate_custom_points(self.points, self.pace, laps=laps)
            if not ok:
                messagebox.showerror("轨迹不符合要求", message, parent=self.top)
                return
            resampled = resample_points(self.points)
            repeated = repeat_loop_points(resampled, laps)
            # 地图里已经点过“修改定位”且起点没变：保持定位正在跑，点确定后
            # 主界面不用再启动一次；否则主界面按老流程在确定后启动保持定位。
            hold_started = bool(
                self._applied_point is not None and self.points
                and self.points[0] == self._applied_point)
            self.result = {"mode": "custom",
                           "points": repeated,
                           "length_m": closed_length_m(repeated),
                           "laps": laps,
                           "hold_started": hold_started}
            self.top.destroy()
        except Exception as error:  # noqa: BLE001 - 确定时的任何异常都要报出来
            messagebox.showerror("确定失败", f"点确定时出错：{error}", parent=self.top)
            self._set_apply_status("failed", f"确定失败：{error}，请重试。")

    def _on_auto(self):
        self.result = {"mode": "auto"}
        self.top.destroy()

    def _on_cancel(self):
        self.result = None
        self.top.destroy()
