# -*- coding: utf-8 -*-
"""无界面入口：``python -m pctools.cli --scan`` / ``--run``。

图形界面跑不起来时（没装 PySide6、或想挂在计划任务里）用它。
"""
from __future__ import annotations

import argparse
import sys

from .core import api, config, discover, job


def _fmt_row(part: job.Part) -> str:
    secs = int(part.duration_ms / 1000)
    size = "%.1f MB" % (part.bytes / 1048576.0)
    flag = {"skip": "跳过", "done": "完成", "failed": "失败",
            "pending": "待处理"}.get(part.status, part.status)
    return "  %-28s p%-2d %5d:%02d %6d kbps %9s  %-6s %s" % (
        (part.label or str(part.rec_id))[:28], part.idx + 1,
        secs // 60, secs % 60, part.kbps, size, flag, part.message)


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except api.ApiError as exc:
        print("服务请求失败：%s" % exc, file=sys.stderr)
        return 1


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pctools",
                                 description="在 PC 上重压录像并回传手机")
    ap.add_argument("--host", default="", help="服务地址，默认读配置")
    ap.add_argument("--discover", action="store_true",
                    help="先在局域网探测地址并写回配置（缓存/UDP/扫网段）")
    ap.add_argument("--token", default=None, help="访问口令")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--scan", action="store_true", help="只列出分片")
    mode.add_argument("--dry", action="store_true", help="只下载和试算")
    mode.add_argument("--run", action="store_true", help="执行压缩并回传")
    ap.add_argument("--limit", type=int, default=0, help="最多处理几片")
    ap.add_argument("--rec", type=int, default=0, help="只处理这一场录像")
    ap.add_argument("--encoder", default="", help="nvenc/qsv/amf/x264")
    args = ap.parse_args(argv)

    cfg = config.load()
    if args.discover and not args.host:
        print("探测局域网里的 capture 服务…", flush=True)
        got = discover.discover()
        if not got:
            print("没找到；可先用 --host 手动指定")
            return 1
        print("找到 %s" % got)
        cfg["host"] = got.host
        config.save(cfg)
    host = args.host or str(cfg.get("host") or "")
    token = cfg.get("token") if args.token is None else args.token
    if args.encoder:
        cfg["encoder"] = args.encoder

    try:
        client, link = api.connect(host, str(cfg.get("fallback_host") or ""), token)
    except api.ApiError as exc:
        print("连接失败：%s" % exc)
        return 1
    print("已连接：%s（%s）" % (client.host, link))

    live, names = client.live()
    if live:
        print("当前有直播在进行：%s" % "、".join(names))

    parts = job.scan(client, int(cfg.get("min_bitrate") or 0),
                     int(cfg.get("min_part_mb") or 0) * 1024 * 1024)
    if args.rec:
        parts = [p for p in parts if p.rec_id == args.rec]
    if not parts:
        print("没有可处理的分片")
        return 0

    if args.scan or not (args.run or args.dry):
        total = sum(p.bytes for p in parts)
        print("%d 片，共 %.1f MB" % (len(parts), total / 1048576.0))
        for p in parts:
            print(_fmt_row(p))
        return 0

    session = job.Session(cfg, client,
                          log=lambda lv, msg: print("[%s] %s" % (lv, msg)))
    print("编码器：%s" % session.describe())
    if not session.ready:
        return 2

    if cfg.get("pause_when_live") and live:
        print("直播中不做高 IO 任务，结束后再跑")
        return 3

    todo = [p for p in parts if p.status != "skip"]
    if args.limit:
        todo = todo[:args.limit]
    if args.dry:
        for p in todo:
            p.status = "pending"
        print("试算 %d 片" % len(todo))

    saved = 0
    for i, part in enumerate(todo, 1):
        print("\n[%d/%d] %s" % (i, len(todo), part.title))
        if cfg.get("pause_when_live") and client.live()[0]:
            print("检测到开播，剩余分片待下次处理")
            return 3
        last_stage = ""
        def show_step(_part, name, ratio):
            nonlocal last_stage
            if sys.stdout.isatty():
                print("  %s %s" % (name, "" if ratio < 0 else "%d%%" % (ratio * 100)),
                      end="\r", flush=True)
            elif last_stage != name:
                print("  " + name, flush=True)
            last_stage = name
        session.run(part, dry=args.dry, on_step=show_step)
        print(_fmt_row(part))
        saved += part.saved
        if session.stopped:
            break
    print("\n合计省下 %.1f MB" % (saved / 1048576.0))
    if not args.dry:
        session.prune_archive()
    return int(any(p.status in ("failed", "stopped") for p in todo))


if __name__ == "__main__":
    sys.exit(main())
