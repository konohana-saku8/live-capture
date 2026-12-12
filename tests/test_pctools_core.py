# -*- coding: utf-8 -*-
"""pctools/core 的纯逻辑测试（不需要 ffmpeg，也不需要 PySide6）。"""
import unittest
import tempfile
import urllib.error
from unittest.mock import Mock, patch

from pctools.core import api, encoder, job, verify
from pctools.core.api import human_size


class FakeClient:
    def __init__(self, items):
        self.items = items

    def recordings(self):
        return self.items


def _rec(**kw):
    base = {"id": 1, "status": "ready", "label": "测试场",
            "mp4_parts": [{"path": "a.mp4", "bytes": 18000000,
                           "duration_ms": 60000}]}
    base.update(kw)
    return base


class ScanTests(unittest.TestCase):
    def test_scan_preserves_completed_parts(self):
        rec = _rec(mp4_parts=[{"name": "real.mp4", "recompressed_at": 10}])
        part, = job.scan(FakeClient([rec]))
        self.assertEqual((part.status, part.path), ("skip", "real.mp4"))

    def test_expands_one_row_per_part(self):
        rec = _rec(mp4_parts=[
            {"path": "a.mp4", "bytes": 100, "duration_ms": 1000},
            {"path": "b.mp4", "bytes": 200, "duration_ms": 1000},
        ])
        parts = job.scan(FakeClient([rec]))
        self.assertEqual([p.idx for p in parts], [0, 1])
        self.assertEqual(parts[1].path, "b.mp4")

    def test_skips_non_ready_recordings(self):
        parts = job.scan(FakeClient([_rec(status="recording"),
                                     _rec(id=2, status="remuxing")]))
        self.assertEqual(parts, [])

    def test_low_bitrate_marked_skip(self):
        # 100000 B / 60 s ≈ 13 kbps，远低于默认 1200 kbps 门槛
        rec = _rec(mp4_parts=[{"path": "a.mp4", "bytes": 100000,
                               "duration_ms": 60000}])
        parts = job.scan(FakeClient([rec]), min_kbps=1200)
        self.assertEqual(parts[0].status, "skip")
        self.assertIn("kbps", parts[0].message)

    def test_no_threshold_keeps_pending(self):
        parts = job.scan(FakeClient([_rec()]), min_kbps=0)
        self.assertEqual(parts[0].status, "pending")

    def test_high_bitrate_not_skipped(self):
        rec = _rec(mp4_parts=[{"path": "a.mp4", "bytes": 30 * 1024 * 1024,
                               "duration_ms": 60000}])
        parts = job.scan(FakeClient([rec]), min_kbps=1200)
        self.assertEqual(parts[0].status, "pending")
        self.assertGreater(parts[0].kbps, 1200)


class PartTests(unittest.TestCase):
    def test_same_part_is_locked_across_jobs(self):
        with tempfile.TemporaryDirectory() as work:
            with job._part_lock(work, 2, 1):
                with self.assertRaises(BlockingIOError), job._part_lock(work, 2, 1):
                    pass
            with job._part_lock(work, 2, 1):
                pass

    def test_kbps_uses_duration(self):
        part = job.Part(rec_id=1, idx=0, label="x", path="a",
                        bytes=1_000_000, duration_ms=8000)
        self.assertEqual(part.kbps, 1000)          # 1 MB / 8 s = 1000 kbps

    def test_kbps_zero_duration(self):
        part = job.Part(rec_id=1, idx=0, label="", path="a",
                        bytes=100, duration_ms=0)
        self.assertEqual(part.kbps, 0)

    def test_saving_ratio(self):
        part = job.Part(rec_id=1, idx=0, label="", path="a",
                        bytes=1000, duration_ms=1000)
        part.est_bytes = 400
        self.assertAlmostEqual(part.saving_ratio, 0.6)

    def test_title_carries_key_numbers(self):
        part = job.Part(rec_id=7, idx=2, label="场次", path="a",
                        bytes=1048576, duration_ms=125000)
        text = part.title
        self.assertIn("第3片", text)
        self.assertIn("2:05", text)


class EncoderTests(unittest.TestCase):
    def test_cli_dry_does_not_run_upload_workflow(self):
        from pctools import cli
        client = Mock()
        client.live.return_value = (False, [])
        client.recordings.return_value = [_rec()]
        with patch.object(cli.api, "connect", return_value=(client, "USB")), \
             patch.object(cli.config, "load", return_value={}), \
             patch.object(cli.job, "Session") as session:
            session.return_value.stopped = False
            self.assertEqual(cli.main(["--dry"]), 0)
            self.assertTrue(session.return_value.run.call_args.kwargs["dry"])
            session.return_value.prune_archive.assert_not_called()

    def test_quality_drops_two_for_hardware(self):
        self.assertEqual(encoder.quality("x264", 23), 23)
        self.assertEqual(encoder.quality("nvenc", 23), 21)
        self.assertEqual(encoder.quality("qsv", 23), 21)
        self.assertEqual(encoder.quality("nvenc", 1), 0)   # 不会变负数

    def test_build_keeps_frame_count(self):
        for kind in ("nvenc", "qsv", "amf", "x264"):
            cmd = encoder.build("ffmpeg", "in.mp4", "out.mp4", encoder=kind,
                                crf=23, max_bitrate=1600, audio_bitrate=96)
            joined = " ".join(cmd)
            # 帧数与帧时序必须和源一致，否则手机端 commit 会按时长拒收
            self.assertIn("-fps_mode passthrough", joined)
            self.assertNotIn(" -r ", joined)
            self.assertNotIn("-vsync", joined)

    def test_build_caps_bitrate(self):
        cmd = encoder.build("ffmpeg", "a", "b", encoder="x264",
                            max_bitrate=1600)
        self.assertIn("-maxrate", cmd)
        self.assertIn("1600k", cmd)
        self.assertIn("3200k", cmd)       # bufsize = 2 × maxrate

    def test_build_without_cap(self):
        cmd = encoder.build("ffmpeg", "a", "b", encoder="x264", max_bitrate=0)
        self.assertNotIn("-maxrate", cmd)

    def test_pick_prefers_requested(self):
        self.assertEqual(encoder.pick(["x264", "nvenc"], "x264"), "x264")
        self.assertEqual(encoder.pick(["x264"], "nvenc"), "x264")
        self.assertEqual(encoder.pick([], "auto"), "")

    def test_detect_without_ffmpeg(self):
        self.assertEqual(encoder.detect(""), [])


class HumanSizeTests(unittest.TestCase):
    def test_units(self):
        self.assertEqual(human_size(0), "0 B")
        self.assertEqual(human_size(1024), "1.0 KB")
        self.assertEqual(human_size(1536), "1.5 KB")
        self.assertEqual(human_size(1024 ** 3 * 2), "2.0 GB")


class VerifyTests(unittest.TestCase):
    def test_usb_connection_rebuilds_lost_forward(self):
        client = api.Client("127.0.0.1:8765")
        client.adb_port = 8765
        response = Mock()
        refused = urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
        with patch.object(api.urllib.request, "urlopen", side_effect=[refused, response]), \
             patch.object(api, "adb_forward", return_value=True) as forward:
            self.assertIs(client._open("/api/health"), response)
            forward.assert_called_once_with(8765)

    def test_incomplete_source_packet_is_not_a_displayed_frame(self):
        info = {"duration_ms": 10000, "vcodec": "h264", "width": 1280,
                "height": 720, "audio_channels": 2, "audio_rate": 48000}
        with patch.object(verify.probe, "probe", return_value=info), \
             patch.object(verify, "_compare", return_value=(0.99, 299)), \
             patch.object(verify, "decode_count", side_effect=[(299, ""), (298, "")]):
            options = dict(expect_duration_ms=10000, expect_frames=300,
                           ffprobe="ffprobe", source=info)
            self.assertTrue(verify.verify("ffmpeg", "in", "out", **options)["ok"])
            self.assertFalse(verify.verify("ffmpeg", "in", "out", **options)["ok"])


if __name__ == "__main__":
    unittest.main()
