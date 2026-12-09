"""Lazy HEIF Pillow registration shared by metadata, previews and inference."""
import hashlib
import io
import json
import os
import subprocess
import threading
import uuid
from pathlib import Path

HEIF_EXTENSIONS = {".heic", ".heif"}
_registered = False
_lock = threading.Lock()


def is_heif(path: Path):
    if path.suffix.lower() in HEIF_EXTENSIONS:
        return True
    with path.open("rb") as stream:
        header = stream.read(32)
    return header[4:8] == b"ftyp" and any(brand in header[8:] for brand in (b"heic", b"heix", b"mif1", b"heif"))


class HeifHeaderRequired(Exception):
    pass


def compatible_metadata_batch(paths):
    """One ExifTool process per batch, instead of one per HEIF file."""
    from . import image_metadata
    result = subprocess.run(image_metadata.command() + ["-j", "-ImageWidth", "-ImageHeight", "-DateTimeOriginal", "-CreateDate", "-Orientation", "-n", *[str(p) for p in paths]], capture_output=True, encoding="utf-8", timeout=60, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    if not result.stdout:
        raise ValueError("HEIC 元数据读取失败：" + result.stderr[:160])
    return {str(Path(item["SourceFile"]).resolve()): item for item in json.loads(result.stdout)}


def compatible_metadata(path: Path):
    return compatible_metadata_batch([path])[str(path.resolve())]


def compatible_preview(path: Path):
    """Use FFmpeg's HEIF grid reader; keep libheif limits intact."""
    from PIL import Image
    from . import config
    stat = path.stat()
    stamp = f"{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}|{stat.st_ctime_ns}"
    target = config.DATA_DIR / ".workbuddy" / "image_tool" / "heif_previews" / (hashlib.sha256(stamp.encode()).hexdigest() + ".jpg")
    if target.exists():
        return Image.open(target)
    result = subprocess.run([config.media_tools()[0], "-v", "error", "-threads", "2", "-i", str(path), "-frames:v", "1", "-c:v", "mjpeg", "-q:v", "2", "-f", "image2pipe", "-"], capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    if result.returncode or not result.stdout:
        raise ValueError("HEIC 兼容解码失败，请使用支持 HEIF 网格图片的 FFmpeg：" + result.stderr.decode(errors="replace")[:160])
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.stem + "." + uuid.uuid4().hex + ".tmp")
    try:
        with Image.open(io.BytesIO(result.stdout)) as image:
            image.thumbnail((2048, 2048))
            image.convert("RGB").save(temporary, format="JPEG", quality=92)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    from . import image_history
    image_history.register_cache(path, target)
    return Image.open(target)


def open_image(path: Path, *, fallback=True):
    from PIL import Image, UnidentifiedImageError
    heif = is_heif(path)
    if heif:
        global _registered
        with _lock:
            if not _registered:
                try:
                    from pillow_heif import register_heif_opener
                    register_heif_opener()
                except (ImportError, OSError) as exc:
                    raise ValueError("HEIC 预览需要 pillow-heif，请在服务使用的 Python 环境安装 requirements.txt") from exc
                _registered = True
    try:
        return Image.open(path)
    except UnidentifiedImageError:
        if not heif or not fallback:
            raise
        return compatible_preview(path)
