# -*- coding: utf-8 -*-
"""快乐跑步 · 健悦校园内置路线（重庆交通大学科学城校区）。

路线由 campus-run/gpx_run.py 生成，转成 RealRun 的 GeoJSON LineString。
坐标是 WGS84（GeoJSON 由 load_route 以 FixedRoute 读出，不做 BD-09 转换）。

健悦校园规则（2026-09-15 ~ 2026-12-25，学期目标 50 公里）：
  单次时长 ≤150 分钟；单次配速 4~15 分/公里；单次里程 1~5 公里。
本模块的每条路线都已按此规则核对过（距离/配速/时长见下表）。
用户已完成 2.79 公里，还差 47.21 公里；下面 10 次共 47.40 公里。
"""

import math

# 每条：文件、日期、显示标签、目标里程（米）、平均配速（分/公里）、预计时长（秒）
CAMPUS_RUNS = [
    {"file": "campus-1211.geojson", "date": "2026-12-11", "label": "12-11 第1次 · 5.0km",
     "distance_m": 4956, "pace_min_km": 7.21, "duration_s": 2160},
    {"file": "campus-1212.geojson", "date": "2026-12-12", "label": "12-12 第2次 · 4.5km",
     "distance_m": 4458, "pace_min_km": 7.24, "duration_s": 1951},
    {"file": "campus-1213.geojson", "date": "2026-12-13", "label": "12-13 第3次 · 5.0km",
     "distance_m": 4949, "pace_min_km": 7.02, "duration_s": 2103},
    {"file": "campus-1214.geojson", "date": "2026-12-14", "label": "12-14 第4次 · 4.5km",
     "distance_m": 4455, "pace_min_km": 6.92, "duration_s": 1865},
    {"file": "campus-1215.geojson", "date": "2026-12-15", "label": "12-15 第5次 · 5.0km",
     "distance_m": 4950, "pace_min_km": 6.37, "duration_s": 1907},
    {"file": "campus-1216.geojson", "date": "2026-12-16", "label": "12-16 第6次 · 4.5km",
     "distance_m": 4458, "pace_min_km": 6.69, "duration_s": 1803},
    {"file": "campus-1217.geojson", "date": "2026-12-17", "label": "12-17 第7次 · 5.0km",
     "distance_m": 4953, "pace_min_km": 6.44, "duration_s": 1927},
    {"file": "campus-1218.geojson", "date": "2026-12-18", "label": "12-18 第8次 · 4.5km",
     "distance_m": 4452, "pace_min_km": 6.63, "duration_s": 1786},
    {"file": "campus-1219.geojson", "date": "2026-12-19", "label": "12-19 第9次 · 5.0km",
     "distance_m": 4950, "pace_min_km": 7.74, "duration_s": 2317},
    {"file": "campus-1220.geojson", "date": "2026-12-20", "label": "12-20 第10次 · 4.5km",
     "distance_m": 4456, "pace_min_km": 7.35, "duration_s": 1980},
]

# 1 公里测试路线：先用它验证整套流程能走通，再跑正式的。
TEST_RUN = {"file": "campus-test-1km.geojson", "date": "test",
            "label": "测试 · 1.1km（先跑这个验证流程）",
            "distance_m": 1082, "pace_min_km": 6.37, "duration_s": 417}

ALL_RUNS = [TEST_RUN] + CAMPUS_RUNS

# 校区中心（科学城校区），路线都绕着它走。起点在环路东侧，距中心约 320 米。
CAMPUS_CENTER = {"lat": 29.42343, "lng": 106.31295}

# 健悦校园有效范围
PACE_MIN = 4.0    # 分/公里
PACE_MAX = 15.0   # 分/公里
DIST_MIN_M = 1000
DIST_MAX_M = 5000
DURATION_MAX_S = 150 * 60


def pace_to_speed(pace_min_km):
    """配速（分/公里）换算成速度（米/秒）。

    配速 0 或负数以前会在这里抛 ZeroDivisionError，调用方没接住就从
    tkinter 回调里静默消失（比如配速填 0 再点“检查设备”就没反应）；
    现在报 ValueError，调用方按配置错误正常提示。
    """
    pace = float(pace_min_km)
    if not math.isfinite(pace) or pace <= 0:
        raise ValueError("配速必须大于 0。")
    return 1000.0 / (pace * 60.0)


def pick_route_for_distance(target_m):
    """按目标里程自动挑一条路线。

    优先挑刚好够长的那条（长度 >= 目标且最短）；没有够长的就挑最长的那条
    （路线会循环播放，跑满目标就停，所以目标比路线略长也没问题）。
    """
    target = float(target_m)
    long_enough = [run for run in ALL_RUNS if run["distance_m"] >= target]
    if long_enough:
        return min(long_enough, key=lambda run: run["distance_m"])
    return max(ALL_RUNS, key=lambda run: run["distance_m"])


def speed_to_pace(speed_m_s):
    """速度（米/秒）换算成配速（分/公里）。"""
    speed = float(speed_m_s)
    if not math.isfinite(speed) or speed <= 0:
        raise ValueError("速度必须大于 0。")
    return 1000.0 / speed / 60.0


def validate_campus_run(distance_m, pace_min_km):
    """按健悦校园规则校验一次跑步。返回 (是否有效, 提示信息)。"""
    distance_m = float(distance_m)
    # 配速先按 2 位小数取整，避免速度↔配速换算的浮点误差把 4.00 判成 3.9999…
    pace_min_km = round(float(pace_min_km), 2)
    if not (DIST_MIN_M <= distance_m <= DIST_MAX_M):
        return False, f"里程 {distance_m / 1000:.2f} 公里超出有效范围（1~5 公里），这次跑了也白跑。"
    if not (PACE_MIN <= pace_min_km <= PACE_MAX):
        return False, f"配速 {pace_min_km:.2f} 分/公里超出有效范围（4~15 分/公里），请调到 4~15 之间。"
    duration_s = distance_m / pace_to_speed(pace_min_km)
    if duration_s > DURATION_MAX_S:
        return False, f"预计用时 {duration_s / 60:.0f} 分钟超过 150 分钟上限，请加快配速或缩短里程。"
    return True, (f"符合健悦校园规则：{distance_m / 1000:.2f} 公里，"
                   f"配速 {pace_min_km:.2f} 分/公里，预计 {duration_s / 60:.0f} 分钟。")


# 手画轨迹的路线文件（运行时生成，不在内置路线里；跑一次画一次）。
CUSTOM_ROUTE_FILE = "custom-route.geojson"
# 运行时注册的手画轨迹（只在本次运行有效，不进 ALL_RUNS——自动挑路线只挑内置路线）。
CUSTOM_RUNS = {}


def register_custom_route(distance_m, path=None):
    """把手画轨迹注册为一条可用路线（仅本次运行）。返回路线字典。

    path：轨迹文件的实际保存位置（2.1.3 起是用户数据目录下的绝对路径，
    不再是安装目录）。"file" 存的就是这个路径——worker 收到 --route
    绝对路径时直接读它（pathlib 拼绝对路径会丢掉左边的安装目录），
    validate_campus_settings 也按这个键在 CUSTOM_RUNS 里找得到。
    不传 path 时沿用老的文件名（兼容旧单测）。
    """
    file_value = str(path) if path is not None else CUSTOM_ROUTE_FILE
    run = {"file": file_value, "date": "custom", "label": "手画轨迹",
           "distance_m": int(round(float(distance_m))), "pace_min_km": 7.0,
           "duration_s": 0}
    CUSTOM_RUNS[file_value] = run
    return run


def find_run(route_file):
    """按文件名找路线：先找内置路线，再找运行时注册的手画轨迹。"""
    for run in ALL_RUNS:
        if run["file"] == route_file:
            return run
    return CUSTOM_RUNS.get(route_file)


def route_start(path):
    """读 GeoJSON 路线文件的第一个坐标点（起点），返回 (lat, lng)。"""
    import json
    from pathlib import Path
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    lng, lat = data["geometry"]["coordinates"][0]
    return float(lat), float(lng)
