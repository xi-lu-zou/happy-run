"""推点间隔时间（2.4.8）测试：默认1秒与旧版逐点一致，自定义间隔坐标原样。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from app_settings import (consume_start_signal, load_settings,
                          parse_push_interval, save_settings,
                          write_start_signal)
from ios_session import _LoggingLocationProxy, _apply_wander
from run import DT, build_pace_model, follow_route, run1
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


class PushIntervalTests(unittest.IsolatedAsyncioTestCase):
    async def _count_points(self, dt, target=260.0, speed=2.6):
        clock = FakeClock()
        provider = Mock()
        provider.set = AsyncMock()
        model = build_pace_model(
            speed, dt=dt,
            variation={"profile": "constant", "targetDistance": target})
        route = straight_route()
        for _ in range(2000):
            if model.reached_target():
                break
            await run1(provider, route, model, dt=dt,
                       clock=clock, sleep=clock.sleep)
        return provider.set.await_count, model

    async def test_default_one_second_and_ten_second_sparse(self):
        self.assertEqual(DT, 1.0)
        normal_count, normal_model = await self._count_points(1.0)
        sparse_count, sparse_model = await self._count_points(10.0)
        # 同样里程同样配速：10 秒间隔点数约 1/10，里程/用时不变。
        self.assertLess(sparse_count, normal_count / 5)
        self.assertAlmostEqual(normal_model.distance, 260.0, delta=0.01)
        self.assertAlmostEqual(sparse_model.distance, 260.0, delta=0.01)
        self.assertAlmostEqual(normal_model.elapsed, sparse_model.elapsed,
                               delta=10.0)

    async def test_follow_route_uses_push_interval(self):
        for variation, expected_dt in (
                ({"profile": "constant", "targetDistance": 5}, 1.0),
                ({"profile": "constant", "targetDistance": 5,
                  "pushInterval": 10}, 10.0),
                ({"profile": "constant", "targetDistance": 5,
                  "pushInterval": 0.5}, 0.5),
                # 非法间隔回默认 1 秒。
                ({"profile": "constant", "targetDistance": 5,
                  "pushInterval": "abc"}, 1.0),
                # 旧 variation 兼容：开=旧间隔、关=1 秒。
                ({"profile": "constant", "targetDistance": 5,
                  "joyrunMode": True, "joyrunInterval": 10}, 10.0),
                ({"profile": "constant", "targetDistance": 5,
                  "joyrunMode": False, "joyrunInterval": 10}, 1.0)):
            provider = Mock()
            provider.set = AsyncMock()
            with patch("run.run1", new=AsyncMock()), \
                    patch("run.build_pace_model") as build_mock:
                build_mock.return_value.reached_target.return_value = True
                build_mock.return_value.target_distance = 5.0
                await follow_route(provider, straight_route(), 2.6,
                                   variation=variation)
            self.assertEqual(build_mock.call_args.args[1], expected_dt)


class PushIntervalProxyTests(unittest.IsolatedAsyncioTestCase):
    async def _run_proxy(self, push_interval, points=50, step_m=13.0):
        sent = []
        provider = Mock()

        async def record(lat, lng):
            sent.append((lat, lng))

        provider.set = record
        proxy = _LoggingLocationProxy(provider, push_interval=push_interval)
        raw = []
        for i in range(points):
            lat = 29.42275 + i * step_m / 111320.0
            raw.append((lat, 106.31581))
            await proxy.set(lat, 106.31581)
        return proxy, raw, sent

    async def test_ten_second_interval_sends_raw_no_wander(self):
        proxy, raw, sent = await self._run_proxy(10.0)
        expected = sum(distance_metres(a, b) for a, b in zip(raw, raw[1:]))
        self.assertAlmostEqual(proxy.pushed_distance_m, expected, places=6)
        self.assertEqual(sent, raw)

    async def test_one_second_matches_legacy_wander_exactly(self):
        proxy, raw, sent = await self._run_proxy(1.0)
        distance = 0.0
        for i, (raw_point, sent_point) in enumerate(zip(raw, sent)):
            if i:
                distance += distance_metres(raw[i - 1], raw_point)
                expected = _apply_wander(raw_point[0], raw_point[1],
                                         distance, (0.0, 1.0))
            else:
                expected = raw_point
            self.assertAlmostEqual(sent_point[0], expected[0], places=12)
            self.assertAlmostEqual(sent_point[1], expected[1], places=12)


class PushIntervalSignalAndSettingsTests(unittest.TestCase):
    def test_start_signal_round_trip_and_legacy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "signal.json"
            payload = {"route": "campus-1211.geojson", "speed": 2.6,
                       "distance": 4100, "minutes": 0,
                       "profile": "recreational", "push_interval": 10}
            self.assertTrue(write_start_signal(path, payload))
            self.assertEqual(consume_start_signal(path)["push_interval"], 10.0)
            # 无间隔字段默认 1 秒。
            payload.pop("push_interval")
            self.assertTrue(write_start_signal(path, payload))
            self.assertEqual(consume_start_signal(path)["push_interval"], 1.0)
            # 旧信号：开=旧间隔、关=1 秒。
            payload.update(joyrun_mode=True, joyrun_interval=10)
            self.assertTrue(write_start_signal(path, payload))
            self.assertEqual(consume_start_signal(path)["push_interval"], 10.0)
            payload.update(joyrun_mode=False)
            self.assertTrue(write_start_signal(path, payload))
            self.assertEqual(consume_start_signal(path)["push_interval"], 1.0)

    def test_settings_default_persist_and_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            self.assertEqual(load_settings(path)["push_interval"], "1")
            save_settings({"push_interval": "10"}, path)
            self.assertEqual(float(load_settings(path)["push_interval"]), 10.0)
            # 坏值不落盘（回默认 1）。
            save_settings({"push_interval": "abc"}, path)
            self.assertEqual(load_settings(path)["push_interval"], "1")
            save_settings({"push_interval": "999"}, path)
            self.assertEqual(load_settings(path)["push_interval"], "1")
            # 旧设置迁移：用户填过的 10.0 保留（开关开或关都保留）。
            for old in ({"joyrun_mode": "1", "joyrun_interval": "10.0"},
                        {"joyrun_mode": "0", "joyrun_interval": "10.0"}):
                path.write_text(json.dumps(old), encoding="utf-8")
                self.assertEqual(load_settings(path)["push_interval"], "10.0")
                self.assertNotIn("joyrun_mode", load_settings(path))
            # 旧设置没动过（默认 0.1、开关关）→ 新默认 1 秒。
            path.write_text(json.dumps(
                {"joyrun_mode": "0", "joyrun_interval": "0.1"}),
                encoding="utf-8")
            self.assertEqual(load_settings(path)["push_interval"], "1")

    def test_parse_push_interval_validation(self):
        for good in ("0.05", "0.1", "1", "5", "10", "30", 10):
            self.assertEqual(parse_push_interval(good), float(good))
        for bad in ("", "abc", "0", "0.01", "-1", "31", "inf", "nan", None):
            with self.assertRaises(ValueError):
                parse_push_interval(bad)

    def test_no_legacy_mode_name_in_user_visible_text(self):
        root = Path(__file__).resolve().parent.parent
        for name in ("launcher.py", "worker.py", "app_settings.py",
                     "run.py", "ios_session.py"):
            text = (root / name).read_text(encoding="utf-8")
            self.assertNotIn("悦跑圈模式", text, name)
        launcher_text = (root / "launcher.py").read_text(encoding="utf-8")
        self.assertIn("推点间隔时间", launcher_text)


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
        self.assertEqual(rebuilds, ["device", "progress"])


if __name__ == "__main__":
    unittest.main()
