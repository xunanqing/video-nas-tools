"""标签本体库：定义「有哪些标签、怎么识别、阈值多少」，与文件标签实例解耦。

设计要点：
- 本体库存于 DATA_DIR/.workbuddy/vocabulary.json，按 label id 索引。
- 每条标签含 category（property/object/person/scene/action）、识别规则 rule、
  文本提示词 prompts、阈值 threshold、启停 enabled、正负样本与采纳/纠正计数。
- 阶段 1 用 rule 驱动规则引擎；阶段 2+ 接视觉模型时把 rule 设为 vision 即可，
  提示词与阈值直接复用，调用方无需改动。
- 反馈闭环：采纳/纠正写入 accepted/rejected 计数并微调阈值，供后续校准使用。
"""
import json
import time
from pathlib import Path
from threading import RLock

from .config import DATA_DIR, get_root, write_json_atomic

VOCAB_FILE = DATA_DIR / ".workbuddy" / "vocabulary.json"
_lock = RLock()

CATEGORIES = ("property", "object", "person", "scene", "action")
CATEGORY_TEXT = {
    "property": "属性", "object": "物体", "person": "人物",
    "scene": "场景", "action": "动作",
}
# rule 类型由 tag_rules 实现；vision 等为后续阶段预留
RULES = (
    "filename", "dirname", "resolution", "fps", "codec",
    "duration", "audio", "rotation", "container", "detection",
    "vision", "object", "face", "action", "dinov2", "semantic",
)


def _default_entry(label_id, name, category, rule, prompts=None,
                   threshold=0.5, enabled=True) -> dict:
    return {
        "id": label_id,
        "name": name,
        "category": category,
        "rule": rule,
        "prompts": prompts or [name],
        "threshold": threshold,
        "enabled": enabled,
        "positive_samples": [],
        "negative_samples": [],
        "accepted": 0,
        "rejected": 0,
        "created_at": time.time(),
        "updated_at": time.time(),
    }


def _seed() -> dict:
    """初始本体库：阶段 1 规则标签 + 阶段 2+ 视觉标签（默认关闭）。"""
    labels = [
        _default_entry("copy", "副本", "property", "filename",
                       ["副本", "copy", "备份"], 0.9, True),
        _default_entry("date", "日期命名", "property", "filename",
                       ["20\\d{6}", "20\\d{2}-\\d{2}-\\d{2}"], 0.8, True),
        _default_entry("uhd_4k", "4K", "property", "resolution",
                       ["4K", "3840"], 0.9, True),
        _default_entry("fhd_1080p", "1080p", "property", "resolution",
                       ["1080p", "1920"], 0.9, True),
        _default_entry("short", "短视频", "property", "duration",
                       ["short"], 0.9, True),
        _default_entry("long", "长视频", "property", "duration",
                       ["long"], 0.9, True),
        _default_entry("high_fps", "高帧率", "property", "fps",
                       ["高帧率"], 0.9, True),
        _default_entry("silent", "无声", "property", "audio",
                       ["无声"], 0.9, True),
        _default_entry("rotated", "带旋转", "property", "rotation",
                       ["带旋转"], 0.9, True),
        _default_entry("h264", "H.264", "property", "codec",
                       ["H.264"], 0.9, True),
        _default_entry("hevc", "HEVC", "property", "codec",
                       ["HEVC"], 0.9, True),
        _default_entry("has_black", "含黑帧", "property", "detection",
                       ["含黑帧"], 0.9, True),
        _default_entry("has_silence", "含静音", "property", "detection",
                       ["含静音"], 0.9, True),
        _default_entry("multi_scene", "多场景", "property", "detection",
                       ["多场景"], 0.9, True),
        # 阶段 2+ 视觉标签：默认关闭，提示词先备好，启用后由 vision 引擎打分
        _default_entry("person", "有人", "person", "vision",
                       ["a photo with people", "person", "有人"], 0.26, True),
        _default_entry("indoor", "室内", "scene", "vision",
                       ["an indoor scene", "室内"], 0.25, True),
        _default_entry("outdoor", "室外", "scene", "vision",
                       ["an outdoor scene", "室外"], 0.25, True),
        _default_entry("beach", "海边", "scene", "vision",
                       ["a photo of a beach", "海边"], 0.24, True),
        _default_entry("car", "汽车", "object", "vision",
                       ["a photo of a car", "汽车"], 0.24, True),
        _default_entry("running", "奔跑", "action", "vision",
                       ["a person running", "奔跑"], 0.25, True),
    ]
    labels.extend(_stage4_labels())
    labels.append(_person_detector_label())
    return {"version": 6, "updated_at": time.time(),
            "labels": {label["id"]: label for label in labels}}


_SEED_VISION_IDS = ("person", "indoor", "outdoor", "beach", "car", "running")


def _person_detector_label() -> dict:
    return _default_entry("obj_person", "有人（检测）", "person", "object", ["person"], 0.5, True)


def _stage4_labels() -> list[dict]:
    """阶段 4 预置标签：物体=YOLO、人脸=专用检测（默认关闭）、动作=CLIP 多帧。"""
    return [
        _default_entry("obj_cat", "猫（检测）", "object", "object",
                       ["cat", "猫"], 0.5, True),
        _default_entry("obj_dog", "狗（检测）", "object", "object",
                       ["dog", "狗"], 0.5, True),
        _default_entry("obj_car", "汽车（检测）", "object", "object",
                       ["car", "汽车"], 0.5, True),
        _default_entry("obj_chair", "椅子（检测）", "object", "object",
                       ["chair", "椅子"], 0.5, True),
        _default_entry("obj_bottle", "瓶子（检测）", "object", "object",
                       ["bottle", "瓶子"], 0.5, True),
        _default_entry("obj_laptop", "笔记本电脑（检测）", "object", "object",
                       ["laptop", "笔记本电脑"], 0.5, True),
        # 人脸隐私敏感，默认关闭；用户可在标签库手动启用
        _default_entry("face", "人脸", "person", "face",
                       ["face", "人脸"], 0.5, False),
        _default_entry("walk", "行走", "action", "action",
                       ["a person walking", "行走"], 0.25, True),
        _default_entry("cycling", "骑行", "action", "action",
                       ["a person riding a bicycle", "骑行"], 0.25, True),
    ]


def _migrate(data: dict) -> bool:
    """版本迁移：v1→v2 启用预置视觉标签；v2→v3 按 CLIP cosine 尺度校准阈值。

    仅迁移一次，之后尊重用户手动设置。CLIP 图像-文本 cosine 实际匹配约 0.25~0.30，
    原 0.35/0.32 阈值过高会导致永不命中。
    """
    version = int(data.get("version", 1))
    changed = False
    if version < 2:
        for label in data["labels"].values():
            if label.get("rule") == "vision" and label.get("id") in _SEED_VISION_IDS:
                label["enabled"] = True
        version = 2
        changed = True
    if version < 3:
        calibrated = {"person": 0.26, "indoor": 0.25, "outdoor": 0.25,
                      "beach": 0.24, "car": 0.24, "running": 0.25}
        for label in data["labels"].values():
            if label.get("rule") == "vision" and label.get("id") in calibrated:
                label["threshold"] = calibrated[label["id"]]
        version = 3
        changed = True
    if version < 4:
        # 阶段 4：补入物体/人脸/动作标签，已存在的（含用户自定义）保持原样
        for entry in _stage4_labels():
            data["labels"].setdefault(entry["id"], entry)
        version = 4
        changed = True
    if version < 5:
        root = get_root().resolve()
        for entry in data["labels"].values():
            votes = entry.setdefault("feedback_votes", {})
            for field, accepted in (("positive_samples", True), ("negative_samples", False)):
                for sample in entry.get(field, []):
                    if sample.get("path"):
                        media_id = str(root / sample["path"])
                        sample["media_id"] = media_id
                        votes[media_id] = accepted
        version = 5
        changed = True
    if version < 6:
        entry = _person_detector_label()
        data["labels"].setdefault(entry["id"], entry)
        version = 6
        changed = True
    if changed:
        data["version"] = version
    return changed


def _load() -> dict:
    with _lock:
        if not VOCAB_FILE.exists():
            return _seed()
        try:
            data = json.loads(VOCAB_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("labels"), dict):
                return _seed()
            if _migrate(data):
                _save(data)
            return data
        except (json.JSONDecodeError, OSError, ValueError):
            return _seed()


def _save(data: dict) -> None:
    with _lock:
        data["updated_at"] = time.time()
        write_json_atomic(VOCAB_FILE, data)


def migrate_legacy() -> None:
    _load()


def list_labels(category: str | None = None, enabled_only: bool = False) -> list:
    data = _load()
    labels = [{key: value for key, value in entry.items() if key != "feedback_votes"}
              for entry in data["labels"].values()]
    if category:
        labels = [l for l in labels if l.get("category") == category]
    if enabled_only:
        labels = [l for l in labels if l.get("enabled")]
    return sorted(labels, key=lambda l: (CATEGORIES.index(l.get("category", "property"))
                                         if l.get("category") in CATEGORIES else 99,
                                         l.get("name", "")))


def get(label_id: str) -> dict | None:
    return _load()["labels"].get(label_id)


def add(label_id: str, name: str, category: str, rule: str,
        prompts: list | None = None, threshold: float = 0.5,
        enabled: bool = True, references: list | None = None) -> dict:
    label_id = str(label_id).strip()
    name = str(name).strip()
    if not label_id or not name:
        raise ValueError("标签 id 和名称不能为空")
    if category not in CATEGORIES:
        raise ValueError(f"无效分类: {category}")
    if rule not in RULES:
        raise ValueError(f"无效规则: {rule}")
    if not 0 <= threshold <= 1:
        raise ValueError("threshold 必须在 0 到 1 之间")
    data = _load()
    if label_id in data["labels"]:
        raise ValueError(f"标签 id 已存在: {label_id}")
    entry = _default_entry(label_id, name, category, rule, prompts,
                           float(threshold), bool(enabled))
    if rule == "dinov2" and category not in ("scene", "object", "property"):
        raise ValueError("素材相似标签请选择场景、物体或属性分类")
    if not 0 <= float(threshold) <= 1:
        raise ValueError("threshold 必须在 0 到 1 之间")
    entry["references"] = references or []
    data["labels"][label_id] = entry
    _save(data)
    return entry


def update(label_id: str, changes: dict) -> dict:
    data = _load()
    entry = data["labels"].get(label_id)
    if entry is None:
        raise ValueError(f"标签不存在: {label_id}")
    previous = (entry.get("rule"), entry.get("prompts"))
    if "name" in changes:
        name = str(changes["name"]).strip()
        if not name:
            raise ValueError("标签名不能为空")
        entry["name"] = name
    if "category" in changes:
        if changes["category"] not in CATEGORIES:
            raise ValueError(f"无效分类: {changes['category']}")
        entry["category"] = changes["category"]
    if "rule" in changes:
        if changes["rule"] not in RULES:
            raise ValueError(f"无效规则: {changes['rule']}")
        entry["rule"] = changes["rule"]
    if "prompts" in changes:
        if not isinstance(changes["prompts"], list):
            raise ValueError("prompts 必须是数组")
        entry["prompts"] = [str(p).strip() for p in changes["prompts"] if str(p).strip()]
    if "threshold" in changes:
        try:
            value = float(changes["threshold"])
        except (TypeError, ValueError):
            raise ValueError("threshold 必须是数字")
        if not 0 <= value <= 1:
            raise ValueError("threshold 必须在 0 到 1 之间")
        entry["threshold"] = value
    if "enabled" in changes:
        entry["enabled"] = bool(changes["enabled"])
    if "references" in changes:
        entry["references"] = changes["references"]
    if entry["rule"] == "dinov2" and entry["category"] not in ("scene", "object", "property"):
        raise ValueError("素材相似标签请选择场景、物体或属性分类")
    if previous != (entry.get("rule"), entry.get("prompts")):
        entry["positive_samples"] = []
        entry["negative_samples"] = []
        entry.pop("feedback_votes", None)
    entry["updated_at"] = time.time()
    _save(data)
    return entry


def remove(label_id: str) -> bool:
    data = _load()
    if label_id not in data["labels"]:
        return False
    del data["labels"][label_id]
    _save(data)
    return True


# 阶段 3：反馈样本沉淀与自动阈值校准。
# 只有分数型规则（模型输出连续置信度）才做校准；规则型标签分数固定，校准无意义。
SCORE_RULES = ("vision", "object", "face", "action", "dinov2")
SAMPLE_LIMIT = 60          # 每类样本上限，FIFO 淘汰最旧的
MIN_SAMPLES = 3            # 正负各至少 3 条才触发自动校准
MAX_CALIBRATION_STEP = 0.05  # 单次自动校准最大调整幅度，避免阈值跳变


def _is_score_rule(entry: dict) -> bool:
    return entry.get("rule") in SCORE_RULES


def _add_sample(entry: dict, accepted: bool, score: float | None, path: str | None,
                media_id: str | None) -> None:
    """沉淀一条反馈样本；同一文件正负互斥，新反馈覆盖旧记录。"""
    if not media_id or not path:
        return
    positive = entry.setdefault("positive_samples", [])
    negative = entry.setdefault("negative_samples", [])
    # 先清掉同一文件在另一类里的旧样本
    other = negative if accepted else positive
    other[:] = [s for s in other if s.get("media_id") != media_id]
    if score is None:
        return
    target = positive if accepted else negative
    sample = {"path": path, "media_id": media_id, "score": round(float(score), 4), "ts": time.time()}
    existing = next((s for s in target if s.get("media_id") == media_id), None)
    if existing:
        existing.update(sample)
    else:
        target.append(sample)
    if len(target) > SAMPLE_LIMIT:
        del target[:len(target) - SAMPLE_LIMIT]


def _percentile(values: list[float], ratio: float) -> float:
    """线性插值分位数，values 必须已排序且非空。"""
    if len(values) == 1:
        return values[0]
    pos = (len(values) - 1) * ratio
    low = int(pos)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (pos - low)


def _calibrate_entry(entry: dict) -> dict:
    """纯计算：基于 entry 自身的样本给出校准建议，不读写文件。"""
    pos = [float(s.get("score", 0)) for s in entry.get("positive_samples", [])
           if isinstance(s.get("score"), (int, float))]
    neg = [float(s.get("score", 0)) for s in entry.get("negative_samples", [])
           if isinstance(s.get("score"), (int, float))]
    current = float(entry.get("threshold", 0.5))
    result = {"label_id": entry["id"], "current": current, "suggested": current,
              "applied": False, "positive_count": len(pos), "negative_count": len(neg),
              "reason": "样本不足（正负各至少 3 条）"}
    if not _is_score_rule(entry) or len(pos) < MIN_SAMPLES or len(neg) < MIN_SAMPLES:
        return result
    pos.sort()
    neg.sort()
    if neg[-1] < pos[0]:
        candidate = (neg[-1] + pos[0]) / 2
        reason = "正负样本完全分离，取中点"
    else:
        candidate = (_percentile(neg, 0.9) + _percentile(pos, 0.1)) / 2
        reason = "样本有重叠，取负样本90分位与正样本10分位中点"
    candidate = round(max(0.05, min(0.95, candidate)), 3)
    candidate = round(max(current - MAX_CALIBRATION_STEP,
                          min(current + MAX_CALIBRATION_STEP, candidate)), 3)
    result.update({"suggested": candidate, "reason": reason,
                   "positive_min": round(pos[0], 4),
                   "negative_max": round(neg[-1], 4)})
    return result


def calibrate(label_id: str, apply: bool = True) -> dict | None:
    """基于正负样本分数分布给出建议阈值；样本不足时不改动。

    完全分离时取正样本最低分与负样本最高分的中点；有重叠时取负样本
    90 分位与正样本 10 分位的中点。单次调整限制在 ±0.05，避免跳变。
    """
    data = _load()
    entry = data["labels"].get(label_id)
    if entry is None:
        return None
    result = _calibrate_entry(entry)
    if apply and result["suggested"] != result["current"] and \
            result["positive_count"] >= MIN_SAMPLES and \
            result["negative_count"] >= MIN_SAMPLES:
        entry["threshold"] = result["suggested"]
        entry["updated_at"] = time.time()
        _save(data)
        result["applied"] = True
    return result


def feedback(label_id: str, accepted: bool, score: float | None = None,
             path: str | None = None, media_id: str | None = None) -> dict | None:
    """采纳/纠正反馈：记数、沉淀样本，并在样本足够时自动校准阈值。"""
    data = _load()
    entry = data["labels"].get(label_id)
    if entry is None:
        return None
    if media_id:
        votes = entry.setdefault("feedback_votes", {})
        if votes.get(media_id) is accepted:
            return entry
        votes[media_id] = accepted
    if accepted:
        entry["accepted"] = int(entry.get("accepted", 0)) + 1
    else:
        entry["rejected"] = int(entry.get("rejected", 0)) + 1
    _add_sample(entry, accepted, score, path, media_id)
    calibration = _calibrate_entry(entry)
    ready = calibration["positive_count"] >= MIN_SAMPLES and \
        calibration["negative_count"] >= MIN_SAMPLES
    if ready and calibration["suggested"] != calibration["current"]:
        # 样本足够：按分布自动校准
        entry["threshold"] = calibration["suggested"]
    entry["updated_at"] = time.time()
    _save(data)
    return entry


def rename_media(old: Path, new: Path, relative: str) -> None:
    data = _load()
    unchanged = True
    for entry in data["labels"].values():
        votes = entry.get("feedback_votes", {})
        if str(old) in votes:
            votes[str(new)] = votes.pop(str(old))
            unchanged = False
        for field in ("positive_samples", "negative_samples"):
            samples = entry.get(field, [])
            if any(sample.get("media_id") == str(old) for sample in samples):
                samples[:] = [sample for sample in samples if sample.get("media_id") != str(new)]
                for sample in samples:
                    if sample.get("media_id") == str(old):
                        sample.update(media_id=str(new), path=relative)
                unchanged = False
    if not unchanged:
        _save(data)


def samples(label_id: str) -> dict | None:
    """返回某标签的反馈样本（正相关 / 负相关）。"""
    entry = get(label_id)
    if entry is None:
        return None
    return {"label_id": label_id,
            "positive": entry.get("positive_samples", []),
            "negative": entry.get("negative_samples", [])}


def reset_feedback(label_id: str, clear_samples: bool = True) -> dict | None:
    """重置反馈计数；默认同时清空沉淀样本。"""
    data = _load()
    entry = data["labels"].get(label_id)
    if entry is None:
        return None
    entry["accepted"] = 0
    entry["rejected"] = 0
    if clear_samples:
        entry["positive_samples"] = []
        entry["negative_samples"] = []
        entry.pop("feedback_votes", None)
    entry["updated_at"] = time.time()
    _save(data)
    return entry
