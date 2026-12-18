"""Own the USB RSD tunnel for both developer-image mounting and GPS services."""

import asyncio
import json
import math
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from packaging.version import Version

from session_control import RunStopped, interruptible_sleep, raise_if_stopped
from telemetry import distance_metres, emit

# 推送中断后重连的次数和间隔。
MAX_RUN_ATTEMPTS = 3
RECONNECT_DELAY_S = 3


class SetLocationError(RuntimeError):
    """设置起点坐标失败（超时/重试耗尽）。

    这是定位服务本身的问题，不是连接问题——重连整条链路（隧道、镜像）
    也帮不上忙，所以 worker 遇到它直接报明确错误，不再重试整个连接。
    """


def run_async(coroutine):
    # DTX's SSL-stripping handshake requires a selector loop on Windows.
    factory = asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        return runner.run(coroutine)


async def preparing(awaitable, timeout=None):
    """Allow cancellation while a library call is opening a tunnel or downloading a DDI."""
    task = asyncio.ensure_future(awaitable)
    try:
        async with asyncio.timeout(timeout):
            while not task.done():
                raise_if_stopped()
                await asyncio.wait((task,), timeout=0.1)
            result = await task
            raise_if_stopped()
            return result
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


async def _connect_lockdown(udid=None):
    """按 UDID 连接 lockdown（多设备版）。udid 为 None 时连第一台，
    行为和旧版 driver.connect 一致：等设备出现、等解锁。"""
    import time as _time

    from pymobiledevice3.exceptions import NoDeviceConnectedError
    from pymobiledevice3.lockdown import create_using_usbmux

    deadline = _time.monotonic() + 60
    while True:
        raise_if_stopped()
        try:
            device = await create_using_usbmux(serial=udid)
            break
        except NoDeviceConnectedError as error:
            if _time.monotonic() >= deadline:
                raise RuntimeError(
                    "未检测到 iOS 设备：请用数据线连接设备、解锁屏幕并点击“信任此电脑”。"
                ) from error
            print("未检测到 iOS 设备，正在重试...", flush=True)
            await interruptible_sleep(2)
    while device.all_values.get("PasswordProtected"):
        if _time.monotonic() >= deadline:
            await device.close()
            raise RuntimeError("设备处于锁定状态：请解锁设备后重新开始。")
        print("设备已锁定，等待解锁...", flush=True)
        await interruptible_sleep(2)
        await device.close()
        device = await create_using_usbmux(serial=udid)
    return device


async def list_devices():
    """枚举 USB 连接的 iOS 设备，返回 [{udid, name, version, product}]。
    拿不到名字的设备也列出来（name 用产品型号或 UDID 短码），不让一台
    未信任的设备把整个列表拖垮。"""
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.usbmux import list_devices as usbmux_list

    result = []
    try:
        mux_devices = await usbmux_list()
    except Exception:
        return result
    seen = set()
    for mux in mux_devices:
        udid = getattr(mux, "serial", None)
        if not udid or udid in seen:
            continue
        seen.add(udid)
        info = {"udid": udid, "name": "", "version": "", "product": ""}
        try:
            device = await create_using_usbmux(serial=udid)
            try:
                values = device.all_values or {}
                info["name"] = values.get("DeviceName") or ""
                info["version"] = values.get("ProductVersion") or ""
                info["product"] = values.get("ProductType") or ""
            finally:
                await device.close()
        except Exception:
            pass
        if not info["name"]:
            info["name"] = info["product"] or ("iPhone " + udid[-4:])
        result.append(info)
    return result


async def device_serial(udid=None):
    device = await _connect_lockdown(udid)
    try:
        version = device.product_version
        print(f"设备已连接：iOS {version} / {device.all_values.get('BuildVersion')}", flush=True)
        if Version(version) < Version("17.4"):
            raise RuntimeError("当前 USB 定位通道需要 iOS 17.4 或更新版本。")
        if not await device.get_developer_mode_status():
            raise RuntimeError("请先在 iPhone 的设置 → 隐私与安全性中开启开发者模式。")
        return device.udid
    finally:
        await device.close()


@asynccontextmanager
async def device_tunnel(serial):
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

    tunnel = UserspaceRsdTunnel(serial=serial, remotepairing_fallback=False)
    try:
        rsd = await preparing(tunnel.aopen(), timeout=45)
        if rsd.udid != serial:
            raise RuntimeError("连接的设备发生变化，请重新检查设备。")
        print("USB RSD 隧道已连接（普通权限）", flush=True)
        yield rsd
    finally:
        await tunnel.aclose()


async def check_device(udid=None):
    serial = await device_serial(udid)
    async with device_tunnel(serial):
        print("iPhone 开发者通道已就绪", flush=True)


async def mount_connected(rsd):
    """挂载开发者镜像。返回 True 表示定位服务已就绪、无需挂载。"""
    from pymobiledevice3.exceptions import AlreadyMountedError
    from pymobiledevice3.services.mobile_image_mounter import auto_mount

    if await preparing(developer_services_ready(rsd), timeout=10):
        print("定位开发者服务已就绪，无需重复挂载镜像", flush=True)
        return True
    print("正在挂载开发者镜像...", flush=True)
    try:
        await preparing(auto_mount(rsd))
    except AlreadyMountedError:
        print("开发者镜像已挂载，继续运行", flush=True)
    else:
        print("开发者镜像挂载成功", flush=True)
    return False


async def developer_services_ready(rsd):
    """只查设备服务列表里有没有 DVT，不真的打开它。

    之前这里会真的打开一次 DVT 定位服务，之后定位播放又打开一次；
    第二次打开没有超时也没有日志，卡住就一直静默停在“保持起点定位中”。
    探活只查列表就够了，定位服务只在 location_service 里打开一次。
    """
    from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider

    return DvtProvider.RSD_SERVICE_NAME in rsd.peer_info.get("Services", {})


async def mount_image(udid=None):
    serial = await device_serial(udid)
    async with device_tunnel(serial) as rsd:
        await mount_connected(rsd)


@asynccontextmanager
async def location_service(rsd, timeout_s=30):
    """打开一次 DVT 定位服务（带超时和日志）。

    定位服务在整个任务里只在这里打开一次；超时会明确报错，
    不会再静默卡住。超时只针对“打开”这一步，不影响打开后的长时间运行。
    """
    from run import ios_location

    context = ios_location(rsd)
    print("正在打开定位服务...", flush=True)
    try:
        async with asyncio.timeout(timeout_s):
            location = await context.__aenter__()
    except TimeoutError as error:
        with suppress(Exception):
            await context.__aexit__(None, None, None)
        raise RuntimeError(
            f"打开定位服务超时（{timeout_s} 秒）。请确认 iPhone 已解锁、"
            "开发者模式已开启，拔插一次数据线再试。") from error
    print("定位服务已打开", flush=True)
    try:
        yield location
    finally:
        await context.__aexit__(None, None, None)


async def clear_location(udid=None):
    """连接设备并清除模拟定位，恢复真实定位。

    这是唯一清除模拟定位的地方：跑满、点停止、worker 正常退出时都不自动
    清（2.2.3，run.ios_location 的 finally 不再清），只有用户点了“恢复”
    才走这里。兜底用——上次跑步被强制结束、应用崩溃或电脑休眠时，手机
    会一直停在最后一个模拟位置；下次打开应用点“恢复”就走这里清掉它。
    清失败要明确报错，不能静默说成功（以前靠 ios_location 的 finally
    再清一次兜底，2.2.3 起 finally 不清了，这里必须自己确认成功）。
    """
    async with developer_provider(udid) as rsd, location_service(rsd) as location:
        if not await _clear_stale_location(location):
            raise RuntimeError(
                "清除模拟定位失败，请确认 iPhone 已解锁、数据线没松动，"
                "再点一次“恢复”。")
        print("已恢复真实定位", flush=True)


@asynccontextmanager
async def developer_provider(udid=None):
    serial = await device_serial(udid)
    print("正在准备设备和开发者镜像...", flush=True)
    async with device_tunnel(serial) as rsd:
        if await mount_connected(rsd):
            # 服务已就绪：直接沿用这条隧道，不用再握手一次。
            print("沿用当前设备隧道", flush=True)
            yield rsd
            return
    # 镜像是刚挂上的：重新握手一次，让设备把 DVT 服务刷出来。
    # （第一次握手时 DVT 可能还没启动起来，所以要再连一次。）
    print("镜像刚挂好，重新连接设备隧道...", flush=True)
    async with device_tunnel(serial) as rsd:
        yield rsd


async def run_ios(loc, speed, duration_seconds=None, variation=None,
                elapsed_offset=0.0, udid=None):
    """跑一条路线（--run 模式和断点续跑都走这里）。

    elapsed_offset：断点续跑时传进来、之前已经跑过的时间（秒），进度显示
    的用时从播放开始累计，不从本次重连开始算。
    跑满目标/时长到后不退出服务、不清除定位，进终点保持（_hold_at_finish）：
    定位停在终点，等用户点“停止”/“恢复”才退出——以前这里一返回就退出
    服务清定位，手机瞬间跳回真实位置，小程序弹“定位异常”（2.2.3 修的 bug）。
    """
    from run import follow_route

    # 目标里程（米）。断线重连时按“已推距离”扣掉已跑部分，再把路线
    # 旋转到断点处继续跑——不从头重跑、不跳回起点。
    try:
        target_m = float(variation.get("targetDistance")) if variation else None
    except (TypeError, ValueError):
        target_m = None
    original_loc = loc
    route = original_loc
    pushed_total = 0.0
    run_started = asyncio.get_running_loop().time()
    last_error = None
    for attempt in range(1, MAX_RUN_ATTEMPTS + 1):  # 首次 + 最多 2 次重连
        remaining_target = target_m - pushed_total if target_m is not None else None
        remaining_duration = None
        if duration_seconds is not None:
            remaining_duration = duration_seconds - (
                asyncio.get_running_loop().time() - run_started)
        if attempt > 1:
            # 剩下的里程/时长都快耗尽了：本次基本已跑完，不再重连，
            # 直接按完成处理（手机里已有接近目标的里程）。
            if remaining_target is not None and remaining_target <= 50:
                print(f"已跑 {pushed_total:.0f} 米，接近目标，本次模拟结束", flush=True)
                return
            if remaining_duration is not None and remaining_duration <= 60:
                print("本次模拟时长已到，结束", flush=True)
                return
        var = dict(variation or {})
        if remaining_target is not None:
            var["targetDistance"] = max(0.0, remaining_target)
        proxy = None
        try:
            async with developer_provider(udid) as rsd, location_service(rsd) as loc_sim:
                await _clear_stale_location(loc_sim)
                # 用时偏移：第 1 次就是传进来的已跑时间；重连后还要加上本次
                # run_ios 从入口到现在的墙钟时间（上一轮的播放时间）。
                loop = asyncio.get_running_loop()
                offset = elapsed_offset + (
                    0.0 if attempt == 1 else loop.time() - run_started)
                proxy = _LoggingLocationProxy(
                    loc_sim, distance_offset=pushed_total, elapsed_offset=offset,
                    joyrun=bool((variation or {}).get("joyrunMode")))
                if attempt == 1:
                    print("开始推送路线定位…", flush=True)
                else:
                    print(f"重连成功，从已跑 {pushed_total:.0f} 米处继续推送…",
                          flush=True)
                await follow_route(proxy, route, speed, remaining_duration, var)
                # 跑满/时长到：不退出服务、不清除，进终点保持，等用户点
                # “停止”/“恢复”。_hold_at_finish 只在收到停止信号时抛
                # RunStopped 退出（那时再退出服务，定位仍不清掉）。
                await _hold_at_finish(loc_sim.set, _finish_point(proxy),
                                      proxy.pushed_distance_m, target_m)
                return
        except RunStopped:
            raise
        except Exception as error:  # noqa: BLE001 - 推送/隧道/DVT 报错都进重连
            last_error = error
            if proxy is not None:
                pushed_total = proxy.pushed_distance_m
            print(f"推送中断（第 {attempt}/{MAX_RUN_ATTEMPTS} 次）：{error}", flush=True)
            if attempt < MAX_RUN_ATTEMPTS:
                route = rotate_route(original_loc, pushed_total)
                print(f"已跑 {pushed_total:.0f} 米，{RECONNECT_DELAY_S} 秒后重连定位服务"
                      "并从断点继续…", flush=True)
                await asyncio.sleep(RECONNECT_DELAY_S)
    raise last_error


def rotate_route(loc, distance_m):
    """把路线旋转到沿线 distance_m 米处作为新起点（断线续跑用）。

    返回一个新的 FixedRoute：起点是原路线 distance_m 米处的插值点，
    其后依次是原路线剩余的点，绕回原起点再到插值点之前。几何与
    run.MetricRoute 完全一致：先去相邻重复点、再把起点补到末尾闭合
    （开放路线也一样，MetricRoute 本来就是这样闭合的），所以旋转后
    的路线总长不变，续跑时位置不跳变。
    distance_m <= 0 或超过总长时返回原路线。
    """
    from util.route import FixedRoute

    pts = []
    for point in loc:
        p = (float(point["lat"]), float(point["lng"]))
        if not pts or distance_metres(pts[-1], p) > 0.001:
            pts.append(p)
    if len(pts) < 2:
        return loc
    if distance_metres(pts[0], pts[-1]) >= 0.001:
        pts.append(pts[0])
    total = sum(distance_metres(a, b) for a, b in zip(pts, pts[1:]))
    if total <= 0 or distance_m <= 0 or distance_m >= total:
        return loc
    remaining = distance_m
    for i, (a, b) in enumerate(zip(pts, pts[1:])):
        seg = distance_metres(a, b)
        if remaining <= seg:
            f = remaining / seg if seg > 0 else 0.0
            start = (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)
            rotated = [start] + pts[i + 1:] + pts[1:i + 1]
            out = FixedRoute()
            for lat, lng in rotated:
                out.append({"lat": lat, "lng": lng})
            return out
        remaining -= seg
    return loc


# 真机 GPS 横向摆动：两段正弦叠加，最大约 1.4 米。
WANDER_A1_M = 1.0
WANDER_L1_M = 80.0
WANDER_A2_M = 0.4
WANDER_L2_M = 29.0
WANDER_PHASE2 = 1.3


def _wander_offset_m(distance_m):
    """沿路线进度的平滑横向摆动（米）。

    真机 GPS 的定位本来就有 ±1~2 米的自然漂移，模拟轨迹如果分毫不差
    地贴在折线上，反而像机器画的。摆动只按“已跑距离”取相位，和时间、
    随机数无关——同一条路线每次推的摆动都一样，可复现、可测试。
    摆动很小：理论上里程多算约 0.3%（5 公里约多 17 米），目标里程
    设 5.00 公里时请留一点余量（建议不超过 4.9 公里）。
    """
    return (WANDER_A1_M * math.sin(2 * math.pi * distance_m / WANDER_L1_M)
            + WANDER_A2_M * math.sin(2 * math.pi * distance_m / WANDER_L2_M
                                     + WANDER_PHASE2))


def _apply_wander(latitude, longitude, distance_m, heading):
    """把横向摆动加到坐标上。heading 为 None（第一个点）时不摆动。"""
    if heading is None:
        return latitude, longitude
    lateral = _wander_offset_m(distance_m)
    if abs(lateral) < 1e-9:
        return latitude, longitude
    # 横向单位向量（米制）= (-hy, hx)；再换算回经纬度。
    ox = -heading[1] * lateral
    oy = heading[0] * lateral
    return (latitude + oy / 111320.0,
            longitude + ox / (111320.0 * math.cos(math.radians(latitude))))


# 悦跑圈模式抖动（2.4.5 测试）：横向+纵向两组正弦叠加，合成偏移
# 最大约 2.7 米、随已跑距离平滑变化（0.2 秒推一个点，相邻点偏移
# 变化 <0.3 米，不跳变），像真 GPS 的自然漂移。只改发给手机的坐标，
# 已推里程/进度仍按未抖动的原始坐标算，不受影响。
JOYRUN_LAT_A1_M, JOYRUN_LAT_L1_M = 1.7, 41.0
JOYRUN_LAT_A2_M, JOYRUN_LAT_L2_M, JOYRUN_LAT_PHASE = 0.6, 17.0, 0.9
JOYRUN_ALONG_A1_M, JOYRUN_ALONG_L1_M = 1.1, 53.0
JOYRUN_ALONG_A2_M, JOYRUN_ALONG_L2_M, JOYRUN_ALONG_PHASE = 0.4, 23.0, 2.1


def _joyrun_offset_m(distance_m):
    """悦跑圈模式偏移（纵向, 横向）米，按已跑距离取相位，平滑可复现。"""
    lateral = (JOYRUN_LAT_A1_M * math.sin(2 * math.pi * distance_m / JOYRUN_LAT_L1_M)
               + JOYRUN_LAT_A2_M * math.sin(2 * math.pi * distance_m / JOYRUN_LAT_L2_M
                                            + JOYRUN_LAT_PHASE))
    along = (JOYRUN_ALONG_A1_M * math.sin(2 * math.pi * distance_m / JOYRUN_ALONG_L1_M
                                          + JOYRUN_ALONG_PHASE)
             + JOYRUN_ALONG_A2_M * math.sin(2 * math.pi * distance_m / JOYRUN_ALONG_L2_M))
    return along, lateral


def _apply_joyrun_jitter(latitude, longitude, distance_m, heading):
    """把悦跑圈模式抖动加到坐标上。heading 为 None（第一个点）时不抖。"""
    if heading is None:
        return latitude, longitude
    along, lateral = _joyrun_offset_m(distance_m)
    ox = heading[0] * along - heading[1] * lateral
    oy = heading[1] * along + heading[0] * lateral
    return (latitude + oy / 111320.0,
            longitude + ox / (111320.0 * math.cos(math.radians(latitude))))


def _read_point_file(point_file):
    """读定点文件（界面启动保持定位前写好的 {"revision": 1, ...}），
    返回起点 (lat, lng)。"""
    target = json.loads(Path(point_file).read_text(encoding="utf-8"))
    return (float(target["latitude"]), float(target["longitude"]))


def _make_logged_setter(location, start):
    """给保持定位用的 set 包装：启动时已经设过一次起点，hold 循环里第一
    次遇到同一坐标直接跳过（不走它那个 10 秒 wait_for）；之后起点变化
    再走同一套带日志/超时的设置。

    2.1.0 的教训：定位服务打开后，hold_point 里第一次 set 没有任何日志，
    成功了用户也看不出来，还以为卡住了；而且它那个 10 秒 wait_for 在
    DVT 调用不响应取消时会被拖住，超时也不报错。所以启动时先在这里设，
    hold_point 第一次调用时直接跳过（坐标相同），之后起点变化再走同一套
    带日志/超时的设置（单次 3 秒，塞得进 hold_point 的 10 秒 wait_for）。
    单次 3 秒、最多 2 次：最坏 3+2+3=8 秒，塞得进 hold_point 那个 10 秒
    wait_for——之前是 8 秒×2 次=18 秒，第一下超时后重试还没跑完就被外层
    wait_for 取消，保持定位直接失败。
    """
    skipped = {"done": False}

    async def set_location_logged(latitude, longitude):
        if (not skipped["done"]
                and abs(latitude - start[0]) < 1e-9
                and abs(longitude - start[1]) < 1e-9):
            skipped["done"] = True
            print("起点坐标已设置（启动时），开始保持定位…", flush=True)
            return
        await set_start_location(location.set, latitude, longitude,
                                 attempts=2, timeout_s=3)

    return set_location_logged


async def hold_ios(point_file, udid=None):
    from fixed_location import hold_point

    # 定点文件是启动保持定位前由界面写好的（{"revision": 1, ...}）。
    start = _read_point_file(point_file)
    async with developer_provider(udid) as rsd, location_service(rsd) as location:
        # 先清一次旧模拟定位（上次崩溃可能残留，会让新的 set 不生效）。
        await _clear_stale_location(location)
        # 启动时先把起点坐标设好（分步日志、超时、重试）。
        await set_start_location(location.set, start[0], start[1])
        await hold_point(_make_logged_setter(location, start), point_file)


async def _hold_until_start(set_location, point_file, start_signal_file):
    """保持定位循环（方案 B 的保持阶段）：每 0.2 秒读一次定点文件，
    revision 变了就应用新起点；同时检查开始信号文件——主界面点“开始
    模拟”写信号，这里读到就返回信号里的跑步参数（dict），调用方直接在
    同一个定位服务里转入播放，不停止、不清除、不重连。

    循环体和上游 fixed_location.hold_point 一样（定点文件 polling +
    10 秒 wait_for），只多了一步开始信号检查；上游文件没动，这里复制
    了那几行。没收到信号就一直保持，直到用户点“停止”
    （raise_if_stopped 抛 RunStopped）。
    """
    from app_settings import consume_start_signal
    from fixed_location import validate_point

    revision = 0
    while True:
        raise_if_stopped()
        target = json.loads(Path(point_file).read_text(encoding="utf-8"))
        if target["revision"] > revision:
            point = validate_point(target["latitude"], target["longitude"])
            await asyncio.wait_for(set_location(point["latitude"], point["longitude"]), timeout=10)
            revision = target["revision"]
            emit("point_set", revision=revision, **point)
        payload = consume_start_signal(start_signal_file)
        if payload is not None:
            return payload
        await interruptible_sleep(0.2)


def _run_params_from_payload(payload, fallback):
    """按开始信号里的跑步参数准备路线播放：路线文件（信号里是内置路线名
    或手画轨迹的绝对路径）、配速、目标里程、时长、波动档位。信号里缺了
    哪项就用 CLI 传来的 fallback 补。返回 (loc, speed, duration_seconds, variation)。"""
    import config
    from app_settings import validate_run
    from util.route import load_route

    route_value = payload.get("route") or fallback.get("route")
    route_path = Path(route_value)
    if not route_path.is_absolute():
        route_path = Path(__file__).resolve().parent / route_path
    loc = load_route(route_path)
    # 多设备错开：轨迹平移 + 配速倍率（信号里带，没有就用 CLI fallback）。
    lat_offset = float(payload.get("lat_offset", fallback.get("lat_offset", 0)) or 0)
    lng_offset = float(payload.get("lng_offset", fallback.get("lng_offset", 0)) or 0)
    if lat_offset or lng_offset:
        from util.route import FixedRoute

        shifted = FixedRoute()
        for point in loc:
            shifted.append({"lat": float(point["lat"]) + lat_offset,
                            "lng": float(point["lng"]) + lng_offset})
        loc = shifted
    speed = float(payload.get("speed", fallback.get("speed")))
    speed *= float(payload.get("speed_factor", fallback.get("speed_factor", 1)) or 1)
    minutes = int(payload.get("minutes", fallback.get("minutes", 0)))
    validate_run(speed, minutes)
    distance = float(payload.get("distance", fallback.get("distance", 0)) or 0)
    variation = apply_profile_for_run(getattr(config.config, "speedVariation", {}),
                                      payload.get("profile", fallback.get("profile")))
    if distance:
        variation["targetDistance"] = distance
    if payload.get("joyrun_mode", fallback.get("joyrun_mode")):
        variation["joyrunMode"] = True
    duration = minutes * 60 if minutes > 0 else None
    return loc, speed, duration, variation


def _finish_point(proxy):
    """终点保持用的坐标：优先用实际发给手机的最后一个点（含摆动），
    没有就用原始坐标；一个点都没推过返回 None（那时只等停止信号，不设点）。"""
    point = getattr(proxy, "_last_sent", None) or getattr(proxy, "_last_point", None)
    return point


# 终点保持时每隔多久把定位重设到终点一次（秒）。DVT 模拟定位设一次就
# 保持住，重设只是保险；10 秒一次足够轻，不刷屏。
FINISH_HOLD_REFRESH_S = 10


async def _hold_at_finish(set_location, finish_point, pushed_m, target_m=None):
    """跑满目标/时长到后保持终点定位，直到用户点“停止”/“恢复”。

    以前 follow_route 一返回就退出定位服务、清掉模拟定位，手机定位瞬间
    从终点跳回真实位置，小程序弹“定位异常”（2.2.3 修的 bug）。现在不退
    出服务、不清除：每隔 FINISH_HOLD_REFRESH_S 秒把定位重设到终点一次，
    收到停止信号（用户点“停止”/“恢复”写 stop 标志文件）才抛 RunStopped
    退出——退出服务时也不清除定位，只有显式点“恢复”才清除。
    pushed_m：已推米数（进度显示和文案用）；target_m：目标米数，有就按
    “已跑满”写文案，没有/没跑满就按“本次模拟已结束”写。
    这个函数正常情况下不返回，只通过 RunStopped 退出。
    """
    if target_m is not None and pushed_m >= target_m - 1.0:
        print(f"已跑满 {pushed_m / 1000:.2f} 公里，定位保持在终点，请先在"
              "小程序里结束并上传，再点「恢复」恢复真实定位", flush=True)
    else:
        print(f"本次模拟已结束（已推 {pushed_m / 1000:.2f} 公里），定位保持"
              "在当前位置，请先在小程序里结束并上传，再点「恢复」恢复真实定位",
              flush=True)
    while True:
        raise_if_stopped()
        if finish_point is not None:
            try:
                await _await_coro(set_location(finish_point[0], finish_point[1]),
                                  15, "保持终点定位")
            except RunStopped:
                raise
            except Exception as error:  # noqa: BLE001 - 刷新失败只警告，继续保持
                print(f"保持终点定位失败：{error}，{FINISH_HOLD_REFRESH_S} 秒后重试…",
                      flush=True)
        await interruptible_sleep(FINISH_HOLD_REFRESH_S)


def apply_profile_for_run(variation, profile):
    """worker.run_main 里那套波动档位处理：按档位替换变异系数，目标里程
    由调用方另外填。抽出来让 --run 和 --hold-and-run 共用。"""
    result = dict(variation or {})
    if profile:
        for key in ("cvPercent", "correlationTime", "fatiguePercent", "lapPercent"):
            result.pop(key, None)
        result["profile"] = profile
    return result


async def hold_and_run_ios(point_file, start_signal_file, fallback=None, udid=None):
    """同进程保持 → 跑（方案 B）：同一个 worker 进程、同一个定位服务连接，
    先把定位定在起点并保持（等用户去健悦校园扫脸、点开始跑步），收到开
    始信号后直接转入路线播放，中间不停止、不清除、不重连——定位从头到
    尾不断。2.1.5 的标记文件机制已删掉，这里不需要任何跨进程标记。

    fallback：CLI 传来的默认跑步参数（route/speed/distance/minutes/
    profile），信号里缺了哪项就用它补。
    播放中途推送中断：退出当前服务（2.2.3 起退出服务不再自动清除定位，
    手机停在最后推到的位置），再走 run_ios 从断点继续；用户点
    “停止”不重连、不续跑。
    """
    from run import follow_route

    fallback = dict(fallback or {})
    # 播放开始时间：断点续跑算剩余时长用。必须从播放开始算，不能从
    # 保持定位开始算——保持阶段可能等几分钟（扫脸、切应用），那段时间
    # 不该扣掉播放时长（2.2.1 的 bug：保持 25 分钟后断线续跑，30 分钟
    # 上限会被算成只剩 5 分钟，甚至直接判“时长已到”结束）。
    run_started = None
    payload_received = False  # 信号已收到：之后再报错就是路线/参数问题，重连也修不好
    reconnect_info = None  # (已推米数, 路线, 配速, 剩余时长, variation)
    for attempt in range(1, 4):  # 连接 + 定起点重试 3 次（只覆盖保持阶段）
        try:
            async with developer_provider(udid) as rsd, location_service(rsd) as location:
                # 先清一次旧模拟定位（上次崩溃可能残留，会让新的 set 不生效）。
                await _clear_stale_location(location)
                # 启动时先把起点坐标设好（分步日志、超时、重试）。
                start = _read_point_file(point_file)
                await set_start_location(location.set, start[0], start[1])
                # 保持阶段：在同一个服务里等开始信号。
                payload = await _hold_until_start(
                    _make_logged_setter(location, start), point_file,
                    start_signal_file)
                payload_received = True
                # ---- 播放阶段：同一个服务、同一条定位连接，直接推路线 ----
                print("收到开始信号，开始推送路线定位…", flush=True)
                route, speed, duration, var = _run_params_from_payload(payload, fallback)
                # 多设备错开出发：每台延迟几秒再播放（定位保持在起点不动）。
                start_delay = float(payload.get(
                    "start_delay", fallback.get("start_delay", 0)) or 0)
                if start_delay > 0:
                    print(f"错开出发：等待 {start_delay:.0f} 秒后开始推送…", flush=True)
                    await interruptible_sleep(start_delay)
                proxy = _LoggingLocationProxy(
                    location, joyrun=bool(var.get("joyrunMode")))
                # 从这里开始计时：断点续跑的剩余时长按播放时间算。
                run_started = asyncio.get_running_loop().time()
                try:
                    await follow_route(proxy, route, speed, duration, var)
                    # 跑满/时长到：不退出服务、不清除，进终点保持，等用户点
                    # “停止”/“恢复”。_hold_at_finish 只在收到停止信号时抛
                    # RunStopped 退出（那时再退出服务，定位仍不清掉）。
                    await _hold_at_finish(location.set, _finish_point(proxy),
                                          proxy.pushed_distance_m,
                                          var.get("targetDistance"))
                except RunStopped:
                    raise
                except Exception as error:  # noqa: BLE001 - 推送/隧道/DVT 报错都进重连
                    reconnect_info = (proxy.pushed_distance_m, route, speed,
                                      duration, var, error, proxy.elapsed_seconds)
                    print(f"推送中断：{error}，{RECONNECT_DELAY_S} 秒后重连"
                          "并从断点继续…", flush=True)
                    # 退出当前服务（失败路径），再走断点续跑。
                    break
        except RunStopped:
            raise
        except SetLocationError:
            raise
        except Exception as error:  # noqa: BLE001 - 连接失败重试整条链路
            if reconnect_info is not None:
                raise  # 播放阶段已处理过，不再重试整条连接
            if payload_received:
                raise  # 信号已收到：路线/参数错了，重连修不好，直接报错
            print(f"定位服务连接失败（第 {attempt}/3 次）：{error}", flush=True)
            if attempt < 3:
                print("3 秒后重试…", flush=True)
                await asyncio.sleep(3)
                continue
            raise RuntimeError(f"定位服务连接失败，已重试 3 次：{error}")
    if reconnect_info is not None:
        pushed_total, route, speed, duration, var, _error, elapsed_s = reconnect_info
        await asyncio.sleep(RECONNECT_DELAY_S)
        try:
            target_m = float(var.get("targetDistance"))
        except (TypeError, ValueError):
            target_m = None
        remaining_duration = None
        if duration is not None and run_started is not None:
            remaining_duration = duration - (
                asyncio.get_running_loop().time() - run_started)
        if target_m is not None and target_m - pushed_total <= 50:
            print(f"已跑 {pushed_total:.0f} 米，接近目标，本次模拟结束", flush=True)
            return
        if remaining_duration is not None and remaining_duration <= 60:
            print("本次模拟时长已到，结束", flush=True)
            return
        var2 = dict(var)
        if target_m is not None:
            var2["targetDistance"] = max(0.0, target_m - pushed_total)
        await run_ios(rotate_route(route, pushed_total), speed,
                      remaining_duration, var2, elapsed_offset=elapsed_s, udid=udid)


def _drop_task_exception(task):
    """吃掉被放弃的后台任务的异常，避免“Task exception was never retrieved”。"""
    try:
        if not task.cancelled():
            task.exception()
    except Exception:  # noqa: BLE001 - 后台任务的异常已经在日志里报过了
        pass


async def _await_coro(coro, timeout_s, what):
    """等一个 DVT 调用完成，带超时；超时后直接放弃，不等它取消。

    不能用 asyncio.wait_for：它超时后会等任务真正取消才返回，而 DVT 调用
    可能不响应取消，那样 wait_for 自己也会一直挂着——这正是“定位服务已
    打开”然后半天没反应、“模拟中”但手机位置不动的另一半原因。
    asyncio.wait 超时只返回，不等取消；被放弃的任务在后台跑完，异常由
    _drop_task_exception 吃掉。每 0.5 秒检查一次停止标志，点“停止”能立刻响应。
    """
    task = asyncio.ensure_future(coro)
    # 创建时就挂上兜底：无论正常返回、超时放弃还是中途停止，任务的异常
    # 都有人取回，不会报“Task exception was never retrieved”。
    task.add_done_callback(_drop_task_exception)
    deadline = asyncio.get_running_loop().time() + timeout_s
    try:
        while True:
            raise_if_stopped()
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            done, _pending = await asyncio.wait((task,), timeout=min(0.5, remaining))
            if task in done:
                return task.result()
        task.cancel()
        raise TimeoutError(f"{what}超时（{timeout_s} 秒）")
    except asyncio.CancelledError:
        task.cancel()
        raise


async def _clear_stale_location(location, timeout_s=10):
    """开始前先清一次旧模拟定位（上次崩溃/强制结束可能残留）。

    返回 True 表示清成功，False 表示清失败。开始前清失败也不拦路：
    记一行警告，继续尝试设置——set 本身有超时和重试兜底。恢复流程
    （clear_location）会检查返回值，失败就明确报错。
    """
    print("正在清除旧模拟定位…", flush=True)
    try:
        await _await_coro(location.clear(), timeout_s, "清除旧模拟定位")
    except RunStopped:
        raise
    except Exception as error:  # noqa: BLE001 - 清失败只警告，不拦路
        print(f"清除旧模拟定位失败（{error}），继续尝试设置起点", flush=True)
        return False
    print("旧模拟定位已清除", flush=True)
    return True


async def set_start_location(set_location, lat, lng, attempts=3, timeout_s=30):
    """设置起点坐标：每一步都写日志，超时重试，耗尽后报明确错误。

    2.1.0 之前这里没有任何日志：定位服务打开后，set 成功了用户也看不到，
    状态栏一直停在“保持起点定位中”，看着就像卡住了。
    """
    last_error = None
    for attempt in range(1, attempts + 1):
        print(f"正在设置起点坐标（{lat:.5f}, {lng:.5f}）…（第 {attempt}/{attempts} 次）",
              flush=True)
        try:
            await _await_coro(set_location(lat, lng), timeout_s,
                              f"设置起点坐标（{lat:.5f}, {lng:.5f}）")
        except RunStopped:
            raise
        except Exception as error:  # noqa: BLE001 - 超时和 DVT 报错都进重试
            last_error = error
            print(f"设置起点坐标失败（第 {attempt}/{attempts} 次）：{error}", flush=True)
            if attempt < attempts:
                raise_if_stopped()
                print("2 秒后重试…", flush=True)
                await asyncio.sleep(2)
            continue
        print(f"起点坐标已设置（{lat:.5f}, {lng:.5f}），定位已固定在起点", flush=True)
        return
    raise SetLocationError(
        f"设置起点坐标失败，已重试 {attempts} 次：{last_error}。"
        "请确认 iPhone 已解锁、开发者模式已开启，拔插一次数据线再试。")


class _LoggingLocationProxy:
    """包一层路线推送：每次 set 都带超时、重试和日志。

    2.1.1 的教训：follow_route（run.py，上游文件不能改）调 loc_sim.set
    没有任何超时和日志——DVT set 一旦不返回，播放就静默卡住：界面显示
    “模拟中”、速度波动也打出来了，但手机位置根本不动（健悦校园 39 秒
    还是 0.00 公里）。这里在外层包住 set：第一个点和每 10 个点记一行
    日志（含经纬度），超时重试、耗尽后报明确错误，不再静默跑着。
    推送间隔是 0.2 秒，每 10 个点打一行正好每 2 秒一行，不刷屏。

    2.1.4 补了三样东西：
    - 推送健康监测：每个 set 计耗时，慢了就明确警告（电脑推点正常
      但手机不动时，至少能从日志里看出隧道/服务是不是在变慢）。
    - 已推位移（pushed_distance_m）：断线重连时用来算还剩多少、路线
      该从哪续——用未加摆动的原始坐标算，和路线进度一致。
    - 平滑横向摆动：真机 GPS 本来就有 ±1~2 米的自然漂移，模拟轨迹
      如果分毫不差地贴在折线上，反而像机器画的；摆动只加横向、不改
      前进方向，最大约 1.4 米，里程多算约 0.3%。
    """

    LOG_EVERY_N = 10
    # 单次 set 超过 5 秒算“很慢”；连续 5 次超过 2 秒算“持续变慢”。
    SLOW_SET_S = 5.0
    SLOW_STREAK_S = 2.0
    SLOW_STREAK_N = 5

    def __init__(self, provider, timeout_s=15, attempts=2, distance_offset=0.0,
                 elapsed_offset=0.0, joyrun=False):
        # 悦跑圈模式：发给手机的坐标加 ±2~3 米平滑抖动；关时走原来的
        # 横向摆动，行为与旧版一致。
        self._joyrun = bool(joyrun)
        self._provider = provider
        self._timeout_s = timeout_s
        self._attempts = attempts
        self._count = 0
        self._last_point = None
        # 最后一次实际发给手机的坐标（含摆动）：跑满后终点保持就重设这个点，
        # 和手机当前收到的位置分毫不差，不会跳变。
        self._last_sent = None
        # 已用时间偏移（秒）：断点续跑时传进来、之前已经跑过的时间，进度
        # 显示的用时从播放开始累计，不从本次重连开始算。
        self._elapsed_offset = float(elapsed_offset or 0.0)
        self._slow_streak = 0
        self._first_set_time = None
        self.elapsed_seconds = 0.0
        self.pushed_distance_m = float(distance_offset)

    def __getattr__(self, name):
        return getattr(self._provider, name)

    async def set(self, latitude, longitude):
        self._count += 1
        loop = asyncio.get_running_loop()
        now = loop.time()
        if self._first_set_time is None:
            self._first_set_time = now
        self.elapsed_seconds = (now - self._first_set_time) + self._elapsed_offset
        # 累计已推位移：用未加摆动的原始坐标算，和路线进度一致。
        if self._last_point is not None:
            self.pushed_distance_m += distance_metres(
                self._last_point, (latitude, longitude))
        heading = self._heading_to(latitude, longitude)
        self._last_point = (latitude, longitude)
        if self._joyrun:
            w_lat, w_lng = _apply_joyrun_jitter(latitude, longitude,
                                                self.pushed_distance_m, heading)
        else:
            w_lat, w_lng = _apply_wander(latitude, longitude,
                                         self.pushed_distance_m, heading)
        started = loop.time()
        last_error = None
        for attempt in range(1, self._attempts + 1):
            try:
                await _await_coro(
                    self._provider.set(w_lat, w_lng), self._timeout_s,
                    f"推送定位点（{w_lat:.5f}, {w_lng:.5f}）")
                break
            except RunStopped:
                raise
            except Exception as error:  # noqa: BLE001 - 超时和 DVT 报错都进重试
                last_error = error
                if attempt < self._attempts:
                    print(f"推送定位点失败（第 {attempt}/{self._attempts} 次）：{error}，"
                          "重试…", flush=True)
                    continue
                raise SetLocationError(
                    f"推送定位点失败，已重试 {self._attempts} 次：{last_error}。"
                    "手机收不到模拟定位，请确认 iPhone 已解锁、数据线没松动，"
                    "拔插一次数据线再试。") from error
        self._last_sent = (w_lat, w_lng)
        self._note_latency(loop.time() - started)
        log_every = 50 if self._joyrun else self.LOG_EVERY_N
        if self._count == 1 or self._count % log_every == 0:
            print(f"正在推送第 {self._count} 个定位点"
                  f"（{w_lat:.5f}, {w_lng:.5f}）", flush=True)
        if self._count % log_every == 0:
            # 实时进度（主界面解析这行更新进度显示）：已推米数和已用秒数
            # 都是 worker 真实推过的数据，不是猜的。5Hz 推点，每 10 个点
            # 正好每 2 秒一行。
            print(f"进度：已推 {self.pushed_distance_m:.0f} 米，"
                  f"用时 {self.elapsed_seconds:.0f} 秒", flush=True)

    def _heading_to(self, latitude, longitude):
        """上一个点 → 当前点的行进方向（米制单位向量），算不出返回 None。"""
        if self._last_point is None:
            return None
        dlat = latitude - self._last_point[0]
        dlng = longitude - self._last_point[1]
        mx = dlng * 111320.0 * math.cos(math.radians(latitude))
        my = dlat * 111320.0
        n = math.hypot(mx, my)
        if n < 1e-9:
            return None
        return (mx / n, my / n)

    def _note_latency(self, seconds):
        """记一次 set 的耗时，慢了就警告。"""
        if seconds > self.SLOW_SET_S:
            print(f"警告：推送定位点很慢（{seconds:.1f} 秒）——手机可能收不到"
                  "位置，请检查数据线是否松动、保持 iPhone 亮屏。", flush=True)
        if seconds > self.SLOW_STREAK_S:
            self._slow_streak += 1
            if self._slow_streak >= self.SLOW_STREAK_N:
                print("警告：连续多个定位点推送都很慢（>2 秒）——USB 隧道或"
                      "定位服务可能不稳，跑步可能随时中断。", flush=True)
                self._slow_streak = 0
        else:
            self._slow_streak = 0
