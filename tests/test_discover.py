# -*- coding: utf-8 -*-
"""局域网探测的纯逻辑测试（不发广播、不扫真网段）。"""
import unittest
from unittest.mock import patch

from pctools.core import discover


class DiscoverLogicTest(unittest.TestCase):
    def test_scan_targets_expands_24(self):
        targets = discover.scan_targets(["10.55.16.36"])
        self.assertEqual(len(targets), 254)
        self.assertIn(("10.55.16.1", 8765), targets)
        self.assertIn(("10.55.16.254", 8765), targets)
        self.assertNotIn(("10.55.16.0", 8765), targets)
        self.assertNotIn(("10.55.16.255", 8765), targets)

    def test_scan_targets_skips_invalid_ips(self):
        self.assertEqual(discover.scan_targets(["127.0.0.1"]), [])
        self.assertEqual(discover.scan_targets(["169.254.1.2"]), [])
        self.assertEqual(discover.scan_targets(["not-an-ip"]), [])

    def test_probe_rejects_foreign_service(self):
        with patch("pctools.core.discover.http.client") as hc:
            conn = hc.HTTPConnection.return_value
            resp = conn.getresponse.return_value
            resp.status = 200
            resp.read.return_value = b'{"ok":true,"app":"something-else"}'
            self.assertIsNone(discover.probe("10.0.0.1"))

    def test_probe_accepts_capture_health(self):
        body = ('{"ok":true,"app":"live-capture","lan_ip":"10.0.0.5",'
                '"port":8765}').encode()
        with patch("pctools.core.discover.http.client") as hc:
            conn = hc.HTTPConnection.return_value
            resp = conn.getresponse.return_value
            resp.status = 200
            resp.read.return_value = body
            data = discover.probe("10.0.0.5")
            self.assertEqual(data["lan_ip"], "10.0.0.5")
            conn.request.assert_called_once_with("GET", "/api/health")

    def test_probe_accepts_legacy_health(self):
        # 老版本没有 app 字段，凭 ok:true 认
        with patch("pctools.core.discover.http.client") as hc:
            conn = hc.HTTPConnection.return_value
            resp = conn.getresponse.return_value
            resp.status = 200
            resp.read.return_value = b'{"ok":true,"ts":123}'
            self.assertIsNotNone(discover.probe("10.0.0.1"))

    def test_probe_handles_http_error(self):
        with patch("pctools.core.discover.http.client") as hc:
            conn = hc.HTTPConnection.return_value
            conn.getresponse.return_value.status = 404
            self.assertIsNone(discover.probe("10.0.0.1"))

    def test_cache_roundtrip(self):
        import json
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "discovered.json")
            with patch.object(discover, "CACHE_FILE", path):
                found = discover.Found("10.0.0.9:8765", "udp", "10.0.0.9")
                discover.save_cache(found)
                self.assertTrue(os.path.exists(path))
                with open(path, encoding="utf-8") as fh:
                    raw = json.load(fh)
                self.assertEqual(raw["host"], "10.0.0.9:8765")
                self.assertEqual(raw["port"], 8765)

    def test_discover_prefers_cache_when_valid(self):
        cached = discover.Found("10.0.0.7:8765", "cache", "10.0.0.7")
        with patch.object(discover, "load_cache", return_value=cached), \
             patch.object(discover, "probe", return_value={"ok": True}), \
             patch.object(discover, "discover_udp") as udp, \
             patch.object(discover, "discover_scan") as scan:
            self.assertEqual(discover.discover(), cached)
            udp.assert_not_called()
            scan.assert_not_called()

    def test_discover_falls_back_to_scan(self):
        with patch.object(discover, "load_cache", return_value=None), \
             patch.object(discover, "discover_udp", return_value=[]), \
             patch.object(discover, "probe", return_value={"ok": True}), \
             patch.object(discover, "discover_scan",
                          return_value=[discover.Found("10.0.0.8:8765",
                                                       "scan", "10.0.0.8")]) as scan, \
             patch.object(discover, "save_cache"):
            got = discover.discover()
            self.assertEqual(got.host, "10.0.0.8:8765")
            scan.assert_called_once()


if __name__ == "__main__":
    unittest.main()
