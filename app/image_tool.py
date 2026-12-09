"""IMAGE_TOOL: independent photo index, local classification and reviewed file plans."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
import threading
from functools import wraps
from contextlib import contextmanager, ExitStack
from concurrent.futures import ThreadPoolExecutor
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

from . import config, vision, image_metadata
from .image_codecs import HEIF_EXTENSIONS, open_image, is_heif, compatible_metadata, compatible_metadata_batch, HeifHeaderRequired

EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif"} | HEIF_EXTENSIONS
BASE = config.DATA_DIR / ".workbuddy" / "image_tool"
DB_FILE = BASE / "library.sqlite3"
OUTPUT = "_IMAGE_TOOL"
MAX_IMAGES = 20000
DEFAULT_RULES = [
    {"id": "nature", "name": "自然风景", "prompts": ["a landscape photograph of mountains, forest, beach or lake"], "keywords": ["风景", "山水", "海边"]},
    {"id": "city", "name": "城市建筑", "prompts": ["a photo of city streets, architecture or buildings"], "keywords": ["建筑", "城市"]},
    {"id": "people", "name": "人像生活", "prompts": ["a portrait photo of people, family or daily life"], "keywords": ["人像", "合影"]},
    {"id": "animals", "name": "动物宠物", "prompts": ["a photo of an animal, pet dog or cat"], "keywords": ["猫咪", "宠物", "狗狗"]},
    {"id": "food", "name": "美食饮品", "prompts": ["a photograph of food, a meal, dessert or drinks"], "keywords": ["美食", "甜品"]},
    {"id": "plants", "name": "花卉植物", "prompts": ["a close-up photograph of flowers, plants or leaves"], "keywords": ["花卉", "植物"]},
    {"id": "objects", "name": "物品静物", "prompts": ["a product photo of objects, furniture or household items"], "keywords": ["静物", "产品"]},
    {"id": "documents", "name": "文档截图", "prompts": ["a screenshot of a computer or phone screen, a document with text"], "keywords": ["截图", "screenshot", "文档"]},
]
_database_local = threading.local()


@contextmanager
def database():
    shared = getattr(_database_local, 'connection', None)
    if shared is not None:
        if getattr(_database_local, 'atomic', False):
            yield shared
        else:
            with shared:
                yield shared
        return
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_FILE, timeout=20)
    db.row_factory = sqlite3.Row
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS images (root TEXT, path TEXT, fingerprint TEXT, data TEXT, PRIMARY KEY(root,path))")
            db.execute("CREATE TABLE IF NOT EXISTS vectors (path TEXT, fingerprint TEXT, signature TEXT, data BLOB, PRIMARY KEY(path,signature))")
            db.execute("CREATE TABLE IF NOT EXISTS actions (plan_id TEXT, source TEXT, data TEXT, PRIMARY KEY(plan_id,source))")
            db.execute("CREATE INDEX IF NOT EXISTS actions_destination ON actions(json_extract(data, '$.destination'))")
            db.execute("CREATE TABLE IF NOT EXISTS records (id TEXT PRIMARY KEY, kind TEXT, root TEXT, data TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS image_cache_files (path TEXT, file TEXT, PRIMARY KEY(path,file))")
            yield db
    finally:
        db.close()


def confirmation_resources(operation):
    @wraps(operation)
    def run(*args, **kwargs):
        with database() as db:
            previous = getattr(_database_local, 'connection', None)
            _database_local.connection = db
            try:
                return operation(*args, **kwargs)
            finally:
                _database_local.connection = previous
    return run


@contextmanager
def grouped_updates():
    """Commit final action, index and progress together; keep recovery barriers."""
    with database():
        previous = getattr(_database_local, 'atomic', False)
        _database_local.atomic = True
        try:
            yield
        finally:
            _database_local.atomic = previous


def root() -> Path:
    value = config.load_settings().get("image_root")
    if not value or not Path(value).is_dir():
        raise ValueError("请先选择并保存图片目录")
    return Path(value).resolve()


def resolve(base: Path, relative: str, *, file=False) -> Path:
    if Path(relative).is_absolute():
        raise ValueError("请使用图片目录内的相对路径")
    target = (base / relative).resolve()
    if not target.is_relative_to(base) or target == base and file:
        raise ValueError("图片路径越界")
    if file and (not target.is_file() or target.suffix.lower() not in EXTENSIONS):
        raise ValueError("图片不存在或格式不支持")
    return target


def fingerprint(path: Path) -> str:
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_dev}:{st.st_ino}"


def rules() -> list[dict]:
    return config.load_settings().get("image_rules") or [dict(r) for r in DEFAULT_RULES]


def rules_signature(entries: list[dict]) -> str:
    return hashlib.sha256(json.dumps(entries, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def put_image(base, rel, stamp, data):
    with database() as db:
        db.execute("INSERT OR REPLACE INTO images VALUES (?,?,?,?)", (str(base), rel, stamp, json.dumps(data, ensure_ascii=False)))


def natural(value):
    return [int(s) if s.isdigit() else s.casefold() for s in re.split(r"(\d+)", value)]


def heif_metadata(path: Path, headers: dict) -> dict:
    st = path.stat()
    width, height = int(headers["ImageWidth"]), int(headers["ImageHeight"])
    if headers.get("Orientation") in {5, 6, 7, 8}:
        width, height = height, width
    captured = headers.get("DateTimeOriginal") or headers.get("CreateDate")
    try:
        moment = datetime.strptime(str(captured)[:19], "%Y:%m:%d %H:%M:%S")
        source = "EXIF 拍摄时间"
    except (ValueError, TypeError):
        moment, source = datetime.fromtimestamp(st.st_mtime), "文件修改时间"
    return {"width": width, "height": height, "size": st.st_size, "format": "HEIF", "date": moment.isoformat(timespec="seconds"), "date_source": source, "group": "unclassified", "tags": [], "analyzed": False}


def metadata(path: Path, *, defer_heif=False) -> dict:
    from PIL import Image, UnidentifiedImageError
    st = path.stat()
    try:
        picture = open_image(path, fallback=False)
    except UnidentifiedImageError:
        if not is_heif(path):
            raise
        if defer_heif:
            raise HeifHeaderRequired()
        headers = compatible_metadata(path)
        return heif_metadata(path, headers)
    with picture:
        exif = picture.getexif()
        captured = exif.get_ifd(34665).get(36867) or exif.get(36867) or exif.get(306)
        try:
            moment = datetime.strptime(str(captured).strip(), "%Y:%m:%d %H:%M:%S")
            source = "EXIF 拍摄时间"
        except (ValueError, TypeError):
            moment = datetime.fromtimestamp(st.st_mtime)
            source = "文件修改时间"
        width, height = picture.size
        if exif.get(274) in {5, 6, 7, 8}:
            width, height = height, width
        return {"width": width, "height": height, "size": st.st_size, "format": picture.format,
                "date": moment.isoformat(timespec="seconds"), "date_source": source,
                "group": "unclassified", "tags": [], "analyzed": False}


def selected_index(base: Path, paths: list[str], *, verify=True) -> dict:
    """Read selected records only; no recursive directory walk for confirmation."""
    cached = {}
    with database() as db:
        for offset in range(0, len(paths), 400):
            chunk = paths[offset:offset + 400]
            rows = db.execute('SELECT * FROM images WHERE root=? AND path IN (' + ','.join('?' for _ in chunk) + ')', [str(base), *chunk])
            cached.update({row['path']: dict(row) for row in rows})
    entries = rules()
    signature = rules_signature(entries)
    valid_groups = {r['id'] for r in entries} | {'unclassified'}
    indexed = {}
    for rel in paths:
        relative = Path(rel)
        if relative.is_absolute() or '..' in relative.parts or set(relative.parts) & {OUTPUT, '.workbuddy', '.thumbnails', '#recycle', '$RECYCLE.BIN'} or relative.name.startswith('.__image_tool_'):
            raise ValueError('不能整理备份、缓存或目录外的图片')
        old = cached.get(rel)
        if verify:
            original = base / rel
            if original.is_symlink() or any(parent.is_symlink() or parent.is_junction() for parent in original.parents if parent != base and parent.is_relative_to(base)):
                raise ValueError('不能整理符号链接中的图片')
            path = resolve(base, rel, file=True)
            stamp = fingerprint(path)
            if old and old['fingerprint'] == stamp:
                info = json.loads(old['data'])
            else:
                info = metadata(path)
                if fingerprint(path) != stamp:
                    raise ValueError('读取过程中图片发生变化')
                put_image(base, rel, stamp, info)
        else:
            if not old:
                raise ValueError('列表缓存已变化，请刷新')
            info, stamp = json.loads(old['data']), old['fingerprint']
        if info.get('rules_signature') != signature:
            info = {**info, 'group': 'unclassified', 'tags': [], 'analyzed': False}
        if info.get('manual_group') in valid_groups:
            info = {**info, 'group': info['manual_group']}
        indexed[rel] = {**info, 'path': rel, 'name': Path(rel).name, 'fingerprint': stamp}
    return indexed


def library(base: Path, relative="", recursive=True) -> dict:
    folder = resolve(base, relative)
    if not folder.is_dir():
        raise ValueError("图片目录不存在")
    with database() as db:
        cached = {r["path"]: r for r in db.execute("SELECT * FROM images WHERE root=?", (str(base),))}
    items, errors = [], []
    truncated = False
    entries = rules()
    signature = rules_signature(entries)
    valid_groups = {r["id"] for r in entries} | {"unclassified"}
    pending_metadata = []
    pending_heif = []
    def flush_heif():
        if not pending_heif:
            return
        try:
            headers = compatible_metadata_batch([p for p, _, _ in pending_heif])
            for path, rel, stamp in pending_heif:
                try:
                    if fingerprint(path) != stamp:
                        raise ValueError("读取过程中图片发生变化")
                    info = heif_metadata(path, headers[str(path.resolve())])
                    items.append({**info, "path": rel, "name": path.name, "fingerprint": stamp})
                    pending_metadata.append((str(base), rel, stamp, json.dumps(info, ensure_ascii=False)))
                except Exception as exc:
                    errors.append({"path": rel, "error": str(exc)[:180]})
        except Exception as exc:
            errors.extend({"path": rel, "error": str(exc)[:180]} for _, rel, _ in pending_heif)
        pending_heif.clear()
        flush_metadata()
    def flush_metadata():
        if pending_metadata:
            with database() as db:
                db.executemany("INSERT OR REPLACE INTO images VALUES (?,?,?,?)", pending_metadata)
            pending_metadata.clear()
    for directory, dirs, names in os.walk(folder, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in {OUTPUT, ".workbuddy", ".thumbnails", "#recycle", "$RECYCLE.BIN"}
                         and not (Path(directory) / d).is_symlink() and not (Path(directory) / d).is_junction())
        for name in sorted(names, key=natural):
            path = Path(directory) / name
            if path.suffix.lower() not in EXTENSIONS or path.is_symlink() or path.name.startswith(".__image_tool_"):
                continue
            if len(items) + len(pending_heif) >= MAX_IMAGES:
                truncated = True
                break
            rel = path.relative_to(base).as_posix()
            try:
                resolve(base, rel, file=True)
                stamp = fingerprint(path)
                old = cached.get(rel)
                if old and old["fingerprint"] == stamp:
                    info = json.loads(old["data"])
                else:
                    info = metadata(path, defer_heif=True)
                    if fingerprint(path) != stamp:
                        raise ValueError("读取过程中图片发生变化")
                    pending_metadata.append((str(base), rel, stamp, json.dumps(info, ensure_ascii=False)))
                    if len(pending_metadata) >= 100:
                        flush_metadata()
                if info.get("rules_signature") != signature:
                    info = {**info, "group": "unclassified", "tags": [], "analyzed": False}
                if info.get("manual_group") in valid_groups:
                    info = {**info, "group": info["manual_group"]}
                items.append({**info, "path": rel, "name": name, "fingerprint": stamp})
            except HeifHeaderRequired:
                pending_heif.append((path, rel, stamp))
                if len(pending_heif) >= 40:
                    flush_heif()
            except Exception as exc:
                errors.append({"path": rel, "error": str(exc)[:180]})
        if truncated or not recursive:
            break
    flush_heif()
    flush_metadata()
    items.sort(key=lambda p: (p["date"], natural(p["path"])))
    folders = [p.relative_to(base).as_posix() for p in folder.iterdir()
               if p.is_dir() and not p.is_symlink() and not p.is_junction() and p.name not in {OUTPUT, ".workbuddy", "#recycle", "$RECYCLE.BIN"}]
    return {"root": str(base), "path": "" if folder == base else folder.relative_to(base).as_posix(),
            "items": items, "folders": sorted(folders, key=natural), "errors": errors, "truncated": truncated, "rules": entries}


def save_record(record: dict):
    with database() as db:
        db.execute("INSERT OR REPLACE INTO records VALUES (?,?,?,?)", (record["id"], record["kind"], record["root"], json.dumps(record, ensure_ascii=False)))


def get_record(record_id: str, base: Path) -> dict:
    with database() as db:
        row = db.execute("SELECT data FROM records WHERE id=? AND root=?", (record_id, str(base))).fetchone()
    if not row:
        raise ValueError("任务或整理方案不存在")
    record = json.loads(row[0])
    if record.get("kind") == "plan":
        with database() as db:
            actions = db.execute("SELECT data FROM actions WHERE plan_id=? ORDER BY rowid", (record_id,)).fetchall()
        by_source = {entry["source"]: entry for entry in record.get("applied", [])}
        for action in actions:
            entry = json.loads(action[0])
            by_source[entry["source"]] = entry
        record["applied"] = list(by_source.values())
    return record


def save_action(record: dict, entry: dict):
    # Commit only the current file, not the entire potentially 20,000-photo plan.
    with database() as db:
        db.execute("INSERT INTO actions VALUES (?,?,?) ON CONFLICT(plan_id,source) DO UPDATE SET data=excluded.data",
                   (record["id"], entry["source"], json.dumps(entry, ensure_ascii=False)))


def records(base: Path, kind=None):
    query = "SELECT data FROM records WHERE root=?"
    params = [str(base)]
    if kind == "jobs":
        query += " AND kind NOT IN ('plan','similarity','migration_manifest')"
    elif kind:
        query += " AND kind=?"
        params.append(kind)
    if kind == "plan":
        query += " AND json_extract(data, '$.state') != 'preview'"
    with database() as db:
        rows = db.execute(query + " ORDER BY rowid DESC LIMIT 30", params).fetchall()
    results = [json.loads(row[0]) for row in rows]
    if kind == "plan":
        states = {}
        if results:
            with database() as db:
                query = "SELECT plan_id,source,json_extract(data,'$.stage') stage,json_extract(data,'$.undone') undone FROM actions WHERE plan_id IN (" + ','.join('?' for _ in results) + ')'
                for action in db.execute(query, [value['id'] for value in results]):
                    states.setdefault(action['plan_id'], {})[action['source']] = not action['undone'] and action['stage'] in {'written','applied'}
        summaries = []
        for value in results:
            applied = {p['source']: not p.get('undone') and p.get('stage') in {'written','applied'} for p in value.get('applied', [])}
            applied.update(states.get(value['id'], {}))
            summaries.append({**{k: v for k, v in value.items() if k not in {"items", "applied"}}, "count": len(value["items"]), "applied_count": sum(applied.values())})
        return summaries
    return results


def new_job(base: Path, kind: str) -> dict:
    record = {"id": uuid.uuid4().hex, "kind": kind, "root": str(base), "state": "running", "completed": 0,
              "total": 0, "current": "", "started_at": time.time(), "errors": []}
    save_record(record)
    return record


def recover_jobs():
    with database() as db:
        for row in db.execute("SELECT id,data FROM records").fetchall():
            value = json.loads(row["data"])
            if value.get("state") in {"running", "undoing"}:
                if value.get("kind") == "plan":
                    by_source = {entry["source"]: entry for entry in value.get("applied", [])}
                    for action in db.execute("SELECT data FROM actions WHERE plan_id=? ORDER BY rowid", (value["id"],)).fetchall():
                        entry = json.loads(action[0])
                        by_source[entry["source"]] = entry
                    value["applied"] = list(by_source.values())
                    for entry in value.get("applied", []):
                        if entry.get("stage") == "prepared" and entry.get("prepared_hash"):
                            try:
                                target = resolve(Path(value["root"]).resolve(), entry["destination"], file=True)
                                if file_hash(target) == entry["prepared_hash"]:
                                    entry.update(stage="written", output_fingerprint=fingerprint(target))
                                    db.execute("UPDATE actions SET data=? WHERE plan_id=? AND source=?",
                                               (json.dumps(entry, ensure_ascii=False), value["id"], entry["source"]))
                            except (OSError, ValueError):
                                pass
                value.update(state="interrupted", error="服务重启，任务已中断；已完成的文件操作保留在记录中")
                db.execute("UPDATE records SET data=? WHERE id=?", (json.dumps(value, ensure_ascii=False), row["id"]))


def image_vector(path: Path, stamp: str, engine):
    from PIL import Image, ImageOps
    import numpy as np
    with database() as db:
        row = db.execute("SELECT data FROM vectors WHERE path=? AND signature=? AND fingerprint=?", (str(path), engine.signature, stamp)).fetchone()
    if row:
        return np.frombuffer(row[0], dtype=np.float32)
    with open_image(path) as picture:
        rgb = ImageOps.fit(ImageOps.exif_transpose(picture).convert("RGB"), (vision.VISION_SIZE, vision.VISION_SIZE), method=Image.Resampling.BICUBIC)
        vector = engine.image_embeddings(rgb.tobytes(), 1)[0]
    vector = vector / max(float(np.linalg.norm(vector)), 1e-9)
    if not np.isfinite(vector).all():
        raise ValueError("图像向量无效")
    if fingerprint(path) != stamp:
        raise ValueError("识别过程中图片发生变化")
    with database() as db:
        db.execute("INSERT OR REPLACE INTO vectors VALUES (?,?,?,?)", (str(path), stamp, engine.signature, vector.astype(np.float32).tobytes()))
    return vector


def sequence_group(item, previous, similarity):
    """Only break a close semantic tie for very similar neighbouring captures."""
    hits = item.get("tags", [])
    best = hits[0]["id"] if hits else "unclassified"
    if item.get("manual_group"):
        return item["manual_group"], None
    if not previous or not hits or similarity < .92:
        return best, None
    if Path(item["path"]).parent != Path(previous["path"]).parent:
        return best, None
    # File modification time is not evidence of a burst of captures.
    if item.get("date_source") != "EXIF 拍摄时间" or previous.get("date_source") != "EXIF 拍摄时间":
        return best, None
    gap = (datetime.fromisoformat(item["date"]) - datetime.fromisoformat(previous["date"])).total_seconds()
    candidate = next((h for h in hits if h["id"] == previous["group"]), None)
    if 0 <= gap <= 120 and candidate and hits[0]["source"] != "filename" and hits[0]["score"] - candidate["score"] <= .02:
        return candidate["id"], previous["path"]
    return best, None


def scan(base: Path, job: dict, relative: str, recursive: bool, force=False):
    data = library(base, relative, recursive)
    entries = rules()
    signature = rules_signature(entries)
    engine, text_vectors = None, None
    try:
        import numpy as np
        engine = vision.get_engine()
        vectors = [engine.text_embeddings(r["prompts"] or [r["name"]]).mean(axis=0) for r in entries]
        text_vectors = np.asarray(vectors)
        text_vectors /= np.maximum(np.linalg.norm(text_vectors, axis=1, keepdims=True), 1e-9)
    except Exception as exc:
        engine, text_vectors = None, None
        job["warning"] = "AI 未就绪，本次仅按文件名关键词分组：" + str(exc)[:200]
    job.update(total=len(data["items"]), errors=data["errors"][:100], phase="按拍摄时间识别", cached=0)
    save_record(job)
    ordered = sorted(data["items"], key=lambda p: (p["date"], natural(p["path"])))
    previous, previous_vector = None, None
    for index, item in enumerate(ordered, 1):
        job.update(current=item["path"], completed=index - 1)
        save_record(job)
        try:
            path = resolve(base, item["path"], file=True)
            vector = image_vector(path, item["fingerprint"], engine) if engine else None
            info = {k: v for k, v in item.items() if k not in {"path", "name", "fingerprint"}}
            if item.get("analyzed") and (engine is None or item.get("model_signature") == engine.signature) and not force:
                job["cached"] += 1
            else:
                path = resolve(base, item["path"], file=True)
                scores = []
                if engine:
                    scores = [float(value) for value in text_vectors @ vector]
                hits = []
                for i, rule in enumerate(entries):
                    matched = any(k.casefold() in path.stem.casefold() for k in rule.get("keywords", []) if k)
                    score = .99 if matched else scores[i] if scores else 0
                    if score >= float(rule.get("threshold", .24)):
                        hits.append({"id": rule["id"], "name": rule["name"], "score": round(score, 4), "source": "filename" if matched else "clip"})
                hits.sort(key=lambda r: -r["score"])
                info = {k: v for k, v in item.items() if k not in {"path", "name", "fingerprint"}}
                info.update(group=hits[0]["id"] if hits else "unclassified", tags=hits[:3], analyzed=True,
                            model_signature=getattr(engine, "signature", None), rules_signature=signature)
                if fingerprint(path) != item["fingerprint"]:
                    raise ValueError("图片已变化，请重新扫描")
            similarity = float(previous_vector @ vector) if vector is not None and previous_vector is not None else 0
            info["group"], info["sequence_from"] = sequence_group({**item, **info}, previous, similarity)
            if fingerprint(path) != item["fingerprint"]:
                raise ValueError("图片已变化，请重新扫描")
            put_image(base, item["path"], item["fingerprint"], info)
            previous, previous_vector = {**item, **info}, vector
        except Exception as exc:
            previous, previous_vector = None, None
            if len(job["errors"]) < 100:
                job["errors"].append({"path": item["path"], "error": str(exc)[:180]})
        job["completed"] = index
        save_record(job)
    job.update(state="done", finished_at=time.time())
    save_record(job)


def assign(base: Path, paths: list[str], group: str):
    if group not in {r["id"] for r in rules()} | {"unclassified"}:
        raise ValueError("分组不存在")
    updates = []
    with database() as db:
        for rel in paths:
            path = resolve(base, rel, file=True)
            row = db.execute("SELECT * FROM images WHERE root=? AND path=?", (str(base), rel)).fetchone()
            if not row or row["fingerprint"] != fingerprint(path):
                raise ValueError(f"图片已变化，请刷新：{rel}")
            info = json.loads(row["data"])
            info["manual_group"] = group
            updates.append((json.dumps(info, ensure_ascii=False), str(base), rel))
        db.executemany("UPDATE images SET data=? WHERE root=? AND path=?", updates)


def component(value: str) -> str:
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value)).strip(" .")[:70]
    if not clean or clean in {".", ".."}:
        clean = "未命名"
    if clean.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *[f"COM{i}" for i in range(1, 10)], *[f"LPT{i}" for i in range(1, 10)]}:
        clean = "_" + clean
    return clean


def numbered_names(items):
    """Shared name template with distinct numeric identifiers; gaps and mixed suffixes are valid."""
    tokens = [re.split(r'(\d+)', Path(item['name']).stem) for item in items]
    if not tokens or len(tokens[0]) < 3:
        return False
    template = tuple(part.casefold() for part in tokens[0][::2])
    if any(tuple(part.casefold() for part in value[::2]) != template for value in tokens):
        return False
    numbers = [tuple(int(part) for part in value[1::2]) for value in tokens]
    return len(set(numbers)) == len(items)


def plan(base: Path, paths: list[str], *, sort="date", pattern="group_seq", write_exif=True, write_mtime=True, start_time=None, interval=60, start_number=1, _persist=True, _indexed=None, _smart_names=False):
    if sort not in {"date", "name", "resolution", "manual"} or pattern not in {"date_group_seq", "group_seq", "seq_original", "first_seq"}:
        raise ValueError("不支持的整理规则")
    if not paths or len(set(paths)) != len(paths) or not 1 <= interval <= 86400 or not 1 <= start_number <= 999999:
        raise ValueError("请选择不重复的图片，排序间隔需在 1～86400 秒之间")
    indexed = _indexed if _indexed is not None else selected_index(base, paths)
    if any(p not in indexed for p in paths):
        raise ValueError("选中的图片已变化，请刷新")
    selected = [indexed[p] for p in paths]
    group_rules = rules() + [{"id": "unclassified", "name": "待确认"}]
    groups = {r["id"]: (i + 1, component(r["name"])) for i, r in enumerate(group_rules)}
    manual_ranks = {path: index for index, path in enumerate(paths)}
    def order(item):
        group_order = groups.get(item["group"], groups["unclassified"])[0]
        detail = manual_ranks[item["path"]] if sort == "manual" else natural(item["path"]) if sort == "name" else (-item["width"] * item["height"], natural(item["path"])) if sort == "resolution" else (item["date"], natural(item["path"]))
        return group_order, detail
    if pattern == "first_seq":
        selected.sort(key=lambda p: manual_ranks[p["path"]] if sort == "manual" else (p["date"], natural(p["path"])))
    else:
        selected.sort(key=order)
    naming_policy = 'keep_single' if _smart_names and len(selected) == 1 else 'keep_numbered' if _smart_names and numbered_names(selected) else 'rename'
    first_name = component(Path(selected[0]["name"]).stem)
    start = datetime.fromisoformat(start_time) if start_time else datetime.fromisoformat(min(p["date"] for p in selected))
    if start.tzinfo is not None:
        start = start.astimezone().replace(tzinfo=None)
    try:
        start + timedelta(seconds=(len(selected) - 1) * interval)
    except OverflowError as exc:
        raise ValueError("排序时间超出可用日期范围，请调整起始时间或间隔") from exc
    record_id = uuid.uuid4().hex
    number_width = max(5, len(str(start_number + len(selected) - 1)))
    counts, mappings = {}, []
    for position, item in enumerate(selected):
        group = item["group"] if item["group"] in groups else "unclassified"
        ordinal, name = groups[group]
        if pattern == "first_seq":
            group, ordinal, name = "similarity", 1, first_name
        counts[group] = counts.get(group, 0) + 1
        seq = str(counts[group] + start_number - 1).zfill(number_width)
        moment = start + timedelta(seconds=position * interval)
        day = (moment.isoformat() if write_exif or write_mtime else item["date"])[:10].replace("-", "")
        stem = f"{ordinal:02d}_{name}_{seq}" if pattern == "group_seq" else f"{ordinal:02d}_{name}_{seq}_{day}" if pattern == "date_group_seq" else f"{position + start_number:0{number_width}d}_{component(Path(item['name']).stem)}"
        if pattern == "first_seq":
            stem = f"{first_name}_{seq}"
        destination = (Path(item["path"]).parent / (stem + Path(item["name"]).suffix.lower())).as_posix()
        if naming_policy != 'rename':
            destination = item['path']
        target = resolve(base, destination)
        if target.exists() and target != resolve(base, item["path"], file=True):
            raise ValueError(f"目标已存在：{destination}。请调整起始序号或命名规则。")
        mappings.append({"source": item["path"], "destination": destination, "fingerprint": item["fingerprint"], "group": name,
                         "metadata_hint": {k: item[k] for k in ("width", "height", "format", "date", "date_source") if k in item},
                         "group_id": group, "naming_policy": naming_policy, "sort_time": moment.isoformat(timespec="seconds"), "old_time": item["date"], "date_source": item["date_source"],
                         "metadata_action": "拍摄时间 / 标题 / 标签" if write_exif and Path(item["name"]).suffix.lower() in image_metadata.SUPPORTED else "仅文件修改时间" if write_mtime else "保留元数据",
                         "classification": {k: item[k] for k in ("group", "tags", "analyzed", "manual_group", "rules_signature", "model_signature") if k in item}})
    result = {"id": record_id, "kind": "plan", "root": str(base), "state": "preview", "mode": "rename", "sort": sort,
              "pattern": pattern, "write_exif": write_exif, "write_mtime": write_mtime, "start_time": start.isoformat(), "interval": interval, "start_number": start_number,
              "rules_signature": rules_signature(rules()), "created_at": time.time(), "items": mappings, "applied": [],
              "output": "原目录整理（保留文件名）" if naming_policy != 'rename' else "原目录内重命名", "naming_policy": naming_policy,
              "renamed_count": sum(p['source'] != p['destination'] for p in mappings),
              "backup_directory": f"{OUTPUT}/backups/{record_id}", "groups": len(counts), "bytes": sum(p["size"] for p in selected)}
    if _persist:
        save_record(result)
    return result


def file_hash(path: Path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def copy_exclusive(source: Path, target: Path, *, digest=False):
    target.parent.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256() if digest else None
    with source.open("rb") as reader, target.open("xb") as writer:
        if hasher is None:
            shutil.copyfileobj(reader, writer, length=1024 * 1024)
        else:
            while chunk := reader.read(1024 * 1024):
                writer.write(chunk)
                hasher.update(chunk)
        writer.flush()
        os.fsync(writer.fileno())
    shutil.copystat(source, target)
    return hasher.hexdigest() if hasher is not None else None


def publish_exclusive(source: Path, target: Path):
    """Publish a prepared file without overwriting a destination that appeared meanwhile."""
    try:
        os.link(source, target)
    except FileExistsError:
        raise
    except OSError:
        copy_exclusive(source, target)
    else:
        # Unlink before recording the fingerprint: link-count changes can affect ctime.
        source.unlink()


def reindex(base, rel, classification, *, metadata_hint=None):
    path = resolve(base, rel, file=True)
    info = {**metadata_hint, "size": path.stat().st_size} if metadata_hint is not None else metadata(path)
    put_image(base, rel, fingerprint(path), {**info, **classification})


def _working_path(base, record, index, item):
    source = resolve(base, item['source'], file=True)
    suffix = source.suffix
    if record['write_exif'] and suffix.lower() in image_metadata.SUPPORTED and suffix.lower() not in HEIF_EXTENSIONS and is_heif(source):
        suffix = '.heic'
    return source.with_name(f".__image_tool_{record['id']}_{index}{suffix}")


def _prepare_image(base, record, index, item, temporary, holder):
    """Only private backups/work files are written here; publication is serial."""
    source = resolve(base, item['source'], file=True)
    backup_rel = f"{record['backup_directory']}/{item['source']}"
    with image_metadata.batch(holder):
        if fingerprint(source) != item['fingerprint']:
            raise ValueError('原图已变化，请重新生成方案')
        backup = resolve(base, backup_rel)
        original_hash = copy_exclusive(source, backup, digest=True)
        if fingerprint(source) != item['fingerprint']:
            raise ValueError('备份期间原图发生变化，已停止')
        copy_exclusive(backup, temporary)
        moment = datetime.fromisoformat(item['sort_time'])
        if record['write_exif']:
            image_metadata.write(temporary, moment, Path(item['destination']).stem, item['group'])
        if record['write_mtime']:
            st = temporary.stat()
            os.utime(temporary, (st.st_atime, moment.timestamp()))
        if fingerprint(source) != item['fingerprint']:
            raise ValueError('原图已变化，修改前已停止')
        return {'temporary': temporary, 'backup': backup_rel, 'original_hash': original_hash, 'prepared_hash': file_hash(temporary)}


@contextmanager
def prepared_batch(base, record):
    workers = min(2, max(1, int(config.load_settings().get('image_confirm_workers', 2))), len(record['items']))
    paths = []
    futures = deque()
    try:
        # Create shared parents before workers start. Windows realpath may keep
        # an extended-path prefix when a missing parent appears mid-resolution.
        for parent in dict.fromkeys(str(Path(item['source']).parent) for item in record['items']):
            resolve(base, (Path(record['backup_directory']) / parent).as_posix()).mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            holders = [stack.enter_context(image_metadata.batch()) for _ in range(workers)]
            if workers == 1:
                def serial():
                    for index, item in enumerate(record['items']):
                        temporary = _working_path(base, record, index, item)
                        paths.append(temporary)
                        yield item, _prepare_image(base, record, index, item, temporary, holders[0])
                yield serial()
                return
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=workers, thread_name_prefix='image-prepare'))
            pending = iter(enumerate(record['items']))
            def submit(slot):
                entry = next(pending, None)
                if entry is not None:
                    index, item = entry
                    temporary = _working_path(base, record, index, item)
                    paths.append(temporary)
                    futures.append((slot, item, pool.submit(_prepare_image, base, record, index, item, temporary, holders[slot])))
            for slot in range(workers):
                submit(slot)
            def completed():
                while futures:
                    slot, item, future = futures.popleft()
                    yield item, future.result()
                    submit(slot)
            try:
                yield completed()
            finally:
                for _, _, future in futures:
                    future.cancel()
                # ExitStack waits for workers before closing their ExifTool sessions.
    except Exception as exc:
        record.update(state='partial', error=str(exc))
        save_record(record)
        raise
    finally:
        for path in paths:
            path.unlink(missing_ok=True)


@confirmation_resources
def execute(base: Path, record: dict, job: dict):
    if record["state"] != "preview":
        raise ValueError("该方案已经执行，请重新生成")
    if record["pattern"] != "first_seq" and record["rules_signature"] != rules_signature(rules()):
        raise ValueError("分组规则已变化，请重新预览")
    if record["write_exif"] and any(Path(p["source"]).suffix.lower() in image_metadata.SUPPORTED for p in record["items"]):
        image_metadata.command()
    for item in record["items"]:
        source = resolve(base, item["source"], file=True)
        target = resolve(base, item["destination"])
        if fingerprint(source) != item["fingerprint"] or target != source and target.exists():
            raise ValueError(f"文件已变化或目标存在：{item['source']}，请重新预览")
    record.update(state="running", job_id=job["id"])
    save_record(record)
    job.update(total=len(record["items"]), plan_id=record["id"], phase="重命名与写入排序元数据")
    save_record(job)
    with prepared_batch(base, record) as prepared_items:
        for item, prepared in prepared_items:
            job["current"] = item["source"]
            source = resolve(base, item["source"], file=True)
            target = resolve(base, item["destination"])
            temporary = prepared["temporary"]
            backup_rel = prepared["backup"]
            original_hash = prepared["original_hash"]
            try:
                if fingerprint(source) != item["fingerprint"]:
                    raise ValueError("原图已变化，修改前已停止")
                applied = {**item, "backup": backup_rel, "original_hash": original_hash, "prepared_hash": prepared["prepared_hash"], "stage": "prepared"}
                record["applied"].append(applied)
                save_action(record, applied)
                if target == source:
                    temporary.replace(target)
                else:
                    publish_exclusive(temporary, target)
                applied.update(stage="written", output_fingerprint=fingerprint(target))
                save_action(record, applied)
                if target != source:
                    if fingerprint(source) != item["fingerprint"]:
                        raise ValueError("原图在重命名前发生变化，已保留原图与新文件")
                    source.unlink()
                with grouped_updates():
                    applied["stage"] = "applied"
                    save_action(record, applied)
                    hint = item.get("metadata_hint")
                    if hint and all(k in hint for k in ("width", "height", "format", "date", "date_source")):
                        hint = dict(hint)
                        # Pixel geometry/orientation do not change in this workflow; dates were read back above.
                        if record["write_exif"] and Path(item["source"]).suffix.lower() in image_metadata.SUPPORTED:
                            hint.update(date=item["sort_time"], date_source="EXIF 拍摄时间")
                        elif record["write_mtime"] and hint["date_source"] != "EXIF 拍摄时间":
                            hint.update(date=item["sort_time"], date_source="文件修改时间")
                    else:
                        hint = None
                    reindex(base, item["destination"], item["classification"], metadata_hint=hint)
                    job["completed"] += 1
                    save_record(job)
            except Exception as exc:
                record.update(state="partial", error=str(exc))
                save_record(record)
                raise
    from . import image_similarity
    image_similarity.applied(base, record)
    record.update(state="done", finished_at=time.time())
    save_record(record)
    job.update(state="done", finished_at=time.time(), output=record["output"])
    save_record(job)


def refresh_restored_actions(base: Path, relative: str, restored_hash: str, current_plan: str):
    """A verified restore changes inode/ctime; preserve older undo chains by hash."""
    stamp = fingerprint(resolve(base, relative, file=True))
    with database() as db:
        rows = db.execute("SELECT a.plan_id,a.data FROM actions a JOIN records r ON r.id=a.plan_id WHERE r.root=? AND a.plan_id!=? AND json_extract(a.data,'$.destination')=?", (str(base), current_plan, relative)).fetchall()
        for row in rows:
            action = json.loads(row["data"])
            if not action.get("undone") and action.get("stage") in {"written", "applied"} and action.get("prepared_hash") == restored_hash:
                action["output_fingerprint"] = stamp
                db.execute("UPDATE actions SET data=? WHERE plan_id=? AND source=?", (json.dumps(action, ensure_ascii=False), row["plan_id"], action["source"]))


def undo(base: Path, record: dict, job: dict):
    if record["state"] not in {"done", "partial", "interrupted"} or not record["applied"]:
        raise ValueError("没有可撤销的整理记录")
    remaining = [entry for entry in record["applied"] if not entry.get("undone") and entry.get("stage") in {"written", "applied"}]
    if not remaining:
        raise ValueError("没有已完成的修改可撤销，请检查操作记录和备份")
    for item in remaining:
        target = resolve(base, item["destination"], file=True)
        source = resolve(base, item["source"])
        backup = resolve(base, item["backup"], file=True)
        if file_hash(backup) != item["original_hash"] or fingerprint(target) != item["output_fingerprint"]:
            raise ValueError("备份或整理后的图片已变化，无法撤销")
        if source != target and source.exists() and file_hash(source) != item["original_hash"]:
            raise ValueError("原位置已有不同文件，无法撤销")
    job.update(total=len(remaining), phase="恢复原文件名与完整原始元数据", plan_id=record["id"])
    record["state"] = "undoing"
    save_record(record)
    for item in reversed(remaining):
        target = resolve(base, item["destination"], file=True)
        source = resolve(base, item["source"])
        backup = resolve(base, item["backup"], file=True)
        job["current"] = item["destination"]
        save_record(job)
        if source == target:
            temporary = source.with_name(f".__image_tool_undo_{record['id']}{source.suffix}")
            try:
                copy_exclusive(backup, temporary)
                temporary.replace(source)
            finally:
                temporary.unlink(missing_ok=True)
        else:
            if not source.exists():
                copy_exclusive(backup, source)
            from send2trash import send2trash
            send2trash(str(target))
        refresh_restored_actions(base, item["source"], item["original_hash"], record["id"])
        item["undone"] = True
        save_action(record, item)
        reindex(base, item["source"], item["classification"])
        job["completed"] += 1
        save_record(job)
    from . import image_similarity
    image_similarity.applied(base, record, undo=True)
    record["state"] = "undone"
    save_record(record)
    job.update(state="done", finished_at=time.time())
    save_record(job)


def thumbnail(base: Path, relative: str, edge: int = 640) -> Path:
    from PIL import Image, ImageOps
    path = resolve(base, relative, file=True)
    key = hashlib.sha256(f"{path}|{fingerprint(path)}|preview-v2|{edge}".encode()).hexdigest()
    target = BASE / "thumbnails" / (key + ".jpg")
    if target.exists():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(key + "." + uuid.uuid4().hex + ".tmp")
    try:
        with open_image(path) as picture:
            picture.draft("RGB", (edge, edge))
            image = ImageOps.exif_transpose(picture).convert("RGB")
            image.thumbnail((edge, edge))
            image.save(temp, format="JPEG", quality=90 if edge > 640 else 84)
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    from . import image_history
    image_history.register_cache(path, target)
    return target


def trash_images(base: Path, entries: list[dict], trash_fn=None, *, batch_fn=None):
    """Explicit selected files only; validate the entire request before moving any."""
    if not entries or len({item["path"] for item in entries}) != len(entries):
        raise ValueError("请选择不重复的图片")
    targets=[]
    for item in entries:
        if OUTPUT in Path(item["path"]).parts:
            raise ValueError("不能通过图片删除操作清理整理备份")
        path=resolve(base,item["path"],file=True)
        if fingerprint(path)!=item["fingerprint"]:
            raise ValueError("图片已变化，请刷新后重新选择："+item["path"])
        targets.append((item,path))
    if trash_fn is None and batch_fn is None:
        from send2trash import send2trash
        batch_fn=send2trash
    deleted,errors=[],[]
    for offset in range(0,len(targets),100):
        valid=[]
        for item,path in targets[offset:offset+100]:
            try:
                if fingerprint(path)!=item['fingerprint']:raise ValueError('图片已变化')
                valid.append((item,path))
            except Exception as exc:errors.append({'path':item['path'],'error':str(exc)[:200]})
        batch_error=None
        if batch_fn and valid:
            try:batch_fn([str(path) for _,path in valid])
            except Exception as exc:batch_error=exc
        for item,path in valid:
            try:
                if not batch_fn:
                    if fingerprint(path)!=item['fingerprint']:raise ValueError('图片已变化')
                    trash_fn(str(path))
                elif batch_error and path.exists():
                    # A native batch may stop partway. Retry only untouched,
                    # unchanged survivors; never re-delete a replacement file.
                    if fingerprint(path)!=item['fingerprint']:raise ValueError('图片已变化')
                    batch_fn([str(path)])
                if path.exists():raise OSError('回收站操作未移走文件')
                deleted.append(item['path'])
            except Exception as exc:
                if not path.exists():deleted.append(item['path'])
                else:errors.append({'path':item['path'],'error':str(exc)[:200]})
    similarity=None
    if deleted:
        with database() as db:
            db.executemany("DELETE FROM images WHERE root=? AND path=?",[(str(base),path) for path in deleted])
            db.executemany("DELETE FROM vectors WHERE path=?",[(str(base/path),) for path in deleted])
        from . import image_similarity
        similarity=image_similarity.remove_paths(base,set(deleted))
    result={"deleted":len(deleted),"deleted_paths":deleted,"errors":errors}
    if deleted:result['similarity']=similarity
    return result
