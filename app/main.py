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

from . import detection_store
from . import image_api
from . import image_tool
from . import detectors
from . import ffmpeg_service as ff
from . import smart_labels
from . import tag_store
from . import vocabulary
from . import vision
from .config import (BASE_DIR, DATA_DIR, MIME_MAP, VIDEO_EXTS, get_preferences,
                     get_root, load_settings, media_tools, save_settings, set_ffmpeg_dir,
                     set_root, validate_ffmpeg_dir, validate_local_directory)
from .dedup.media import DecodeMode
from .dedup.review import Review
from .dedup.session import load_review, save_review
from .dedup.web import DISPLAY_LIMIT, invalidate_features, scan_folder
from .task_queue import Task, TaskQueue, TaskResult, TaskStatus

app = FastAPI(title="Video NAS Tools")
app.include_router(image_api.router)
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


@app.get("/images")
async def image_workspace():
    return FileResponse(STATIC_DIR / "images.html")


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
    migrate_media_stores()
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
    """查重任务状态；仅恢复属于当前根目录的结果。"""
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
    # 兼容既有 API 调用方；客户端断开不得取消后台任务。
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
        items, errors, renamed = [], [], []
        for src, dst in plan:
            old, new = src.relative_to(root).as_posix(), dst.relative_to(root).as_posix()
            if src == dst:
                items.append({"from": old, "to": new, "skipped": True})
                continue
            try:
                media = detection_store.fingerprint(src)
                src.rename(dst)
            except OSError as exc:
                errors.append(f"{src.name}: {exc}")
                continue
            items.append({"from": old, "to": new, "skipped": False})
            renamed.append((src, dst, old, new, media))
        return items, errors, renamed

    items, errors, renamed = await asyncio.to_thread(do)
    warnings = []
    for src, dst, old, new, media in renamed:
        try:
            tag_store.rename(root, old, new)
            vocabulary.rename_media(src, dst, new)
            detection_store.rename(src, dst, media)
        except (OSError, sqlite3.Error) as exc:
            LOGGER.warning("重命名后更新标签或检测结果失败：%s", exc)
            warnings.append(f"{new} 的标签或检测记录未能迁移")
    return {"renamed": len(items) - sum(1 for x in items if x["skipped"]),
            "skipped": sum(1 for x in items if x["skipped"]),
            "failed": len(errors), "errors": errors, "items": items, "warnings": warnings}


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
                    # 旋转会写回原 mtime，但 ctime 必然变化——用于缩略图破浏览器缓存
                    "ctime": st.st_ctime_ns,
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
        detection_store.invalidate(path)
        await asyncio.to_thread(vision.invalidate, path)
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
                        headers={"Cache-Control": "public, max-age=300, must-revalidate"})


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

def _detection_for(p: Path, labels: list[dict] | None = None) -> dict:
    labels = vocabulary.list_labels(enabled_only=True) if labels is None else labels
    return detection_store.combined(detection_store.read(p), detectors.label_signatures(labels), labels)


async def _suggest_for(p: Path, rel: str, info: dict | None = None,
                       labels: list[dict] | None = None) -> tuple[list, bool]:
    """元数据视图与目录扫描共用相同的标签规则。"""
    if info is None:
        try:
            info = await ff.probe(p, detailed=False)
        except (OSError, RuntimeError, ValueError):
            pass
    return tag_store.suggest(rel, info, _detection_for(p, labels), labels), info is not None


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
    confidence: float = Field(default=1, ge=0, le=1)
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
async def tag_linked_files(name: str, label_id: str | None = None):
    """反查：某标签关联了哪些视频（相对路径列表）。"""
    return {"name": name, "files": tag_store.files_with_tag(name, label_id)}


@app.get("/api/tags/scan")
async def scan_tags(path: str = Query(""), page: int = Query(1, ge=1),
                    page_size: int = Query(20, ge=1, le=200)):
    """分页扫描目录下视频并生成建议，与「当前视频建议」用同一套逻辑。

    始终探测元数据 + 读检测缓存（与 /api/metadata 命中一致）；
    每页只 probe 当前页文件，并发限 4 避免 ffprobe 风暴。结果不落库，前端按需采纳。
    """
    rel_dir, chunk, total, page, pages = analysis_page(path, page, page_size)
    labels = vocabulary.list_labels(enabled_only=True)
    saved_tags = tag_store.get_many()
    sem = asyncio.Semaphore(4)

    async def one(p: Path) -> dict:
        rel = rel_posix(p)
        async with sem:
            suggestions, probed = await _suggest_for(p, rel, labels=labels)
        return {
            "name": p.name,
            "path": rel,
            "suggestions": suggestions,
            "tags": saved_tags.get(rel, {}).get("tags", []),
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
    try:
        tags = tag_store.add(rel, req.name, req.source, req.confidence, meta)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    if req.label_id and req.source in ("auto", "detected"):
        vocabulary.feedback(req.label_id, accepted=True, score=req.confidence,
                            path=rel, media_id=str(p))
    return {"tags": tags}


@app.delete("/api/tags")
async def delete_tag(req: TagDeleteReq):
    p = require_video(safe_resolve(req.path))
    rel = rel_posix(p)
    existing = [tag for tag in tag_store.get(rel) if tag.get("name") == req.name
                and (req.source is None or tag.get("source") == req.source)]
    tags = tag_store.remove(rel, req.name, req.source)
    for tag in existing:
        label_id = (tag.get("meta") or {}).get("label_id")
        if label_id and tag.get("source") in ("auto", "detected"):
            vocabulary.feedback(label_id, accepted=False, score=tag.get("confidence"),
                                path=rel, media_id=str(p))
    return {"tags": tags}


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
    """校验参考画面：必须位于当前根目录内、视频存在、参考时间不越界。"""
    import math

    if not isinstance(references, list) or len(references) > 20:
        raise ValueError("参考画面必须是数组，最多 20 张")
    root = str(get_root().resolve())
    result = []
    for ref in references:
        if not isinstance(ref, dict):
            raise ValueError("参考画面格式错误")
        if ref.get("root") and ref["root"] != root:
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
        value = {"path": rel_posix(path), "time": second, "root": root}
        if value not in result:
            result.append(value)
    return result


@app.get("/api/vocabulary")
async def get_vocabulary(category: Optional[str] = None):
    labels = vocabulary.list_labels(category=category)
    linked = tag_store.association_counts(labels)
    for label in labels:
        label["linked_count"] = linked[label["id"]]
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
    if "name" in req.changes:
        tag_store.rename_label(label_id, entry["name"])
    return {"label": entry}


@app.delete("/api/vocabulary/{label_id}")
async def delete_vocabulary(label_id: str):
    if not vocabulary.remove(label_id):
        raise HTTPException(404, "标签不存在")
    return {"ok": True}


class VocabFeedbackReq(BaseModel):
    score: Optional[float] = Field(default=None, ge=-1, le=1)
    path: str = ""


@app.post("/api/vocabulary/{label_id}/feedback")
async def vocabulary_feedback(label_id: str, accepted: bool = Query(...),
                              req: VocabFeedbackReq | None = Body(None)):
    p = require_video(safe_resolve(req.path)) if req and req.path else None
    entry = vocabulary.feedback(
        label_id, accepted, score=req.score if req else None,
        path=rel_posix(p) if p else None, media_id=str(p) if p else None)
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

def migrate_media_stores() -> None:
    root = get_root().resolve()
    tag_store.migrate_legacy()
    vocabulary.migrate_legacy()
    detection_store.migrate_legacy(root)


class DetectReq(BaseModel):
    path: str
    types: list[str] = Field(default_factory=lambda: ["black", "silence"])
    options: dict = Field(default_factory=dict)


@app.get("/api/detect")
async def get_detection(path: str):
    """读取检测结果缓存；无缓存返回 status=none。"""
    p = require_video(safe_resolve(path))
    rows = detection_store.read(p)
    labels = vocabulary.list_labels(enabled_only=True)
    result = detection_store.combined(rows, detectors.label_signatures(labels), labels)
    if result:
        return {"status": "done", "result": result,
                "updated_at": max(row["updated"] for row in rows.values())}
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
        media = detection_store.fingerprint(p)
        result = await ff.detect_media(p, types, req.options, on_progress)
        detection_store.save(p, media, {"technical": ("", result)}, merge_technical=True)

    task = await queue.submit(
        "detect", f"检测 {p.name}", rel, rel, job)
    return {"taskId": task.id, "status": task.status}


# ---------- 多引擎智能识别 ----------

@app.get("/api/vision/status")
async def get_vision_status():
    return await asyncio.to_thread(vision.status)


@app.get("/api/detectors/status")
async def get_detectors_status():
    return await asyncio.to_thread(detectors.status)


def analysis_page(path: str, page: int, page_size: int):
    relative = "" if path in ("", ".") else path
    directory = safe_resolve(relative)
    if not directory.is_dir():
        raise HTTPException(404, "目录不存在")
    try:
        videos = [item for item in directory.iterdir() if not item.is_symlink()
                  and item.is_file() and item.suffix.lower() in VIDEO_EXTS
                  and ".rot_tmp_" not in item.name and ".meta_tmp_" not in item.name
                  and not item.name.startswith(".output_tmp_")]
    except OSError as exc:
        raise HTTPException(500, f"读取目录失败: {exc}") from exc
    videos.sort(key=lambda item: (item.name.casefold(), item.name))
    pages = max(1, (len(videos) + page_size - 1) // page_size)
    page = min(page, pages)
    return relative, videos[(page - 1) * page_size:page * page_size], len(videos), page, pages


class AIScanReq(BaseModel):
    engine: str | None = None
    path: str = ""
    page: int = 1
    page_size: int = 20
    force: bool = False


@app.post("/api/vision/scan")
async def run_vision_scan(req: AIScanReq):
    return await _submit_ai_scan(req, vision_only=True)


@app.post("/api/ai/scan")
async def run_ai_scan(req: AIScanReq):
    return await _submit_ai_scan(req)


async def _submit_ai_scan(req: AIScanReq, *, vision_only: bool = False):
    if req.engine is not None and req.engine not in detectors.ENGINE_RULE:
        raise HTTPException(400, "不支持的识别引擎")
    if req.page < 1 or not 1 <= req.page_size <= 200:
        raise HTTPException(400, "page 从 1 起，page_size 1~200")
    relative, selected, total, page, pages = analysis_page(req.path, req.page, req.page_size)
    enabled = vocabulary.list_labels(enabled_only=True)
    engine_state = (await asyncio.to_thread(detectors.status))["engines"]
    grouped = {}
    unavailable = {}
    signatures = {}
    for engine, rule in detectors.ENGINE_RULE.items():
        if req.engine is not None and engine != req.engine:
            continue
        if req.engine is None and rule == "dinov2":
            continue
        if vision_only and rule != "vision":
            continue
        if rule == "dinov2":
            # 素材相似标签依赖参考画面，不走统一路由，直接按 rule 取。
            labels = [label for label in enabled if label["rule"] == "dinov2"]
        else:
            labels = smart_labels.engine_labels(enabled, rule)
        if not labels:
            continue
        status = engine_state[engine]
        if status["ready"]:
            grouped[rule] = labels
            signatures[rule] = detectors.scan_signature(status["signature"], labels)
        else:
            unavailable[rule] = status["reason"]
    if not grouped:
        if req.engine is not None:
            return {"skipped": True, "reason": next(iter(unavailable.values()), "未启用对应模型标签")}
        if unavailable:
            raise HTTPException(503, "；".join(f"{rule}：{reason}" for rule, reason in unavailable.items()))
        raise HTTPException(400, "标签库中未启用相关的模型标签")

    async def job(on_progress):
        counts = {rule: {"scored": 0, "cached": 0, "failed": 0, "skipped": 0}
                  for rule in [*grouped, *unavailable]}
        for rule in unavailable:
            counts[rule]["skipped"] = len(selected)
        examples = []
        for index, p in enumerate(selected, 1):
            # 校验文件仍在根目录内且未被替换。Windows 短路径（ADMINI~1）
            # 与长路径不一致，is_relative_to 必须两边都 resolve。
            try:
                root_resolved = get_root().resolve()
                if not p.resolve().is_relative_to(root_resolved):
                    raise ValueError("视频路径已变化")
            except (OSError, ValueError):
                for rule in grouped:
                    counts[rule]["failed"] += 1
                if len(examples) < 8:
                    examples.append({"file": p.name, "error": "视频路径已变化"})
                on_progress(index / len(selected))
                continue
            pending = grouped
            try:
                media = detection_store.fingerprint(p)
                cached = detection_store.read(p, media)
                pending = {rule: labels for rule, labels in grouped.items()
                           if req.force or cached.get(rule, {}).get("signature") != signatures[rule]}
                for rule in grouped.keys() - pending.keys():
                    counts[rule]["cached"] += 1
                if pending:
                    results, errors = await asyncio.to_thread(detectors.score_video, p, pending)
                    detection_store.save(p, media, {
                        rule: (signatures[rule], payload) for rule, payload in results.items()
                    })
                    for rule in results:
                        counts[rule]["scored"] += 1
                    for rule, error in errors.items():
                        counts[rule]["failed"] += 1
                        if len(examples) < 8:
                            examples.append({"file": p.name, "engine": rule, "error": error})
            except (OSError, sqlite3.Error, RuntimeError) as exc:
                for rule in pending:
                    counts[rule]["failed"] += 1
                if len(examples) < 8:
                    examples.append({"file": p.name, "error": str(exc)[:240]})
            on_progress(index / len(selected))
        usable = any(count["scored"] or count["cached"] for count in counts.values())
        return TaskResult({"engines": counts, "errors": examples, "unavailable": unavailable},
                          "本页识别失败，请查看引擎错误" if selected and not usable else "")

    kind = "vision" if vision_only else "ai"
    task = await queue.submit(kind, f"智能识别 · {relative or '根目录'} 第{page}页", relative, "", job)
    return {"taskId": task.id, "status": task.status, "total": total,
            "page": page, "pages": pages, "labels": sum(map(len, grouped.values())),
            "engines": sorted(grouped), "unavailable": unavailable}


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


class OrientationReq(BaseModel):
    path: str = ""  # 相对根目录的目录路径，空为根目录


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


@app.post("/api/orientation/check")
async def check_orientation(req: OrientationReq):
    """检查当前目录所有视频的实际显示方向，返回需转正（竖屏）的文件。

    显示方向 = 编码宽高经 rotation 交换后的结果；顺时针 90° 可把任意
    竖屏（显示高 > 宽）转为横屏。仅探测不修改，探测失败的文件单独列出。
    """
    rel = "" if req.path in ("", ".") else req.path
    d = safe_resolve(rel)
    if not d.is_dir():
        raise HTTPException(404, "目录不存在")

    candidates = []
    for item in sorted(d.iterdir(), key=lambda x: x.name.lower()):
        try:
            if item.is_file() and item.suffix.lower() in VIDEO_EXTS \
                    and ".rot_tmp_" not in item.name and not item.name.startswith(".output_tmp_"):
                candidates.append(item)
        except OSError:
            continue

    # 用线程池 + 同步 ffprobe：Windows 上大量 asyncio 子进程会累积未释放句柄，
    # 导致同一进程内后续 probe 全部失败（rc=5 无输出）。同步 subprocess.run 无此问题。
    # 注意：该环境的 ffprobe 并发调用会失败（rc=5 无输出），必须串行探测。
    sem = asyncio.Semaphore(1)

    def probe_sync(p: Path) -> dict:
        try:
            cmd = [media_tools()[1], "-v", "error", "-print_format", "json",
                   "-show_format", "-show_streams", str(p)]
            raw = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
            if raw.returncode != 0:
                raise RuntimeError(f"ffprobe rc={raw.returncode}: "
                                   f"{raw.stderr.decode(errors='replace')[:200]}")
            data = json.loads(raw.stdout.decode(errors="replace"))
            v_stream = next((s for s in data.get("streams", [])
                             if s.get("codec_type") == "video"), None)
            if not v_stream:
                raise RuntimeError("没有视频流")
            width = int(v_stream.get("width") or 0)
            height = int(v_stream.get("height") or 0)
            rotation = 0
            for sd in v_stream.get("side_data_list", []):
                if "rotation" in sd:
                    rotation = int(sd["rotation"]) % 360
                    break
        except Exception as exc:  # noqa: BLE001
            return {"path": rel_posix(p), "name": p.name, "error": str(exc)[:200]}

        # 与 dedup.media.probe_video_size 一致：旋转 90/270 时宽高互换
        if rotation % 180 == 90:
            display_w, display_h = height, width
        else:
            display_w, display_h = width, height
        return {
            "path": rel_posix(p),
            "name": p.name,
            "width": width,
            "height": height,
            "rotation": rotation,
            "display_width": display_w,
            "display_height": display_h,
            "portrait": bool(display_h > display_w),
            "size": int(data.get("format", {}).get("size") or 0),
        }

    async def inspect(p: Path) -> dict:
        async with sem:
            return await asyncio.to_thread(probe_sync, p)

    results = await asyncio.gather(*(inspect(p) for p in candidates))
    upright = [r for r in results if not r.get("portrait") and not r.get("error")]
    portrait = [r for r in results if r.get("portrait")]
    failed = [r for r in results if r.get("error")]
    return {
        "path": rel,
        "total": len(results),
        "landscape_count": len(upright),
        "portrait_count": len(portrait),
        "failed_count": len(failed),
        "portrait": portrait,   # 显示为竖屏、需顺时针 90° 转正
        "failed": failed,
    }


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


def task_response(task: Task) -> dict:
    return {"id": task.id, "kind": task.kind, "title": task.title, "source": task.source,
            "output": task.output, "external_output": task.external_output is not None,
            "sources": task.sources, "status": task.status, "result": task.result,
            "progress": round(task.progress, 3), "error": task.error}


@app.get("/api/tasks")
async def tasks():
    return {"tasks": [task_response(t) for t in queue.list()]}


@app.get("/api/tasks/{task_id}")
async def get_task(task_id: str):
    task = queue.get(task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    return task_response(task)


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
    await asyncio.to_thread(image_tool.recover_jobs)
    await queue.set_workers(get_preferences()["processing_workers"])
    await asyncio.to_thread(migrate_media_stores)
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
