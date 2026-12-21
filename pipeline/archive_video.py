"""Low-priority FFmpeg + Pillow timelapse generator for ThermoHuddle.

- Reuses captured JPEGs (never opens the camera).
- Renders annotated daily 30 FPS MP4s for closed days with PHT (UTC+8) timestamps
  and strictly measured, fresh sensor/detection overlays (missing values marked
  'Unavailable', never fabricated).
- Concatenates daily MP4s for 10-day complete-cycle videos so cycle rollups never
  depend on deleted original JPEGs.
- Builds condensed thesis-defense video (default every 5th frame) from daily MP4s.
- Atomic output writes and post-encode frame count verification.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple

PHT = timezone(timedelta(hours=8))
DEFAULT_FPS = 30
DEFAULT_WIDTH = 960
DEFAULT_HEIGHT = 540
DEFAULT_THREADS = 2
FRAME_COUNT_RE = re.compile(r"frame=\s*(\d+)")


class TimelapseError(RuntimeError):
    """Raised when FFmpeg encoding or verification fails."""


def find_ffmpeg(explicit_bin: Optional[str] = None) -> Optional[str]:
    if explicit_bin:
        p = Path(explicit_bin)
        if p.is_file():
            return str(p)
        found = shutil.which(explicit_bin)
        if found:
            return found
        return None
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return str(exe)
    except Exception:
        pass
    return None


def _even(n: int) -> int:
    v = max(64, int(n))
    return v - (v % 2)


def _fmt_num(value: Any, unit: str = "", digits: int = 1) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:.{digits}f}{unit}"
    return "Unavailable"


def _fmt_bool(value: Any, true_label: str = "ON", false_label: str = "OFF") -> str:
    if value is True:
        return true_label
    if value is False:
        return false_label
    return "Unavailable"


def _format_overlay_lines(
    *,
    cycle: int,
    day: int,
    capture_utc: datetime,
    sensor: Optional[Dict[str, Any]],
    vision: Optional[Dict[str, Any]],
    tz_offset_hours: int = 8,
) -> Tuple[str, str, str, str]:
    tz = timezone(timedelta(hours=tz_offset_hours))
    local_dt = capture_utc.astimezone(tz)
    tz_label = "PHT" if tz_offset_hours == 8 else f"UTC{tz_offset_hours:+d}"
    line1 = f"THERMOHUDDLE   CYCLE {cycle:02d} / DAY {day:02d}"
    line2 = f"{local_dt.strftime('%Y-%m-%d %H:%M:%S')} {tz_label}"

    temp_str = _fmt_num((sensor or {}).get("pv_c"), " C", 1)
    hum_str = _fmt_num((sensor or {}).get("humidity_pct"), "%", 0)
    heater_allowed = (sensor or {}).get("heater_allowed")
    duty_pct = (sensor or {}).get("duty_pct")
    if isinstance(duty_pct, (int, float)) and not isinstance(duty_pct, bool):
        heater_str = f"ON ({duty_pct:.0f}%)" if duty_pct > 0 and heater_allowed is not False else "OFF"
    else:
        heater_str = _fmt_bool(heater_allowed)
    fan_str = _fmt_bool((sensor or {}).get("fan_on"))

    count_val = (vision or {}).get("count")
    count_str = str(int(count_val)) if isinstance(count_val, (int, float)) and not isinstance(count_val, bool) else "Unavailable"
    dist_val = (vision or {}).get("distribution")
    dist_str = str(dist_val) if isinstance(dist_val, str) and dist_val.strip() else "Unavailable"

    line3 = f"Temp: {temp_str}   Humidity: {hum_str}   Chicks: {count_str}"
    line4 = f"Distribution: {dist_str}   Heater: {heater_str}   Fan: {fan_str}"
    return line1, line2, line3, line4


def _render_annotated_rgb(
    image_path: Path,
    *,
    width: int,
    height: int,
    overlay_lines: Tuple[str, str, str, str],
) -> bytes:
    from PIL import Image, ImageDraw, ImageFont  # type: ignore

    with Image.open(image_path) as im:
        rgb = im.convert("RGB")
        if rgb.size != (width, height):
            rgb = rgb.resize((width, height), Image.Resampling.BILINEAR)

    draw = ImageDraw.Draw(rgb, "RGBA")
    font = ImageFont.load_default()
    band_h = 68
    draw.rectangle([(0, 0), (width, band_h)], fill=(12, 18, 26, 205))
    y = 6
    colors = [
        (240, 248, 255, 255),
        (185, 215, 235, 255),
        (255, 245, 220, 255),
        (220, 235, 225, 255),
    ]
    for text, color in zip(overlay_lines, colors):
        draw.text((10, y), text, fill=color, font=font)
        y += 15
    return rgb.tobytes()


def count_video_frames(mp4_path: Path, *, ffmpeg_bin: Optional[str] = None, timeout_s: float = 120.0) -> int:
    exe = find_ffmpeg(ffmpeg_bin)
    if not exe:
        raise TimelapseError("ffmpeg binary not found")
    if not mp4_path.is_file():
        raise TimelapseError(f"video file missing: {mp4_path}")
    cmd = [exe, "-v", "info", "-i", str(mp4_path), "-map", "0:v:0", "-f", "null", "-"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    if proc.returncode != 0:
        raise TimelapseError(f"ffmpeg decode check failed ({proc.returncode}): {(proc.stderr or '')[-240:]}")
    matches = FRAME_COUNT_RE.findall(proc.stderr or "")
    if not matches:
        raise TimelapseError(f"unable to determine decoded frame count for {mp4_path}")
    return int(matches[-1])


def sources_manifest_digest(items: Sequence[Tuple[str, str]]) -> str:
    h = hashlib.sha256()
    for key, digest in items:
        h.update(key.encode("utf-8"))
        h.update(b":")
        h.update(digest.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def build_daily_timelapse(
    frames: Sequence[Dict[str, Any]],
    out_mp4: Path,
    *,
    cycle: int,
    day: int,
    fps: int = DEFAULT_FPS,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    threads: int = DEFAULT_THREADS,
    tz_offset_hours: int = 8,
    ffmpeg_bin: Optional[str] = None,
    timeout_s: float = 600.0,
) -> Dict[str, Any]:
    """Encode an annotated daily timelapse MP4 atomically and verify frame count.

    Each item in `frames` must have:
      - `path`: Path to source JPEG
      - `capture_utc`: timezone-aware datetime
      - `sha256`: str
      - `sensor`: Optional[dict] (actual matched fresh telemetry or None)
      - `vision`: Optional[dict] (actual matched detection summary or None)
    """
    if not frames:
        raise TimelapseError(f"no source photos for cycle {cycle} day {day}")
    exe = find_ffmpeg(ffmpeg_bin)
    if not exe:
        raise TimelapseError("ffmpeg binary not found; install ffmpeg or imageio-ffmpeg")

    w = _even(width)
    h = _even(height)
    out_mp4 = Path(out_mp4)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tl_", suffix=".mp4", dir=str(out_mp4.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)

    cmd = [
        exe,
        "-y",
        "-v",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{w}x{h}",
        "-r",
        str(int(fps)),
        "-i",
        "-",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "23",
        "-pix_fmt",
        "yuv420p",
        "-threads",
        str(max(1, int(threads))),
        "-movflags",
        "+faststart",
        str(tmp_path),
    ]

    proc: Optional[subprocess.Popen[bytes]] = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None
        written = 0
        try:
            for item in frames:
                lines = _format_overlay_lines(
                    cycle=cycle,
                    day=day,
                    capture_utc=item["capture_utc"],
                    sensor=item.get("sensor"),
                    vision=item.get("vision"),
                    tz_offset_hours=tz_offset_hours,
                )
                raw_rgb = _render_annotated_rgb(
                    Path(item["path"]),
                    width=w,
                    height=h,
                    overlay_lines=lines,
                )
                proc.stdin.write(raw_rgb)
                written += 1
        finally:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                # Prevent communicate() from flushing a closed stdin on POSIX.
                proc.stdin = None

        _stdout, stderr = proc.communicate(timeout=timeout_s)
        if proc.returncode != 0:
            raise TimelapseError(
                f"ffmpeg daily encode failed ({proc.returncode}): {(stderr or b'').decode('utf-8', 'replace')[-240:]}"
            )
        if not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
            raise TimelapseError("ffmpeg produced empty daily timelapse")

        decoded_frames = count_video_frames(tmp_path, ffmpeg_bin=exe)
        if decoded_frames != written:
            raise TimelapseError(
                f"frame count mismatch after encode: wrote {written}, decoded {decoded_frames}"
            )
        os.replace(tmp_path, out_mp4)
        digest = sources_manifest_digest([(str(Path(f["path"]).name), str(f.get("sha256") or "")) for f in frames])
        return {
            "path": str(out_mp4),
            "frames": decoded_frames,
            "fps": int(fps),
            "width": w,
            "height": h,
            "duration_s": round(decoded_frames / float(fps), 3),
            "sources_digest": digest,
            "size_bytes": out_mp4.stat().st_size,
        }
    except Exception:
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        raise
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _concat_mp4s(
    daily_mp4s: Sequence[Path],
    out_mp4: Path,
    *,
    ffmpeg_bin: Optional[str] = None,
    reencode_vf: Optional[str] = None,
    fps: int = DEFAULT_FPS,
    threads: int = DEFAULT_THREADS,
    timeout_s: float = 600.0,
) -> int:
    if not daily_mp4s:
        raise TimelapseError("no daily MP4 inputs provided")
    exe = find_ffmpeg(ffmpeg_bin)
    if not exe:
        raise TimelapseError("ffmpeg binary not found")
    for p in daily_mp4s:
        if not Path(p).is_file():
            raise TimelapseError(f"missing input daily timelapse: {p}")

    out_mp4 = Path(out_mp4)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    fd_list, list_name = tempfile.mkstemp(prefix=".concat_", suffix=".txt", dir=str(out_mp4.parent))
    os.close(fd_list)
    list_path = Path(list_name)
    fd_out, tmp_name = tempfile.mkstemp(prefix=".rollup_", suffix=".mp4", dir=str(out_mp4.parent))
    os.close(fd_out)
    tmp_path = Path(tmp_name)

    try:
        lines = []
        for p in daily_mp4s:
            escaped = str(Path(p).resolve()).replace("\\", "/").replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
        list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        cmd = [exe, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(list_path)]
        if reencode_vf:
            cmd.extend(
                [
                    "-vf",
                    reencode_vf,
                    "-r",
                    str(int(fps)),
                    "-an",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "fast",
                    "-crf",
                    "23",
                    "-pix_fmt",
                    "yuv420p",
                    "-threads",
                    str(max(1, int(threads))),
                    "-movflags",
                    "+faststart",
                ]
            )
        else:
            cmd.extend(["-an", "-c", "copy", "-movflags", "+faststart"])
        cmd.append(str(tmp_path))

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
        if proc.returncode != 0:
            raise TimelapseError(f"ffmpeg rollup failed ({proc.returncode}): {(proc.stderr or '')[-240:]}")
        if not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
            raise TimelapseError("ffmpeg produced empty rollup timelapse")
        decoded = count_video_frames(tmp_path, ffmpeg_bin=exe)
        os.replace(tmp_path, out_mp4)
        return decoded
    finally:
        list_path.unlink(missing_ok=True)
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def build_cycle_timelapse(
    daily_mp4s: Sequence[Path],
    out_mp4: Path,
    *,
    expected_frames: Optional[int] = None,
    fps: int = DEFAULT_FPS,
    ffmpeg_bin: Optional[str] = None,
) -> Dict[str, Any]:
    decoded = _concat_mp4s(daily_mp4s, out_mp4, ffmpeg_bin=ffmpeg_bin, reencode_vf=None, fps=fps)
    if expected_frames is not None and decoded != expected_frames:
        raise TimelapseError(
            f"cycle timelapse frame mismatch: expected {expected_frames}, decoded {decoded}"
        )
    return {
        "path": str(out_mp4),
        "frames": decoded,
        "fps": int(fps),
        "duration_s": round(decoded / float(fps), 3),
        "inputs": len(daily_mp4s),
        "size_bytes": Path(out_mp4).stat().st_size,
    }


def build_condensed_timelapse(
    daily_mp4s: Sequence[Path],
    out_mp4: Path,
    *,
    stride: int = 5,
    fps: int = DEFAULT_FPS,
    threads: int = DEFAULT_THREADS,
    ffmpeg_bin: Optional[str] = None,
) -> Dict[str, Any]:
    step = max(1, int(stride))
    vf = f"select=not(mod(n\\,{step})),setpts=N/{int(fps)}/TB"
    decoded = _concat_mp4s(
        daily_mp4s,
        out_mp4,
        ffmpeg_bin=ffmpeg_bin,
        reencode_vf=vf,
        fps=fps,
        threads=threads,
    )
    return {
        "path": str(out_mp4),
        "frames": decoded,
        "stride": step,
        "fps": int(fps),
        "duration_s": round(decoded / float(fps), 3),
        "inputs": len(daily_mp4s),
        "size_bytes": Path(out_mp4).stat().st_size,
    }
