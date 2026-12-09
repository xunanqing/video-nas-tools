"""Lossless metadata updates through ExifTool; never re-encode photo pixels."""
import json
import os
import shutil
import subprocess
import uuid
import queue
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import config

SUPPORTED = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".heic", ".heif"}
_local = threading.local()


class ExifSession:
    """One process per worker batch; each request drains both output streams."""
    def __init__(self):
        self.prefix = command()
        self.process = subprocess.Popen(self.prefix + ['-stay_open', 'True', '-@', '-'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding='utf-8', errors='replace', bufsize=1,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        self.streams = []
        for stream in (self.process.stdout, self.process.stderr):
            messages = queue.Queue()
            self.streams.append(messages)
            def read(source=stream, output=messages):
                try:
                    for line in source:
                        output.put(line)
                finally:
                    output.put(None)
            threading.Thread(target=read, daemon=True).start()
        self.sequence = 0

    def run(self, args, timeout):
        self.sequence += 1
        number = str(self.sequence)
        marker = '__image_tool_' + uuid.uuid4().hex
        payload = args[len(self.prefix):] + ['-echo4', marker, '-execute' + number]
        deadline = time.monotonic() + timeout
        self.process.stdin.write('\n'.join(payload) + '\n')
        self.process.stdin.flush()
        results = []
        for messages, end in zip(self.streams, ('{ready' + number + '}', marker)):
            lines = []
            while True:
                try:
                    line = messages.get(timeout=max(.001, deadline - time.monotonic()))
                except queue.Empty as exc:
                    raise TimeoutError('ExifTool 写入超时，原图未替换') from exc
                if line is None:
                    raise ValueError('ExifTool 进程意外退出，原图未替换')
                if line.rstrip('\r\n') == end:
                    break
                lines.append(line)
            results.append(''.join(lines))
        stdout, stderr = results
        return subprocess.CompletedProcess(args, 1 if 'Error:' in stderr else 0, stdout, stderr)

    def close(self):
        try:
            if self.process.poll() is None:
                self.process.stdin.write('-stay_open\nFalse\n')
                self.process.stdin.flush()
                self.process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            self.process.kill()
            self.process.wait()
        finally:
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                stream.close()


@contextmanager
def batch(holder=None):
    previous = getattr(_local, 'batch', None)
    owned = holder is None
    if owned:
        holder = {}
    _local.batch = holder
    try:
        yield holder
    finally:
        _local.batch = previous
        if owned and holder.get('session'):
            holder['session'].close()


def _run(args, **options):
    holder = getattr(_local, 'batch', None)
    # The argument-file protocol cannot encode literal newlines. Preserve the
    # normal argv path for unusual filenames/titles instead of altering them.
    if holder is None or any('\n' in arg or '\r' in arg for arg in args):
        return subprocess.run(args, **options)
    if not holder.get('session'):
        holder['session'] = ExifSession()
    return holder['session'].run(args, options['timeout'])


def perl_command():
    perl = os.environ.get("VIDEO_NAS_PERL") or shutil.which("perl")
    git = shutil.which("git")
    if not perl and git and os.name == "nt":
        candidate = Path(git).parent.parent / "usr" / "bin" / "perl.exe"
        if candidate.is_file():
            perl = str(candidate)
    return perl


def command() -> list[str]:
    configured = os.environ.get("VIDEO_NAS_EXIFTOOL") or config.load_settings().get("image_exiftool")
    if configured:
        if not Path(configured).is_file():
            raise ValueError("配置的 ExifTool 路径不存在")
        tool = Path(configured).resolve()
        if tool.suffix.lower() != ".exe" and perl_command():
            return [perl_command(), tool.as_posix()]
        return [str(tool)]
    found = shutil.which("exiftool")
    if found:
        return [found]
    bundled = config.DATA_DIR / ".workbuddy" / "tools" / "exiftool"
    for path in (bundled / "exiftool.exe", bundled / "exiftool-13.64_64" / "exiftool.exe"):
        if path.is_file():
            return [str(path)]
    source = bundled / "source" / "exiftool"
    perl = perl_command()
    if source.is_file() and perl:
        return [perl, source.resolve().as_posix()]
    raise ValueError("写入拍摄时间需要 ExifTool；请安装后加入 PATH，或通过 VIDEO_NAS_EXIFTOOL 指定可执行文件")


def status():
    try:
        command()
        return {"ready": True, "name": "ExifTool", "reason": "无损写入 EXIF / XMP，保留图像编码数据"}
    except ValueError as exc:
        return {"ready": False, "name": "ExifTool", "reason": str(exc)}


def write(path: Path, moment, title: str, group: str):
    if path.suffix.lower() not in SUPPORTED:
        return False
    from .image_codecs import is_heif, HEIF_EXTENSIONS
    if path.suffix.lower() not in HEIF_EXTENSIONS and is_heif(path):
        # ExifTool chooses its writer by extension. A HEIC disguised as JPG must
        # be edited under a HEIC name, then atomically replace the working copy.
        staging = path.with_name(".__image_tool_metadata_" + uuid.uuid4().hex + ".heic")
        try:
            with path.open("rb") as source, staging.open("xb") as target:
                shutil.copyfileobj(source, target)
            shutil.copystat(path, staging)
            _write(staging, moment, title, group)
            staging.replace(path)
        finally:
            staging.unlink(missing_ok=True)
        return True
    return _write(path, moment, title, group)


def _write(path: Path, moment, title: str, group: str):
    local = moment.astimezone()
    zone = local.strftime("%z")
    offset = zone[:3] + ":" + zone[3:]
    date = moment.strftime("%Y:%m:%d %H:%M:%S")
    args = command() + ["-overwrite_original", "-P", "-charset", "filename=UTF8", "-charset", "exif=UTF8",
        f"-EXIF:DateTimeOriginal={date}", f"-EXIF:CreateDate={date}", f"-EXIF:ModifyDate={date}",
        f"-EXIF:OffsetTimeOriginal={offset}", f"-EXIF:OffsetTimeDigitized={offset}", f"-EXIF:OffsetTime={offset}",
        f"-XMP:DateTimeOriginal={local.isoformat(timespec='seconds')}", f"-XMP:CreateDate={local.isoformat(timespec='seconds')}",
        f"-XMP:ModifyDate={local.isoformat(timespec='seconds')}",
        f"-XMP:Title={title}", f"-XMP:Subject-={group}", f"-XMP:Subject+={group}", path.resolve().as_posix()]
    run_options = dict(capture_output=True, encoding="utf-8", errors="replace", timeout=60,
                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    # Both operations run in a single ExifTool process, retaining independent read-back.
    verify_args = ["-j", "-EXIF:DateTimeOriginal", "-EXIF:CreateDate", "-EXIF:ModifyDate", path.resolve().as_posix()]
    process = _run(args + ["-execute"] + verify_args, **run_options)
    if "Bad IFD1 directory" in process.stderr:
        # Only remove an explicitly corrupt embedded-thumbnail directory. Keep
        # healthy thumbnails and all other EXIF; the image pixels are untouched.
        process = _run(args[:-1] + ["-IFD1:all=", args[-1], "-execute"] + verify_args, **run_options)
    if process.returncode != 0 or not any(text in process.stdout for text in ("1 image files updated", "1 image files unchanged")):
        raise ValueError("元数据写入失败：" + (process.stderr or process.stdout).strip()[:250])
    try:
        json_start = process.stdout.index("[")
        written = json.loads(process.stdout[json_start:])[0]
    except (ValueError, IndexError, TypeError) as exc:
        raise ValueError("元数据写入后无法校验日期") from exc
    if any(written.get(tag) != date for tag in ("DateTimeOriginal", "CreateDate", "ModifyDate")):
        raise ValueError("元数据日期校验失败，原图未替换；请检查图片内的 EXIF 结构")
    return True
