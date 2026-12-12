# -*- coding: utf-8 -*-
"""采集器列表：网页里增删，持久化在 data/rooms.json。

一个采集器对应一位 up 主：条目里既存 up 主 uid / 昵称 / 头像，也存解析出来的
直播间号，弹幕与 SC 仍按房间号（id）分表存放，历史数据不用迁移。

采集状态不在文件里（由 CaptureManager 持有），重启服务后所有采集器默认未采集；
需要的话在配置页打开「服务启动时自动采集」。

每个采集器可以选择采集哪些数据（collect_live / collect_dynamics）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone

# 每间直播间可覆盖的采集参数（服务级配置 host/port/token 等不在此列）
PARAM_KEYS = ("protover", "heartbeat_seconds", "stale_seconds",
              "record_danmaku", "record_sc", "record_events", "record_guard",
              "record_gift", "record_red_pocket", "record_enter",
              "record_interact", "auto_record", "record_qn")
# 采集器可以选择采哪些数据
COLLECT_KEYS = ("collect_live", "collect_dynamics", "live_only")
# 推送开关：按 up 主各存一份，默认开（房间 webhook 为空时一律不推）
NOTIFY_KEYS = ("notify_live", "notify_dynamic")

BEIJING = timezone(timedelta(hours=8))


def validate_live_windows(rows, minimum=20):
    if not isinstance(rows, list):
        raise ValueError("检测时段必须是列表")
    clean = []
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError("第 %d 个检测时段格式错误" % i)
        start, end = row.get("start"), row.get("end")
        if not all(isinstance(v, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", v)
                   for v in (start, end)) or start == end:
            raise ValueError("第 %d 个时段需要不同的开始和结束时间（HH:MM）" % i)
        day = row.get("date", "")
        if day != "":
            try:
                if date.fromisoformat(day).isoformat() != day:
                    raise ValueError
            except (ValueError, TypeError):
                raise ValueError("第 %d 个一次性时段需要开始日期（YYYY-MM-DD）" % i)
        interval = row.get("seconds")
        if type(interval) is not int or not minimum <= interval <= 3600:
            raise ValueError("第 %d 个时段的检测间隔须为 %d–3600 秒的整数" % (i, minimum))
        clean.append(dict(start=start, end=end, date=day, seconds=interval))
    return clean


def live_all_day(room):
    # Older rooms stored the all-day flag only as a fallback for enabled windows.
    return room.get("live_poll", not room.get("live_windows_enabled") or
                    bool(room.get("live_outside_windows")))


def live_probe_interval(room, default, now=None):
    """北京时间，左闭右开；跨零点的一次性窗口归属开始日。"""
    baseline = (room.get("live_interval") or default) if live_all_day(room) else None
    if not room.get("live_windows_enabled"):
        return baseline
    local = datetime.fromtimestamp(time.time() if now is None else now, BEIJING)
    clock = local.strftime("%H:%M")
    active = [baseline] if baseline is not None else []
    for window in room.get("live_windows", []):
        start, end = window["start"], window["end"]
        day = local.date()
        if start > end and clock < end:
            day -= timedelta(days=1)
        elif not (start <= clock and (start > end or clock < end)):
            continue
        if not window["date"] or window["date"] == day.isoformat():
            active.append(window["seconds"])
    return min(active, default=None)


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# 本地测试源（test_source.py 造的假房间）没有 up 主，uid 恒为 0。前端四处、
# 动态定时抓取、动态推送都按这个判据认它；后端任何要连 B 站的入口都先问一句
# is_test_room()，免得拿假房间去调接口刷日志。
def is_test_room(room):
    return _as_int((room or {}).get("uid")) <= 0


def migrate_daily_check(item, poll):
    windows = list(item.get("dyn_windows") or [])
    if not item.get("dyn_auto") or poll:
        return windows
    hour = min(23, max(0, _as_int(item.get("dyn_hour"), 8)))
    minute = min(59, max(0, _as_int(item.get("dyn_minute"))))
    start = "%02d:%02d" % (hour, minute)
    for window in windows:
        if window.get("date"):
            continue
        a, b = window["start"], window["end"]
        if (a <= start < b) or (a > b and (start >= a or start < b)):
            return windows
    end = (hour * 60 + minute + 1) % 1440
    windows.append(dict(start=start, end="%02d:%02d" % divmod(end, 60), date="", seconds=60))
    return windows


class RoomStore:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.items = []
        self.load()

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
            items = data.get("items") if isinstance(data, dict) else data
            if isinstance(items, list):
                seen = set()
                clean = []
                for x in items:
                    rid = _as_int(x.get("id") if isinstance(x, dict) else x)
                    if rid > 0 and rid not in seen:
                        seen.add(rid)
                        clean.append(self._normalize(x if isinstance(x, dict)
                                                     else {"id": rid}))
                with self.lock:
                    self.items = clean
        except (OSError, ValueError):
            return
        if isinstance(items, list) and any(isinstance(x, dict) and
                any(k in x for k in ("dyn_auto", "dyn_hour", "dyn_minute")) for x in items):
            with self.lock:
                self._save()

    @staticmethod
    def _normalize(item):
        rid = _as_int(item.get("id"))
        params = item.get("params") if isinstance(item.get("params"), dict) else {}
        poll = bool(item.get("dyn_poll", bool(item.get("feishu_webhook")) and
                             item.get("notify_dynamic", True)))
        return {"id": rid,
                "label": str(item.get("label") or ("房间 %s" % rid))[:80],
                "title": str(item.get("title") or "")[:200],
                "uid": _as_int(item.get("uid")),
                "short_id": _as_int(item.get("short_id")),
                "live_status": _as_int(item.get("live_status")),
                "live_time": _as_int(item.get("live_time")),
                "online": _as_int(item.get("online")),
                "uname": str(item.get("uname") or "")[:80],
                "face": str(item.get("face") or "")[:300],
                "collect_live": item.get("collect_live", True) is not False,
                "collect_dynamics": item.get("collect_dynamics", True) is not False,
                # 只在开播期间连弹幕服务器；没开播就只定时探状态
                "live_only": item.get("live_only", False) is True,
                "live_poll": live_all_day(item),
                "live_interval": _as_int(item.get("live_interval")),
                "live_outside_windows": item.get("live_outside_windows") is True,
                "live_windows_enabled": item.get("live_windows_enabled") is True,
                "live_windows": item.get("live_windows", []),
                "dyn_poll": poll,
                "dyn_interval": _as_int(item.get("dyn_interval")),
                "dyn_windows": migrate_daily_check(item, poll),
                "dyn_notify_epoch": _as_int(item.get("dyn_notify_epoch")),
                "dyn_last_ts": _as_int(item.get("dyn_last_ts")),
                "feishu_webhook": str(item.get("feishu_webhook") or ""),
                "feishu_secret": str(item.get("feishu_secret") or ""),
                "notify_live": item.get("notify_live", True) is not False,
                "notify_dynamic": item.get("notify_dynamic", True) is not False,
                "params": {k: params[k] for k in PARAM_KEYS if k in params},
                "created_at": _as_int(item.get("created_at"))}

    def _save(self):
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"items": self.items}, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    @staticmethod
    def _public(item):
        room = dict(item)
        for key in ("feishu_webhook", "feishu_secret"):
            room[key + "_set"] = bool(room.pop(key, ""))
        return room

    def channel(self, room_id):
        with self.lock:
            item = next((x for x in self.items if x["id"] == _as_int(room_id)), {})
            return item.get("feishu_webhook", ""), item.get("feishu_secret", "")

    def list(self):
        with self.lock:
            return {"ok": True, "items": [self._public(x) for x in self.items]}

    def get(self, room_id):
        rid = _as_int(room_id)
        with self.lock:
            return next((self._public(x) for x in self.items if x["id"] == rid), None)

    def add(self, room_id, label="", brief=None):
        rid = _as_int(room_id)
        if rid <= 0:
            raise ValueError("房间号必须是正整数")
        brief = brief or {}
        title = str(brief.get("title") or "")
        uname = str(brief.get("uname") or "")
        given = str(label or "").strip()
        display = given or (uname[:24] or title[:24] or "房间 %s" % rid)
        with self.lock:
            for item in self.items:
                if item["id"] == rid:
                    if given:
                        item["label"] = given[:80]
                    if title:
                        item["title"] = title[:200]
                    if brief:
                        self._apply_brief(item, brief)
                    self._save()
                    return self._public(item), False
            item = self._normalize({
                "id": rid, "label": display, "title": title,
                "uid": brief.get("uid"), "short_id": brief.get("short_id"),
                "live_status": brief.get("live_status"),
                "live_time": brief.get("live_time"),
                "online": brief.get("online"),
                "uname": brief.get("uname"), "face": brief.get("face"),
                "created_at": int(time.time() * 1000)})
            self.items.append(item)
            self._save()
            return self._public(item), True

    def find_by_uid(self, uid):
        uid = _as_int(uid)
        with self.lock:
            return next((self._public(x) for x in self.items if uid and x["uid"] == uid),
                        None)

    def collect_targets(self, key="collect_dynamics"):
        """返回打开了某个采集开关的采集器（用于按 up 主拉动态）。"""
        with self.lock:
            return [self._public(x) for x in self.items if x.get(key, True)]

    @staticmethod
    def _apply_brief(item, brief):
        for key in ("uid", "short_id", "live_status", "live_time", "online"):
            item[key] = _as_int(brief.get(key))
        if brief.get("title"):
            item["title"] = str(brief["title"])[:200]
        if brief.get("uname"):
            item["uname"] = str(brief["uname"])[:80]
        if brief.get("face"):
            item["face"] = str(brief["face"])[:300]

    @staticmethod
    def _dynamic_alerts(item):
        return bool(item.get("feishu_webhook") and item.get("notify_dynamic") and
                    item.get("collect_dynamics"))

    def settings(self, room_id, patch):
        """合并保存某个采集器的开关与采集参数；不存在返回 None。"""
        rid = _as_int(room_id)
        with self.lock:
            for item in self.items:
                if item["id"] == rid:
                    params = item.setdefault("params", {})
                    was_enabled = self._dynamic_alerts(item)
                    for key, value in (patch or {}).items():
                        if key in PARAM_KEYS:
                            params[key] = value
                        elif key in COLLECT_KEYS:
                            item[key] = bool(value)
                        elif key in ("feishu_webhook", "feishu_secret"):
                            item[key] = value
                        elif key in NOTIFY_KEYS:
                            item[key] = bool(value)
                        elif key in ("live_windows", "live_windows_enabled", "live_outside_windows",
                                     "live_poll", "live_interval"):
                            item[key] = value
                        elif key in ("dyn_poll", "dyn_interval", "dyn_windows"):
                            item[key] = value
                        elif key == "dyn_last_ts":
                            item["dyn_last_ts"] = _as_int(value)
                    if "live_poll" in patch:
                        item["live_outside_windows"] = item["live_poll"]
                    elif "live_windows_enabled" in patch or "live_outside_windows" in patch:
                        item["live_poll"] = (not item["live_windows_enabled"] or
                                             item["live_outside_windows"])
                    if was_enabled != self._dynamic_alerts(item):
                        item["dyn_notify_epoch"] = time.time_ns() // 1000000
                    self._save()
                    return self._public(item)
        return None

    def refresh(self, room_id, brief):
        rid = _as_int(room_id)
        with self.lock:
            for item in self.items:
                if item["id"] == rid:
                    self._apply_brief(item, brief or {})
                    self._save()
                    return self._public(item)
        return None

    def remove(self, room_id):
        rid = _as_int(room_id)
        with self.lock:
            before = len(self.items)
            self.items = [x for x in self.items if x["id"] != rid]
            changed = before != len(self.items)
            if changed:
                self._save()
            return changed
