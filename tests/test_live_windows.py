import asyncio
from datetime import datetime
from threading import Event
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from app.notifier import NotifierScheduler
from capture import LiveChecks, RoomWorker
from rooms import live_probe_interval, validate_live_windows


class LiveWindowTests(TestCase):
    def test_overlap_and_once_across_midnight(self):
        room = {"live_windows_enabled": True, "live_windows": validate_live_windows([
            dict(start="21:00", end="01:00", date="", seconds=120),
            dict(start="23:50", end="00:45", date="2026-12-12", seconds=20)])}
        for when, want in [("12T20:59", None), ("12T21:00", 120), ("12T23:50", 20),
                           ("13T00:44", 20), ("13T00:45", 120), ("13T01:00", None),
                           ("13T23:55", 120), ("14T00:10", 120)]:
            ts = datetime.fromisoformat("2026-12-" + when + "+08:00").timestamp()
            self.assertEqual(live_probe_interval(room, 45, ts), want)

    def test_all_day_and_window_take_fastest(self):
        room = {"live_windows_enabled": True, "live_outside_windows": True,
                "live_windows": [dict(start="00:00", end="02:00", date="", seconds=30)]}
        for hour, expected in [(0, 30), (1, 30), (2, 60), (12, 60)]:
            ts = datetime.fromisoformat("2026-12-13T%02d:00+08:00" % hour).timestamp()
            self.assertEqual(live_probe_interval(room, 60, ts), expected)
            self.assertEqual(live_probe_interval(room, 20, ts), 20)

    def test_concurrent_capture_and_alert_share_live_result(self):
        from concurrent.futures import ThreadPoolExecutor
        checks = LiveChecks()
        started, release = Event(), Event()
        def fetch(room):
            started.set()
            assert release.wait(3)
            return {"real_room_id": room, "live_status": 1, "live_time": 100}
        capture = Mock(side_effect=fetch)
        alert = Mock()
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(checks.read, 12, 60, capture)
            self.assertTrue(started.wait(3))
            second = pool.submit(checks.read, 12, 60, alert)
            release.set()
            checked, brief = first.result()
            self.assertEqual(second.result(), (checked, brief))
        alert.assert_not_called()
        with patch("capture.time.monotonic", return_value=checked + 30):
            checks.read(12, 20, alert)
        alert.assert_called_once_with(12)

    def test_independent_all_day_and_window_switches(self):
        ts = datetime.fromisoformat("2026-12-13T00:15+08:00").timestamp()
        window = dict(start="00:05", end="00:30", date="", seconds=20)
        for poll, windows, expected in [(True, False, 90), (False, False, None),
                                        (True, True, 20), (False, True, 20)]:
            room = dict(live_poll=poll, live_interval=90, live_windows_enabled=windows,
                        live_windows=[window])
            self.assertEqual(live_probe_interval(room, 60, ts), expected)
            self.assertEqual(live_probe_interval(room, 60, ts + 3600), 90 if poll else None)

    def test_invalid_windows(self):
        for change in [dict(start="24:00"), dict(end="23:50"), dict(date="2026-02-30"),
                       dict(seconds=0), dict(seconds=True)]:
            row = dict(start="23:50", end="00:45", date="", seconds=30)
            with self.assertRaises(ValueError):
                validate_live_windows([dict(row, **change)])

    def test_empty_schedule_blocks_capture_and_notifications(self):
        room = dict(feishu_webhook_set=True, id=12, uid=34, live_windows_enabled=True, live_windows=[])
        self.assertIsNone(live_probe_interval(room, 45))
        self.assertEqual(live_probe_interval({}, 45), 45)
        n = Mock()
        n.rooms.list.return_value = {"items": [room]}
        n._live_probed = {}
        self.assertEqual(NotifierScheduler.check_live(n, 60), 0)
        n.live_probe.assert_not_called()
        worker = Mock(room_id=12, cfg={}, state={})
        worker.manager.live_checks = None
        worker._stop = Event()
        worker._window_settings.return_value = room
        worker._sleep = AsyncMock(side_effect=lambda _: worker._stop.set())
        with patch("capture.BiliApi") as api:
            asyncio.run(RoomWorker._main(worker))
            api.return_value.resolve_room.assert_not_called()

    def test_active_recording_reconnects_after_window_then_stays_idle(self):
        worker = Mock(room_id=12, cfg={}, state={})
        worker.manager.live_checks = None
        worker._stop = Event()
        worker._set.side_effect = lambda **fields: worker.state.update(fields)
        worker._window_settings.return_value = {"live_windows_enabled": True}
        worker._sleep = AsyncMock(side_effect=lambda _: worker._stop.set())
        worker._connect = AsyncMock()
        worker._serve = AsyncMock()  # 模拟已开播连接断开后回到主循环
        with patch("capture.live_probe_interval", side_effect=[20, None, None, None]), \
                patch("capture.BiliApi") as api:
            live = dict(real_room_id=12, live_time=100, live_status=1)
            api.return_value.resolve_room.side_effect = [live, live, dict(live, live_status=0)]
            api.return_value.get_danmu_info.return_value = ("token", [])
            asyncio.run(RoomWorker._main(worker))
        self.assertEqual(worker._serve.await_count, 2)
        self.assertEqual(api.return_value.resolve_room.call_count, 3)
