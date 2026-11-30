import json
import logging
import math
import subprocess
from pathlib import Path
from typing import Literal

from app.config import media_tools

SIDE = 32
FRAME_BYTES = SIDE * SIDE
DecodeMode = Literal["auto", "cpu"]
LOGGER = logging.getLogger(__name__)


class MediaError(Exception):
    pass


def run_tool(binary: str, args: list[str], timeout: float = 30) -> bytes:
    try:
        result = subprocess.run(
            [binary, "-v", "error", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"{binary} 超过 {timeout:g} 秒") from exc
    except subprocess.CalledProcessError as exc:
        message = exc.stderr.decode(errors="replace").strip()[-500:]
        raise MediaError(f"{binary} 退出码 {exc.returncode}，{message}") from exc
    return result.stdout


def probe_duration(path: Path) -> float:
    output = run_tool(media_tools()[1], [
        "-protocol_whitelist", "file", "-select_streams", "V:0",
        "-show_entries", "stream=duration:format=duration", "-of", "json", str(path),
    ])
    info = json.loads(output)
    if not info.get("streams"):
        raise MediaError("没有可用的视频流")
    for metadata in (info["streams"][0], info.get("format", {})):
        try:
            duration = float(metadata.get("duration", "nan"))
        except (TypeError, ValueError):
            continue
        if duration > 0 and math.isfinite(duration):
            return duration
    raise MediaError("无法获取有效的视频时长")


def sample_times(duration: float, samples: int) -> list[float]:
    return [duration * (index / (samples + 1)) for index in range(1, samples + 1)]


def probe_video_size(path: Path) -> tuple[int, int]:
    """读取 FFmpeg 自动旋转后的画面宽高，用于还原 letterbox 检测框。"""
    output = run_tool(media_tools()[1], [
        "-protocol_whitelist", "file", "-select_streams", "V:0",
        "-show_entries", "stream=width,height:stream_side_data=rotation:stream_tags=rotate",
        "-of", "json", str(path),
    ])
    info = json.loads(output)
    if not info.get("streams"):
        raise MediaError("没有可用的视频流")
    stream = info["streams"][0]
    width, height = int(stream["width"]), int(stream["height"])
    rotation = next((item["rotation"] for item in stream.get("side_data_list", [])
                     if "rotation" in item), stream.get("tags", {}).get("rotate", 0))
    try:
        if float(rotation) % 180 == 90:
            return height, width
    except (TypeError, ValueError):
        pass
    return width, height


def contain_geometry(width: int, height: int, size: int) -> dict[str, float]:
    """返回 letterbox 缩放比例与补边偏移（与 extract_rgb_frames_contain 一致）。"""
    scale = min(size / width, size / height)
    return {"scale": scale,
            "pad_x": (size - width * scale) / 2,
            "pad_y": (size - height * scale) / 2}


def extract_gray_frames(
    path: Path, duration: float, samples: int, decode_mode: DecodeMode = "auto",
) -> bytes:
    positions = sample_times(duration, samples)
    ffmpeg, _ = media_tools()
    if decode_mode == "auto":
        try:
            return _extract_gray_frames(ffmpeg, path, positions, "auto")
        except MediaError as exc:
            LOGGER.info("%s 自动解码未成功，改用 CPU 重新抽帧：%s", path, exc)
    return _extract_gray_frames(ffmpeg, path, positions, "none")


def extract_rgb_frames(
    path: Path, duration: float, samples: int, size: int = 224,
    decode_mode: DecodeMode = "auto",
) -> bytes:
    """抽取彩色 RGB 帧供 CLIP 使用（224×224，保持比例中心裁剪）。

    复用 sample_times 的均匀采样与硬解/CPU 回退策略，失败时抛 MediaError。
    """
    positions = sample_times(duration, samples)
    ffmpeg, _ = media_tools()
    if decode_mode == "auto":
        try:
            return _extract_rgb_frames(ffmpeg, path, positions, size, "auto")
        except MediaError as exc:
            LOGGER.info("%s 自动解码未成功，改用 CPU 重新抽彩色帧：%s", path, exc)
    return _extract_rgb_frames(ffmpeg, path, positions, size, "none")


def extract_rgb_frames_contain(
    path: Path, duration: float, samples: int, size: int = 640,
    decode_mode: DecodeMode = "auto",
) -> bytes:
    """抽取彩色 RGB 帧供目标检测使用（letterbox 缩放，保留完整画面）。

    与 extract_rgb_frames 的中心裁剪不同，检测模型需要看到画面边缘的物体，
    故用 force_original_aspect_ratio=decrease + pad 补边到 size×size。
    """
    positions = sample_times(duration, samples)
    ffmpeg, _ = media_tools()
    if decode_mode == "auto":
        try:
            return _extract_rgb_contain(ffmpeg, path, positions, size, "auto")
        except MediaError as exc:
            LOGGER.info("%s 自动解码未成功，改用 CPU 重新抽检测帧：%s", path, exc)
    return _extract_rgb_contain(ffmpeg, path, positions, size, "none")


def _extract_rgb_contain(
    ffmpeg: str, path: Path, positions: list[float], size: int, hwaccel: str,
) -> bytes:
    frames = bytearray()
    frame_bytes = size * size * 3
    vf = (f"scale={size}:{size}:force_original_aspect_ratio=decrease:flags=bicubic,"
          f"pad={size}:{size}:(ow-iw)/2:(oh-ih)/2:color=black,format=rgb24")
    for position in positions:
        frame = run_tool(ffmpeg, [
            "-nostdin", "-filter_threads", "1", "-protocol_whitelist", "file",
            "-ss", f"{position:.9f}", "-threads", "1",
            "-hwaccel:V:0", hwaccel, "-i", str(path),
            "-map", "0:V:0", "-frames:v", "1", "-vf", vf,
            "-threads", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ])
        if len(frame) != frame_bytes:
            raise MediaError(f"{position:.3f} 秒处未取到完整检测帧")
        frames.extend(frame)
    return bytes(frames)


def _extract_rgb_frames(
    ffmpeg: str, path: Path, positions: list[float], size: int, hwaccel: str,
) -> bytes:
    frames = bytearray()
    frame_bytes = size * size * 3
    vf = (f"scale={size}:{size}:force_original_aspect_ratio=increase:flags=bicubic,"
          f"crop={size}:{size},format=rgb24")
    for position in positions:
        frame = run_tool(ffmpeg, [
            "-nostdin", "-filter_threads", "1", "-protocol_whitelist", "file",
            "-ss", f"{position:.9f}", "-threads", "1",
            "-hwaccel:V:0", hwaccel, "-i", str(path),
            "-map", "0:V:0", "-frames:v", "1", "-vf", vf,
            "-threads", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
        ])
        if len(frame) != frame_bytes:
            raise MediaError(f"{position:.3f} 秒处未取到完整彩色帧")
        frames.extend(frame)
    return bytes(frames)


def _extract_gray_frames(ffmpeg: str, path: Path, positions: list[float], hwaccel: str) -> bytes:
    frames = bytearray()
    for position in positions:
        frame = run_tool(ffmpeg, [
            "-nostdin", "-filter_threads", "1", "-protocol_whitelist", "file",
            "-ss", f"{position:.9f}", "-threads", "1",
            "-hwaccel:V:0", hwaccel, "-i", str(path),
            "-map", "0:V:0", "-frames:v", "1",
            "-vf", f"scale={SIDE}:{SIDE}:flags=bicubic,format=gray",
            "-threads", "1", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
        ])
        if len(frame) != FRAME_BYTES:
            raise MediaError(f"{position:.3f} 秒处未取得完整灰度帧")
        frames.extend(frame)
    return bytes(frames)
