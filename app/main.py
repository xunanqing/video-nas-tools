"""Video NAS Tools — NAS 视频批量管理 Web 应用（FastAPI + ffmpeg）。"""
import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

from fastapi import Body, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import detectors
from . import ffmpeg_service as ff
from . import tag_store
from . import vocabulary
from . import vision
from . import smart_labels
from .config import (BASE_DIR, DATA_DIR, MIME_MAP, VIDEO_EXTS, get_preferences,
                     get_root, load_settings, media_tools, save_settings, set_ffmpeg_dir,
                     set_root, validate_ffmpeg_dir, validate_local_directory)
from .dedup.media import DecodeMode
from .dedup.review import Review
from .dedup.session import load_review, save_review
from .dedup.web import DISPLAY_LIMIT, invalidate_features, scan_folder
from .task_queue import TaskQueue, TaskStatus

app = FastAPI(title="Video NAS Tools")
queue = TaskQueue(workers=2)
pending_outputs: set[Path] = set()
dedup_lock = asyncio.Lock()
dedup_review: tuple[str, Review] | None = None
dedup_job: asyncio.Task | None = None
dedup_state: dict = {"status": "idle"}
DEDUP_REVIEW_FILE = DATA_DIR / ".workbuddy" / "dedup-review.json"
picker_lock = asyncio.Lock()
CHUNK_SIZE = 1024 * 1024
LOGGER = logging.getLogger(__name__)

STATIC_DIR = BASE_DIR / "static"
THUMB_DIR = DATA_DIR / ".thumbnails"
THUMB_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------- 工具 ----------

def rel_posix(p: Path) -> str:
    return p.resolve().relative_to(get_root().resolve()).as_posix()


def safe_resolve(rel: str) -> Path:
    root = get_root().resolve()
    p = (root / rel).resolve()
    if not p.is_relative_to(root):
        raise HTTPException(400, "非法路径")
    return p


def unique_output(p: Path) -> Path:
    """输出文件已存在时自动加序号，避免覆盖。"""
    if not (p.exists() or p.is_symlink() or p in pending_outputs):
        return p
    for i in range(1, 999):
        cand = p.with_name(f"{p.stem}_{i}{p.suffix}")
        if not (cand.exists() or cand.is_symlink() or cand in pending_outputs):
            return cand
    raise HTTPException(409, "输出文件冲突过多")


def require_video(p: Path) -> Path:
    if not p.is_file():
        raise HTTPException(404, "文件不存在")
    if p.suffix.lower() not in VIDEO_EXTS:
        raise HTTPException(400, f"不支持的视频格式: {p.suffix}")
    return p


# ---------- 页面 ----------

@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


# ---------- 设置 ----------

@app.get("/api/settings")
async def read_settings():
    preferences = get_preferences()
    return {
        "root": str(get_root()),
        "native_folder_picker": sys.platform in {"win32", "darwin"},
        "video_extensions": sorted(VIDEO_EXTS),
        "ffmpeg_dir": preferences["ffmpeg_dir"],
        "preferences": preferences,
    }


class SettingsReq(BaseModel):
    root: str


@app.post("/api/settings")
async def update_settings(req: SettingsReq):
    try:
        root = set_root(req.root)
    except NotADirectoryError as e:
        raise HTTPException(400, str(e))
    return {"root": str(root)}


class FFmpegSettingsReq(BaseModel):
    ffmpeg_dir: str


@app.post("/api/settings/ffmpeg")
async def update_ffmpeg_settings(req: FFmpegSettingsReq, content_type: str = Header()):
    if content_type.partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "请使用 JSON 提交配置")
    try:
        directory = set_ffmpeg_dir(req.ffmpeg_dir)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        LOGGER.warning("保存 FFmpeg 目录失败: %s", exc)
        raise HTTPException(500, "无法保存 FFmpeg 配置，请检查服务端目录权限") from exc
    return {"ffmpeg_dir": directory}


class PreferencesReq(BaseModel):
    ffmpeg_dir: str
    dedup_threshold: float = Field(ge=0, le=1)
    dedup_decode_mode: DecodeMode
    dedup_exact_only: bool
    dedup_excluded_dirs: list[str]
    dedup_workers: int = Field(ge=1, le=8)
    processing_workers: int = Field(ge=1, le=8)
    output_dir: str
    cache_dir: str
    smart_page_size: int = Field(default=20, ge=1, le=200)
    smart_ai_enabled: bool = True
    preview_boxes: bool = True
    box_min_score: float = Field(default=0.25, ge=0.05, le=0.95)


def normalize_exclusions(rules: list[str]) -> list[str]:
    exclusions = []
    for rule in rules:
        value = rule.strip()
        if not value:
            continue
        path = Path(value).expanduser()
        if path.is_absolute():
            exclusions.append(str(path.resolve()))
        elif value not in (".", "..") and "/" not in value and "\\" not in value:
            exclusions.append(value)
        else:
            raise ValueError(f"排除目录请填写单个目录名或绝对路径：{value}")
    return list(dict.fromkeys(exclusions))


@app.post("/api/settings/preferences")
async def update_preferences(req: PreferencesReq, content_type: str = Header()):
    if content_type.partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "请使用 JSON 提交配置")
    previous = get_preferences()
    preferences = dict(req)
    try:
        if req.ffmpeg_dir != previous["ffmpeg_dir"]:
            preferences["ffmpeg_dir"] = validate_ffmpeg_dir(req.ffmpeg_dir)
        for key, label in (("output_dir", "输出目录"), ("cache_dir", "缓存目录")):
            if preferences[key] != previous[key]:
                preferences[key] = validate_local_directory(preferences[key], label, writable=True)
        preferences["dedup_excluded_dirs"] = normalize_exclusions(req.dedup_excluded_dirs)
        save_settings({**load_settings(), **preferences})
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        LOGGER.warning("保存配置失败: %s", exc)
        raise HTTPException(500, "无法保存配置，请检查服务端目录权限") from exc
    await queue.set_workers(req.processing_workers)
    return {"preferences": preferences}


# ---------- 原生目录选择 ----------

_PS_PICK = r"""
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Threading;
public class PickerTop {
  [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] static extern bool BringWindowToTop(IntPtr h);
  [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr h, IntPtr after, int x, int y, int cx, int cy, uint flags);
  [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] static extern uint GetCurrentThreadId();
  [DllImport("user32.dll")] static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
  [DllImport("user32.dll")] static extern void SwitchToThisWindow(IntPtr h, bool altTab);
  [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr h, int nCmdShow);
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern IntPtr FindWindowEx(IntPtr parent, IntPtr childAfter, string cls, string name);
  static readonly IntPtr TOPMOST = new IntPtr(-1);
  static volatile bool running = false;
  static uint targetPid = 0;

  public static void Start(uint pid) {
    targetPid = pid;
    running = true;
    Thread t = new Thread(Run);
    t.IsBackground = true;
    t.Start();
  }
  public static void Stop() { running = false; }

  static IntPtr FindDialog() {
    IntPtr h = IntPtr.Zero;
    while (true) {
      h = FindWindowEx(IntPtr.Zero, h, "#32770", null);
      if (h == IntPtr.Zero) return IntPtr.Zero;
      uint pid;
      GetWindowThreadProcessId(h, out pid);
      if (pid == targetPid) return h;
    }
  }

  static void Run() {
    IntPtr dlg = IntPtr.Zero;
    while (running && dlg == IntPtr.Zero) {
      dlg = FindDialog();
      if (dlg == IntPtr.Zero) Thread.Sleep(60);
    }
    while (running && dlg != IntPtr.Zero) {
      try {
        SetWindowPos(dlg, TOPMOST, 0, 0, 0, 0, 0x0003);
        if (GetForegroundWindow() != dlg) {
          ShowWindow(dlg, 9);  // SW_RESTORE
          uint fgPid;
          uint fgThread = GetWindowThreadProcessId(GetForegroundWindow(), out fgPid);
          uint ourThread = GetCurrentThreadId();
          if (fgThread != ourThread && fgThread != 0) {
            if (AttachThreadInput(ourThread, fgThread, true)) {
              BringWindowToTop(dlg);
              SetForegroundWindow(dlg);
              SwitchToThisWindow(dlg, true);
              AttachThreadInput(ourThread, fgThread, false);
            }
          } else {
            SetForegroundWindow(dlg);
          }
        }
      } catch (Exception) { }
      Thread.Sleep(150);
    }
  }
}
"@
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.ShowNewFolderButton = $false;
$d.Description = '选择文件夹'
if ($env:VIDEO_NAS_PICKER_INITIAL) { $d.SelectedPath = $env:VIDEO_NAS_PICKER_INITIAL }
[PickerTop]::Start([uint32][System.Diagnostics.Process]::GetCurrentProcess().Id)
$result = $d.ShowDialog()
[PickerTop]::Stop()
if ($result -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath }
"""

_MAC_PICK = """
on run argv
    try
        activate
        set folderPrompt to "选择文件夹"
        if (count of argv) > 0 then
            set initialFolder to POSIX file (item 1 of argv) as alias
            set selectedFolder to choose folder with prompt folderPrompt default location initialFolder
        else
            set selectedFolder to choose folder with prompt folderPrompt
        end if
        return POSIX path of selectedFolder
    on error number -128
        return ""
    end try
end run
"""


class PickReq(BaseModel):
    initial: str = ""
    timeout: float = Field(default=300, ge=2, le=600)


@app.post("/api/pick-folder")
async def pick_folder(req: PickReq):
    """在运行服务的桌面上打开原生目录选择器。"""
    if sys.platform not in {"win32", "darwin"}:
        raise HTTPException(501, "请填写服务端可访问的目录路径，例如 /media/videos，然后保存")
    if picker_lock.locked():
        raise HTTPException(409, "已有目录选择窗口打开")
    async with picker_lock:
        try:
            path = await asyncio.to_thread(_run_picker, req)
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(408, "目录选择已超时") from exc
        except (subprocess.CalledProcessError, OSError) as exc:
            LOGGER.warning("目录选择器启动或运行失败 %s", getattr(exc, "stderr", None) or exc)
            raise HTTPException(503, "无法打开服务端的目录选择器，请直接填写目录路径") from exc
    return {"path": path}


def _run_picker(req: PickReq) -> str | None:
    initial = Path(req.initial) if req.initial else None
    location = str(initial.absolute()) if initial and initial.is_dir() else ""
    if sys.platform == "win32":
        command = ["powershell", "-NoProfile", "-STA", "-Command", _PS_PICK]
        platform_options = {
            "creationflags": subprocess.CREATE_NO_WINDOW,
            "env": {**os.environ, "VIDEO_NAS_PICKER_INITIAL": location},
        }
    else:
        command = ["/usr/bin/osascript", "-e", _MAC_PICK, "--"]
        if location:
            command.append(location)
        platform_options = {}
    completed = subprocess.run(
        command, capture_output=True, check=True, timeout=req.timeout,
        encoding="utf-8", errors="replace", **platform_options,
    )
    return completed.stdout.rstrip("\r\n") or None


# ---------- 在系统文件管理器中打开当前目录 ----------

class OpenFolderReq(BaseModel):
    path: str = ""


def _open_in_file_manager(target: Path) -> None:
    """跨 Windows / macOS / Linux 用系统默认文件管理器打开目录。"""
    if sys.platform == "win32":
        # os.startfile 对 UNC 网络路径同样有效；explorer 作为兜底
        try:
            os.startfile(str(target))  # noqa: S606
        except OSError:
            subprocess.run(["explorer", str(target)], check=True, timeout=15)
    elif sys.platform == "darwin":
        subprocess.run(["open", str(target)], check=True, timeout=15)
    else:
        # Linux：优先 xdg-open，其次 gio，最后尝试 nautilus/dolphin/thunar
        for cmd in (["xdg-open"], ["gio", "open"], ["nautilus"], ["dolphin"], ["thunar"]):
            try:
                subprocess.run(cmd + [str(target)], check=True, timeout=15,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except FileNotFoundError:
                continue
        raise RuntimeError("未找到可用的文件管理器（xdg-open / gio / nautilus / dolphin / thunar）")


@app.post("/api/open-folder")
async def open_folder(req: OpenFolderReq):
    """在运行服务的桌面上打开文件管理器并定位到当前目录。"""
    target = safe_resolve(req.path)
    if not target.is_dir():
        raise HTTPException(404, "目录不存在")
    try:
        await asyncio.to_thread(_open_in_file_manager, target)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("打开目录失败 %s: %s", target, exc)
        raise HTTPException(500, f"无法打开目录: {exc}") from exc
    return {"path": str(target)}


# ---------- 视频查重 ----------

class DedupReq(BaseModel):
    path: str = ""
    threshold: float | None = Field(default=None, ge=0, le=1)
    exact_only: bool | None = None
    decode_mode: DecodeMode | None = None
    background: bool = False


@app.get("/api/dedup/status")
async def dedup_status():
    # Only restore results belonging to the currently configured root.
    if dedup_state.get("root") != str(get_root().resolve()):
        return {"status": "busy" if dedup_job and not dedup_job.done() else "idle"}
    return dedup_state


async def _run_dedup(req: DedupReq, root: Path, folder: Path, prefs: dict):
    global dedup_review
    loop = asyncio.get_running_loop()
    job_state = dedup_state

    def progress(record: dict):
        loop.call_soon_threadsafe(job_state.update, {"progress": record})

    async with dedup_lock:
        try:
            result, review = await asyncio.to_thread(
                scan_folder, root, folder,
                prefs["dedup_threshold"] if req.threshold is None else req.threshold,
                prefs["dedup_exact_only"] if req.exact_only is None else req.exact_only,
                req.decode_mode or prefs["dedup_decode_mode"],
                excluded_dirs=tuple(prefs["dedup_excluded_dirs"]), workers=prefs["dedup_workers"],
                progress=progress,
            )
            review_id = uuid.uuid4().hex
            dedup_review = (review_id, review)
            completed = {**dedup_state, "status": "done", "result": {**result, "review_id": review_id}}
            try:
                await asyncio.to_thread(save_review, DEDUP_REVIEW_FILE, completed, review)
            except Exception:
                LOGGER.exception("保存查重结果失败")
            dedup_state.update(completed)
        except Exception as exc:
            LOGGER.exception("查重扫描失败")
            dedup_state.update(status="failed", error=str(exc))
    return dedup_state


@app.post("/api/dedup/scan")
async def dedup_scan(req: DedupReq):
    global dedup_job, dedup_state
    root = get_root().resolve()
    folder = safe_resolve(req.path)
    if not folder.is_dir():
        raise HTTPException(404, "扫描目录不存在")
    if dedup_job and not dedup_job.done():
        if req.background:
            return await dedup_status()
        raise HTTPException(409, "已有查重扫描正在运行")
    if dedup_lock.locked():
        raise HTTPException(409, "查重结果正在清理，请稍后再试")
    dedup_state = {"status": "running", "root": str(root), "path": folder.relative_to(root).as_posix(),
                   "started_at": time.time(),
                   "progress": {"phase": "discover", "completed": 0, "total": None, "current": ""}}
    if dedup_state["path"] == ".":
        dedup_state["path"] = ""
    dedup_job = asyncio.create_task(_run_dedup(req, root, folder, get_preferences()))
    if req.background:
        return dedup_state
    # Compatibility for existing API callers; disconnects must not cancel the worker.
    outcome = await asyncio.shield(dedup_job)
    if outcome["status"] == "failed":
        raise HTTPException(503, outcome["error"])
    return outcome["result"]


class DedupTrashReq(BaseModel):
    review_id: str
    paths: list[str] = Field(min_length=1, max_length=DISPLAY_LIMIT ** 2)


@app.post("/api/dedup/trash")
async def trash_duplicates(req: DedupTrashReq):
    from send2trash import send2trash

    if (dedup_job and not dedup_job.done()) or dedup_lock.locked():
        raise HTTPException(409, "查重任务正在运行，请稍后再试")
    async with dedup_lock:
        if not dedup_review or req.review_id != dedup_review[0] or dedup_review[1].root != get_root().resolve():
            raise HTTPException(409, "查重结果已过期，请重新扫描")
        try:
            outcome = await asyncio.to_thread(dedup_review[1].move_to_trash, req.paths, send2trash)
            result = dedup_state.get("result")
            if result and result["review_id"] == req.review_id:
                deleted = set(outcome["deleted_paths"])
                result["matches"] = [
                    {**match, "paths": paths, "path_count": match["path_count"] - len(deleted.intersection(match["paths"]))}
                    for match in result["matches"]
                    if len(paths := [p for p in match["paths"] if p not in deleted]) >= 2
                ]
                remaining = {p for match in result["matches"] for p in match["paths"]}
                result["files"] = {p: info for p, info in result["files"].items() if p in remaining}
                result["selected"] = [p for p in result["selected"] if p in remaining]
                try:
                    await asyncio.to_thread(save_review, DEDUP_REVIEW_FILE, dedup_state, dedup_review[1])
                except Exception:
                    LOGGER.exception("保存清理后的查重结果失败")
            return outcome
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc


# ---------- 批量删除（移入回收站） ----------

class DeleteReq(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=200)


@app.post("/api/delete")
async def delete_files(req: DeleteReq):
    from send2trash import send2trash

    root = get_root().resolve()
    targets = []
    for rel in req.paths:
        p = safe_resolve(rel)
        if p.resolve() == root:
            raise HTTPException(400, "不能删除根目录本身")
        if not p.is_file() and not p.is_dir():
            raise HTTPException(404, f"路径不存在: {rel}")
        targets.append(p)

    def do():
        errors = []
        for p in targets:
            try:
                send2trash(str(p))
            except Exception as e:  # noqa: BLE001
                errors.append(f"{p.name}: {e}")
        return errors

    errors = await asyncio.to_thread(do)
    if errors and len(errors) == len(targets):
        raise HTTPException(500, "全部删除失败: " + "; ".join(errors[:3]))
    return {"deleted": len(targets) - len(errors),
            "failed": len(errors), "errors": errors}


# ---------- 批量重命名 ----------

class RenameReq(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=500)
    base: str = ""        # 自定义基础名；为空则用第一个文件的文件名（不含扩展名）
    start: int = 1        # 起始序号
    digits: int = 0       # 序号补零位数，0 表示不补零


@app.post("/api/rename")
async def rename_files(req: RenameReq):
    """按 基础名_序号.原扩展名 批量重命名；全部冲突预检通过后才执行。"""
    if req.start < 0:
        raise HTTPException(400, "起始序号不能为负数")
    if req.digits < 0 or req.digits > 6:
        raise HTTPException(400, "补零位数需在 0~6 之间")

    base = req.base.strip()
    if not base:
        base = safe_resolve(req.paths[0]).stem
    # 清理 Windows 文件名非法字符，防止路径穿越
    base = re.sub(r'[\\/:*?"<>|]', "_", base).strip().rstrip(".")
    if not base:
        raise HTTPException(400, "基础文件名无效")

    root = get_root().resolve()
    plan = []
    seen = {}
    for i, rel in enumerate(req.paths):
        src = require_video(safe_resolve(rel))
        num = str(req.start + i).zfill(req.digits) if req.digits else str(req.start + i)
        dst = src.with_name(f"{base}_{num}{src.suffix}")
        if not dst.resolve().is_relative_to(root):
            raise HTTPException(400, f"非法目标路径: {dst.name}")
        key = str(dst).lower()   # Windows 文件系统大小写不敏感
        if key in seen:
            raise HTTPException(409, f"目标文件名重复: {dst.name}")
        seen[key] = i
        plan.append((src, dst))

    # 磁盘冲突预检：目标已存在且不是源文件自身，直接拒绝，避免覆盖
    for src, dst in plan:
        if dst.exists() and dst.resolve() != src.resolve():
            raise HTTPException(409, f"目标文件已存在: {dst.name}（请先处理冲突）")

    def do():
        items, errors = [], []
        for src, dst in plan:
            if src.resolve() == dst.resolve():
                items.append({"from": rel_posix(src), "to": rel_posix(dst), "skipped": True})
                continue
            try:
                src.rename(dst)
                items.append({"from": rel_posix(src), "to": rel_posix(dst), "skipped": False})
            except Exception as e:  # noqa: BLE001
                errors.append(f"{src.name}: {e}")
        return items, errors

    items, errors = await asyncio.to_thread(do)
    return {"renamed": len(items) - sum(1 for x in items if x["skipped"]),
            "skipped": sum(1 for x in items if x["skipped"]),
            "failed": len(errors), "errors": errors, "items": items}


# ---------- 文件浏览 ----------

@app.get("/api/files")
async def list_files(path: str = Query("")):
    rel = "" if path in ("", ".") else path
    d = safe_resolve(rel)
    if not d.is_dir():
        raise HTTPException(404, "目录不存在")
    dirs, files = [], []
    try:
        entries = sorted(d.iterdir(), key=lambda x: x.name.lower())
    except OSError as e:
        raise HTTPException(500, f"读取目录失败: {e}")
    for item in entries:
        try:
            if item.is_dir():
                dirs.append({"name": item.name, "path": rel_posix(item)})
            elif item.suffix.lower() in VIDEO_EXTS and item.is_file():
                if ".rot_tmp_" in item.name or item.name.startswith(".output_tmp_"):
                    continue
                st = item.stat()
                files.append({
                    "name": item.name,
                    "path": rel_posix(item),
                    "size": st.st_size,
                    "mtime": int(st.st_mtime),
                })
        except OSError:
            continue  # 无权限等，跳过
    if d.resolve() == get_root().resolve():
        parent = None
    else:
        parent_rel = d.parent.resolve().relative_to(get_root().resolve())
        parent = "" if str(parent_rel) == "." else parent_rel.as_posix()
    return {"path": rel, "parent": parent,
            "dirs": dirs, "files": files}


def thumb_prefix(p: Path) -> str:
    """缓存文件名前缀只由路径决定，便于旋转后按文件批量失效。"""
    return hashlib.md5(str(p.resolve()).encode()).hexdigest()


def thumb_file(p: Path) -> Path:
    st = p.stat()
    return thumbnail_directory() / f"{thumb_prefix(p)}_{st.st_mtime_ns}_{st.st_ctime_ns}_{st.st_size}.jpg"


def thumbnail_directory() -> Path:
    directory = load_settings().get("cache_dir")
    return Path(directory) / "thumbnails" if directory else THUMB_DIR


def invalidate_thumbnail(p: Path) -> None:
    """删除该视频的所有缓存缩略图。

    旋转会保留原 mtime（排序稳定），单靠 mtime 做缓存 key 无法感知内容变化，
    因此必须在替换完成后主动失效。
    """
    prefix = thumb_prefix(p) + "_"
    for cached in thumbnail_directory().glob(prefix + "*.jpg"):
        try:
            cached.unlink()
        except OSError:
            pass


async def invalidate_replaced_video(path: Path) -> None:
    # 旋转和元数据编辑都会保留 mtime，替换后主动清除缓存。
    invalidate_thumbnail(path)
    try:
        await asyncio.to_thread(invalidate_features, path)
    except (OSError, sqlite3.Error) as exc:
        LOGGER.warning("清除查重特征失败 %s", exc)


@app.get("/api/thumbnail")
async def thumbnail(path: str):
    """视频缩略图：ffmpeg 取第1秒帧，按 路径+mtime+大小 缓存到 .thumbnails/。"""
    p = require_video(safe_resolve(path))
    out = thumb_file(p)
    if not out.exists():
        out.parent.mkdir(exist_ok=True)
        temp = out.with_name(f"{out.stem}-{uuid.uuid4().hex}.jpg")
        try:
            for position in ("1", "0"):
                proc = await asyncio.create_subprocess_exec(
                    media_tools()[0], "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-ss", position, "-i", str(p), "-map", "0:V:0", "-frames:v", "1",
                    "-vf", "scale=240:-2", "-q:v", "5", str(temp),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
                _, err = await proc.communicate()
                if proc.returncode == 0 and temp.is_file() and temp.stat().st_size:
                    temp.replace(out)
                    break
                temp.unlink(missing_ok=True)
            else:
                raise HTTPException(500, f"缩略图生成失败: {err.decode(errors='replace')[:200]}")
        finally:
            temp.unlink(missing_ok=True)
    return FileResponse(out, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


class ThumbInvalidateReq(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=200)


@app.post("/api/thumbnail/invalidate")
async def invalidate_thumbs(req: ThumbInvalidateReq):
    """主动失效指定文件的缩略图缓存（任务完成后由前端调用）。"""
    count = 0
    for rel in req.paths:
        try:
            p = safe_resolve(rel)
            if p.is_file():
                invalidate_thumbnail(p)
                count += 1
        except HTTPException:
            continue
    return {"invalidated": count}


@app.get("/api/probe")
async def probe_file(path: str):
    p = require_video(safe_resolve(path))
    try:
        info = await ff.probe(p)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, str(e))
    info["name"] = p.name
    return info


# ---------- 元数据读取 / 编辑 ----------

def _detection_for(p: Path) -> dict | None:
    """读取已完成检测的缓存结果，供规则引擎使用。"""
    cached = _detections_load().get(_detect_key(p))
    if cached and cached.get("status") == "done":
        return cached.get("result")
    return None


async def _suggest_for(p: Path, rel: str, info: dict | None = None) -> tuple[list, bool]:
    """统一智能标签入口：元数据视图与目录扫描共用，确保两者命中一致。

    info 缺省时探测元数据（detailed=False 已含规则所需全部字段）；
    始终读取检测缓存。返回 (suggestions, probed)。
    """
    probed = info is not None
    if info is None:
        try:
            info = await ff.probe(p, detailed=False)
            probed = True
        except Exception:  # noqa: BLE001
            info = None
    return tag_store.suggest(rel, info, _detection_for(p)), probed


@app.get("/api/metadata")
async def get_metadata(path: str):
    """完整元数据：容器/流标签、章节，以及本地标签。"""
    p = require_video(safe_resolve(path))
    rel = rel_posix(p)
    try:
        info = await ff.probe(p, detailed=True)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, str(e))
    info["name"] = p.name
    info["path"] = rel
    info["tags"] = tag_store.get(rel)
    # 智能标签：与目录扫描共用同一建议逻辑（此处 info 已探测，零额外开销）
    info["suggestions"], _ = await _suggest_for(p, rel, info)
    return info


class MetadataReq(BaseModel):
    path: str
    format_tags: dict = Field(default_factory=dict)
    stream_tags: dict = Field(default_factory=dict)


@app.post("/api/metadata")
async def update_metadata(req: MetadataReq):
    """重写容器/流元数据（stream copy），走队列并原子替换原文件，保留 mtime。"""
    src = require_video(safe_resolve(req.path))
    rel = rel_posix(src)
    tmp = src.with_name(
        f"{src.stem}.meta_tmp_{uuid.uuid4().hex[:8]}{src.suffix}")
    lock = file_lock(str(src))

    async def job(on_progress):
        async with lock:
            st = src.stat()
            orig_times = (st.st_atime, st.st_mtime)
            info = await ff.probe(src)
            try:
                await ff.run_ffmpeg(
                    ff.build_metadata_args(
                        src, tmp, req.format_tags, req.stream_tags),
                    info["duration"], on_progress)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
            for attempt in range(6):
                try:
                    tmp.replace(src)
                    break
                except PermissionError:
                    if attempt == 5:
                        raise RuntimeError(
                            f"文件被占用，请关闭后重试；已生成的临时文件保留为 {tmp.name}")
                    await asyncio.sleep(0.5)
            try:
                os.utime(src, orig_times)
            except OSError:
                pass
            await invalidate_replaced_video(src)

    task = await queue.submit(
        "metadata", f"更新元数据 {src.name}", rel, rel, job)
    return {"taskId": task.id, "status": task.status}


# ---------- 标签（与容器元数据解耦，预留智能标签） ----------

class TagReq(BaseModel):
    path: str
    name: str
    source: str = "manual"
    confidence: float = 1.0
    meta: dict = Field(default_factory=dict)
    label_id: Optional[str] = None


class TagDeleteReq(BaseModel):
    path: str
    name: str
    source: Optional[str] = None
    label_id: Optional[str] = None


@app.get("/api/tags")
async def get_tags(path: str = ""):
    if not path:
        return {"all": tag_store.all_tags()}
    p = require_video(safe_resolve(path))
    rel = rel_posix(p)
    return {"path": rel, "tags": tag_store.get(rel),
            "suggestions": tag_store.suggest(rel)}


@app.get("/api/tags/files")
async def tag_linked_files(name: str):
    """反查：某标签关联了哪些视频（相对路径列表）。"""
    return {"name": name, "files": tag_store.files_with_tag(name)}


@app.get("/api/tags/scan")
async def scan_tags(path: str = Query(""), page: int = Query(1, ge=1),
                    page_size: int = Query(20, ge=1, le=200)):
    """分页扫描目录下视频并生成建议，与「当前视频建议」用同一套逻辑。

    始终探测元数据 + 读检测缓存（与 /api/metadata 命中一致）；
    每页只 probe 当前页文件，并发限 4 避免 ffprobe 风暴。结果不落库，前端按需采纳。
    """
    rel_dir = "" if path in ("", ".") else path
    d = safe_resolve(rel_dir)
    if not d.is_dir():
        raise HTTPException(404, "目录不存在")

    videos = []
    try:
        for item in sorted(d.iterdir(), key=lambda x: x.name.lower()):
            if (item.is_file() and item.suffix.lower() in VIDEO_EXTS
                    and ".rot_tmp_" not in item.name
                    and not item.name.startswith(".output_tmp_")):
                videos.append(item)
    except OSError as e:
        raise HTTPException(500, f"读取目录失败: {e}")

    total = len(videos)
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    chunk = videos[(page - 1) * page_size: page * page_size]

    sem = asyncio.Semaphore(4)

    async def one(p: Path) -> dict:
        rel = rel_posix(p)
        async with sem:
            suggestions, probed = await _suggest_for(p, rel)
        return {
            "name": p.name,
            "path": rel,
            "suggestions": suggestions,
            "tags": tag_store.get(rel),
            "probed": probed,
        }

    items = await asyncio.gather(*(one(p) for p in chunk))
    return {"path": rel_dir, "total": total, "page": page, "page_size": page_size,
            "pages": pages, "items": list(items)}


@app.post("/api/tags")
async def add_tag(req: TagReq):
    p = require_video(safe_resolve(req.path))
    rel = rel_posix(p)
    meta = dict(req.meta or {})
    if req.label_id:
        meta["label_id"] = req.label_id
        # 采纳智能建议时沉淀正样本（含分数），用于阶段 3 阈值自动校准
        if req.source in ("auto", "detected"):
            vocabulary.feedback(req.label_id, accepted=True,
                                score=req.confidence, path=rel)
    try:
        tags = tag_store.add(rel, req.name, req.source, req.confidence, meta)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"tags": tags}


@app.delete("/api/tags")
async def delete_tag(req: TagDeleteReq):
    p = require_video(safe_resolve(req.path))
    rel = rel_posix(p)
    # 删除自动标签视为一次纠正反馈：从原标签取回分数沉淀负样本
    if req.label_id:
        existing = next((t for t in tag_store.get(rel)
                         if t.get("name") == req.name and
                         (not req.source or t.get("source") == req.source)), None)
        score = existing.get("confidence") if existing else None
        vocabulary.feedback(req.label_id, accepted=False, score=score, path=rel)
    return {"tags": tag_store.remove(rel, req.name, req.source)}


# ---------- 标签本体库（智能标签扩展点） ----------

class VocabAddReq(BaseModel):
    id: str
    name: str
    category: str = "object"
    rule: str = "semantic"
    prompts: list[str] = Field(default_factory=list)
    threshold: float = 0.25
    enabled: bool = True
    references: list[dict] = Field(default_factory=list, max_length=20)


class VocabUpdateReq(BaseModel):
    changes: dict = Field(default_factory=dict)


async def _validate_references(references):
    import math
    if not isinstance(references, list) or len(references) > 20:
        raise ValueError("参考画面必须是数组，最多 20 张")
    result = []
    for ref in references:
        if not isinstance(ref, dict):
            raise ValueError("参考画面格式错误")
        if ref.get("root") and ref["root"] != str(get_root().resolve()):
            raise ValueError("参考画面属于其他根目录，请重新选择")
        path = require_video(safe_resolve(str(ref.get("path", ""))))
        try:
            second = float(ref.get("time", 0))
        except (TypeError, ValueError):
            raise ValueError("参考时间必须是非负秒数")
        if not math.isfinite(second) or second < 0:
            raise ValueError("参考时间必须是非负秒数")
        from .dedup.media import probe_duration
        duration = await asyncio.to_thread(probe_duration, path)
        if second >= duration:
            raise ValueError("参考时间超出视频时长")
        value = {"path": rel_posix(path), "time": second, "root": str(get_root().resolve())}
        if value not in result:
            result.append(value)
    return result


@app.get("/api/vocabulary")
async def get_vocabulary(category: Optional[str] = None):
    labels = vocabulary.list_labels(category=category)
    linked = tag_store.all_tags()
    for label in labels:
        label["linked_count"] = linked.get(label["name"], {}).get("count", 0)
    return {"labels": labels,
            "categories": vocabulary.CATEGORY_TEXT,
            "rules": list(vocabulary.RULES)}


@app.post("/api/vocabulary")
async def add_vocabulary(req: VocabAddReq):
    try:
        references = await _validate_references(req.references)
        if req.rule == "dinov2" and not references:
            raise ValueError("DINOv2 标签需要至少一张参考画面")
        entry = vocabulary.add(req.id, req.name, req.category, req.rule,
                               req.prompts, req.threshold, req.enabled, references)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"label": entry}


@app.put("/api/vocabulary/{label_id}")
async def update_vocabulary(label_id: str, req: VocabUpdateReq):
    try:
        if "references" in req.changes:
            req.changes["references"] = await _validate_references(req.changes["references"])
        effective = {**(vocabulary.get(label_id) or {}), **req.changes}
        if effective.get("rule") == "dinov2" and not effective.get("references"):
            raise ValueError("DINOv2 标签需要至少一张参考画面")
        entry = vocabulary.update(label_id, req.changes)
    except ValueError as e:
        raise HTTPException(404 if "不存在" in str(e) else 400, str(e))
    return {"label": entry}


@app.delete("/api/vocabulary/{label_id}")
async def delete_vocabulary(label_id: str):
    if not vocabulary.remove(label_id):
        raise HTTPException(404, "标签不存在")
    return {"ok": True}


class VocabFeedbackReq(BaseModel):
    score: Optional[float] = None
    path: str = ""


@app.post("/api/vocabulary/{label_id}/feedback")
async def vocabulary_feedback(label_id: str, accepted: bool = Query(...),
                              req: VocabFeedbackReq | None = Body(None)):
    entry = vocabulary.feedback(
        label_id, accepted, score=req.score if req else None,
        path=req.path or None if req else None)
    if entry is None:
        raise HTTPException(404, "标签不存在")
    return {"label": entry}


@app.get("/api/vocabulary/{label_id}/samples")
async def vocabulary_samples(label_id: str):
    """查看某标签沉淀的正负反馈样本。"""
    data = vocabulary.samples(label_id)
    if data is None:
        raise HTTPException(404, "标签不存在")
    return data


@app.post("/api/vocabulary/{label_id}/calibrate")
async def vocabulary_calibrate(label_id: str, apply: bool = Query(True)):
    """按样本分布计算并应用建议阈值；样本不足时不改动。"""
    result = vocabulary.calibrate(label_id, apply=apply)
    if result is None:
        raise HTTPException(404, "标签不存在")
    return result


@app.post("/api/vocabulary/{label_id}/feedback/reset")
async def vocabulary_reset_feedback(label_id: str, clear_samples: bool = Query(True)):
    """重置采纳/纠正计数，可选同时清空沉淀样本。"""
    entry = vocabulary.reset_feedback(label_id, clear_samples=clear_samples)
    if entry is None:
        raise HTTPException(404, "标签不存在")
    return {"label": entry}


# ---------- 智能检测（黑帧 / 静音 / 场景切换） ----------

DETECT_FILE = DATA_DIR / ".workbuddy" / "detections.json"


def _detections_load() -> dict:
    try:
        if DETECT_FILE.exists():
            data = json.loads(DETECT_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (json.JSONDecodeError, OSError, ValueError):
        pass
    return {}


def _detections_save(data: dict) -> None:
    DETECT_FILE.parent.mkdir(parents=True, exist_ok=True)
    DETECT_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _detect_key(p: Path) -> str:
    st = p.stat()
    return f"{rel_posix(p)}|{int(st.st_mtime * 1000)}|{st.st_size}"


class DetectReq(BaseModel):
    path: str
    types: list[str] = Field(default_factory=lambda: ["black", "silence"])
    options: dict = Field(default_factory=dict)


@app.get("/api/detect")
async def get_detection(path: str):
    """读取检测结果缓存；无缓存返回 status=none。"""
    p = require_video(safe_resolve(path))
    cached = _detections_load().get(_detect_key(p))
    if cached and cached.get("status") == "done":
        result = dict(cached["result"])
        result["ai_boxes"] = detectors.clean_preview_frames(result)
        return {"status": "done", "result": result,
                "updated_at": cached.get("updated_at")}
    return {"status": "none"}


@app.post("/api/detect")
async def run_detection(req: DetectReq):
    p = require_video(safe_resolve(req.path))
    types = [t for t in req.types if t in ("black", "silence", "scene")]
    if not types:
        raise HTTPException(400, "types 必须是 black/silence/scene 之一")
    noise = str(req.options.get("silence_noise", "-40dB"))
    if not re.fullmatch(r"-?\d+(?:\.\d+)?(?:dB|%)?", noise):
        raise HTTPException(400, "silence_noise 格式无效")
    for key in ("black_min", "black_pix_th", "silence_min", "scene_threshold"):
        if key in req.options:
            try:
                float(req.options[key])
            except (TypeError, ValueError):
                raise HTTPException(400, f"{key} 必须是数字")
    rel = rel_posix(p)

    async def job(on_progress):
        result = await ff.detect_media(p, types, req.options, on_progress)
        data = _detections_load()
        data[_detect_key(p)] = {
            "status": "done", "result": result,
            "updated_at": time.time(), "types": types}
        _detections_save(data)

    task = await queue.submit(
        "detect", f"检测 {p.name}", rel, rel, job)
    return {"taskId": task.id, "status": task.status}


# ---------- CLIP 视觉识别（阶段 2） ----------

@app.get("/api/vision/status")
async def get_vision_status():
    """视觉引擎就绪状态：依赖、模型、版本、参数。"""
    return vision.status()


class VisionScanReq(BaseModel):
    path: str = ""
    page: int = 1
    page_size: int = 20
    force: bool = False


@app.post("/api/vision/scan")
async def run_vision_scan(req: VisionScanReq):
    """对目录当前页的视频跑 CLIP 视觉识别，分数写入检测缓存。

    分数存于 detections.json 的 result['vision_scores']，
    /api/metadata 与 /api/tags/scan 通过 _detection_for 自动读取，
    r_vision 规则随即生效。已缓存的图像向量不重复计算（force=true 强制重算）。
    """
    if req.page < 1 or not 1 <= req.page_size <= 200:
        raise HTTPException(400, "page 从 1 起，page_size 1~200")
    ready = vision.status()
    if not ready["ready"]:
        raise HTTPException(503, ready["reason"])
    rel_dir = "" if req.path in ("", ".") else req.path
    d = safe_resolve(rel_dir)
    if not d.is_dir():
        raise HTTPException(404, "目录不存在")

    videos = []
    try:
        for item in sorted(d.iterdir(), key=lambda x: x.name.lower()):
            if (item.is_file() and item.suffix.lower() in VIDEO_EXTS
                    and ".rot_tmp_" not in item.name
                    and not item.name.startswith(".output_tmp_")):
                videos.append(item)
    except OSError as e:
        raise HTTPException(500, f"读取目录失败: {e}")

    total = len(videos)
    pages = max(1, (total + req.page_size - 1) // req.page_size)
    page = min(req.page, pages)
    selected = videos[(page - 1) * req.page_size: page * req.page_size]
    labels = [l for l in vocabulary.list_labels(enabled_only=True)
              if l.get("rule") == "vision"]
    if not labels:
        raise HTTPException(400, "本体库中未启用任何视觉标签，请先在「标签库」启用")
    rel = rel_posix(d)

    async def job(on_progress):
        done = 0
        for p in selected:
            if req.force:
                vision.invalidate(p)
            scores = await asyncio.to_thread(vision.score_video, p, labels)
            data = _detections_load()
            key = _detect_key(p)
            old = data.get(key) or {}
            result = dict(old.get("result") or {})
            result["vision_scores"] = scores
            types = list(dict.fromkeys([*(old.get("types") or []), "vision"]))
            data[key] = {"status": "done", "result": result,
                         "updated_at": time.time(), "types": types}
            _detections_save(data)
            done += 1
            on_progress(done / max(1, len(selected)))

    task = await queue.submit(
        "vision", f"智能识别 · 视觉任务 {rel or '根目录'} 第{page}页", rel, rel, job)
    return {"taskId": task.id, "status": task.status, "total": total,
            "page": page, "pages": pages, "labels": len(labels)}


# ---------- 阶段 3/4：多引擎智能识别 ----------

@app.get("/api/detectors/status")
async def get_detectors_status():
    """任务 2 各引擎就绪状态：CLIP / 物体 / 人脸 / 动作。"""
    return detectors.status()


class AIScanReq(BaseModel):
    path: str = ""
    page: int = 1
    page_size: int = 20
    force: bool = False
    engine: Optional[str] = None


@app.post("/api/ai/scan")
async def run_ai_scan(req: AIScanReq):
    """任务 2 统一入口：按本体库启用的模型标签调度各引擎，结果回填检测缓存。

    分数写入 detection['ai_scores']（按 rule 分组），vision 同时兼容
    vision_scores；tag_rules 的 vision/object/face/action 规则随即生效，
    /api/metadata 与 /api/tags/scan 自动带出建议并回填同一列表。
    已识别过的文件（mtime/size 未变）默认跳过，force=true 强制重算。
    """
    if req.page < 1 or not 1 <= req.page_size <= 200:
        raise HTTPException(400, "page 从 1 起，page_size 1~200")
    st = detectors.status()
    # 引擎名 → 本体库 rule：status() 用 clip 表示 CLIP，规则引擎里叫 vision
    engine_rule = {"clip": "vision", "object": "object",
                   "face": "face", "action": "action", "dinov2": "dinov2"}
    rules = {engine_rule.get(name, name)
             for name, info in st["engines"].items() if info["ready"]}
    if req.engine is not None:
        if req.engine not in engine_rule:
            raise HTTPException(400, "无效引擎")
        rules &= {engine_rule[req.engine]}
    else:
        rules.discard("dinov2")
    if not rules:
        raise HTTPException(503, "所有识别引擎均未就绪：" + st["engines"]["clip"]["reason"])

    rel_dir = "" if req.path in ("", ".") else req.path
    d = safe_resolve(rel_dir)
    if not d.is_dir():
        raise HTTPException(404, "目录不存在")
    try:
        videos = [item for item in sorted(d.iterdir(), key=lambda x: x.name.lower())
                  if item.is_file() and item.suffix.lower() in VIDEO_EXTS
                  and ".rot_tmp_" not in item.name
                  and not item.name.startswith(".output_tmp_")]
    except OSError as e:
        raise HTTPException(500, f"读取目录失败: {e}")

    total = len(videos)
    pages = max(1, (total + req.page_size - 1) // req.page_size)
    page = min(req.page, pages)
    selected = videos[(page - 1) * req.page_size: page * req.page_size]
    enabled_labels = vocabulary.list_labels(enabled_only=True)
    labels = [label for rule in sorted(rules)
              for label in smart_labels.engine_labels(enabled_labels, rule)]
    if not labels:
        reason = ("暂无启用的素材相似标签：请预览参考素材，在「标签库」新建标签并保存参考画面"
                  if req.engine == "dinov2" else "未启用对应模型标签")
        return {"skipped": True, "reason": reason}
    rel = rel_posix(d)

    async def job(on_progress):
        done = 0
        for p in selected:
            key = _detect_key(p)
            cached = _detections_load().get(key) or {}
            cached_result = cached.get("result") or {}
            # 旧缓存只有 ai_scores 没有 ai_boxes，需要重算一次以补齐预览检测框
            cached_scores = cached_result.get("ai_scores") or {}
            has_scores = all(l["id"] in cached_scores.get(l["rule"], {})
                             for l in labels) and "ai_boxes" in cached_result
            signatures = cached_result.get("ai_score_signatures") or {}
            has_scores = has_scores and all(
                signatures.get(l["rule"], {}).get(l["id"]) == smart_labels.score_signature(l)
                for l in labels)
            if any((cached_result.get("ai_box_versions") or {}).get(rule) != detectors.MODEL_VERSION
                   for rule in rules & {"object", "face"}):
                has_scores = False
            if not req.force and has_scores and "dinov2" not in rules:
                done += 1
                on_progress(done / max(1, len(selected)))
                continue
            dino_matches = None
            ordinary = [l for l in labels if l["rule"] != "dinov2"]
            scores, boxes = await asyncio.to_thread(
                detectors.score_video, p, ordinary, True) if ordinary else ({}, [])
            if "dinov2" in rules:
                from . import dinov2
                dino_labels = [l for l in labels if l["rule"] == "dinov2"]
                if dino_labels:
                    scores["dinov2"], dino_matches = await asyncio.to_thread(
                        dinov2.score_video, p, dino_labels)
            if any(not scores.get(rule) for rule in {l["rule"] for l in labels}):
                raise RuntimeError(f"{p.name} 引擎推理失败，未生成分数")
            data = _detections_load()
            old = data.get(key) or {}
            result = dict(old.get("result") or {})
            result["ai_scores"] = {**(result.get("ai_scores") or {}), **scores}
            result["ai_score_signatures"] = {**(result.get("ai_score_signatures") or {}),
                **{rule: {l["id"]: smart_labels.score_signature(l) for l in labels if l["rule"] == rule}
                   for rule in scores}}
            if dino_matches is not None:
                result["dinov2_matches"] = dino_matches
            # 每个引擎独立运行时保留其他引擎的框，重跑则替换本引擎旧框。
            box_rules = rules & {"object", "face"}
            merged_boxes = {}
            for frame in detectors.clean_preview_frames(result):
                kept = [obj for obj in frame["objects"]
                        if ("face" if obj.get("name") == "face" else "object") not in box_rules]
                if kept:
                    merged_boxes.setdefault(frame["t"], []).extend(kept)
            for frame in boxes:
                merged_boxes.setdefault(frame["t"], []).extend(frame["objects"])
            result["ai_boxes"] = [{"t": t, "objects": objs}
                                  for t, objs in sorted(merged_boxes.items())]
            if box_rules:
                result["ai_box_versions"] = {**(result.get("ai_box_versions") or {}),
                                            **{rule: detectors.MODEL_VERSION for rule in box_rules}}
            if "vision" in scores:
                result["vision_scores"] = scores["vision"]
            types = list(dict.fromkeys([*(old.get("types") or []), "ai"]))
            data[key] = {"status": "done", "result": result,
                         "updated_at": time.time(), "types": types}
            _detections_save(data)
            done += 1
            on_progress(done / max(1, len(selected)))

    task = await queue.submit(
        "ai", f"智能识别 · AI 任务 {rel or '根目录'} 第{page}页", rel, rel, job)
    return {"taskId": task.id, "status": task.status, "total": total,
            "page": page, "pages": pages, "labels": len(labels),
            "engines": sorted(rules)}


# ---------- 视频流（支持 Range，供 <video> 播放） ----------

@app.get("/api/stream")
async def stream(path: str, range_: Optional[str] = Header(None, alias="Range")):
    p = require_video(safe_resolve(path))
    return video_stream(p, range_)


def video_stream(p: Path, range_: str | None):
    mime = MIME_MAP.get(p.suffix.lower(), "application/octet-stream")
    size = p.stat().st_size
    start, end, status = 0, size - 1, 200
    headers = {"Accept-Ranges": "bytes"}

    if range_:
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_.strip())
        if match and (match[1] or match[2]):
            if match[1]:
                start = int(match[1])
                if match[2]:
                    end = min(int(match[2]), size - 1)
            else:
                start = max(0, size - int(match[2]))
            if start > end or start >= size:
                return StreamingResponse(iter([]), status_code=416, headers={
                    "Content-Range": f"bytes */{size}"})
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    headers["Content-Length"] = str(end - start + 1)

    def iter_file():
        # 每次读完一块就关闭句柄，避免在 Windows 上长时间占用文件。
        offset = start
        while offset <= end:
            with p.open("rb") as f:
                f.seek(offset)
                chunk = f.read(min(CHUNK_SIZE, end - offset + 1))
            if not chunk:
                break
            offset += len(chunk)
            yield chunk

    return StreamingResponse(iter_file(), status_code=status, media_type=mime, headers=headers)


# ---------- 任务提交 ----------

class CutReq(BaseModel):
    path: str
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    lossless: bool = True


class RotateReq(BaseModel):
    path: str
    degree: int = Field(ge=0, le=359)
    lossless: bool = True


class BatchReq(BaseModel):
    action: str  # cut | rotate
    paths: list[str] = Field(min_length=1, max_length=200)
    start: float = 0
    end: float = 0
    degree: int = 90
    lossless: bool = True


async def submit_cut(rel: str, start: float, end: float, lossless: bool):
    src = require_video(safe_resolve(rel))
    if end <= start:
        raise HTTPException(400, "结束时间必须大于开始时间")
    duration = (await ff.probe(src))["duration"]

    async def job(out, on_progress):
        await ff.run_ffmpeg(
            ff.build_cut_args(src, out, start, end, lossless),
            duration, on_progress)

    return await submit_output_task(
        "cut", f"截取 {src.name}", rel,
        src.with_name(f"{src.stem}_cut_{start:.1f}-{end:.1f}{src.suffix}"), job)


async def submit_output_task(kind, title, source, default_path, write, sources=None):
    directory = load_settings().get("output_dir")
    folder = Path(directory) if directory else default_path.parent
    if not folder.is_dir():
        raise HTTPException(400, "输出目录不存在，请检查配置")
    out = unique_output(folder.resolve() / default_path.name)
    root = get_root().resolve()
    external = not out.is_relative_to(root)
    pending_outputs.add(out)

    async def job(on_progress):
        temporary = out.with_name(f".output_tmp_{uuid.uuid4().hex}{out.suffix}")
        try:
            await write(temporary, on_progress)
            # 独占创建可防止任务执行期间出现的同名文件被覆盖。
            with out.open("xb"):
                pass
            try:
                temporary.replace(out)
            except OSError:
                out.unlink(missing_ok=True)
                raise
        finally:
            pending_outputs.discard(out)
            temporary.unlink(missing_ok=True)

    try:
        return await queue.submit(
            kind, title, source, str(out) if external else out.relative_to(root).as_posix(),
            job, sources=sources, external_output=out if external else None)
    except BaseException:
        pending_outputs.discard(out)
        raise


_file_locks: dict = {}


def file_lock(path: str) -> asyncio.Lock:
    """同一文件的互斥锁：防止并发任务对同一文件 probe/替换交错。"""
    if path not in _file_locks:
        _file_locks[path] = asyncio.Lock()
    return _file_locks[path]


async def submit_rotate(rel: str, degree: int, lossless: bool):
    """旋转直接替换原文件：先输出到同目录临时文件，成功后原子替换，失败自动清理。
    probe 在任务执行时（锁内）读取当前真实角度后累加，避免连续提交时读到旧状态。"""
    src = require_video(safe_resolve(rel))
    if degree not in (90, 180, 270):
        raise HTTPException(400, "角度必须是 90/180/270")
    tmp = src.with_name(f"{src.stem}.rot_tmp_{uuid.uuid4().hex[:8]}{src.suffix}")
    lock = file_lock(str(src))

    async def job(on_progress):
        async with lock:
            st = src.stat()
            orig_times = (st.st_atime, st.st_mtime)  # 保留原修改时间，排序不变
            info = await ff.probe(src)
            cur_ccw = info["rotation"]  # 执行时刻的当前逆时针角度
            try:
                await ff.run_ffmpeg(
                    ff.build_rotate_args(src, tmp, degree, lossless, cur_ccw),
                    info["duration"], on_progress)
            except Exception:
                tmp.unlink(missing_ok=True)  # ffmpeg 失败：清理半成品，原文件无损
                raise

            # 替换阶段失败时保留已处理好的临时文件（用户可手动恢复），不删除
            for attempt in range(6):
                try:
                    tmp.replace(src)  # 同卷 rename，原子替换
                    break
                except PermissionError:
                    if attempt == 5:
                        raise RuntimeError(
                            f"原文件被占用（可能正在播放或被其他程序打开），请关闭后重试。"
                            f"已处理好的文件保留为: {tmp.name}")
                    await asyncio.sleep(0.5)

            # 写回原时间戳：旋转后修改日期不变，前端按时间排序保持稳定
            import os
            try:
                os.utime(src, orig_times)
            except OSError:
                pass  # 时间戳写回失败不影响旋转结果

            await invalidate_replaced_video(src)

    return await queue.submit(
        "rotate", f"旋转{degree}°并替换 {src.name}", rel, rel, job)


@app.post("/api/cut")
async def cut(req: CutReq):
    task = await submit_cut(req.path, req.start, req.end, req.lossless)
    return {"taskId": task.id, "status": task.status, "output": task.output}


@app.post("/api/rotate")
async def rotate(req: RotateReq):
    task = await submit_rotate(req.path, req.degree, req.lossless)
    return {"taskId": task.id, "status": task.status, "output": task.output}


@app.post("/api/batch")
async def batch(req: BatchReq):
    tasks = []
    for rel in req.paths:
        if req.action == "cut":
            t = await submit_cut(rel, req.start, req.end, req.lossless)
        elif req.action == "rotate":
            t = await submit_rotate(rel, req.degree, req.lossless)
        else:
            raise HTTPException(400, "action 必须是 cut 或 rotate")
        tasks.append({"taskId": t.id, "output": t.output})
    return {"count": len(tasks), "tasks": tasks}


# ---------- 视频拼接 ----------

class ConcatReq(BaseModel):
    paths: list[str] = Field(min_length=2, max_length=100)  # 按用户指定顺序
    mode: str = "copy"       # copy=无损(编码一致) | reencode=兼容(重编码)
    name: str = ""           # 输出文件名（不含扩展名），为空则自动生成


@app.post("/api/concat")
async def concat_videos(req: ConcatReq):
    """按顺序拼接成一个新文件，原视频保留。提交为单个队列任务。"""
    if req.mode not in ("copy", "reencode"):
        raise HTTPException(400, "mode 必须是 copy 或 reencode")

    # 按顺序解析、校验所有源文件
    sources = [require_video(safe_resolve(rel)) for rel in req.paths]
    if len({str(p).lower() for p in sources}) != len(sources):
        raise HTTPException(400, "拼接列表中存在重复文件")
    first = sources[0]
    infos = [await ff.probe(p) for p in sources]

    if req.mode == "copy":
        sigs = {ff.concat_signature(i) for i in infos}
        if len(sigs) != 1:
            raise HTTPException(
                400, "所选视频的编码/分辨率/帧率/音轨不一致，无法无损拼接；"
                     "请改用「兼容拼接」模式")

    # 输出名：用户指定 > 自动生成，沿用第一个文件的扩展名
    name = req.name.strip()
    if name:
        name = re.sub(r'[\\/:*?"<>|]', "_", name).strip().rstrip(".")
        if not name:
            raise HTTPException(400, "输出文件名无效")
    else:
        name = f"{first.stem}_拼接"
    output_name = name + first.suffix.lower()
    total_duration = sum(i["duration"] for i in infos)

    async def job(out, on_progress):
        list_path = out.with_name(f".concat_{uuid.uuid4().hex[:8]}.txt")
        try:
            if req.mode == "copy":
                list_path.write_text(ff.concat_list_text(sources), encoding="utf-8")
                args = ff.build_concat_copy_args(list_path, out)
            else:
                args = ff.build_concat_filter_args(sources, infos, out)
            await ff.run_ffmpeg(args, total_duration, on_progress)
        finally:
            list_path.unlink(missing_ok=True)

    task = await submit_output_task(
        "concat", f"拼接 {len(sources)} 个视频 → {output_name}",
        req.paths[0], first.with_name(output_name), job, sources=req.paths)
    return {"taskId": task.id, "status": task.status, "output": task.output}


@app.get("/api/tasks")
async def tasks():
    return {"tasks": [
        {"id": t.id, "kind": t.kind, "title": t.title, "source": t.source,
         "output": t.output, "external_output": t.external_output is not None,
         "sources": t.sources, "status": t.status,
         "progress": round(t.progress, 3), "error": t.error}
        for t in queue.list()]}


@app.get("/api/tasks/{task_id}/output")
async def task_output(task_id: str, range_: Optional[str] = Header(None, alias="Range")):
    task = queue.get(task_id)
    if not task or task.status != TaskStatus.DONE or task.external_output is None:
        raise HTTPException(404, "任务输出不存在")
    output = task.external_output
    if output.resolve() != output:
        raise HTTPException(404, "任务输出路径已变化")
    return video_stream(require_video(output), range_)


@app.delete("/api/tasks")
async def clear_tasks():
    """清除已结束的任务记录，运行中的任务不受影响。"""
    return {"cleared": queue.clear_finished()}


# ---------- 提示默认目录 ----------

@app.on_event("startup")
async def on_startup():
    global dedup_state, dedup_review
    await queue.set_workers(get_preferences()["processing_workers"])
    root = get_root()
    try:
        restored = await asyncio.to_thread(load_review, DEDUP_REVIEW_FILE, root.resolve())
        if restored:
            dedup_state, review = restored
            dedup_review = (dedup_state["result"]["review_id"], review)
    except Exception:
        LOGGER.exception("恢复查重结果失败，请重新扫描")
    if not load_settings().get("root"):
        print(f"[i] 未配置根目录，默认使用: {root}（可通过设置页修改）")
    for binary in media_tools():
        if not shutil.which(binary):
            print(f"[!] 找不到 {binary}，请在「配置」中设置 FFmpeg 目录。")
