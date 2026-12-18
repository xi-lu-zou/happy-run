"""悦跑圈模式（2.4.5）测试：加密推点 + 平滑抖动，默认关时与旧版一致。"""
import asyncio
import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from app_settings import consume_start_signal, load_settings, save_settings, write_start_signal
from ios_session import (
    _LoggingLocationProxy,
    _apply_joyrun_jitter,
    _apply_wander,
    _joyrun_offset_m,
)
from run import DT, JOYRUN_DT, build_pace_model, follow_route, run1
from telemetry import distance_metres
from util.route import FixedRoute


def straight_route(length_m=400):
    route = FixedRoute()
    route.append({"lat": 29.42275, "lng": 106.31581})
    route.append({"lat": 29.42275 + length_m / 111320.0, "lng": 106.31581})
    return route


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


class JoyrunIntervalTests(unittest.IsolatedAsyncioTestCase):
    async def _count_points(self, dt, target=26.0, speed=2.6):
        clock = FakeClock()
        provider = Mock()
        provider.set = AsyncMock()
        model = build_pace_model(
            speed, dt=dt,
            variation={"profile": "constant", "targetDistance": target})
        route = straight_route()
        for _ in range(20):
            if model.reached_target():
                break
            await run1(provider, route, model, dt=dt,
                       clock=clock, sleep=clock.sleep)
        return provider.set.await_count, model

    async def test_joyrun_dt_is_five_times_denser(self):
        self.assertEqual(DT, 1.0)
        self.assertEqual(JOYRUN_DT, 0.2)
        normal_count, normal_model = await self._count_points(DT)
        joyrun_count, joyrun_model = await self._count_points(JOYRUN_DT)
        # 同样里程同样配速：悦跑圈模式点数约 5 倍，里程/用时不变。
        self.assertGreater(joyrun_count, normal_count * 4)
        self.assertAlmostEqual(normal_model.distance, 26.0, delta=0.01)
        self.assertAlmostEqual(joyrun_model.distance, 26.0, delta=0.01)
        self.assertAlmostEqual(normal_model.elapsed, joyrun_model.elapsed, delta=1.0)

    async def test_follow_route_uses_joyrun_dt_only_when_enabled(self):
        for variation, expected_dt in (
                ({"profile": "constant", "targetDistance": 5}, DT),
                ({"profile": "constant", "targetDistance": 5,
                  "joyrunMode": True}, JOYRUN_DT)):
            provider = Mock()
            provider.set = AsyncMock()
            with patch("run.run1", new=AsyncMock()) as run1_mock, \
                    patch("run.build_pace_model") as build_mock:
                build_mock.return_value.reached_target.return_value = True
                build_mock.return_value.target_distance = 5.0
                await follow_route(provider, straight_route(), 2.6,
                                   variation=variation)
            self.assertEqual(build_mock.call_args.args[1], expected_dt)


class JoyrunJitterTests(unittest.TestCase):
    def test_offset_amplitude_within_3m(self):
        worst = 0.0
        for i in range(0, 200000):
            along, lateral = _joyrun_offset_m(i / 10.0)
            worst = max(worst, math.hypot(along, lateral))
        self.assertLessEqual(worst, 3.0)
        self.assertGreater(worst, 2.0)  # 确实有 ±2~3 米量级的抖动

    def test_offset_changes_smoothly_between_dense_points(self):
        # 0.2 秒推一个点、约 0.52 米一步：相邻偏移变化必须很小，不跳变。
        previous = _joyrun_offset_m(0.0)
        for i in range(1, 20000):
            current = _joyrun_offset_m(i * 0.52)
            change = math.hypot(current[0] - previous[0],
                                current[1] - previous[1])
            self.assertLess(change, 0.3)
            previous = current

    def test_first_point_has_no_jitter(self):
        lat, lng = _apply_joyrun_jitter(29.42275, 106.31581, 0.0, None)
        self.assertEqual((lat, lng), (29.42275, 106.31581))


class JoyrunProxyTests(unittest.IsolatedAsyncioTestCase):
    async def _run_proxy(self, joyrun, points=200, step_m=0.52):
        sent = []
        provider = Mock()

        async def record(lat, lng):
            sent.append((lat, lng))

        provider.set = record
        proxy = _LoggingLocationProxy(provider, joyrun=joyrun)
        raw = []
        for i in range(points):
            lat = 29.42275 + i * step_m / 111320.0
            raw.append((lat, 106.31581))
            await proxy.set(lat, 106.31581)
        return proxy, raw, sent

    async def test_joyrun_jitter_does_not_change_pushed_distance(self):
        proxy, raw, sent = await self._run_proxy(joyrun=True)
        expected = sum(distance_metres(a, b) for a, b in zip(raw, raw[1:]))
        self.assertAlmostEqual(proxy.pushed_distance_m, expected, places=6)
        # 发给手机的点确实被抖动过（偏离原始直线 1 米以上出现过）。
        deviations = [distance_metres(r, s) for r, s in zip(raw, sent)]
        self.assertGreater(max(deviations), 1.0)
        self.assertLessEqual(max(deviations), 3.0)

    async def test_off_mode_matches_legacy_wander_exactly(self):
        proxy, raw, sent = await self._run_proxy(joyrun=False)
        # 关时每个点都应等于旧版 _apply_wander 的结果（第一个点无摆动）。
        distance = 0.0
        for i, (raw_point, sent_point) in enumerate(zip(raw, sent)):
            if i:
                distance += distance_metres(raw[i - 1], raw_point)
                heading = (0.0, 1.0)  # 正北
                expected = _apply_wander(raw_point[0], raw_point[1],
                                         distance, heading)
            else:
                expected = raw_point
            self.assertAlmostEqual(sent_point[0], expected[0], places=12)
            self.assertAlmostEqual(sent_point[1], expected[1], places=12)


class JoyrunSignalAndSettingsTests(unittest.TestCase):
    def test_start_signal_round_trip_joyrun_flag(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "signal.json"
            payload = {"route": "campus-1211.geojson", "speed": 2.6,
                       "distance": 4100, "minutes": 0,
                       "profile": "recreational", "joyrun_mode": True}
            self.assertTrue(write_start_signal(path, payload))
            consumed = consume_start_signal(path)
            self.assertTrue(consumed["joyrun_mode"])
            # 旧信号没有这个字段时默认关。
            payload.pop("joyrun_mode")
            self.assertTrue(write_start_signal(path, payload))
            self.assertFalse(consume_start_signal(path)["joyrun_mode"])

    def test_settings_default_off_and_persist(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            self.assertEqual(load_settings(path)["joyrun_mode"], "0")
            save_settings({"joyrun_mode": "1"}, path)
            self.assertEqual(load_settings(path)["joyrun_mode"], "1")
            save_settings({"joyrun_mode": "yes"}, path)
            self.assertEqual(load_settings(path)["joyrun_mode"], "0")


class DevicePollingNoRebuildTests(unittest.TestCase):
    """AGENTS.md 教训：连续多轮设备轮询不能重建行/闪烁。"""

    def test_five_polls_do_not_rebuild_rows(self):
        import launcher

        app = object.__new__(launcher.RunnerApp)
        app.devices = {}
        app._device_order = []
        app._rows_signature = None
        app.device_summary = Mock()
        app.refresh_buttons = Mock()
        rebuilds = []
        app._rebuild_device_rows = lambda: rebuilds.append("device")
        app._rebuild_progress_rows = lambda: rebuilds.append("progress")
        found = [{"udid": "UDID-1", "name": "iPhone", "version": "18.7.12"}]
        for _ in range(5):
            app._on_devices_found(found)
        # 第一轮建一次，之后 4 轮设备没变化，一次都不许重建。
        self.assertEqual(rebuilds, ["device", "progress"])


if __name__ == "__main__":
    unittest.main()
