"""按媒体路径和分析类型独立保存结果，兼容旧 JSON 缓存。"""
import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .config import DATA_DIR

LEGACY_FILE = DATA_DIR / ".workbuddy" / "detections.json"
DB_FILE = DATA_DIR / ".workbuddy" / "detections.sqlite3"
LOGGER = logging.getLogger(__name__)


@contextmanager
def _database():
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_FILE, timeout=10)
    try:
        with db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS analysis (
                    path TEXT, kind TEXT, fingerprint TEXT,
                    signature TEXT, payload TEXT, updated REAL,
                    PRIMARY KEY (path, kind)
                )
                """)
            db.execute("CREATE TABLE IF NOT EXISTS migrations (name TEXT PRIMARY KEY)")
            yield db
    finally:
        db.close()


def fingerprint(path: Path) -> str:
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_dev}:{st.st_ino}"


def migrate_legacy(root: Path) -> None:
    if not LEGACY_FILE.is_file():
        return
    with _database() as db:
        if db.execute("SELECT 1 FROM migrations WHERE name='legacy-json'").fetchone():
            return
        try:
            data = json.loads(LEGACY_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("检测缓存格式无效")
        except (OSError, ValueError) as exc:
            LOGGER.warning("无法迁移旧检测缓存：%s", exc)
            return
        for key, entry in data.items():
            try:
                relative, stamp, size = key.rsplit("|", 2)
                path = (root / relative).resolve()
                if not path.is_relative_to(root) or not path.is_file():
                    continue
                st = path.stat()
                if int(st.st_mtime * 1000) != int(stamp) or st.st_size != int(size):
                    continue
                result = entry["result"]
                raw = {key: value for key, value in result.items()
                       if key not in {"ai_scores", "ai_boxes", "vision_scores"}}
                if raw:
                    _put(db, path, fingerprint(path), "technical", "", raw)
                # 旧 AI 缓存没有模型或词表版本，等待重扫；已采纳标签由标签库独立保留。
            except (AttributeError, KeyError, OSError, TypeError, ValueError):
                continue
        db.execute("INSERT INTO migrations VALUES ('legacy-json')")


def _put(db, path: Path, media: str, kind: str, signature: str, payload: dict) -> None:
    db.execute("""
        INSERT INTO analysis (path, kind, fingerprint, signature, payload, updated)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (path, kind) DO UPDATE SET fingerprint=excluded.fingerprint,
            signature=excluded.signature, payload=excluded.payload, updated=excluded.updated
        """, (str(path), kind, media, signature, json.dumps(payload, ensure_ascii=False), time.time()))


def read(path: Path, media: str | None = None) -> dict:
    if not DB_FILE.is_file():
        return {}
    with _database() as db:
        rows = db.execute("""
            SELECT kind, signature, payload, updated FROM analysis WHERE path=? AND fingerprint=?
            """, (str(path), media or fingerprint(path))).fetchall()
    return {kind: {"signature": signature, "payload": json.loads(payload), "updated": updated}
            for kind, signature, payload, updated in rows}


def save(path: Path, media: str, results: dict, *, merge_technical: bool = False) -> None:
    if fingerprint(path) != media:
        raise OSError("视频在分析期间发生变化")
    with _database() as db:
        for kind, (signature, payload) in results.items():
            if merge_technical and kind == "technical":
                row = db.execute("""
                    SELECT payload FROM analysis WHERE path=? AND kind=? AND fingerprint=?
                    """, (str(path), kind, media)).fetchone()
                if row:
                    old = json.loads(row[0])
                    kinds = list(dict.fromkeys([*old.get("types", []), *payload.get("types", [])]))
                    errors = {key: value for key, value in old.get("errors", {}).items()
                              if key not in payload.get("types", [])}
                    payload = {**old, **payload, "types": kinds,
                               "errors": {**errors, **payload.get("errors", {})}}
            _put(db, path, media, kind, signature, payload)


def rename(old: Path, new: Path, old_media: str) -> None:
    if not DB_FILE.is_file():
        return
    with _database() as db:
        db.execute("DELETE FROM analysis WHERE path=?", (str(new),))
        db.execute("""
            UPDATE analysis SET path=?, fingerprint=? WHERE path=? AND fingerprint=?
            """, (str(new), fingerprint(new), str(old), old_media))
        db.execute("DELETE FROM analysis WHERE path=?", (str(old),))


def invalidate(path: Path) -> None:
    if DB_FILE.is_file():
        with _database() as db:
            db.execute("DELETE FROM analysis WHERE path=?", (str(path),))


def combined(rows: dict, signatures: dict[str, str], enabled_labels: list[dict]) -> dict:
    from . import detectors
    from . import smart_labels

    result = dict(rows.get("technical", {}).get("payload", {}))
    scores = {}
    boxes: dict[float, list] = {}
    matches: dict[str, dict] = {}
    label_signatures: dict[str, dict] = {}
    for rule in ("vision", "object", "face", "action", "dinov2"):
        if rule not in rows:
            continue
        payload = rows[rule]["payload"]
        stored_labels = payload.get("labels", {})
        # 按该引擎的路由形态计算签名，与写入时的形态一致（路由会重写 prompts）。
        if rule == "dinov2":
            routed = [label for label in enabled_labels if label.get("rule") == "dinov2"]
        else:
            routed = smart_labels.engine_labels(enabled_labels, rule)
        expected = detectors.label_signatures(routed) if routed else {}
        valid = {key: value for key, value in payload.get("scores", {}).items()
                 if key in expected and expected[key] == stored_labels.get(key)}
        if not valid:
            continue
        scores[rule] = valid
        label_signatures[rule] = {key: stored_labels[key] for key in valid}
        for frame in payload.get("boxes", []):
            boxes.setdefault(frame["t"], []).extend(frame["objects"])
        for key, value in (payload.get("matches") or {}).items():
            if key in valid:
                matches[key] = value
    if scores:
        result["ai_scores"] = scores
        if "vision" in scores:
            result["vision_scores"] = scores["vision"]
        result["ai_boxes"] = [{"t": t, "objects": objects} for t, objects in sorted(boxes.items())]
        result["ai_score_signatures"] = label_signatures
    if matches:
        result["dinov2_matches"] = matches
    return result
