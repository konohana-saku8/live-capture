from unittest import TestCase
from unittest.mock import MagicMock, patch

from capture import OP_HEARTBEAT_REPLY, Packet, RoomWorker
from store import Store


class RoomPeakTests(TestCase):
    def test_peak_between_and_clear(self):
        s = Store(":memory:")
        s.add_peak(123, 1000, 256)
        s.add_peak(123, 2000, 780)
        s.add_peak(123, 3000, 512)
        s.add_peak(999, 2000, 99999)
        self.assertEqual(s.peak_between(123, 0, 4000), 780)
        self.assertEqual(s.peak_between(123, 2500, 4000), 512)
        self.assertIsNone(s.peak_between(123, 4000, 5000))
        s.clear(room_id=123)
        self.assertIsNone(s.peak_between(123, 0, 4000))
        self.assertEqual(s.peak_between(999, 0, 4000), 99999)

    def test_heartbeat_writes_peak(self):
        # 构造一个最小 RoomWorker：只用到 store / room_id / log / state
        manager = MagicMock()
        manager.store = Store(":memory:")
        manager.publish = MagicMock()
        w = RoomWorker(manager, 42, "test", {})
        # 人气值 256 的 4 字节大端包（与 selftest 一致）
        body = (256).to_bytes(4, "big")
        pkt = Packet(OP_HEARTBEAT_REPLY, 0, body)
        with patch("capture.iter_packets", return_value=[pkt]):
            w._handle_frame(b"dummy", 0)
        self.assertEqual(w.state["popularity"], 256)
        self.assertEqual(manager.store.peak_between(42, 0, 9999999999999), 256)
