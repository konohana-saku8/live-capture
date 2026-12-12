from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Event
from unittest.mock import Mock, patch

from app.scheduler import DynamicScheduler
from rooms import BEIJING


def test_all_day_and_cross_midnight_window_share_a_fetch(tmp_path):
    from rooms import RoomStore
    from store import Store

    rooms = RoomStore(str(tmp_path / "rooms.json"))
    rooms.add(1, brief={"uid": 9})
    rooms.settings(1, {"dyn_poll": True, "dyn_interval": 300,
                       "dyn_windows": [{"start": "23:00", "end": "01:00",
                                        "date": "2026-12-12", "seconds": 60}]})
    fetcher = Mock()
    fetcher.return_value.fetch.return_value = ([{"id": "abc", "mid": 9, "pub_ts": 1}], False)
    store = Store(str(tmp_path / "archive.db"))
    scheduler = DynamicScheduler(store, Mock(), Mock(), fetcher, rooms)
    now = datetime(2026, 12, 13, 0, 15, tzinfo=BEIJING).timestamp()
    try:
        with patch("app.scheduler.time.time", return_value=now):
            scheduler._tick()
            scheduler._tick()
            assert scheduler.next_check(rooms.get(1)) == now + 60
        after = now + 3600
        assert scheduler.next_check(rooms.get(1), after) == after
        fetcher.return_value.fetch.assert_called_once()
    finally:
        store.db.close()


def test_manual_and_scheduled_share_inflight_fetch():
    started, release, joined = Event(), Event(), Event()
    def fetch(mid, limit):
        started.set()
        assert release.wait(5)
        return [{"id": "1", "mid": mid}], False

    fetcher = Mock()
    fetcher.return_value.fetch.side_effect = fetch
    scheduler = DynamicScheduler(Mock(), Mock(), Mock(), fetcher)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(scheduler.pull_one, 9, "计划")
        assert started.wait(5)
        future = scheduler._inflight[9]
        original = future.result
        def wait():
            joined.set()
            return original()
        with patch.object(future, "result", side_effect=wait):
            second = pool.submit(scheduler.pull_one, 9, "手动")
            assert joined.wait(5)
            release.set()
            assert first.result() == second.result()
    fetcher.return_value.fetch.assert_called_once()


def test_new_id_ends_only_current_dynamic_window(tmp_path):
    from store import Store

    path = str(tmp_path / "archive.db")
    now = datetime(2026, 12, 13, 0, 8, tzinfo=BEIJING).timestamp()
    window = dict(start="00:03", end="00:18", date="", seconds=60, stop_after_new=True)
    room = dict(uid=9, collect_dynamics=True, dyn_poll=True, dyn_interval=300,
                dyn_last_ts=int(now * 1000), dyn_windows=[window])
    store = Store(path)
    try:
        scheduler = DynamicScheduler(store, Mock(), Mock())
        seen = dict(id="old", mid=9, pub_ts=int(now - 400))
        with patch("store.time.time", return_value=now - 360):
            store.upsert_dynamics([seen])
        with patch("store.time.time", return_value=now):
            store.upsert_dynamics([seen, dict(id="backfill", mid=9, pub_ts=int(now - 86400))])
            assert scheduler.next_check(room, now) == now + 60
            store.upsert_dynamics([dict(id="new", mid=9, pub_ts=int(now - 10))])
        assert scheduler.next_check(room, now) == now + 300
        assert scheduler.next_check(dict(room, dyn_windows=[dict(window, stop_after_new=False)]),
                                    now) == now + 60
    finally:
        store.db.close()
    reopened = Store(path)
    try:
        scheduler = DynamicScheduler(reopened, Mock(), Mock())
        assert scheduler.next_check(room, now) == now + 300
        tomorrow = now + 86400
        assert scheduler.next_check(dict(room, dyn_last_ts=int(tomorrow * 1000)),
                                    tomorrow) == tomorrow + 60
    finally:
        reopened.db.close()

def test_migrate_daily_schedule_once(tmp_path):
    import json
    from rooms import RoomStore

    path = tmp_path / "rooms.json"
    recurring = dict(start="00:03", end="00:18", date="", seconds=60)
    path.write_text(json.dumps({"items": [
        dict(id=1, dyn_auto=True, dyn_hour=0, dyn_minute=15, dyn_windows=[recurring]),
        dict(id=2, dyn_auto=True, dyn_hour=23, dyn_minute=59),
        dict(id=3, dyn_auto=False),
        dict(id=4, dyn_auto=True, dyn_poll=True),
    ]}))
    store = RoomStore(str(path))
    assert store.get(1)["dyn_windows"] == [recurring]
    assert store.get(2)["dyn_windows"] == [dict(start="23:59", end="00:00", date="", seconds=60)]
    assert store.get(3)["dyn_windows"] == store.get(4)["dyn_windows"] == []
    assert "dyn_auto" not in path.read_text()
    assert store.list() == RoomStore(str(path)).list()
