# -*- coding: utf-8 -*-
"""压缩结果校验。

三条硬指标，任何一条不过就不能传回手机：

1. 时长与源分片差 ≤ 150 ms —— 弹幕轴按毫秒对齐，差一点就整体偏移
2. 视频帧数与源一致
3. 整片解码无 error，且 SSIM 不低于阈值（默认 0.96）

帧数用 ``-progress`` 里的 ``frame=`` 统计，和「完整解码一遍」合成一次，
比 ``ffprobe -count_frames`` 再单跑一遍快一倍。
"""
from __future__ import annotations

import re
import subprocess
import sys
import tempfile

from . import encoder, probe

CREATE_NO_WINDOW = 0x08000000 if sys.platform.startswith("win") else 0
DRIFT_MS = 150
SSIM_MIN = 0.96


def decode_count(ffmpeg: str, path: str, duration_ms: int = 0,
                 on_progress=None, holder=None) -> tuple[int, str]:
    """完整解码一遍，返回 ``(视频帧数, 错误输出尾部)``。"""
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-xerror", "-progress", "pipe:1",
           "-nostats", "-i", path, "-map", "0:v:0", "-map", "0:a:0?",
           "-fps_mode", "passthrough", "-f", "null", "-"]
    frames = 0
    with tempfile.TemporaryFile() as stderr, subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=stderr, text=True,
            creationflags=CREATE_NO_WINDOW) as proc:
        if holder is not None:
            holder["proc"] = proc
        try:
            for line in proc.stdout:
                key, _, value = line.strip().partition("=")
                if key == "frame" and value.isdecimal():
                    frames = int(value)
                if key == "out_time_us" and on_progress and value.isdecimal():
                    on_progress(min(1, int(value) / max(1, duration_ms * 1000)))
            proc.wait()
        finally:
            if holder is not None:
                holder.pop("proc", None)
        stderr.seek(0)
        error = stderr.read().decode("utf-8", "replace").strip()
    if proc.returncode or frames == 0:
        error = error or "解码未完成"
    return frames, error[-1500:]



def _compare(ffmpeg: str, src: str, out: str, holder=None) -> tuple[float, int]:
    """同时统计源的可解码帧数。断流的 MP4 索引可能包含不完整的末帧。"""
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-progress", "pipe:1",
           "-i", src, "-i", out, "-filter_complex",
           "[0:v:0]split[count][ref];[ref][1:v:0]ssim[quality]",
           "-map", "[count]", "-map", "[quality]", "-fps_mode", "passthrough",
           "-f", "null", "-"]
    frames = 0
    def count(value):
        nonlocal frames
        frames = value
    code, tail = encoder.run(cmd, 0, holder=holder, on_frame=count)
    match = re.search(r"All:([0-9.]+)", tail)
    return (float(match.group(1)) if not code and match else -1.0), frames


def verify(ffmpeg: str, src: str, out: str, *, expect_duration_ms: int,
           expect_frames: int = 0, check_ssim: bool = True,
           ssim_min: float = SSIM_MIN, on_stage=None, holder=None,
           ffprobe: str, source: dict) -> dict:
    """返回 ``{ok, issues, frames, duration_ms, ssim}``。"""
    issues: list[str] = []
    result = {"ok": False, "issues": issues, "frames": 0,
              "duration_ms": 0, "ssim": -1.0}
    output = probe.probe(ffprobe, out)
    result["duration_ms"] = output["duration_ms"]
    if abs(output["duration_ms"] - expect_duration_ms) > DRIFT_MS:
        issues.append("分片时长发生变化")
    if output["vcodec"] != "h264" or any(
            output[k] != source[k] for k in ("width", "height", "audio_channels", "audio_rate")):
        issues.append("编码格式、分辨率或音轨不匹配")
    if issues:
        return result

    if on_stage:
        on_stage("解码校验")
    frames, err = decode_count(ffmpeg, out, expect_duration_ms, holder=holder)
    result["frames"] = frames
    if err:
        issues.append("解码报错：%s" % err.splitlines()[-1][:160])
    if check_ssim and not issues:
        if on_stage:
            on_stage("画质比对")
        value, expect_frames = _compare(ffmpeg, src, out, holder=holder)
        result["ssim"] = value
        if value < 0:
            issues.append("SSIM 计算失败")
        elif value < ssim_min:
            issues.append("SSIM %.4f 低于 %.2f，压得太狠" % (value, ssim_min))

    elif not issues and frames != expect_frames:
        expect_frames = probe.probe(ffprobe, src, count_frames=True)["frames"]
    if not expect_frames or frames != expect_frames:
        issues.append("成品 %d 帧，源视频可解码 %d 帧" % (frames, expect_frames))
    result["ok"] = not issues
    return result
