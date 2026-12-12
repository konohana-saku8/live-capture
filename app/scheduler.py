"""按房间检查动态，全天检查与指定时段共用抓取结果。"""
from __future__ import annotations

from concurrent.futures import Future
from datetime import datetime, time as clock_time, timedelta
import threading
import time
from typing import Any

from dynamics import DynamicsFetcher
from rooms import BEIJING

from .settings import as_int


class DynamicScheduler:
    def __init__(self, store, config, logs, fetcher_cls=DynamicsFetcher,
                 rooms=None, accounts=None):
        self.store = store
        self.config = config
        self.logs = logs
        self.fetcher_cls = fetcher_cls
        self.rooms = rooms
        self.accounts = accounts          # AccountStore：取当前启用账号的 cookie
        self.lock = threading.RLock()
        self.last_result: dict[str, Any] = {"ok": False, "msg": "尚未拉取", "ts": 0}
        self._stop = threading.Event()
        # room_id -> (上次未成功时间, 退避秒数, 连续次数)。空结果和失败都进这里，
        # 关键是都**不写 dyn_last_ts**，当天还有机会补抓。
        self._fail: dict[int, tuple[float, int, int]] = {}
        self._inflight = {}
        self.legacy_alert_times = {}
        self._thread: threading.Thread | None = None

    # ---------- 目标 ----------

    def targets(self) -> list[int]:
        """所有打开了「采集动态」的 uid（「立即拉取」针对单个 up 主时用不到）。"""
        items = self.rooms.collect_targets("collect_dynamics") \
            if self.rooms is not None else []
        mids = [as_int(x.get("uid")) for x in items]
        mids = [m for m in mids if m > 0]
        if not mids:
            legacy = as_int(self.config.get().get("dyn_mid"))
            if legacy:
                mids = [legacy]
        return mids

    def auto_rooms(self) -> list[dict[str, Any]]:
        """打开了定时抓取的采集器（各自带时:分）。"""
        return [r for r in self.rooms.collect_targets("collect_dynamics")
                if r.get("dyn_poll") or r.get("dyn_windows")] if self.rooms else []

    # ---------- 拉取 ----------

    def active_cookie(self) -> dict:
        """当前启用账号的 cookie（匿名用户返回空 dict）。

        抓动态带登录态能绕开 B站对匿名请求的 412 风控；账号过期时 SESSDATA
        还在，接口仍可能失败，但会走退避重试，不会静默整天丢数据。
        """
        active = self.accounts.active() if self.accounts is not None else None
        return dict((active or {}).get("cookies") or {})

    def auth_label(self) -> str:
        """日志 / 页面状态里显示的抓取身份，便于区分匿名风控与账号异常。"""
        active = self.accounts.active() if self.accounts is not None else None
        if not active:
            return "匿名"
        return "账号 %s" % (active.get("label") or active.get("profile", {}).get("uname")
                            or "未命名")

    def pull_one(self, mid: int, reason: str = "手动", limit: int = 20):
        mid = as_int(mid)
        with self.lock:
            future = self._inflight.get(mid)
            owner = future is None
            if owner:
                self._inflight[mid] = future = Future()
        if not owner:
            return future.result()
        try:
            items, _ = self.fetcher_cls(cookies=self.active_cookie()).fetch(mid, limit=limit)
            rooms = [r for r in self.rooms.collect_targets("collect_dynamics")
                     if r.get("uid") == mid] if self.rooms else []
            alerts = [(r["id"], r.get("dyn_notify_epoch", 0), self.legacy_alert_times.get(mid, 0))
                      for r in rooms if r.get("feishu_webhook_set") and r.get("notify_dynamic")]
            n = self.store.upsert_dynamics(items, alerts=alerts)
            if n:
                ts = int(time.time() * 1000)
                for room in rooms:
                    self.rooms.settings(room["id"], {"dyn_last_ts": ts})
                with self.lock:
                    self._fail.pop(mid, None)
            future.set_result((len(items), n))
            return future.result()
        except Exception as exc:
            future.set_exception(exc)
            raise
        finally:
            with self.lock:
                self._inflight.pop(mid, None)

    def pull(self, reason: str = "手动", limit: int = 20, mid: int = 0) -> dict[str, Any]:
        mids = [as_int(mid)] if as_int(mid) > 0 else self.targets()
        if not mids:
            result = {"ok": False, "msg": "没有开启「采集动态」的 up 主",
                      "ts": int(time.time() * 1000)}
            with self.lock:
                self.last_result = result
            return result
        ok, done, total, errors = True, 0, 0, []
        auth = self.auth_label()
        for one in mids:
            try:
                got, _ = self.pull_one(one, reason, limit)
                if not got:
                    raise ValueError("接口返回 0 条动态")
                total += got
                done += 1
            except Exception as exc:            # 单个 up 失败不影响其他
                ok = False
                errors.append("uid %s：%s" % (one, exc))
        ts = int(time.time() * 1000)
        if errors and not done:
            msg = "%s拉取失败（%s）：%s" % (reason, auth, "；".join(errors))
        else:
            msg = "%s拉取 %d 位 up 主，共 %d 条（%s）%s" % (
                reason, done, total, auth,
                ("；失败 " + "；".join(errors)) if errors else "")
        result = {"ok": ok, "msg": msg, "ts": ts, "count": total,
                  "mids": mids, "auth": auth}
        self.logs.add("info" if ok else "error", msg)
        with self.lock:
            self.last_result = result
        return result

    def status(self) -> dict[str, Any]:
        with self.lock:
            out = dict(self.last_result)
        out["total"] = self.store.list_dynamics(limit=1)[0]
        out["targets"] = self.targets()
        out["auto"] = [as_int(x.get("id")) for x in self.auto_rooms()]
        return out

    # ---------- 定时 ----------

    def start(self) -> None:
        """定时线程常驻：某位 up 主随时打开定时，30 秒内就生效。"""
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="dyn-scheduler")
        self._thread.start()

    def next_check(self, room, now=None):
        if not room.get("collect_dynamics") or not room.get("uid"):
            return None
        now = time.time() if now is None else now
        today = datetime.fromtimestamp(now, BEIJING).date()
        last = room.get("dyn_last_ts", 0) / 1000
        with self.lock:
            retry = self._fail.get(room["uid"], (0, 0, 0))
        earliest = max(now, retry[0] + retry[1])
        candidates = []
        if room.get("dyn_poll"):
            interval = room.get("dyn_interval") or self.config.get().get("notify_dyn_seconds", 300)
            candidates.append(max(earliest, last + interval))
        for window in room.get("dyn_windows", []):
            dates = ([datetime.fromisoformat(window["date"]).date()] if window["date"] else
                     [today + timedelta(days=d) for d in (-1, 0, 1, 2)])
            for day in dates:
                start = datetime.combine(day, clock_time.fromisoformat(window["start"]), BEIJING)
                end = datetime.combine(day, clock_time.fromisoformat(window["end"]), BEIJING)
                if end <= start:
                    end += timedelta(days=1)
                due = max(earliest, start.timestamp(), last + window["seconds"])
                if due >= end.timestamp():
                    continue
                if window.get("stop_after_new") and start.timestamp() <= now < end.timestamp():
                    midnight = datetime.combine(day, clock_time.min, BEIJING)
                    if self.store.found_dynamic_in_window(room["uid"], start.timestamp(),
                                                          end.timestamp(), midnight.timestamp()):
                        continue
                candidates.append(due)
        return min(candidates, default=None)

    def _loop(self):
        while not self._stop.wait(5):
            try:
                self._tick()
            except Exception as exc:
                self.logs.add("error", "动态计划检查出错：%s" % exc, exc=exc)

    def _tick(self):
        for room in self.rooms.collect_targets("collect_dynamics"):
            room = self.rooms.get(room["id"])
            if not room:
                continue
            now = time.time()
            due = self.next_check(room, now)
            if due is None or due > now:
                continue
            uid = room["uid"]
            try:
                got, _ = self.pull_one(uid, "计划")
                if not got:
                    raise ValueError("接口返回 0 条动态")
            except Exception as exc:
                with self.lock:
                    streak = self._fail.get(uid, (0, 0, 0))[2] + 1
                    delay = min(60 * 2 ** min(streak - 1, 5), 1800)
                    self._fail[uid] = (time.time(), delay, streak)
                    self.last_result = {"ok": False, "msg": str(exc),
                                        "ts": int(time.time() * 1000), "mids": [uid]}
                self.logs.add("warn", "动态检查失败（%s），%d 秒后可重试：%s" % (uid, delay, exc))
                continue
            with self.lock:
                self.last_result = {"ok": True, "msg": "计划检查 %d 条动态" % got,
                                    "ts": int(time.time() * 1000), "count": got, "mids": [uid]}

    def stop(self) -> None:
        self._stop.set()
