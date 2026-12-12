"""局域网发现应答：收到广播后回报本机的 HTTP 地址。

设计取舍：

- 只回一句 JSON，不带任何鉴权信息；`/api/health` 本来就是免口令探针，
  这里暴露的也只有 IP 和端口，不增加攻击面。
- 用 magic 串过滤，避免回应同网段其他 UDP 广播（Android 上这类包很多）。
- 广播不保证到达（省电策略、AP 隔离、多网卡都可能丢），所以 PC 端必须
  还有网段扫描兜底；这里只负责「能收到时秒回」。

端口单独占一个，不和 HTTP 的 8765 抢。Android 上绑定 0.0.0.0 的 UDP
端口不需要特殊权限，Termux 直接可用。
"""
from __future__ import annotations

import json
import logging
import socket
import threading
import time

MAGIC = b"LIVE-CAPTURE-DISCOVER-v1"
PORT = 8766
REPLY_TAG = "live-capture"

log = logging.getLogger("discovery")


class Discoverer:
    """UDP 广播应答器；随服务启停，失败不影响主服务。"""

    def __init__(self, http_port: int, lan_ip: str, port: int = PORT):
        self.http_port = int(http_port)
        self.lan_ip = lan_ip or "127.0.0.1"
        self.port = int(port)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._sock: socket.socket | None = None

    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return True
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind(("0.0.0.0", self.port))
            sock.settimeout(0.5)
        except OSError as exc:
            log.warning("发现服务启动失败（不影响主服务）：%s", exc)
            return False
        self._sock = sock
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, name="discovery",
                                        daemon=True)
        self._thread.start()
        log.info("发现服务已启动：UDP %d → http://%s:%d/",
                 self.port, self.lan_ip, self.http_port)
        return True

    def _serve(self) -> None:
        payload = json.dumps({
            "app": REPLY_TAG, "lan_ip": self.lan_ip,
            "port": self.http_port, "ts": int(time.time() * 1000),
        }, ensure_ascii=False).encode("utf-8")
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    return
                continue
            if data.strip() != MAGIC:
                continue
            try:
                self._sock.sendto(payload, addr)
            except OSError as exc:
                log.debug("发现应答失败 %s：%s", addr, exc)

    def stop(self) -> None:
        self._stop.set()
        sock, self._sock = self._sock, None
        if sock:
            try:
                sock.close()
            except OSError:
                pass
        thread, self._thread = self._thread, None
        if thread and thread.is_alive():
            thread.join(timeout=2)
