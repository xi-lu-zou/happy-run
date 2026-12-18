"""Keep user preferences outside the installation directory."""

import json
import math
import os
import tempfile
import time
from pathlib import Path

from campus_runs import ALL_RUNS, CUSTOM_ROUTE_FILE, validate_campus_run

DEFAULTS = {
    "backend": "ios",
    "route": "campus-1211.geojson",
    "distance_km": "5",  # 目标里程（公里），1~5，用户直接填。
    "speed": "2.3119",  # 7.21 分/公里（12-11 第 1 次的配速）。
    "minutes": "0",  # 0 表示仅按目标里程停止（健悦校园按里程计分）。
    "profile": "recreational",
    "push_interval": "1",  # 推点间隔时间（秒，2.4.8）：默认 1=原健悦校园推法（含横向摆动）；填 10 即 10 秒一个点、坐标原样。
    "serial": "",
    "avd": "",
    "sdk": "",
    "app": "tyys",
    "last_lat": "",  # 上次用过的起点纬度（地图下次打开时居中到这里）。
    "last_lng": "",  # 上次用过的起点经度。
    "android_home": "",
    "android_gpu": "auto",
    "scrcpy": "",
    "login_tyys": "",
    "login_ding": "",
}
# 快乐跑步内置路线：1 条测试路线 + 10 条校园路线（12-11 ~ 12-20）。
ROUTES = tuple(run["file"] for run in ALL_RUNS)
RUN_BY_FILE = {run["file"]: run for run in ALL_RUNS}


def data_dir() -> Path:
    override = os.environ.get("IOSREALRUN_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / ".local" / "share") / "iOSRealRun"


def custom_route_path() -> Path:
    """手画轨迹的保存位置：用户数据目录（不是安装目录）。

    2.1.2 之前写在安装目录（BASE_DIR / custom-route.geojson），而安装目录
    是 Program Files，普通用户没有写权限——点“确定”保存轨迹时抛
    PermissionError，又被 tkinter 静默吞掉（冻结应用是无窗口模式），用户
    看到的就是“点确定没有任何反应”。改到 LOCALAPPDATA 下的数据目录，
    和设置文件放一起，普通用户一定能写。
    """
    return data_dir() / CUSTOM_ROUTE_FILE


# 同进程保持 → 跑的开始信号（方案 B，2.2.0）：主界面点“开始模拟”时写一
# 个信号文件，正在保持定位的 worker 读到就直接转入路线播放——同一个进
# 程、同一个定位服务连接，中间不停止、不清除、不重连，定位全程不断。
# 信号里带本次跑步参数（路线、配速、里程、时长、波动档位），worker 按它跑。
# 10 分钟过期（防残留信号误触发），读到就删掉（只触发一次）。
START_SIGNAL_TTL_S = 600


def write_start_signal(path, payload) -> bool:
    """写开始信号文件。payload: {"route", "speed", "distance", "minutes",
    "profile"}。写失败返回 False（调用方提示用户重试），不抛错。"""
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        data = dict(payload or {})
        data["created"] = time.time()
        fd, temporary = tempfile.mkstemp(prefix="start-run-", suffix=".tmp",
                                         dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(data, ensure_ascii=False))
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
    except (OSError, TypeError, ValueError):
        return False
    return True


PUSH_INTERVAL_DEFAULT = 1.0
PUSH_INTERVAL_MIN = 0.05
PUSH_INTERVAL_MAX = 30.0
# 旧名别名（2.4.7 及以前的内部调用/旧信号兼容）。
JOYRUN_INTERVAL_DEFAULT = 0.1
JOYRUN_INTERVAL_MIN = PUSH_INTERVAL_MIN
JOYRUN_INTERVAL_MAX = PUSH_INTERVAL_MAX


def parse_push_interval(value):
    """校验推点间隔时间（秒）：数字、0.05~30，非法抛 ValueError 带中文提示。"""
    try:
        interval = float(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError("推点间隔时间请填数字（秒），比如 1、5、10。") from None
    if not math.isfinite(interval) or not PUSH_INTERVAL_MIN <= interval <= PUSH_INTERVAL_MAX:
        raise ValueError(
            f"推点间隔时间要在 {PUSH_INTERVAL_MIN}~{PUSH_INTERVAL_MAX:g} 秒之间，"
            "比如 1、5、10。")
    return interval


parse_joyrun_interval = parse_push_interval


def resolve_push_interval(data, fallback=None):
    """从开始信号/参数 dict 解析推点间隔（秒）。

    新字段 push_interval 优先；旧信号（joyrun_mode + joyrun_interval）按
    旧逻辑换算：开=该间隔、关=1.0。缺失/非法回 fallback（再缺回默认 1.0），
    不让整次开始作废。
    """
    data = data or {}
    if "push_interval" in data:
        try:
            return parse_push_interval(data["push_interval"])
        except ValueError:
            pass
    elif "joyrun_mode" in data:
        if data.get("joyrun_mode"):
            try:
                return parse_push_interval(
                    data.get("joyrun_interval", JOYRUN_INTERVAL_DEFAULT))
            except ValueError:
                return JOYRUN_INTERVAL_DEFAULT
        return PUSH_INTERVAL_DEFAULT
    if fallback is not None:
        try:
            return parse_push_interval(fallback)
        except ValueError:
            pass
    return PUSH_INTERVAL_DEFAULT


def consume_start_signal(path):
    """读开始信号：没有、损坏、过期（超 10 分钟）、缺关键字段都返回 None
    （并清掉残留文件）。新鲜的返回 payload dict，并删掉文件（只触发一次）。
    删不掉时把内容改写成过期时间戳，保证下次不再重复触发。"""
    target = Path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        created = float(data["created"])
        route = data["route"]
        speed = float(data["speed"])
        distance = float(data["distance"])
        minutes = int(data["minutes"])
        profile = str(data["profile"])
        # 多设备错开参数必须带回来：以前这里丢掉，正常流程（保持→开始）
        # 多台轨迹完全重合、同时出发，自动错开没生效（2.4.4 修）。
        # 推点间隔：新信号带 push_interval；旧信号按旧开关逻辑换算。
        push_interval = resolve_push_interval(data)
        lat_offset = float(data.get("lat_offset", 0.0))
        lng_offset = float(data.get("lng_offset", 0.0))
        speed_factor = float(data.get("speed_factor", 1.0))
        start_delay = float(data.get("start_delay", 0.0))
    except (OSError, ValueError, TypeError, KeyError):
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    age = time.time() - created
    if (not math.isfinite(age) or age < -60 or age > START_SIGNAL_TTL_S
            or not isinstance(route, str) or not route
            or not math.isfinite(speed) or speed <= 0
            or not math.isfinite(distance) or not 0 < distance <= 20000
            or minutes < 0 or not profile
            or not all(math.isfinite(v) for v in
                       (lat_offset, lng_offset, speed_factor, start_delay))
            or abs(lat_offset) > 0.01 or abs(lng_offset) > 0.01
            or not 0.5 <= speed_factor <= 1.5
            or not 0 <= start_delay <= 120):
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    try:
        target.unlink()
    except OSError:
        try:
            target.write_text(json.dumps({"created": 0}, ensure_ascii=False),
                              encoding="utf-8")
        except OSError:
            pass
    return {"route": route, "speed": speed, "distance": distance,
            "minutes": minutes, "profile": profile,
            "push_interval": push_interval,
            "lat_offset": lat_offset, "lng_offset": lng_offset,
            "speed_factor": speed_factor, "start_delay": start_delay}


def validate_run(speed, minutes):
    speed, minutes = float(speed), int(minutes)
    if not math.isfinite(speed) or not 0.1 <= speed <= 100 or minutes < 0:
        raise ValueError("速度范围为 0.1–100 m/s，时长必须是非负整数。")
    return speed, minutes


def validate_campus_settings(route_file, speed_m_s, minutes, distance_m=None):
    """按健悦校园规则校验一次跑步设置。

    route_file：内置路线文件名；speed_m_s：速度（米/秒）；
    minutes：时长上限（分钟），0 表示仅按目标里程停止；
    distance_m：本次目标里程（米）。不传时用路线自带的目标里程；
    传了就以目标里程为准校验（路线文件只是提供轨迹，实际跑的是目标里程）。
    返回 (是否有效, 提示信息)。里程取路线自带的目标里程，配速由速度换算。
    """
    from campus_runs import find_run, pace_to_speed, speed_to_pace
    run = find_run(route_file)
    if run is None:
        raise ValueError(f"找不到路线：{route_file}")
    pace = speed_to_pace(speed_m_s)
    dist = float(distance_m) if distance_m is not None else run["distance_m"]
    ok, message = validate_campus_run(dist, pace)
    if not ok:
        return False, message
    # 时长是输入框里直接读的字符串：用户手输了 "abc" 以前会在 int() 这里
    # 抛 ValueError，refresh_run_info 没接住就静默消失；现在返回提示，
    # 不抛。负数也一样拦下来（worker 的 validate_run 也会拦，但界面先拦
    # 一步，提示更清楚）。
    try:
        minutes_int = int(minutes)
    except (TypeError, ValueError):
        return False, "时长请填整数分钟。"
    if minutes_int < 0:
        return False, "时长不能为负数。"
    if minutes_int > 0:
        # 有时长上限时，跑满目标里程所需时间不能超过它
        need_s = dist / pace_to_speed(pace)
        if need_s > minutes_int * 60:
            return False, (f"按配速 {pace:.2f} 分/公里跑完 {dist / 1000:.2f} 公里"
                           f"需要约 {need_s / 60:.0f} 分钟，超过了设定的 {minutes_int} 分钟上限。")
    return True, message


def load_settings(path=None):
    result = dict(DEFAULTS)
    try:
        saved = json.loads((Path(path) if path else data_dir() / "settings.json").read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            return result
        result.update({key: value for key, value in saved.items() if key in DEFAULTS and isinstance(value, str)})
        # 旧设置迁移（2.4.8 前）：旧间隔是用户填过的（开关开着，或填了非
        # 默认 0.1 的值如 10.0）就保留为新推点间隔；没动过则用默认 1 秒。
        if "push_interval" not in saved:
            old_mode = saved.get("joyrun_mode") == "1"
            old_interval = saved.get("joyrun_interval")
            if old_interval is not None and (old_mode or old_interval != "0.1"):
                try:
                    result["push_interval"] = str(parse_push_interval(old_interval))
                except ValueError:
                    pass
        validate_run(result["speed"], result["minutes"])
    except (OSError, ValueError, TypeError, OverflowError):
        return dict(DEFAULTS)
    if result["backend"] not in ("ios", "android"):
        result["backend"] = DEFAULTS["backend"]
    if result["route"] not in ROUTES:
        result["route"] = DEFAULTS["route"]
    if result["profile"] not in ("constant", "steady", "recreational", "variable"):
        result["profile"] = DEFAULTS["profile"]
    try:
        parse_push_interval(result["push_interval"])
    except ValueError:
        result["push_interval"] = DEFAULTS["push_interval"]
    if result["android_gpu"] not in ("auto", "host", "swiftshader"):
        result["android_gpu"] = DEFAULTS["android_gpu"]
    return result


def save_settings(settings, path=None):
    target = Path(path) if path else data_dir() / "settings.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    saved = {key: str(settings.get(key, default)) for key, default in DEFAULTS.items()}
    # 坏间隔绝不落盘：非法就存默认值（界面层会先拦截并提示，这里是兜底）。
    try:
        parse_push_interval(saved["push_interval"])
    except ValueError:
        saved["push_interval"] = DEFAULTS["push_interval"]
    fd, temporary = tempfile.mkstemp(prefix="settings-", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(saved, handle, ensure_ascii=False, indent=2)
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)
