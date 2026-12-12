# -*- coding: utf-8 -*-
"""在局域网里找到 capture 服务地址。

两条通道，都不需要访问口令：

1. **UDP 广播**：往 255.255.255.255:8766 发一句 magic，服务端回报
   ``{"app":"live-capture","lan_ip":...,"port":...}``。最快，但 Android
   的省电策略 / AP 隔离可能丢包。
2. **网段扫描**：扫本机各网卡的 /24 上的 8765，逐个 GET ``/api/health``，
   只认 ``app == "live-capture"`` 的应答。不依赖服务端新增代码，老版本也能找到。

缓存上次成功的地址，先验证再复用；换网络后验证失败会自动重扫。
只依赖标准库，CLI 和 GUI 共用。

    python -m pctools.core.discover          # 直接跑，打印结果
"""
from __future__ import annotations

import concurrent.futures
import http.client
import ipaddress
import json
import os
import socket
import sys
import time
from dataclasses import dataclass

# 与服务端 app/discovery.py 保持一致。跨仓库/跨设备用，不用互相 import。
MAGIC = b"LIVE-CAPTURE-DISCOVER-v1"
DISCOVER_PORT = 8766
REPLY_TAG = "live-capture"

DEFAULT_HTTP_PORT = 8765


@dataclass(frozen=True)
class Found:
    host: str          # "10.55.16.104:8765"，可直接填进 api.Client
    source: str        # cache / udp / scan
    ip: str
    port: int = DEFAULT_HTTP_PORT

    def __str__(self) -> str:
        return "%s（%s）" % (self.host, self.source)


# ---------------------------------------------------------------- 本机地址

def local_ips() -> list[str]:
    """枚举本机可路由的 IPv4；只取私网段，跳过回环与 169.254。

    先靠「连公网不发包」拿主网卡地址，再补 hostname 解析；这样不必解析
    ipconfig 的多语言输出，也不会被虚拟网卡的网关地址带偏。
    """
    found: list[str] = []
    for target in ("223.5.5.5", "8.8.8.8", "1.1.1.1"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.4)
        try:
            s.connect((target, 80))
            ip = s.getsockname()[0]
            if _usable(ip) and ip not in found:
                found.append(ip)
        except OSError:
            pass
        finally:
            s.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET, socket.SOCK_STREAM):
            ip = info[4][0]
            if _usable(ip) and ip not in found:
                found.append(ip)
    except OSError:
        pass
    return found


def _usable(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return (addr.is_private and not addr.is_loopback
            and not addr.is_link_local and not addr.is_unspecified)


def scan_targets(ips: list[str] | None = None, port: int = DEFAULT_HTTP_PORT
                 ) -> list[tuple[str, int]]:
    """把本机各网卡所在的 /24 展开成待扫地址（去掉网络号与广播号）。"""
    ips = ips if ips is not None else local_ips()
    targets: list[tuple[str, int]] = []
    seen: set[str] = set()
    for ip in ips:
        if not _usable(ip):
            continue
        try:
            net = ipaddress.ip_network("%s/24" % ip, strict=False)
        except ValueError:
            continue
        for host in net.hosts():
            text = str(host)
            if text not in seen:
                seen.add(text)
                targets.append((text, port))
    return targets


# ---------------------------------------------------------------- HTTP 探针

def probe(host: str, timeout: float = 0.6, port: int | None = None
          ) -> dict | None:
    """GET ``/api/health``，确认是 capture 服务才返回结果。

    ``host`` 可以是 ``ip`` 或 ``ip:port``；``port`` 显式给出时覆盖前者。
    网络错误一律返回 None，便于并发扫描里直接用。
    """
    host = str(host or "").strip()
    if not host:
        return None
    if ":" in host and not host.startswith("["):
        h, _, p = host.rpartition(":")
        try:
            host, port = h, int(p)
        except ValueError:
            pass
    port = int(port or DEFAULT_HTTP_PORT)
    conn = None
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("GET", "/api/health")
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        data = json.loads(resp.read(4096) or b"{}")
    except (OSError, ValueError, TypeError, http.client.HTTPException):
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
    if not isinstance(data, dict) or not data.get("ok"):
        return None
    # 老版本没有 app 字段：health 的 ok:true 也认，但标注来源，便于排查误判。
    if data.get("app") and data.get("app") != REPLY_TAG:
        return None
    return data


# ---------------------------------------------------------------- 两条通道

def discover_udp(timeout: float = 2.0, hints: list[str] | None = None
                 ) -> list[Found]:
    """广播询问，收集所有应答；不保证一定能收到（见模块说明）。

    ``hints`` 是已知的可能地址（例如上次缓存的 IP）：广播在 Windows 多网卡 /
    虚拟机环境下常走错网卡，对已知地址补一次单播更可靠，且同样秒回。
    """
    receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    receiver.bind(("0.0.0.0", 0))
    receiver.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    receiver.settimeout(0.3)
    results: list[Found] = []
    try:
        # 所有探测包都用 receiver 自己发：服务端把应答发回包的来源端口，
        # 换另一个 socket 发就收不到回包。
        for ip in dict.fromkeys(hints or []):
            try:
                receiver.sendto(MAGIC, (ip, DISCOVER_PORT))
            except OSError:
                pass
        for target in ("255.255.255.255", "10.255.255.255",
                       "172.16.255.255", "192.168.255.255"):
            try:
                receiver.sendto(MAGIC, (target, DISCOVER_PORT))
            except OSError:
                pass
        for ip in local_ips():
            try:
                receiver.sendto(MAGIC, (_directed_broadcast(ip), DISCOVER_PORT))
            except OSError:
                pass
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                payload, _ = receiver.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                data = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(data, dict) or data.get("app") != REPLY_TAG:
                continue
            ip = str(data.get("lan_ip") or "").strip()
            if not ip or not _usable(ip):
                continue
            port = int(data.get("port") or DEFAULT_HTTP_PORT)
            found = Found("%s:%d" % (ip, port), "udp", ip, port)
            if found not in results:
                results.append(found)
                # 拿到一个权威地址就够了，早退省得每次等满超时
                break
    finally:
        receiver.close()
    return results


def _directed_broadcast(ip: str) -> str:
    parts = ip.split(".")
    return ".".join(parts[:3] + ["255"]) if len(parts) == 4 else "255.255.255.255"


def discover_scan(ips: list[str] | None = None, port: int = DEFAULT_HTTP_PORT,
                  timeout: float = 0.35, workers: int = 64,
                  limit: int = 8) -> list[Found]:
    """并发扫本机 /24，验证 health；按响应快慢取前 ``limit`` 个。"""
    targets = scan_targets(ips, port)
    results: list[Found] = []

    def task(item: tuple[str, int]) -> Found | None:
        ip, p = item
        data = probe(ip, timeout=timeout, port=p)
        if not data:
            return None
        # health 里的 lan_ip 更权威；没有就用扫到的地址
        real_ip = str(data.get("lan_ip") or ip)
        real_port = int(data.get("port") or p)
        return Found("%s:%d" % (real_ip, real_port), "scan", real_ip, real_port)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for fut in concurrent.futures.as_completed(
                [pool.submit(task, t) for t in targets]):
            try:
                got = fut.result()
            except Exception:                          # noqa: BLE001
                continue
            if got and got not in results:
                results.append(got)
                if len(results) >= limit:
                    break
    return results


# ---------------------------------------------------------------- 缓存

CACHE_FILE = os.path.join(os.path.expanduser("~"), ".live-capture-pc",
                          "discovered.json")


def load_cache(ttl: float = 7 * 86400) -> Found | None:
    try:
        with open(CACHE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        host = str(data.get("host") or "")
        if not host or time.time() - float(data.get("at") or 0) > ttl:
            return None
        ip = host.rsplit(":", 1)[0]
        return Found(host, "cache", ip, int(data.get("port") or DEFAULT_HTTP_PORT))
    except (OSError, ValueError, TypeError):
        return None


def save_cache(found: Found) -> None:
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        tmp = CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"host": found.host, "port": found.port,
                       "at": time.time()}, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, CACHE_FILE)
    except OSError:
        pass


# ---------------------------------------------------------------- 入口

def discover(use_cache: bool = True, udp_timeout: float = 2.0,
             scan_timeout: float = 0.35, prefer_scan: bool = False
             ) -> Found | None:
    """按 缓存 → UDP → 网段扫描 的顺序找，找到的第一个可用地址返回。

    ``prefer_scan=True`` 时跳过 UDP（比如已知广播被 AP 隔离挡掉）。
    返回值已写过缓存，可直接给 ``api.Client`` 用。
    """
    hints: list[str] = []
    if use_cache:
        cached = load_cache()
        if cached:
            hints.append(cached.ip)
            if probe(cached.host, timeout=1.0):
                return cached

    found: Found | None = None
    if not prefer_scan:
        for got in discover_udp(udp_timeout, hints=hints):
            if probe(got.host, timeout=1.0):
                found = got
                break
    if found is None:
        for got in discover_scan(timeout=scan_timeout):
            if probe(got.host, timeout=1.0):
                found = got
                break
    if found:
        save_cache(found)
    return found


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="pctools.discover",
                                 description="在局域网里找 capture 服务")
    ap.add_argument("--no-cache", action="store_true", help="忽略缓存，强制重扫")
    ap.add_argument("--no-udp", action="store_true", help="跳过 UDP 广播，只扫网段")
    ap.add_argument("--udp-timeout", type=float, default=2.0)
    ap.add_argument("--scan-timeout", type=float, default=0.35)
    args = ap.parse_args(argv)
    t0 = time.monotonic()
    got = discover(use_cache=not args.no_cache, udp_timeout=args.udp_timeout,
                   scan_timeout=args.scan_timeout, prefer_scan=args.no_udp)
    if not got:
        print("没找到 capture 服务：确认手机连着同一个 Wi-Fi、服务已启动、"
              "且 8765 端口没被防火墙挡住。")
        return 1
    print("找到 %s  %.2fs" % (got, time.monotonic() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
