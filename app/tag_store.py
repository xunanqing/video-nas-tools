"""标签存储：与容器元数据解耦的本地标签库，为智能标签预留扩展点。

设计要点：
- 标签按「相对路径」索引，独立于视频文件，不写回容器，避免格式兼容问题。
- 每个标签带 source（manual / auto / detected / imported）与 confidence，
  未来智能标签写入时无需迁移数据结构。
- meta 为自由扩展字段（模型名、检测器类型、命中规则等）。
- all() 返回聚合视图，便于后续做「按标签筛选 / 标签云」。
"""
import json
import time
from pathlib import Path
from threading import RLock

from .config import DATA_DIR, get_root, write_json_atomic

TAGS_FILE = DATA_DIR / ".workbuddy" / "tags.json"
_lock = RLock()

VALID_SOURCES = {"manual", "auto", "detected", "imported"}


def _empty() -> dict:
    return {"version": 2, "updated_at": time.time(), "roots": {}}


def _load() -> dict:
    with _lock:
        if not TAGS_FILE.exists():
            return _empty()
        try:
            data = json.loads(TAGS_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return _empty()
            if isinstance(data.get("items"), dict):
                backup = TAGS_FILE.with_suffix(".v1.json")
                if not backup.exists():
                    write_json_atomic(backup, data)
                data = {"version": 2, "roots": {str(get_root().resolve()): data["items"]}}
                _save(data)
            if not isinstance(data.get("roots"), dict):
                return _empty()
            return data
        except (json.JSONDecodeError, OSError, ValueError):
            return _empty()


def _save(data: dict) -> None:
    with _lock:
        data["updated_at"] = time.time()
        write_json_atomic(TAGS_FILE, data)


def _items(data: dict, root: Path | None = None) -> dict:
    return data["roots"].setdefault(str(root or get_root().resolve()), {})


def get(rel: str) -> list:
    """返回单个文件的标签列表。"""
    return _items(_load()).get(rel, {}).get("tags", [])


def get_many() -> dict:
    return _items(_load())


def add(rel: str, name: str, source: str = "manual",
        confidence: float = 1.0, meta: dict | None = None) -> list:
    """新增标签；同名（含来源）已存在则更新置信度与 meta。"""
    name = str(name).strip()
    if not name:
        raise ValueError("标签名不能为空")
    if source not in VALID_SOURCES:
        raise ValueError(f"无效来源: {source}")
    data = _load()
    item = _items(data).setdefault(rel, {"tags": [], "updated_at": time.time()})
    tags = item["tags"]
    label_id = (meta or {}).get("label_id")
    def same_tag(tag):
        stored_id = (tag.get("meta") or {}).get("label_id")
        return tag["source"] == source and (
            stored_id == label_id if stored_id and label_id else tag["name"] == name)

    existing = next((tag for tag in tags if same_tag(tag)), None)
    if existing:
        existing["name"] = name
        existing["confidence"] = float(confidence)
        existing["meta"] = meta or {}
    else:
        tags.append({
            "name": name,
            "source": source,
            "confidence": float(confidence),
            "meta": meta or {},
            "created_at": time.time(),
        })
    item["updated_at"] = time.time()
    _save(data)
    return tags


def remove(rel: str, name: str, source: str | None = None) -> list:
    """删除标签；source 为空时删除所有同名标签。"""
    data = _load()
    item = _items(data).get(rel)
    if not item:
        return []
    before = len(item["tags"])
    item["tags"] = [t for t in item["tags"]
                    if not (t["name"] == name and
                            (source is None or t["source"] == source))]
    if len(item["tags"]) != before:
        item["updated_at"] = time.time()
        _save(data)
    return item["tags"]


def clear(rel: str) -> None:
    """清空单个文件的全部标签。"""
    data = _load()
    if _items(data).pop(rel, None) is not None:
        _save(data)


def migrate_legacy() -> None:
    _load()


def rename(root: Path, old: str, new: str) -> None:
    data = _load()
    items = _items(data, root)
    incoming = items.pop(old, None)
    if incoming is not None:
        items[new] = incoming
        _save(data)
    elif items.pop(new, None) is not None:
        _save(data)


def all_tags() -> dict:
    """聚合视图：{标签名: {"count": n, "sources": [...]}}。"""
    data = _load()
    result: dict = {}
    for item in _items(data).values():
        seen = set()
        for t in item.get("tags", []):
            entry = result.setdefault(t["name"], {"count": 0, "sources": set()})
            if t["name"] not in seen:
                entry["count"] += 1
                seen.add(t["name"])
            entry["sources"].add(t.get("source", "manual"))
    return {k: {"count": v["count"], "sources": sorted(v["sources"])}
            for k, v in result.items()}


def files_with_tag(name: str, label_id: str | None = None) -> list:
    """反查：返回打过指定标签（按名称）的文件相对路径列表。"""
    name = str(name).strip()
    data = _load()
    return sorted(rel for rel, item in _items(data).items() if any(
        (t.get("meta") or {}).get("label_id") == label_id
        if label_id and (t.get("meta") or {}).get("label_id")
        else t.get("name") == name for t in item.get("tags", [])))


def association_counts(labels: list[dict]) -> dict[str, int]:
    names: dict[str, set[str]] = {}
    ids: dict[str, set[str]] = {}
    for path, item in get_many().items():
        for tag in item.get("tags", []):
            label_id = (tag.get("meta") or {}).get("label_id")
            (ids if label_id else names).setdefault(label_id or tag["name"], set()).add(path)
    return {label["id"]: len(ids.get(label["id"], set()) | names.get(label["name"], set()))
            for label in labels}


def rename_label(label_id: str, name: str) -> None:
    data = _load()
    changed = False
    for items in data["roots"].values():
        for item in items.values():
            for tag in item.get("tags", []):
                if (tag.get("meta") or {}).get("label_id") == label_id and tag["name"] != name:
                    tag["name"] = name
                    changed = True
    if changed:
        _save(data)


def suggest(rel: str, info: dict | None = None, detection: dict | None = None,
            labels: list[dict] | None = None) -> list:
    """智能标签建议，委托给本体库驱动的规则引擎。

    info 为 probe 元数据、detection 为检测结果缓存；缺省时只跑轻量规则。
    返回项含 name / label_id / source / confidence / meta。
    """
    from .tag_rules import suggest as _suggest
    try:
        return _suggest(rel, info, detection, labels)
    except Exception:
        # 建议功能不应影响主流程（元数据/标签读取）
        return []
