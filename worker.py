import argparse
import asyncio
import multiprocessing
import os
import sys
import time
from pathlib import Path

from app_info import APP_VERSION
from app_settings import DEFAULTS, parse_push_interval, validate_run
from session_control import RunStopped, raise_if_stopped


def apply_profile(variation, profile):
    from ios_session import apply_profile_for_run

    return apply_profile_for_run(variation, profile)


async def check_device(udid=None):
    from ios_session import check_device as check_ios
    await check_ios(udid)


async def mount_image(udid=None):
    from ios_session import mount_image as mount_ios
    await mount_ios(udid)


def shift_route(loc, lat_offset, lng_offset):
    """多设备轨迹平移：整条路线平移 (lat_offset, lng_offset) 度，
    每台设备偏移不同，避免多台轨迹完全重合。"""
    if not lat_offset and not lng_offset:
        return loc
    from util.route import FixedRoute

    out = FixedRoute()
    for point in loc:
        out.append({"lat": float(point["lat"]) + lat_offset,
                    "lng": float(point["lng"]) + lng_offset})
    return out


async def start_tunnel():
    from pymobiledevice3.cli.lockdown import async_cli_start_tunnel
    from pymobiledevice3.lockdown import create_using_usbmux

    await async_cli_start_tunnel(await create_using_usbmux(), script_mode=True)


def _args_push_interval(args):
    """CLI 推点间隔：新参数 --push-interval；旧 --joyrun-mode 开时用旧间隔。"""
    if getattr(args, "joyrun_mode", False):
        return parse_push_interval(getattr(args, "joyrun_interval", 0.1))
    return parse_push_interval(getattr(args, "push_interval", 1.0))


def run_main(args):
    import config
    from ios_session import run_async, run_ios
    from util.route import load_route

    route_path = (Path(__file__).resolve().parent / args.route).resolve()
    loc = shift_route(load_route(route_path), args.lat_offset, args.lng_offset)
    variation = apply_profile(getattr(config.config, "speedVariation", {}), args.profile)
    # 快乐跑步：按本次的目标里程跑（米）。不传则用 config.yaml 里的 targetDistance。
    if getattr(args, "distance", 0):
        variation["targetDistance"] = float(args.distance)
    variation["pushInterval"] = _args_push_interval(args)
    duration = args.minutes * 60 if args.minutes > 0 else None
    if args.start_delay > 0:
        time.sleep(args.start_delay)
    run_async(run_ios(loc, args.speed * args.speed_factor, duration, variation,
                      udid=args.udid or None))


async def android_action(args):
    from android_emulator import AndroidEmulator, run_android

    device = AndroidEmulator(args.sdk or None, args.serial or None)
    if args.list_android:
        devices = await asyncio.to_thread(device.devices)
        print("Android 模拟器：" + ("、".join(f"{serial} ({state})" for serial, state in devices) or "无"), flush=True)
        try:
            print("可用 AVD：" + ("、".join(await asyncio.to_thread(device.avds)) or "无，请先创建虚拟设备"), flush=True)
        except RuntimeError as error:
            print(str(error), flush=True)
    elif args.start_emulator:
        from android_performance import optimize_display
        print("Android 模拟器已就绪：" + await device.start(args.avd, headless=args.headless, graphics=args.gpu), flush=True)
        await asyncio.to_thread(optimize_display, device, lambda text: print(text, flush=True))
    elif args.install_apk:
        print(await asyncio.to_thread(device.install_apk, args.install_apk), flush=True)
        print("APK 安装完成。请在模拟器内打开应用并登录。", flush=True)
    elif args.check:
        print("Android 模拟器已就绪：" + await asyncio.to_thread(device.check), flush=True)
    elif args.hold_point:
        from functools import partial
        from android_emulator import EmulatorLocation
        from fixed_location import hold_point

        serial = await asyncio.to_thread(device.check)
        async with EmulatorLocation(serial) as location:
            await hold_point(partial(location.set, stationary=True), args.hold_point)
    elif args.run:
        import config
        from util.route import load_route

        route_path = (Path(__file__).resolve().parent / args.route).resolve()
        loc = load_route(route_path)
        variation = apply_profile(getattr(config.config, "speedVariation", {}), args.profile)
        await run_android(loc, args.speed, args.minutes, variation, args.sdk, args.serial)
    else:
        raise ValueError("Android 模式支持 --check、--run、--list-android、--start-emulator、--install-apk。")


def build_parser():
    """构建 worker 的命令行解析器（单独成函数，方便单测直接测解析）。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action="version", version=APP_VERSION)
    # 注意：--hold-point 不能放进下面的互斥组——它是 --hold-and-run 的参数
    # （主界面同时传 --hold-and-run --hold-point --start-signal），放进互斥组
    # 会导致 argparse 直接报错退出（2.2.0 的 bug，退出码 2）。它现在是普通
    # 可选参数：单独传 --hold-point 走旧的单机保持模式。
    parser.add_argument("--hold-point", type=Path, default=None,
                        help=argparse.SUPPRESS)
    actions = parser.add_mutually_exclusive_group(required=False)
    actions.add_argument("--tunnel", action="store_true")
    actions.add_argument("--check", action="store_true")
    actions.add_argument("--mount", action="store_true")
    actions.add_argument("--run", action="store_true")
    actions.add_argument("--hold-and-run", action="store_true",
                         help="同进程保持→跑：先把定位定在起点保持，收到开始信号"
                              "（--start-signal）后在同一进程、同一条定位连接"
                              "里直接播放路线，中间不断定位")
    actions.add_argument("--clear-location", action="store_true",
                         help="清除手机上的模拟定位，恢复真实定位（上次跑步被强制结束后的兜底）")
    actions.add_argument("--list-devices", action="store_true",
                         help="列出 USB 连接的 iOS 设备（JSON，每行一台）")
    actions.add_argument("--list-android", action="store_true")
    actions.add_argument("--start-emulator", action="store_true")
    actions.add_argument("--install-apk", metavar="APK")
    parser.add_argument("--start-signal", type=Path, default=None,
                        help="开始信号文件路径（--hold-and-run 用，主界面点"
                             "“开始模拟”时写，worker 读到就转入路线播放）")
    parser.add_argument("--backend", choices=("ios", "android"), default="ios")
    parser.add_argument("--sdk", default="")
    parser.add_argument("--serial", default="")
    parser.add_argument("--avd", default="")
    parser.add_argument("--headless", action="store_true", help="启动 Android 模拟器时不显示窗口")
    parser.add_argument("--gpu", choices=("auto", "host", "swiftshader"), default="auto", help="Android 图形模式，默认自动选择显卡加速")
    parser.add_argument("--events", action="store_true", help="输出桌面工作台使用的结构化位置事件")
    parser.add_argument("--route", default="ZJGroute.txt")
    parser.add_argument("--speed", type=float, default=float(DEFAULTS["speed"]))
    parser.add_argument("--distance", type=float, default=0,
                        help="本次目标里程（米），0 表示用 config.yaml 里的 targetDistance")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--push-interval", type=float, default=1.0,
                        help="推点间隔时间（秒，0.05~30，默认 1=原健悦校园推法）")
    # 旧参数兼容（2.4.7 及以前）：--joyrun-mode 开时按 --joyrun-interval。
    parser.add_argument("--joyrun-mode", action="store_true",
                        help="旧参数兼容：开时按 --joyrun-interval 推点")
    parser.add_argument("--joyrun-interval", type=float, default=0.1,
                        help="旧参数兼容：旧模式推点间隔（秒）")
    parser.add_argument("--udid", default="",
                        help="指定设备 UDID（多设备版每台一个 worker）")
    parser.add_argument("--lat-offset", type=float, default=0.0,
                        help="轨迹纬度平移（度，多设备错开用）")
    parser.add_argument("--lng-offset", type=float, default=0.0,
                        help="轨迹经度平移（度，多设备错开用）")
    parser.add_argument("--speed-factor", type=float, default=1.0,
                        help="配速倍率（多设备各自小幅抖动用）")
    parser.add_argument("--start-delay", type=float, default=0.0,
                        help="开始播放前等待秒数（多设备错开出发用）")
    parser.add_argument("--minutes", type=int, default=30)
    return parser


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    parser = build_parser()
    args = parser.parse_args()
    if args.events:
        os.environ["IOSREALRUN_EVENTS"] = "1"
    try:
        parse_push_interval(_args_push_interval(args))
        validate_run(args.speed, args.minutes)
        raise_if_stopped()
        if args.backend == "android":
            asyncio.run(android_action(args))
        elif args.list_android or args.start_emulator or args.install_apk:
            parser.error("Android 操作需要 --backend android")
        elif args.tunnel:
            asyncio.run(start_tunnel())
        elif args.list_devices:
            import json as _json

            from ios_session import list_devices, run_async
            for info in run_async(list_devices()):
                print("DEVICE " + _json.dumps(info, ensure_ascii=False), flush=True)
            print("DEVICE_LIST_DONE", flush=True)
        elif args.check:
            from ios_session import run_async
            run_async(check_device(args.udid or None))
        elif args.mount:
            from ios_session import run_async
            run_async(mount_image(args.udid or None))
        elif args.hold_and_run:
            from ios_session import hold_and_run_ios, run_async
            if not args.hold_point or not args.start_signal:
                parser.error("--hold-and-run 需要 --hold-point 和 --start-signal")
            # 信号里带本次跑步参数；这里传 CLI 默认值做兜底（信号里缺了哪项
            # 就用它补）。连接重试只覆盖保持阶段，播放阶段有自己的断点续跑，
            # 不从头重来——重试逻辑在 hold_and_run_ios 里面。
            # 注意：这个分支必须在 --hold-point 分支之前——--hold-point 现在
            # 是 --hold-and-run 的参数，两者同时出现时要走同进程保持→跑，
            # 不能误走到旧的单机保持模式。
            fallback = {"route": args.route, "speed": args.speed,
                        "distance": args.distance, "minutes": args.minutes,
                        "profile": args.profile,
                        "lat_offset": args.lat_offset,
                        "lng_offset": args.lng_offset,
                        "speed_factor": args.speed_factor,
                        "start_delay": args.start_delay,
                        "push_interval": _args_push_interval(args)}
            run_async(hold_and_run_ios(args.hold_point, args.start_signal,
                                       fallback, udid=args.udid or None))
        elif args.hold_point:
            from ios_session import SetLocationError, hold_ios, run_async
            # 定位服务打开失败会明确报错；重试 2 次（共 3 次），每次都重新走一遍
            # 连接流程。用户点“停止”会抛 RunStopped，直接退出，不重试。
            # 设置起点坐标失败（SetLocationError）不重试整个连接：那是定位服务
            # 本身的问题，重连隧道、镜像也帮不上忙，直接报明确错误、界面恢复。
            last_error = None
            for attempt in range(1, 4):
                try:
                    print(f"正在连接定位服务（第 {attempt}/3 次）...", flush=True)
                    run_async(hold_ios(args.hold_point, udid=args.udid or None))
                    break
                except RunStopped:
                    raise
                except SetLocationError:
                    raise
                except Exception as error:
                    last_error = error
                    print(f"定位服务连接失败（第 {attempt}/3 次）：{error}", flush=True)
                    if attempt < 3:
                        print("3 秒后重试...", flush=True)
                        time.sleep(3)
            else:
                raise RuntimeError(f"定位服务连接失败，已重试 3 次：{last_error}")
        elif args.clear_location:
            from ios_session import clear_location, run_async
            run_async(clear_location(args.udid or None))
        elif args.run:
            run_main(args)
        else:
            parser.error("需要指定 --check、--mount 或 --run")
    except RunStopped:
        print("操作已停止", flush=True)
    except KeyboardInterrupt:
        print("操作已取消", flush=True)
        raise SystemExit(130)
    except Exception as error:
        print(f"错误：{error}", flush=True)
        raise SystemExit(1)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
