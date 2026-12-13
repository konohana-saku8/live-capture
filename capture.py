# -*- coding: utf-8 -*-
"""Bilibili live danmaku / Super Chat collector.

Protocol details are ported from danmaku-it/collector (WBI signing, 16-byte
packet header, zlib/brotli nesting, SUPER_CHAT_MESSAGE_JPN translation,
emoticon payload decoding). The client asks for protover=2 (zlib) by default
so Termux does not need to compile brotli.

One RoomWorker thread per live room: several rooms can be captured at the same
time, each with its own state, buffers and reconnect loop.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import http.cookiejar
import json
import os
import re
import struct
import threading
import time
import urllib.parse
import urllib.request
import zlib

from rooms import PARAM_KEYS, is_test_room, live_probe_interval
from recorder import LiveRecorder
from recordings import RecordingService
from raw_fields import RawCache

try:
    import brotli
    HAVE_BROTLI = True
except ImportError:
    brotli = None
    HAVE_BROTLI = False

try:
    from websockets.asyncio.client import connect
    WS_IMPORT_ERROR = ""
except Exception as exc:                       # pragma: no cover - depends on pip
    connect = None
    WS_IMPORT_ERROR = str(exc)

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
]

HEADER = struct.Struct(">IHHII")
HEADER_SIZE = 16
OP_HEARTBEAT = 2
OP_HEARTBEAT_REPLY = 3
OP_MESSAGE = 5
OP_AUTH = 7
OP_AUTH_REPLY = 8
PROTO_ZLIB = 2
PROTO_BROTLI = 3
CLIENT_PROTO_VER = 1

EMOTE_PX = 20
EMOTE_BIG_PX = 40
EMOTE_TOKEN_RE = re.compile(r"\[([^\[\]\s][^\[\]]{0,31})\]")


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Packet:
    __slots__ = ("operation", "proto_ver", "body")

    def __init__(self, operation, proto_ver, body):
        self.operation = operation
        self.proto_ver = proto_ver
        self.body = body


def pack_packet(operation, body=b"", header_ver=CLIENT_PROTO_VER, sequence=1):
    return HEADER.pack(HEADER_SIZE + len(body), HEADER_SIZE, header_ver,
                       operation, sequence) + body


def pack_auth(room_id, token, uid=0, protover=2):
    payload = {"uid": uid, "roomid": room_id, "protover": protover,
               "platform": "web", "type": 2, "key": token}
    return pack_packet(OP_AUTH,
                       json.dumps(payload, separators=(",", ":")).encode("utf-8"))


def pack_heartbeat():
    return pack_packet(OP_HEARTBEAT, b"[object Object]")


def iter_packets(data):
    offset, total = 0, len(data)
    while offset + HEADER_SIZE <= total:
        packet_len, header_len, proto_ver, operation, _seq = \
            HEADER.unpack_from(data, offset)
        if packet_len < HEADER_SIZE or offset + packet_len > total:
            return
        yield Packet(operation, proto_ver,
                     data[offset + header_len: offset + packet_len])
        offset += packet_len


def _decompress(proto_ver, body):
    if proto_ver == PROTO_ZLIB:
        return zlib.decompress(body)
    if proto_ver == PROTO_BROTLI:
        if not HAVE_BROTLI:
            raise RuntimeError("brotli 未安装，把压缩协议改成 2 (zlib)")
        return brotli.decompress(body)
    return body


def _json_objects(body):
    try:
        obj = json.loads(body.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return
    if isinstance(obj, dict):
        yield obj
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                yield item


def load_messages(packet):
    if packet.proto_ver in (PROTO_ZLIB, PROTO_BROTLI):
        try:
            inflated = _decompress(packet.proto_ver, packet.body)
        except Exception:
            return
        nested = list(iter_packets(inflated))
        if nested:
            for sub in nested:
                if sub.proto_ver in (PROTO_ZLIB, PROTO_BROTLI):
                    yield from load_messages(sub)
                else:
                    yield from _json_objects(sub.body)
        else:
            yield from _json_objects(inflated)
        return
    yield from _json_objects(packet.body)


def parse_auth_reply(packet):
    try:
        obj = json.loads(packet.body.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def parse_popularity(packet):
    if len(packet.body) == 4:
        return struct.unpack(">I", packet.body)[0]
    return None


# ---------------- protobuf payloads (ported from danmaku-it/collector) -------

def _read_varint(buf, index):
    shift, value = 0, 0
    while index < len(buf):
        byte = buf[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, index
        shift += 7
        if shift > 63:
            return None, index
    return None, index


def _decode_fields(raw):
    """Shallow protobuf decode: varints as int, length-delimited as bytes."""
    if not isinstance(raw, (bytes, bytearray)):
        return None
    fields, index, total = {}, 0, len(raw)
    while index < total:
        key, index = _read_varint(raw, index)
        if key is None:
            return None
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, index = _read_varint(raw, index)
            if value is None:
                return None
            fields[field] = value
        elif wire == 2:
            size, index = _read_varint(raw, index)
            if size is None or index + size > total:
                return None
            fields[field] = raw[index:index + size]
            index += size
        elif wire == 5:
            index += 4
        elif wire == 1:
            index += 8
        else:
            return None
    return fields


def _pb_text(value):
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else ""


def parse_interact_word_v2(pb_base64):
    """INTERACT_WORD_V2：字段 1=uid、2=uname、5=msg_type、6=room_id、7=timestamp。"""
    try:
        raw = base64.b64decode(str(pb_base64 or ""))
    except (TypeError, ValueError):
        return None
    fields = _decode_fields(raw)
    if not fields or fields.get(1) is None:
        return None
    return {"uid": fields.get(1), "uname": _pb_text(fields.get(2)),
            "msg_type": fields.get(5, 0), "room_id": fields.get(6),
            "timestamp": fields.get(7)}


def parse_send_gift_v2(pb_base64):
    """SEND_GIFT_V2：礼物在字段 10，用户资料在字段 15。"""
    try:
        raw = base64.b64decode(str(pb_base64 or ""))
    except (TypeError, ValueError):
        return None
    top = _decode_fields(raw)
    if not top:
        return None
    gift = _decode_fields(top.get(10) or b"")
    if not gift:
        return None
    user = _decode_fields(top.get(15) or b"") or {}
    base = _decode_fields(user.get(2) or b"") or {}
    medal = _decode_fields(user.get(3) or b"") or {}
    medal_inner = _decode_fields(medal.get(1) or b"") or {}
    gift_name = _pb_text(gift.get(2))
    if not gift_name:
        return None
    return {"uid": _as_int(top.get(1)) or _as_int(user.get(1)),
            "uname": _pb_text(base.get(1)),
            "giftId": _as_int(gift.get(1)), "giftName": gift_name,
            "num": _as_int(gift.get(3)) or 1, "price": _as_int(gift.get(5)),
            "coin_type": _pb_text(gift.get(8)) or "gold",
            "tid": _pb_text(gift.get(9)), "timestamp": _as_int(gift.get(10)),
            "medal_name": _pb_text(medal_inner.get(11)) or _pb_text(medal.get(3)),
            "medal_level": _as_int(medal.get(2))}


# ---------------- emoticons (ported from danmaku-it/collector/collector.py) ----

def _https(url):
    url = str(url or "")
    return url.replace("http://", "https://", 1) if url.startswith("http://") else url


def _emote_key(name):
    return str(name or "").strip().strip("[]").strip()


def _emote_px(node):
    try:
        height = int(node.get("height") or 0)
    except (TypeError, ValueError):
        height = 0
    return EMOTE_BIG_PX if height > 64 else EMOTE_PX


def _emoticon_payload(head):
    """Return (whole-message emoticon, name -> emoticon node)."""
    single, table = {}, {}
    if not isinstance(head, list):
        return single, table
    for index in (13, 12):
        if len(head) <= index or not isinstance(head[index], dict):
            continue
        node = head[index]
        if node.get("url") or node.get("emoticon_unique"):
            single = single or node
        for name, item in (node.get("emots") or {}).items():
            if isinstance(item, dict) and item.get("url"):
                table.setdefault(_emote_key(name), item)
    for index in (15, 14):
        node = head[index] if len(head) > index else None
        if not isinstance(node, dict) or not node.get("extra"):
            continue
        try:
            extra = json.loads(node["extra"])
        except (TypeError, ValueError):
            extra = None
        if isinstance(extra, dict):
            for name, item in (extra.get("emots") or {}).items():
                if isinstance(item, dict) and item.get("url"):
                    table.setdefault(_emote_key(name), item)
        break
    return single, table


def _used_emotes(text, single, table):
    """Only keep the emoticons that actually occur in the message."""
    used = {}
    for name, node in table.items():
        if name and "[%s]" % name in text:
            used[name] = [_https(node.get("url") or ""), _emote_px(node)]
    if single:
        url = _https(single.get("url") or "")
        name = _emote_key(text)
        if url and name and text.strip().startswith("[") and text.strip().endswith("]"):
            used.setdefault(name, [url, _emote_px(single)])
    return used


class BiliApi:
    """Anonymous-capable HTTP client: buvid seeding, WBI signing, room/token info."""

    def __init__(self, config):
        self.user_agent = DEFAULT_UA
        self.timeout = float(config.get("http_timeout") or 10)
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar))
        self._mixin_key = None
        self._mixin_key_at = 0.0
        self._ready = False
        self.warning = ""
        for name, key in (("SESSDATA", "sessdata"),
                          ("DedeUserID", "dede_user_id"),
                          ("buvid3", "buvid3")):
            if config.get(key):
                self._set_cookie(name, str(config[key]))
        # 网页上传的 cookie CSV 全量注入；只接受 CSV 账号，不再手填凭证。
        extra = config.get("_cookies") or {}
        if isinstance(extra, dict):
            for name, value in extra.items():
                if name and value:
                    self._set_cookie(str(name), str(value))

    def _request(self, url, referer="https://live.bilibili.com/"):
        req = urllib.request.Request(url, headers={
            "User-Agent": self.user_agent,
            "Referer": referer,
            "Accept": "application/json, text/plain, */*",
        })
        with self._opener.open(req, timeout=self.timeout) as resp:
            return resp.read()

    def _get_json(self, url, referer="https://live.bilibili.com/"):
        return json.loads(self._request(url, referer).decode("utf-8"))

    def _set_cookie(self, name, value, domain=".bilibili.com"):
        self._jar.set_cookie(http.cookiejar.Cookie(
            0, name, value, None, False, domain, False, False, "/", True,
            False, None, True, None, None, {},
        ))

    def cookies(self):
        return {c.name: c.value for c in self._jar}

    def cookie_header(self):
        return "; ".join("%s=%s" % (c.name, c.value) for c in self._jar)

    def ensure_cookies(self):
        if self._ready:
            return
        if "buvid3" not in self.cookies():
            try:
                self._request("https://www.bilibili.com/",
                              referer="https://www.bilibili.com/")
            except Exception:
                pass
        try:
            spi = self._get_json(
                "https://api.bilibili.com/x/frontend/finger/spi",
                referer="https://www.bilibili.com/")
            data = spi.get("data") or {}
            if data.get("b_3"):
                self._set_cookie("buvid3", data["b_3"])
            if data.get("b_4"):
                self._set_cookie("buvid4", data["b_4"])
        except Exception:
            pass
        if self.cookies().get("SESSDATA") and not self.cookies().get("DedeUserID"):
            try:
                nav = self._get_json(
                    "https://api.bilibili.com/x/web-interface/nav",
                    referer="https://www.bilibili.com/")
                mid = (nav.get("data") or {}).get("mid")
                if mid:
                    self._set_cookie("DedeUserID", str(mid))
            except Exception:
                pass
        self._ready = True

    def _refresh_mixin_key(self):
        nav = self._get_json(
            "https://api.bilibili.com/x/web-interface/nav",
            referer="https://www.bilibili.com/")
        wbi = (nav.get("data") or {}).get("wbi_img") or {}
        img_key = (wbi.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
        sub_key = (wbi.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
        if not img_key or not sub_key:
            raise RuntimeError("nav 未返回 wbi keys")
        raw = img_key + sub_key
        self._mixin_key = "".join(raw[i] for i in MIXIN_KEY_ENC_TAB)[:32]
        self._mixin_key_at = time.time()
        return self._mixin_key

    def mixin_key(self):
        if self._mixin_key is None or time.time() - self._mixin_key_at > 1800:
            return self._refresh_mixin_key()
        return self._mixin_key

    def sign(self, params):
        try:
            key = self.mixin_key()
        except Exception as exc:
            self.warning = "WBI 签名不可用，改用无签名请求：%s" % exc
            plain = dict(params)
            plain["wts"] = int(time.time())
            return urllib.parse.urlencode(sorted(plain.items()))
        signed = dict(params)
        signed["wts"] = int(time.time())
        filtered = {k: "".join(ch for ch in str(v) if ch not in "!'()*")
                    for k, v in signed.items()}
        query = urllib.parse.urlencode(sorted(filtered.items()))
        filtered["w_rid"] = hashlib.md5((query + key).encode("utf-8")).hexdigest()
        return urllib.parse.urlencode(sorted(filtered.items()))

    def resolve_room(self, room_id):
        self.ensure_cookies()
        query = self.sign({"room_id": room_id, "web_location": "444.8"})
        url = ("https://api.live.bilibili.com/xlive/web-room/v1/index/"
               "getInfoByRoom?" + query)
        data = self._get_json(url)
        if data.get("code") != 0:
            raise RuntimeError("getInfoByRoom code=%s %s" %
                               (data.get("code"), data.get("message")))
        payload = data.get("data") or {}
        room = payload.get("room_info") or {}
        anchor = (payload.get("anchor_info") or {}).get("base_info") or {}
        return {"real_room_id": _as_int(room.get("room_id"), room_id),
                "title": room.get("title") or "",
                "uname": anchor.get("uname") or "",
                "live_status": _as_int(room.get("live_status")),
                # 本场开播的 unix 秒（只在播时有意义），用于补记开播时间
                "live_time": _as_int(room.get("live_start_time") or
                                     room.get("live_time")),
                "online": _as_int(room.get("online"))}

    def get_danmu_info(self, room_id):
        self.ensure_cookies()
        query = self.sign({"id": room_id, "type": 0, "web_location": "444.8"})
        url = ("https://api.live.bilibili.com/xlive/web-room/v1/index/"
               "getDanmuInfo?" + query)
        data = self._get_json(url)
        if data.get("code") != 0:
            raise RuntimeError("getDanmuInfo code=%s %s" %
                               (data.get("code"), data.get("message")))
        payload = data.get("data") or {}
        token = payload.get("token") or ""
        hosts = payload.get("host_list") or []
        if not token or not hosts:
            raise RuntimeError("getDanmuInfo 返回空 token/host_list")
        return token, hosts

    def get_play_urls(self, room_id, qn=10000):
        """返回同一档 AVC/FLV 的 CDN 地址，以及平台确认的档位（0 表示未知）。"""
        self.ensure_cookies()
        query = self.sign({"room_id": room_id, "qn": qn, "platform": "web",
                           "protocol": "0", "format": "0", "codec": "0",
                           "ptype": 8})
        url = ("https://api.live.bilibili.com/xlive/web-room/v2/index/"
               "getRoomPlayInfo?" + query)
        try:
            data = self._get_json(url)
        except (OSError, ValueError):
            data = {}
        if data.get("code") == 0:
            info = (data.get("data") or {}).get("playurl_info") or {}
            streams = (info.get("playurl") or {}).get("stream") or []
            by_qn = {}
            for stream in streams:
                if stream.get("protocol_name") != "http_stream":
                    continue
                for fmt in stream.get("format") or []:
                    if fmt.get("format_name") != "flv":
                        continue
                    for codec in fmt.get("codec") or []:
                        base = codec.get("base_url")
                        if codec.get("codec_name") != "avc" or not base:
                            continue
                        actual = _as_int(codec.get("current_qn"))
                        for node in codec.get("url_info") or []:
                            if node.get("host"):
                                by_qn.setdefault(actual, []).append(
                                    node["host"] + base + (node.get("extra") or ""))
            if by_qn:
                requested = _as_int(qn)
                # 优先目标档，其次取不超过目标的最高档，再取可用的最低档。
                lower = [n for n in by_qn if 0 < n <= requested]
                actual = max(lower) if lower else min((n for n in by_qn if n), default=0)
                return by_qn[actual], actual

        # 新接口暂不可用或没有可录的 FLV，沿用旧接口保住录制。
        query = self.sign({"cid": room_id, "qn": qn, "platform": "web",
                           "web_location": "444.8"})
        url = ("https://api.live.bilibili.com/room/v1/Room/playUrl?" + query)
        data = self._get_json(url)
        if data.get("code") != 0:
            raise RuntimeError("playUrl code=%s %s" %
                               (data.get("code"), data.get("message")))
        payload = data.get("data") or {}
        durl = payload.get("durl") or []
        urls = [item.get("url") for item in durl
                if isinstance(item, dict) and item.get("url")]
        if not urls:
            raise RuntimeError("playUrl 返回空直播流")
        return urls, _as_int(payload.get("current_qn"))

    @staticmethod
    def websocket_urls(host_list):
        urls = []
        for host in host_list:
            name, port = host.get("host"), host.get("wss_port")
            if name and port:
                urls.append("wss://%s:%s/sub" % (name, port))
        fallback = "wss://broadcastlv.chat.bilibili.com:443/sub"
        if fallback not in urls:
            urls.append(fallback)
        return urls


def fetch_room_brief(room_id, timeout=3):
    """Lightweight room info for the room list; no WBI signing required.

    Also fetches the anchor's name / avatar so the web UI can show basic
    room info; both extra calls are best-effort.
    """
    url = ("https://api.live.bilibili.com/room/v1/Room/"
           "get_info?room_id=%d" % _as_int(room_id))
    req = urllib.request.Request(url, headers={
        "User-Agent": DEFAULT_UA, "Referer": "https://live.bilibili.com/"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("code") != 0:
        raise RuntimeError("room info code=%s" % data.get("code"))
    info = data.get("data") or {}
    out = {"title": str(info.get("title") or ""),
           "uid": _as_int(info.get("uid")),
           "short_id": _as_int(info.get("short_id")),
           "live_status": _as_int(info.get("live_status")),
           "live_time": _as_int(info.get("live_time")),
           "online": _as_int(info.get("online")),
           "uname": "", "face": ""}
    if out["uid"]:
        # card 是无需登录态的公开接口，最稳；先取它，头像/名字缺失再用直播区接口兜底。
        _fill_identity_from_card(out, timeout)
        if not out["face"] or not out["uname"]:
            try:
                mreq = urllib.request.Request(
                    "https://api.live.bilibili.com/live_user/v1/Master/info?uid=%d"
                    % out["uid"],
                    headers={"User-Agent": DEFAULT_UA,
                             "Referer": "https://live.bilibili.com/"})
                with urllib.request.urlopen(mreq, timeout=timeout) as mresp:
                    master = json.loads(mresp.read().decode("utf-8"))
                minfo = (master.get("data") or {}).get("info") or {}
                out["uname"] = out["uname"] or str(minfo.get("uname") or "")
                out["face"] = out["face"] or str(minfo.get("face") or "")
            except Exception:
                pass
    return out


def fetch_room_by_uid(uid, timeout=3):
    """按 up 主 uid 找直播间，再补一份完整房间信息。

    采集器以 up 主 uid 为单位添加：填 uid 就能自动拿到房间号、昵称、头像、
    直播状态与人气。没有开通直播间的主播会抛错。
    """
    uid = _as_int(uid)
    if uid <= 0:
        raise ValueError("up 主 uid 必须是正整数")
    url = ("https://api.live.bilibili.com/room/v1/Room/"
           "getRoomInfoOld?mid=%d" % uid)
    req = urllib.request.Request(url, headers={
        "User-Agent": DEFAULT_UA, "Referer": "https://live.bilibili.com/"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("code") != 0:
        raise RuntimeError("uid 查询 code=%s" % data.get("code"))
    info = data.get("data") or {}
    rid = _as_int(info.get("roomid"))
    if rid <= 0:
        raise RuntimeError("该 uid 没有开通直播间")
    try:
        out = fetch_room_brief(rid, timeout=timeout)
    except Exception:
        out = {"title": str(info.get("title") or ""), "uid": uid,
               "short_id": 0, "live_status": _as_int(info.get("liveStatus")),
               "live_time": 0, "online": _as_int(info.get("online")),
               "uname": "", "face": str(info.get("face") or "")}
    out["room_id"] = rid
    if not _as_int(out.get("uid")):
        out["uid"] = uid
    if _as_int(out.get("live_status")) == 1 and not _as_int(out.get("live_time")):
        out["live_time"] = _as_int(info.get("live_time"))
    return out


def fetch_identity(uid, timeout=3):
    """按 uid 取头像昵称（公开接口），给账号/直播间共用。失败返回空串。"""
    out = {"uid": _as_int(uid), "uname": "", "face": ""}
    if out["uid"]:
        _fill_identity_from_card(out, timeout)
    return out


def _fill_identity_from_card(out, timeout):
    """用 x/web-interface/card 公开接口把 uname/face 填进 out（原地修改）。"""
    try:
        req = urllib.request.Request(
            "https://api.bilibili.com/x/web-interface/card?mid=%d" % out["uid"],
            headers={"User-Agent": DEFAULT_UA,
                     "Referer": "https://www.bilibili.com/"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        card = (data.get("data") or {}).get("card") or {}
        out["uname"] = str(card.get("name") or "")
        out["face"] = str(card.get("face") or "")
    except Exception:
        pass


def build_danmaku(room_id, info, now_ms):
    """Flatten one DANMU_MSG info array, including emoticon image URLs."""
    try:
        head = info[0] if isinstance(info[0], list) else []
        profile = info[2] if len(info) > 2 and isinstance(info[2], list) else []
        user = {}
        if len(head) > 15 and isinstance(head[15], dict):
            user = head[15].get("user") or {}
        base = user.get("base") or {}
        medal = user.get("medal") or {}
        uid = _as_int(user.get("uid")) or _as_int(profile[0] if profile else 0)
        uname = base.get("name") or (profile[1] if len(profile) > 1 else "") or ""
        event_time = _as_int(head[4]) // 1000 if len(head) > 4 else 0
        text = str(info[1] or "")
        single, table = _emoticon_payload(head)
        emote_map = _used_emotes(text, single, table)
        return {"room_id": room_id, "uid": uid, "uname": uname,
                "text": text, "event_time": event_time,
                "received_at": now_ms,
                "medal_name": medal.get("name") or "",
                "medal_level": _as_int(medal.get("level")),
                "guard_level": _as_int(medal.get("guard_level")),
                "is_admin": 1 if len(profile) > 2 and profile[2] else 0,
                "is_emoticon": 1 if single else 0,
                "emote_url": _https(single.get("url") or ""),
                "emote_px": _emote_px(single),
                "emote_map": emote_map}
    except (IndexError, TypeError, ValueError, AttributeError):
        return None


def extract_sc(room_id, data, now_ms):
    """Flatten one SUPER_CHAT_MESSAGE payload (mirrors danmaku-it)."""
    sc_id = data.get("id")
    if sc_id is None:
        return None
    user = data.get("user_info") or {}
    medal = data.get("medal_info") or {}
    start = _as_int(data.get("start_time")) or now_ms // 1000
    return {"sc_id": str(sc_id), "room_id": room_id,
            "uid": _as_int(data.get("uid")), "uname": user.get("uname") or "",
            "price": _as_int(data.get("price")), "message": data.get("message") or "",
            "message_trans": (data.get("message_trans") or "").strip() or None,
            "start_time": start, "end_time": _as_int(data.get("end_time")),
            "received_at": now_ms,
            "guard_level": _as_int(user.get("guard_level")),
            "medal_name": medal.get("medal_name") or "",
            "medal_level": _as_int(medal.get("medal_level")),
            "raw_json": json.dumps(data, ensure_ascii=False, separators=(",", ":"))}


GUARD_NAMES = {1: "总督", 2: "提督", 3: "舰长"}
# INTERACT_WORD.msg_type：1=进入（默认不记，受 record_enter 控制）
INTERACT_KINDS = {2: "follow", 3: "share", 4: "special_follow", 5: "mutual_follow"}
INTERACT_LABELS = {"follow": "关注了主播", "share": "分享了直播间",
                   "special_follow": "特别关注", "mutual_follow": "互相关注"}


def event_row(room_id, kind, data, now_ms):
    data = data if isinstance(data, dict) else {}
    sender = data.get("sender_info")
    sender = sender if isinstance(sender, dict) else {}
    winner = data.get("winner_info")
    winner = winner if isinstance(winner, dict) else {}
    return {"room_id": room_id, "kind": kind,
            "uid": _as_int(data.get("uid") or sender.get("uid")
                           or winner.get("uid")),
            "uname": (data.get("uname") or data.get("username")
                      or data.get("sender_name") or sender.get("uname")
                      or winner.get("uname") or ""),
            "detail": _event_detail(kind, data),
            "event_time": _as_int(data.get("start_time") or data.get("timestamp")),
            "received_at": now_ms,
            "raw_json": json.dumps(data, ensure_ascii=False, separators=(",", ":"))[:4000]}


def _event_detail(kind, data):
    if kind == "live":
        return "开播" if data.get("live") else "下播"
    if kind == "guard":
        level = _as_int(data.get("guard_level"))
        name = data.get("gift_name") or GUARD_NAMES.get(level) or "舰长"
        return "%s ×%s" % (name, _as_int(data.get("num")) or 1)
    if kind == "gift":
        gift = data.get("gift") if isinstance(data.get("gift"), dict) else {}
        name = (data.get("giftName") or data.get("gift_name")
                or gift.get("giftName") or gift.get("gift_name") or "礼物")
        num = _as_int(data.get("num")) or _as_int(gift.get("num")) or 1
        action = str(data.get("action") or "").strip() or "投喂"
        return "%s %s ×%s" % (action, name, num)
    if kind == "red_pocket":
        name = data.get("gift_name") or data.get("giftName") or ""
        total = _as_int(data.get("total_price") or data.get("gift_price"))
        text = "人气红包" + ((" · " + str(name)) if name else "")
        if total > 0:
            text += " · ¥%s" % _money(total)
        return text
    if kind == "enter":
        return "进入直播间"
    if kind in INTERACT_LABELS:
        return INTERACT_LABELS[kind]
    if kind == "sc_delete":
        return "删除 SC：%s" % (data.get("ids") or data.get("id") or "")
    return kind


def _money(value):
    """金瓜子换算成元：1000 = ¥1，去掉多余的小数零。"""
    return ("%.2f" % (value / 1000.0)).rstrip("0").rstrip(".")


COUNT_KEYS = ("messages", "danmaku", "sc", "events", "duplicates", "sc_trans")
# 「只在开播时采集」时，没开播就只隔一会儿探一次直播状态
WATCH_INTERVAL = 45


def blank_state():
    return {"running": False, "room_id": 0, "label": "", "real_room_id": 0,
            "title": "", "uname": "", "live_status": 0, "online": 0,
            "live_started_at": 0, "waiting": False, "live_only": False,
            "started_at": 0, "stopped_at": 0, "last_packet_at": 0,
            "last_error": "", "warning": "", "reconnects": 0,
            "popularity": 0, "configured": True,
            "recording": False, "record_started_at": 0, "record_bytes": 0,
            "record_path": "", "record_error": "", "record_qn": 250,
            "record_qn_actual": 0, "record_status": "idle",
            "counts": {k: 0 for k in COUNT_KEYS}}


class LiveChecks:
    """Both consumers use the same room snapshot and serialize refreshes per room."""

    def __init__(self):
        self.lock = threading.Lock()
        self.room_locks = {}
        self.results = {}

    def read(self, room, interval, fetch):
        with self.lock:
            room_lock = self.room_locks.setdefault(room, threading.Lock())
        with room_lock:
            previous = self.results.get(room)
            if previous and time.monotonic() - previous[0] < interval:
                checked, info, error = previous
                if error:
                    raise RuntimeError(error)
                return checked, info
            try:
                info = fetch(room)
            except Exception as exc:
                self.results[room] = (time.monotonic(), None, str(exc) or type(exc).__name__)
                raise
            checked = time.monotonic()
            self.results[room] = (checked, info, None)
            return checked, info

    def invalidate(self, room):
        with self.lock:
            room_lock = self.room_locks.get(room)
        if room_lock:
            with room_lock:
                self.results.pop(room, None)


class RoomWorker:
    """One room's websocket loop, state and write buffer."""

    def __init__(self, manager, room_id, label, cfg):
        self.manager = manager
        self.store = manager.store
        self.lock = manager.lock
        self.log = manager.log
        self.room_id = room_id
        self.label = label or ("房间 %s" % room_id)
        self.cfg = cfg
        self.tag = "[%s] " % self.label
        self.state = blank_state()
        self.state.update({"room_id": room_id, "label": self.label,
                           "running": True,
                           "started_at": int(time.time() * 1000)})
        self._stop = threading.Event()
        self._dm_buf = []
        self._pending_trans = {}
        self.run_id = 0
        self.thread = None
        self.recorder = None
        self.record_qn = _as_int(cfg.get("record_qn")) or 250
        data_dir = os.path.dirname(os.path.abspath(self.store.path))
        # 原始报文在解析之前落盘，解析失败/被丢弃的消息也能事后回溯。
        self.raw_cache = RawCache(data_dir, log=self.log)
        if cfg.get("auto_record"):
            self.recorder = LiveRecorder(
                data_dir, room_id, self.label, self.log,
                on_state=lambda **kw: self._set(**kw),
                recordings=getattr(manager, "recordings", None))
            # 单独一个 API 实例，避免录制线程和弹幕线程共用 urllib opener
            self.record_api = BiliApi(cfg)
        else:
            self.record_api = None

    # ---- state helpers ----
    def _set(self, **kwargs):
        with self.lock:
            self.state.update(kwargs)

    def _inc(self, key, amount=1):
        with self.lock:
            self.state["counts"][key] += amount

    def _publish(self, kind, rows):
        """刚入库的数据推给页面；推送失败不能影响采集本身。"""
        if not rows:
            return
        # _raw 是给入库提取字段用的完整原始报文（几 KB/条），不能推给页面；
        # 页面只需要展示字段，raw_json 已在入库前清空。
        clean = [{k: v for k, v in row.items()
                  if k not in ("_raw", "raw_json")} for row in rows]
        try:
            self.manager.publish(kind, clean)
        except Exception as exc:
            self.log("warn", self.tag + "实时推送失败：%s" % exc)

    def _start_recording(self):
        if not self.recorder or self._stop.is_set():
            return
        try:
            started = _as_int(self.state.get("live_started_at"))
            now = int(time.time() * 1000)
            # state 里的开播时间可能是上一场残留的（下播不清零、补记分支不覆盖），
            # 离现在太远就当成没有，免得录像被挂到前一天的场次上。
            if not started or abs(now - started) > 6 * 3600 * 1000:
                started = now
                self._set(live_started_at=now)
            self.recorder.start(
                self.record_api,
                live_started_at=started,
                qn=self.record_qn)
        except Exception as exc:
            self._set(record_error="启动录制失败：%s" % exc)
            self.log("error", self.tag + "启动录制失败：%s" % exc, exc=exc)

    def _stop_recording(self, reason=""):
        if not self.recorder:
            return
        try:
            self.recorder.stop(reason)
        except Exception as exc:
            self.log("warn", self.tag + "停止录制失败：%s" % exc)

    def start(self):
        self.thread = threading.Thread(
            target=self._thread_main, name="capture-%s" % self.room_id,
            daemon=True)
        self.thread.start()

    def request_stop(self):
        self._stop.set()
        self._stop_recording("手动停止")
        # 先落状态再等线程：网页与 API 立刻就能读到「已停止」。
        self._set(running=False, stopped_at=int(time.time() * 1000))

    # ---- network loop ----
    def _thread_main(self):
        try:
            asyncio.run(self._main())
        except Exception as exc:
            self._set(last_error="采集线程异常：%s" % exc)
            self.log("error", self.tag + "采集线程异常：%s" % exc, exc=exc)
        finally:
            self._stop_recording("采集线程退出")
            self._flush_danmaku()
            # 原始报文是缓冲写的（50 条或 2 秒），停下前把尾巴落盘
            self.raw_cache.flush()
            if self.run_id:
                self.store.end_run(self.run_id)
            with self.lock:
                if self.manager.workers.get(self.room_id) is self:
                    self.state["running"] = False
                    self.state["stopped_at"] = int(time.time() * 1000)

    async def _main(self):
        room, cfg = self.room_id, self.cfg
        api = BiliApi(cfg)
        live_only = bool(cfg.get("live_only"))
        self._set(live_only=live_only)
        self.run_id = self.store.start_run(room, cfg)
        backoff = 1.0
        last_idle_probe = None
        active_start = 0
        try:
            while not self._stop.is_set():
                try:
                    settings = self._window_settings()
                    scheduled = settings.get("live_windows_enabled") or settings.get("live_poll") is False
                    checks = self.manager.live_checks
                    default = (self.manager.config_getter().get("notify_live_seconds", 60)
                               if checks else WATCH_INTERVAL)
                    interval = live_probe_interval(settings, default)
                    continuing = bool(active_start and self.state.get("live_status") == 1)
                    if not continuing:
                        if interval is None:
                            last_idle_probe = None
                            if not self.state.get("waiting"):
                                self._wait_for_live()
                            await self._sleep(1)
                            continue
                        if last_idle_probe is not None:
                            remaining = last_idle_probe + interval - time.monotonic()
                            if remaining > 0:
                                await self._sleep(min(1, remaining))
                                continue
                    known = True
                    try:
                        if checks:
                            checked, info = await asyncio.to_thread(
                                checks.read, room, 0 if continuing else interval, api.resolve_room)
                        else:
                            info = await asyncio.to_thread(api.resolve_room, room)
                            checked = time.monotonic()
                    except Exception as exc:
                        if continuing and scheduled:
                            raise
                        info = {"real_room_id": room, "title": "", "uname": "",
                                "live_status": 0, "online": 0}
                        checked = time.monotonic()
                        known = False
                        self._set(warning="房间信息获取失败，直接用输入房间号：%s" % exc)
                    self._set(real_room_id=info["real_room_id"],
                              title=info.get("title", ""),
                              uname=info.get("uname", ""),
                              live_status=info.get("live_status", 0),
                              online=info.get("online", 0),
                              warning=api.warning)
                    # 只在开播时采集：没开播就不连弹幕服务器，只定时探状态。
                    # 真开播时 live_start_time 一定有值；状态说在播但开播时间是
                    # 0（"0000-00-00"），是 B 站的瞬时抖动/轮播误报，当没开播。
                    # 探状态失败（known=False）同样当没开播：连上也收不到东西
                    # （_serve 第一圈就会断开），只会补记出幻影「开播」。
                    live_on = (info.get("live_status") == 1 and
                               _as_int(info.get("live_time")) > 0)
                    if interval is None and info.get("live_time") != active_start:
                        live_on = False
                    if live_on:
                        active_start = info["live_time"]
                        last_idle_probe = None
                        self._start_recording()
                    else:
                        active_start = 0
                        self._stop_recording("未开播")
                    if (live_only or scheduled) and not live_on:
                        last_idle_probe = checked
                        self._wait_for_live()
                        continue
                    token, hosts = await asyncio.to_thread(
                        api.get_danmu_info, info["real_room_id"])
                    urls = api.websocket_urls(hosts)
                    ws = await self._connect(api, info["real_room_id"],
                                             token, urls, cfg)
                    backoff = 1.0
                    self._set(last_error="", waiting=False)
                    if live_only or scheduled:
                        self._note_live_start(info)
                    await self._serve(ws, info["real_room_id"], self.run_id, cfg)
                except Exception as exc:
                    if self._stop.is_set():
                        break
                    with self.lock:
                        self.state["reconnects"] += 1
                    self._set(last_error=str(exc))
                    self.log("warn", self.tag + "连接中断：%s，%.0f 秒后重连" %
                             (exc, backoff))
                    await self._sleep(backoff)
                    backoff = min(60.0, backoff * 2)
        finally:
            if self.run_id:
                self.store.end_run(self.run_id)

    def _window_settings(self):
        rooms = self.manager.rooms
        return (rooms.get(self.room_id) or {}) if rooms else {}

    def _wait_for_live(self):
        """没开播：状态标成「等待开播」，由外层循环隔一会儿再探一次。"""
        self._stop_recording("等待开播")
        with self.lock:
            was_waiting = self.state["waiting"]
            self.state["waiting"] = True
            self.state["live_status"] = 0
        if not was_waiting:
            self.log("info", self.tag + "等待开播检测")

    def _note_live_start(self, info):
        """只在开播时采集：连上时按开播时间补一条「开播」记录。

        B 站不会在我们连上时补发 LIVE 消息，没有这条记录，这一场的数据就会
        落进「场间」。已经处在「开播」状态时不重复写，避免把同一场切两半。
        """
        last = self.store.last_live_mark(self.room_id)
        if last and last[1] == "开播":
            self._start_recording()
            return
        now = int(time.time() * 1000)
        ts = _as_int(info.get("live_time")) * 1000
        if not ts or ts > now or now - ts > 24 * 3600 * 1000:
            ts = now
        row = event_row(self.room_id, "live", {"live": 1, "start_time": ts // 1000},
                        ts)
        row["run_id"] = self.run_id
        row["_raw"] = {"live": 1, "start_time": ts // 1000}
        row["raw_json"] = ""
        try:
            self.store.insert_event(row)
            self._inc("events")
            self._publish("events", [row])
            self._set(live_started_at=ts)
            self._start_recording()
            self.log("info", self.tag + "在播，补记开播时间")
        except Exception as exc:
            self.log("warn", self.tag + "补记开播时间失败：%s" % exc)

    async def _connect(self, api, room_id, token, urls, cfg):
        protover = _as_int(cfg.get("protover"), 2)
        if protover == 3 and not HAVE_BROTLI:
            protover = 2
            self._set(warning="brotli 未安装，已退回 zlib（protover=2）")
        headers = {"User-Agent": api.user_agent,
                   "Origin": "https://live.bilibili.com",
                   "Referer": "https://live.bilibili.com/"}
        cookie = api.cookie_header()
        if cookie:
            headers["Cookie"] = cookie
        uid = _as_int(api.cookies().get("DedeUserID"))
        last = "无可用服务器"
        for url in urls:
            if self._stop.is_set():
                break
            ws = None
            try:
                ws = await connect(url, additional_headers=headers,
                                   open_timeout=10, close_timeout=3,
                                   ping_interval=None, max_size=None,
                                   compression=None)
                await ws.send(pack_auth(room_id, token, uid, protover))
                reply = await asyncio.wait_for(self._await_auth(ws), timeout=12)
                if reply and _as_int(reply.get("code"), -1) == 0:
                    self.log("info", self.tag + "已连接 %s（protover=%s）" %
                             (url, protover))
                    return ws
                last = "鉴权被拒：%s" % reply
            except Exception as exc:
                last = str(exc)
            if ws is not None:
                try:
                    await ws.close()
                except Exception:
                    pass
            self.log("warn", self.tag + "%s 连接失败：%s" % (url, last))
        raise ConnectionError("所有弹幕服务器都连不上：%s" % last)

    async def _await_auth(self, ws):
        while True:
            raw = await ws.recv()
            if not isinstance(raw, (bytes, bytearray)):
                continue
            for packet in iter_packets(raw):
                if packet.operation == OP_AUTH_REPLY:
                    return parse_auth_reply(packet)

    async def _serve(self, ws, room_id, run_id, cfg):
        heartbeat = asyncio.create_task(self._heartbeat(ws, cfg))
        stale = max(30, _as_int(cfg.get("stale_seconds"), 120))
        live_only = bool(cfg.get("live_only"))
        last = time.time()
        try:
            while not self._stop.is_set():
                # 只在开播时采集：收到下播就断开，回去等下一场
                if self.state.get("live_status") != 1:
                    settings = self._window_settings()
                    if live_only or settings.get("live_windows_enabled") or settings.get("live_poll") is False:
                        self.log("info", self.tag + "已下播，断开连接等下一场")
                        break
                try:
                    # 1 秒一醒：停止采集时不用等满一个长 recv 超时
                    raw = await asyncio.wait_for(ws.recv(), timeout=1)
                except (asyncio.TimeoutError, TimeoutError):
                    self._flush_danmaku()
                    if time.time() - last > stale:
                        raise ConnectionError("超过 %s 秒没有收到数据" % stale)
                    continue
                last = time.time()
                if isinstance(raw, (bytes, bytearray)):
                    self._handle_frame(raw, run_id)
        finally:
            heartbeat.cancel()
            self._flush_danmaku()
            try:
                await ws.close()
            except Exception:
                pass

    async def _heartbeat(self, ws, cfg):
        period = max(10, _as_int(cfg.get("heartbeat_seconds"), 30))
        ticks = 0
        while not self._stop.is_set():
            await asyncio.sleep(1)
            ticks += 1
            # 每秒落一次库：冷清直播间不用等 recv 超时，页面能立刻收到
            if self._dm_buf:
                self._flush_danmaku()
            if ticks >= period:
                ticks = 0
                try:
                    await ws.send(pack_heartbeat())
                except Exception:
                    return

    async def _sleep(self, seconds):
        end = time.time() + seconds
        while time.time() < end and not self._stop.is_set():
            await asyncio.sleep(min(1.0, max(0.1, end - time.time())))

    # ---- packet handling ----
    def _handle_frame(self, raw, run_id):
        for packet in iter_packets(raw):
            if packet.operation == OP_HEARTBEAT_REPLY:
                pop = parse_popularity(packet)
                if pop is not None:
                    self._set(popularity=pop)
                    # 房间人气值落库：只采样不补历史，用来在趋势里看最高同接。
                    self.store.add_peak(self.room_id, int(time.time() * 1000), pop)
                continue
            if packet.operation != OP_MESSAGE:
                continue
            for message in load_messages(packet):
                self._handle_message(message, run_id)

    def _handle_message(self, message, run_id):
        self._inc("messages")
        cmd = (message.get("cmd") or "").split(":", 1)[0]
        data = message.get("data")
        now = int(time.time() * 1000)
        # 先存档再解析：只有入库成功的消息才有 raw_json，解析失败的那批恰恰
        # 是最需要原始报文的；统一在入口写，所有消息都在文件里。
        self.raw_cache.write(now, self.room_id, cmd, message)
        self._set(last_packet_at=now)
        cfg = self.cfg
        room_id = self.room_id

        if cmd == "DANMU_MSG":
            if not cfg.get("record_danmaku", True):
                return
            row = build_danmaku(room_id, message.get("info"), now)
            if row:
                row["run_id"] = run_id
                row["_raw"] = message
                self._dm_buf.append(row)
                if len(self._dm_buf) >= 50:
                    self._flush_danmaku()
            return

        if not cfg.get("record_sc", True) and cmd.startswith("SUPER_CHAT"):
            return

        if cmd == "SUPER_CHAT_MESSAGE" and isinstance(data, dict):
            row = extract_sc(room_id, data, now)
            if row is None:
                return
            pending = self._pending_trans.pop(row["sc_id"], None)
            if pending and not row.get("message_trans"):
                row["message_trans"] = pending
            row["run_id"] = run_id
            row["_raw"] = data
            row["raw_json"] = ""
            if self.store.insert_sc(row):
                self._inc("sc")
                self._publish("sc", [row])
                self.log("info", self.tag + "SC ¥%s %s：%s" %
                         (row["price"], row["uname"], (row["message"] or "")[:40]))
            else:
                self._inc("duplicates")
            return

        if cmd == "SUPER_CHAT_MESSAGE_JPN":
            payload = data if isinstance(data, dict) else message
            sc_id = payload.get("id") or payload.get("sc_id")
            text = (payload.get("message_trans") or
                    payload.get("translation") or "").strip()
            if sc_id is None or not text:
                return
            if not self.store.update_sc_translation(sc_id, text):
                if len(self._pending_trans) > 200:
                    self._pending_trans.clear()
                self._pending_trans[str(sc_id)] = text
            self._inc("sc_trans")
            return

        if cmd == "SUPER_CHAT_MESSAGE_DELETE" and isinstance(data, dict):
            ids = data.get("ids") or ([data["id"]] if data.get("id") else [])
            self.store.mark_sc_deleted(ids)
            if cfg.get("record_events", True):
                self._record_event("sc_delete", data, run_id, now)
            return

        record_events = cfg.get("record_events", True)
        record_gift = record_events and cfg.get("record_gift", True)
        record_guard = record_events and cfg.get("record_guard", True)
        record_red = record_events and cfg.get("record_red_pocket", True)
        record_enter = record_events and cfg.get("record_enter", False)
        record_interact = record_events and cfg.get("record_interact", True)

        # 礼物 / 投喂：旧报文是扁平的 SEND_GIFT；灰度房间只发 protobuf 的 V2
        if cmd == "SEND_GIFT_V2" and record_gift:
            payload = parse_send_gift_v2(
                data.get("pb") if isinstance(data, dict) else "")
            if payload:
                self._record_event("gift", payload, run_id, now)
            return
        if cmd == "SEND_GIFT" and record_gift:
            self._record_event("gift", data if isinstance(data, dict) else message,
                               run_id, now)
            return

        if cmd == "GUARD_BUY" and record_guard:
            self._record_event("guard", data if isinstance(data, dict) else message,
                               run_id, now)
            return

        # 人气红包：START 是发红包，NEW 是红包刷新 / 开出
        if cmd in ("POPULARITY_RED_POCKET_START",
                   "POPULARITY_RED_POCKET_NEW") and record_red:
            self._record_event("red_pocket",
                               data if isinstance(data, dict) else message,
                               run_id, now)
            return

        # 互动：进入默认不记（record_enter=False），关注 / 分享等由 record_interact 控制
        if cmd in ("INTERACT_WORD", "INTERACT_WORD_V2") and record_events:
            payload = data if isinstance(data, dict) else message
            if cmd == "INTERACT_WORD_V2":
                payload = parse_interact_word_v2(payload.get("pb") or "")
                if not payload:
                    return
            msg_type = _as_int(payload.get("msg_type"))
            if msg_type == 1:
                if not record_enter:
                    return
                kind = "enter"
            else:
                if not record_interact:
                    return
                kind = INTERACT_KINDS.get(msg_type)
                if not kind:
                    return
            self._record_event(kind, payload, run_id, now)
            return

        # 开播 / 下播：区分「未开播期间」与「本场直播」的数据边界
        if cmd == "LIVE":
            if self.state.get("live_status") != 1 and live_probe_interval(
                    self._window_settings(), WATCH_INTERVAL) is None:
                return
            if self.manager.live_checks:
                self.manager.live_checks.invalidate(self.room_id)
            self._set(live_status=1, live_started_at=now, waiting=False)
            self._start_recording()
            self.log("info", self.tag + "开播了")
            # 刚补记过开播（连上时就记了）就别再插一条，否则同一场被切两半
            last = self.store.last_live_mark(room_id)
            if last and last[1] == "开播" and now - last[0] < 180000:
                return
            row = event_row(room_id, "live", {"live": 1,
                                              "start_time": now // 1000}, now)
            row["run_id"] = run_id
            row["_raw"] = {"live": 1, "start_time": now // 1000}
            row["raw_json"] = ""
            self.store.insert_event(row)
            self._inc("events")
            self._publish("events", [row])
            return
        if cmd == "PREPARING":
            if self.manager.live_checks:
                self.manager.live_checks.invalidate(self.room_id)
            self._set(live_status=0)
            self._stop_recording("下播")
            self.log("info", self.tag + "下播了")
            row = event_row(room_id, "live", {"live": 0,
                                              "start_time": now // 1000}, now)
            row["run_id"] = run_id
            row["_raw"] = {"live": 0, "start_time": now // 1000}
            row["raw_json"] = ""
            self.store.insert_event(row)
            self._inc("events")
            self._publish("events", [row])
            return

    def _record_event(self, kind, data, run_id, now):
        """入库并推一条事件；礼物 / 红包 / 互动都走这里。"""
        row = event_row(self.room_id, kind, data, now)
        row["run_id"] = run_id
        row["_raw"] = data
        row["raw_json"] = ""
        self.store.insert_event(row)
        self._inc("events")
        self._publish("events", [row])
        return row

    def _flush_danmaku(self):
        if not self._dm_buf:
            return
        rows, self._dm_buf = self._dm_buf, []
        try:
            self._inc("danmaku", self.store.insert_danmaku(rows))
            self._publish("danmaku", rows)
        except Exception as exc:
            self.log("error", self.tag + "弹幕入库失败：%s" % exc, exc=exc)


class CaptureManager:
    """Multi-room capture manager: one RoomWorker per room, HTTP reads state."""

    def __init__(self, store, config_getter, log_fn, accounts=None, rooms=None,
                 publish=None, recordings=None, live_checks=None):
        self.store = store
        self.config_getter = config_getter
        self.live_checks = live_checks
        self.log = log_fn
        self.accounts = accounts
        self.rooms = rooms
        # 入库成功后把数据推给页面（SSE）；旧 server.py 不传就不推
        self.publish = publish or (lambda kind, rows: None)
        self.lock = threading.RLock()
        self.workers = {}
        self.recordings = recordings or RecordingService(
            store, os.path.dirname(os.path.abspath(store.path)), log_fn,
            config_getter=config_getter)

    @staticmethod
    def blank_state():
        return blank_state()

    def snapshot(self):
        configured = []
        if self.rooms:
            configured = self.rooms.list().get("items") or []
        with self.lock:
            workers = dict(self.workers)
        states = []
        seen = set()
        for room in configured:
            rid = _as_int(room.get("id"))
            seen.add(rid)
            worker = workers.get(rid)
            st = dict(worker.state) if worker else blank_state()
            if not worker:
                st["room_id"] = rid
                st["label"] = room.get("label") or ("房间 %s" % rid)
                st["live_status"] = _as_int(room.get("live_status"))
                st["title"] = room.get("title") or ""
                st["live_only"] = bool(room.get("live_only"))
            st["counts"] = dict(st["counts"])
            st["configured"] = True
            states.append(st)
        for rid, worker in workers.items():
            if rid in seen:
                continue
            st = dict(worker.state)
            st["counts"] = dict(st["counts"])
            st["configured"] = False
            states.append(st)
        counts = {k: sum(st["counts"].get(k, 0) for st in states)
                  for k in COUNT_KEYS}
        problems = []
        for st in states:
            if st.get("last_error"):
                problems.append("%s：%s" % (st.get("label"), st["last_error"]))
            if st.get("warning"):
                problems.append("%s：%s" % (st.get("label"), st["warning"]))
            if st.get("record_error"):
                problems.append("%s 录制：%s" % (st.get("label"),
                                               st["record_error"]))
        return {"running": any(st["running"] for st in states),
                "active": sum(1 for st in states if st["running"]),
                "rooms": states, "counts": counts,
                "storage": self.store.counts(),
                "reconnects": sum(st["reconnects"] for st in states),
                "last_packet_at": max([st["last_packet_at"] for st in states] + [0]),
                "problems": problems}

    def _cookie_cfg(self, cfg):
        if self.accounts:
            acc = self.accounts.active()
            if acc:
                cookies = acc["cookies"]
                cfg["_cookies"] = cookies
                for name, key in (("SESSDATA", "sessdata"),
                                  ("DedeUserID", "dede_user_id"),
                                  ("buvid3", "buvid3")):
                    if cookies.get(name):
                        cfg[key] = cookies[name]
                self.log("info", "使用 cookie 账号：%s" % acc["label"])
        return cfg

    def _room(self, room_id):
        if not self.rooms:
            return {"id": _as_int(room_id), "label": "房间 %s" % room_id}
        return self.rooms.get(_as_int(room_id))

    def start(self, room_id=None):
        rid = _as_int(room_id)
        if not rid and self.rooms:
            items = self.rooms.list().get("items") or []
            rid = _as_int(items[0]["id"]) if items else 0
        if not rid:
            return False, "请先在「直播间」页添加直播间"
        room = self._room(rid)
        if not room:
            return False, "直播间 %s 不在列表里，请先添加" % rid
        # 测试源只有本地视频和复用数据，连 B 站一定失败
        if is_test_room(room):
            return False, "本地测试源不连接 B 站，无需开始采集"
        with self.lock:
            worker = self.workers.get(rid)
        if worker and worker.thread and worker.thread.is_alive():
            if not worker._stop.is_set():
                return False, "该直播间已在采集"
            # 刚点过停止：等旧线程退出再拉起，避免两个线程同时写库
            worker.thread.join(timeout=2.5)
            if worker.thread.is_alive():
                return False, "上一个采集线程正在退出，请稍后再试"
        if connect is None:
            return False, "缺少依赖 websockets：%s" % (WS_IMPORT_ERROR or "未安装")
        cfg = self._cookie_cfg(dict(self.config_getter()))
        cfg["room_id"] = rid
        # 每间直播间的独立参数覆盖全局默认值
        for key in PARAM_KEYS:
            value = (room.get("params") or {}).get(key)
            if value is not None:
                cfg[key] = value
        cfg["live_only"] = bool(room.get("live_only"))
        label = room.get("label") or ("房间 %s" % rid)
        worker = RoomWorker(self, rid, label, cfg)
        with self.lock:
            self.workers[rid] = worker
        worker.start()
        self.log("info", "开始采集：%s（%s）" % (label, rid))
        return True, "已启动：%s" % label

    def stop(self, room_id=None):
        if room_id is None or not _as_int(room_id):
            return self.stop_all()
        rid = _as_int(room_id)
        with self.lock:
            worker = self.workers.get(rid)
        if not worker:
            return True, "该直播间未在运行"
        worker.request_stop()
        self.log("info", "停止采集：%s（%s）" % (worker.label, rid))
        self._reap(worker)
        return True, "已停止：%s" % worker.label

    def stop_all(self):
        with self.lock:
            workers = [w for w in self.workers.values() if w.state["running"]]
        for worker in workers:
            worker.request_stop()
            self._reap(worker)
        if workers:
            self.log("info", "已停止全部采集（%s 个直播间）" % len(workers))
        return True, "已全部停止（%s 个）" % len(workers)

    def _reap(self, worker):
        def join():
            if worker.thread and worker.thread.is_alive():
                worker.thread.join(timeout=8)
            self.log("info", "[%s] 采集线程已退出" % worker.label)
        threading.Thread(target=join, name="reap-%s" % worker.room_id,
                         daemon=True).start()
