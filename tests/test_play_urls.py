import unittest
from unittest.mock import patch

from capture import BiliApi


def codec(name, qn, host="https://cdn"):
    return {"codec_name": name, "current_qn": qn, "base_url": "/live",
            "url_info": [{"host": host, "extra": "?signed=1"}]}


def play_info(codecs):
    stream = {"protocol_name": "http_stream",
              "format": [{"format_name": "flv", "codec": codecs}]}
    return {"code": 0, "data": {"playurl_info": {"playurl": {"stream": [stream]}}}}


class TestPlayUrls(unittest.TestCase):
    def setUp(self):
        self.api = BiliApi({})
        self.api._ready = True
        self.sign = self.enter_mock("sign", return_value="signed")

    def enter_mock(self, name, **kwargs):
        mock = patch.object(self.api, name, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def test_exact_quality_and_codec_across_reconnects(self):
        streams = [codec("avc", 10000), codec("hevc", 250),
                   codec("avc", 250, "https://a"), codec("avc", 250, "https://b")]
        self.enter_mock("_get_json", side_effect=[play_info(streams), play_info(streams[:2])])
        self.assertEqual(self.api.get_play_urls(123, 250),
                         (["https://a/live?signed=1", "https://b/live?signed=1"], 250))
        self.assertEqual(self.api.get_play_urls(123, 250),
                         (["https://cdn/live?signed=1"], 10000))
        self.assertEqual([call.args[0]["qn"] for call in self.sign.call_args_list], [250, 250])

    def test_legacy_fallback_does_not_invent_actual_quality(self):
        legacy = {"code": 0, "data": {"durl": [{"url": "https://legacy/live"}]}}
        for unavailable in [play_info([codec("hevc", 250)]), OSError("timeout")]:
            with patch.object(self.api, "_get_json", side_effect=[unavailable, legacy]):
                self.assertEqual(self.api.get_play_urls(123, 250), (["https://legacy/live"], 0))
