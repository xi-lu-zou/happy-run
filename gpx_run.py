#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
校园跑 GPX 轨迹生成器（按健悦校园规则校准）

学校规则（重庆交通大学，2026-09-15 ~ 2026-12-25，学期目标 50 公里）：
  单次时长 0~150 分钟；单次配速 4~15 分钟/公里；单次里程 1~5 公里。
本脚本把配速钳制在 5~10 分/公里的安全区间内，留出余量。

生成一条逼真的跑步轨迹（GPX 1.1 文件），配合虚拟定位工具在 iPhone 上模拟跑步：
  - Mac：Xcode → 连接 iPhone → Debug → Simulate Location → 选择 GPX
  - Windows：3uTools 虚拟定位 / iOSFakeRun 等工具导入轨迹后按路线移动

轨迹特点：配速带随机波动（不会匀速得像机器）、带少量 GPS 漂移噪声。

用法示例：
  # 单次：校区环形路，3 公里，平均配速 6 分 30 秒（坐标为科学城校区示例）
  python3 gpx_run.py --lat 29.42343 --lon 106.31295 --distance 3.0 --pace 6.5

  # 400 米标准跑道，2 公里
  python3 gpx_run.py --track --lat 29.42343 --lon 106.31295 --distance 2.0 --pace 6.5

  # 批量：从明天早上 7 点起、每天一次、共 10 次，凑够剩余里程（每次换路线/配速）
  python3 gpx_run.py --batch 10 --lat 29.42343 --lon 106.31295

参数说明：
  --lat / --lon   跑步区域中心点经纬度（操场中心或校区中心，在地图 App 长按可得）
  --distance      总距离（公里），默认 3.0
  --pace          平均配速（分钟/公里），默认 6.5
  --shape         路线形状：loop（默认，校区椭圆形环路）/ track（400 米标准跑道）
  --track         等同于 --shape track
  --seed          随机种子，不填则每次都不同
  --start         开始时间，如 2026-12-11T07:00:00，不填则用当前时间
  --batch N       批量生成 N 次跑步（每天一次，从明天 07:00 开始，距离 4.5~5 公里交替）
  --out           输出文件名，默认 run.gpx（批量时自动命名为 run-01.gpx 等）
"""

import argparse
import math
import random
import sys
from datetime import datetime, timedelta, timezone

EARTH_R = 6371000.0  # 地球半径（米）

# 配速安全区间（分/公里）：学校要求 4~15，脚本钳制在 5~10，留余量
PACE_MIN = 5.0
PACE_MAX = 10.0


def offset_latlon(lat, lon, dx_m, dy_m):
    """从中心点向东 dx 米、向北 dy 米，返回新的经纬度。"""
    dlat = dy_m / EARTH_R * 180.0 / math.pi
    dlon = dx_m / (EARTH_R * math.cos(math.radians(lat))) * 180.0 / math.pi
    return lat + dlat, lon + dlon


def build_loop_path(rx, ry, step_m=5.0):
    """椭圆形环路，返回一圈的 (dx, dy) 点列（米，相对中心）。"""
    circ = 2 * math.pi * math.sqrt((rx * rx + ry * ry) / 2.0)
    n = max(16, int(circ / step_m))
    pts = []
    for i in range(n):
        t = 2 * math.pi * i / n
        pts.append((rx * math.cos(t), ry * math.sin(t)))
    return pts, circ


def build_track_path(step_m=5.0):
    """400 米标准跑道：一圈 = 2 条直道（84.39m）+ 2 个半圆（半径 36.5m）。"""
    straight = 84.39
    r = 36.5
    pts = []
    n_s = max(4, int(straight / step_m))
    for i in range(n_s):
        x = -straight / 2 + straight * i / n_s
        pts.append((x, r))
    n_c = max(8, int(math.pi * r / step_m))
    for i in range(n_c):
        a = math.pi / 2 - math.pi * i / n_c
        pts.append((straight / 2 + r * math.cos(a), r * math.sin(a)))
    for i in range(n_s):
        x = straight / 2 - straight * i / n_s
        pts.append((x, -r))
    for i in range(n_c):
        a = -math.pi / 2 - math.pi * i / n_c
        pts.append((-straight / 2 + r * math.cos(a), r * math.sin(a)))
    return pts, 400.0


def dist_m(p1, p2):
    return math.hypot(p1[0] - p2[0], p1[1] - p2[1])


def generate_run(lat, lon, distance_km, pace, shape, seed, start_dt, out):
    """生成一次跑步的 GPX，返回 (距离米, 用时秒, 平均配速分/公里)。"""
    rng = random.Random(seed)
    total_m = distance_km * 1000.0
    base_speed = 1000.0 / (pace * 60.0)  # 米/秒
    # 配速钳制对应的速度上下限
    speed_lo = 1000.0 / (PACE_MAX * 60.0)
    speed_hi = 1000.0 / (PACE_MIN * 60.0)

    if shape == "track":
        loop_pts, _ = build_track_path()
    else:
        loop_pts, _ = build_loop_path(320.0, 200.0)

    # 沿环路连续走满总距离（允许最后一圈只走一部分）
    path = []
    acc = 0.0
    i = 0
    while acc < total_m:
        p = loop_pts[i % len(loop_pts)]
        if path:
            acc += dist_m(path[-1], p)
        path.append(p)
        i += 1

    t = start_dt
    speed_factor = 1.0
    total_dist = 0.0
    # 1) 平滑 GPS 漂移：白噪声先做 11 点滑动平均再使用。
    #    真实 GPS 误差是缓慢漂移的，不是每秒独立乱跳；
    #    独立噪声会让逐点累加的里程虚增约 30%，可能冲破单次 5 公里上限。
    def _smooth_noise(n):
        white = [rng.gauss(0, 3.0) for _ in range(n)]
        sm = []
        for i in range(n):
            lo = max(0, i - 5)
            hi = min(n, i + 6)
            sm.append(sum(white[lo:hi]) / (hi - lo) * 2.0)
        return sm
    nx = _smooth_noise(len(path))
    ny = _smooth_noise(len(path))
    noisy = [(dx + nx[i], dy + ny[i]) for i, (dx, dy) in enumerate(path)]
    # 2) 按噪声后的实测距离整体缩放回目标里程，保证小程序实测正好达标。
    #    留 10 米余量：球面距离比平面略大，余量保证实测不超单次 5 公里上限。
    meas = 0.0
    for i in range(1, len(noisy)):
        meas += dist_m(noisy[i - 1], noisy[i])
    if meas > 0:
        k = (total_m - 10.0) / meas
        noisy = [(dx * k, dy * k) for dx, dy in noisy]
    trackpoints = []
    for i, (dx, dy) in enumerate(noisy):
        if i > 0:
            step = dist_m(noisy[i - 1], (dx, dy))
            # 配速平滑波动：每步微调 ±2%，整体在 ±12% 内
            speed_factor += rng.uniform(-0.02, 0.02)
            speed_factor = max(0.88, min(1.12, speed_factor))
            speed = max(speed_lo, min(speed_hi, base_speed * speed_factor))
            t += timedelta(seconds=step / speed)
            total_dist += step
        la, lo = offset_latlon(lat, lon, dx, dy)
        trackpoints.append((la, lo, t))

    duration = (trackpoints[-1][2] - trackpoints[0][2]).total_seconds()
    avg_pace = duration / 60.0 / (total_dist / 1000.0)

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="campus-run-gpx" '
        'xmlns="http://www.topografix.com/GPX/1/1">',
        '  <trk>',
        '    <name>Campus Run</name>',
        '    <trkseg>',
    ]
    for la, lo, tt in trackpoints:
        lines.append(
            '      <trkpt lat="%.6f" lon="%.6f">'
            '<ele>0</ele><time>%s</time></trkpt>'
            % (la, lo, tt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        )
    lines += ['    </trkseg>', '  </trk>', '</gpx>']
    with open(out, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return total_dist, duration, avg_pace


def main():
    # Windows 控制台默认编码不是 UTF-8（比如 cp1252），打印中文会崩；
    # 先把标准输出/错误流改成 UTF-8（失败就跳过，不影响生成）。
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="生成逼真跑步轨迹 GPX（健悦校园规则校准）")
    ap.add_argument("--lat", type=float, required=True, help="中心点纬度")
    ap.add_argument("--lon", type=float, required=True, help="中心点经度")
    ap.add_argument("--distance", type=float, default=3.0, help="总距离（公里），默认 3.0")
    ap.add_argument("--pace", type=float, default=6.5, help="平均配速（分/公里），默认 6.5")
    ap.add_argument("--shape", choices=["loop", "track"], default="loop",
                    help="loop=校区环路（默认），track=400米跑道")
    ap.add_argument("--track", action="store_true", help="等同于 --shape track")
    ap.add_argument("--seed", type=int, default=None, help="随机种子")
    ap.add_argument("--start", type=str, default=None, help="开始时间，如 2026-12-11T07:00:00")
    ap.add_argument("--batch", type=int, default=0,
                    help="批量生成 N 次（每天一次，从明天 07:00 开始）")
    ap.add_argument("--out", type=str, default="run.gpx", help="输出文件名，默认 run.gpx")
    args = ap.parse_args()

    if args.track:
        args.shape = "track"

    if args.batch and args.batch > 0:
        # 批量：每天一次，从明天 07:00 起；距离 4.5/5.0 公里交替，配速 6~8 分
        rng = random.Random(args.seed if args.seed is not None else 20261211)
        day0 = datetime.now(timezone.utc).replace(
            hour=7, minute=0, second=0, microsecond=0) + timedelta(days=1)
        total_km = 0.0
        print("批量生成 %d 次跑步：" % args.batch)
        for k in range(args.batch):
            dist = 5.0 if k % 2 == 0 else 4.5
            pace = round(rng.uniform(6.0, 8.0), 1)
            seed = rng.randint(1, 100000)
            # 中心点每次抖动 ±60 米，路线不完全重合
            clat, clon = offset_latlon(args.lat, args.lon,
                                       rng.uniform(-60, 60), rng.uniform(-60, 60))
            start_dt = day0 + timedelta(days=k)
            out = "run-%02d.gpx" % (k + 1)
            d, dur, apace = generate_run(clat, clon, dist, pace, args.shape,
                                         seed, start_dt, out)
            total_km += d / 1000.0
            print("  %s  %s  %.2f 公里  %d 分 %d 秒  配速 %.2f 分/公里"
                  % (out, start_dt.strftime("%m-%d %H:%M"), d / 1000.0,
                     dur // 60, dur % 60, apace))
        print("合计 %.2f 公里（加上你已有的 2.79 公里，共 %.2f 公里，目标 50 公里）"
              % (total_km, total_km + 2.79))
        return

    if args.start:
        start_dt = datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc)
    else:
        start_dt = datetime.now(timezone.utc)
    d, dur, apace = generate_run(args.lat, args.lon, args.distance, args.pace,
                                 args.shape, args.seed, start_dt, args.out)
    print("已生成：%s" % args.out)
    print("总距离：%.2f 公里（目标 %.2f 公里）" % (d / 1000.0, args.distance))
    print("总用时：%d 分 %d 秒" % (dur // 60, dur % 60))
    print("平均配速：%.2f 分/公里（目标 %.2f，学校要求 4~15）" % (apace, args.pace))
    if not (4.0 <= apace <= 15.0):
        print("警告：平均配速超出学校要求范围！")
        sys.exit(1)


if __name__ == "__main__":
    main()
