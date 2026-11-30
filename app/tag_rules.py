"""智能标签规则引擎（阶段 1）。

只读输入（相对路径 / probe 元数据 / 检测结果），按本体库定义生成建议，
不写任何标签库。每条规则是纯函数，返回 0..1 的置信度或 None。

阶段 2+ 接入视觉模型时，只需给 vision 规则补实现；本体库、API 与前端无需改动。
"""
import re
from pathlib import Path

from . import vocabulary


def _extract_number(prompts: list, minimum: int = 0, maximum: int = 1000000) -> float | None:
    """从提示词里提取第一个数字，作为参数阈值（如 3840、1920、60）。"""
    for prompt in prompts or []:
        match = re.search(r"(\d+(?:\.\d+)?)", str(prompt))
        if match:
            value = float(match.group(1))
            if minimum <= value <= maximum:
                return value
    return None


def _text_of(label: dict) -> str:
    return " ".join(str(p) for p in label.get("prompts", [])) + " " + label.get("name", "")


def r_filename(label: dict, rel: str, info: dict | None, detection: dict | None) -> float | None:
    name = Path(rel).name
    for prompt in label.get("prompts", []):
        pattern = str(prompt)
        try:
            if re.search(pattern, name, re.IGNORECASE):
                return 0.95
        except re.error:
            if pattern.lower() in name.lower():
                return 0.95
    return None


def r_dirname(label: dict, rel: str, info: dict | None, detection: dict | None) -> float | None:
    parent = Path(rel).parent.name
    if not parent or parent == ".":
        return None
    for prompt in label.get("prompts", []):
        pattern = str(prompt)
        try:
            if re.search(pattern, parent, re.IGNORECASE):
                return 0.85
        except re.error:
            if pattern.lower() in parent.lower():
                return 0.85
    return None


def r_resolution(label: dict, rel: str, info: dict | None, detection: dict | None) -> float | None:
    if not info or not info.get("width"):
        return None
    width = int(info["width"])
    text = _text_of(label).lower()
    # 4K / 1080p 常见叫法
    is_4k = "4k" in text or "uhd" in text
    is_1080 = "1080" in text or "fhd" in text
    # 档位互斥：4K 视频不再打 1080p，1080p 档位上限 3840
    if is_4k and width >= 3840:
        return 0.98
    if is_4k:
        return None
    if is_1080 and (width < 1920 or width >= 3840):
        return None
    # 从提示词取数字作为宽度下限，例如 3840、1920
    threshold = _extract_number(label.get("prompts", []), 320, 10000)
    if threshold and width >= threshold and not (is_1080 and width >= 3840):
        return 0.95
    return None


def r_fps(label: dict, rel: str, info: dict | None, detection: dict | None) -> float | None:
    if not info or not info.get("fps"):
        return None
    threshold = _extract_number(label.get("prompts", []), 1, 500)
    if threshold is None:
        threshold = 50.0
    return 0.95 if float(info["fps"]) >= threshold else None


def r_codec(label: dict, rel: str, info: dict | None, detection: dict | None) -> float | None:
    if not info or not info.get("codec"):
        return None
    codec = str(info["codec"]).lower()
    text = _text_of(label).lower().replace(".", "")
    # h264/H.264/avc、hevc/h265/H.265 互认
    if ("h264" in text or "avc" in text) and codec in ("h264", "avc"):
        return 0.98
    if ("hevc" in text or "h265" in text) and codec in ("hevc", "h265"):
        return 0.98
    if codec in text:
        return 0.95
    return None


def r_duration(label: dict, rel: str, info: dict | None, detection: dict | None) -> float | None:
    if not info or not info.get("duration"):
        return None
    duration = float(info["duration"])
    text = _text_of(label).lower()
    if "short" in text or "短视频" in text:
        return 0.95 if duration < 60 else None
    if "long" in text or "长视频" in text:
        return 0.95 if duration > 1800 else None
    threshold = _extract_number(label.get("prompts", []), 1, 1000000)
    if threshold is not None:
        return 0.9 if duration >= threshold else None
    return None


def r_audio(label: dict, rel: str, info: dict | None, detection: dict | None) -> float | None:
    if not info:
        return None
    text = _text_of(label)
    has_audio = info.get("has_audio")
    if "无声" in text and has_audio is False:
        return 0.98
    if "有声" in text and has_audio is True:
        return 0.98
    return None


def r_rotation(label: dict, rel: str, info: dict | None, detection: dict | None) -> float | None:
    if not info:
        return None
    rotation = int(info.get("rotation") or 0)
    if "旋转" in _text_of(label) and rotation != 0:
        return 0.95
    return None


def r_detection(label: dict, rel: str, info: dict | None, detection: dict | None) -> float | None:
    if not detection:
        return None
    text = _text_of(label)
    if ("黑帧" in text or "black" in text.lower()) and detection.get("black"):
        return 0.95
    if ("静音" in text or "silence" in text.lower()) and detection.get("silence"):
        return 0.95
    if ("场景" in text or "scene" in text.lower()) and len(detection.get("scene", [])) >= 20:
        return 0.9
    return None


def r_vision(label: dict, rel: str, info: dict | None, detection: dict | None) -> float | None:
    """阶段 2：CLIP 零样本分数，读 vision_scores（兼容 ai_scores.vision）。"""
    if not detection:
        return None
    scores = detection.get("vision_scores") or {}
    ai = (detection.get("ai_scores") or {}).get("vision") or {}
    value = scores.get(label["id"])
    if value is None:
        value = ai.get(label["id"])
    if value is None:
        return None
    return float(value) if float(value) >= float(label.get("threshold", 0.5)) else None


def _ai_score(detection: dict | None, rule: str, label_id: str) -> float | None:
    """阶段 4：从 detection['ai_scores'] 读取对应引擎的分数。"""
    if not detection:
        return None
    group = (detection.get("ai_scores") or {}).get(rule) or {}
    value = group.get(label_id)
    return float(value) if value is not None else None


def r_object(label: dict, rel: str, info: dict | None, detection: dict | None) -> float | None:
    value = _ai_score(detection, "object", label["id"])
    if value is None or value < float(label.get("threshold", 0.5)):
        return None
    return value


def r_face(label: dict, rel: str, info: dict | None, detection: dict | None) -> float | None:
    value = _ai_score(detection, "face", label["id"])
    if value is None or value < float(label.get("threshold", 0.5)):
        return None
    return value


def r_action(label: dict, rel: str, info: dict | None, detection: dict | None) -> float | None:
    value = _ai_score(detection, "action", label["id"])
    if value is None or value < float(label.get("threshold", 0.5)):
        return None
    return value


def r_dinov2(label, rel, info, detection):
    from . import dinov2
    match = (detection or {}).get("dinov2_matches", {}).get(label["id"], {})
    try:
        if match.get("signature") != dinov2.label_signature(label):
            return None
    except (ValueError, OSError, KeyError):
        return None
    value = _ai_score(detection, "dinov2", label["id"])
    return value if value is not None and value >= label.get("threshold", 0.8) else None


RULES = {
    "filename": r_filename,
    "dirname": r_dirname,
    "resolution": r_resolution,
    "fps": r_fps,
    "codec": r_codec,
    "duration": r_duration,
    "audio": r_audio,
    "rotation": r_rotation,
    "detection": r_detection,
    "vision": r_vision,
    "object": r_object,
    "face": r_face,
    "action": r_action,
    "dinov2": r_dinov2,
}


def suggest(rel: str, info: dict | None = None, detection: dict | None = None,
            labels: list[dict] | None = None) -> list:
    """按本体库生成建议；info/detection 为空时只跑轻量规则。"""
    result = []
    all_labels = vocabulary.list_labels()
    if labels is None:
        labels = vocabulary.list_labels(enabled_only=True)
    for label in labels:
        # 停用标签不产生任何建议（labels 传入时也需显式过滤）。
        if not label.get("enabled", True):
            continue
        if label.get("category") in ("object", "person", "scene", "action"):
            from . import smart_labels
            match = smart_labels.unified_match(label, rel, detection)
            if match:
                confidence, rule_name = match
                result.append({"name": label["name"], "label_id": label["id"],
                    "source": "auto", "confidence": round(confidence, 3),
                    "meta": {"rule": rule_name, "category": label["category"],
                             "reason": _reason({"rule": rule_name}, confidence)}})
                continue
            # Compatibility for explicitly requested legacy reference scans only.
            if label.get("rule") != "dinov2":
                continue
        rule = RULES.get(label.get("rule"))
        if rule is None:
            continue
        # 轻量模式：无元数据时跳过依赖 info 的规则
        if info is None and label.get("rule") in (
            "resolution", "fps", "codec", "duration", "audio", "rotation",
        ):
            continue
        # 无检测结果时跳过检测/模型规则
        if detection is None and label.get("rule") in (
            "detection", "vision", "object", "face", "action", "dinov2",
        ):
            continue
        try:
            confidence = rule(label, rel, info, detection)
        except (TypeError, ValueError, KeyError):
            continue
        if confidence is None:
            continue
        result.append({
            "name": label["name"],
            "label_id": label["id"],
            "source": "auto",
            "confidence": round(float(confidence), 3),
            "meta": {
                "rule": label["rule"],
                "category": label.get("category", "property"),
                "reason": _reason(label, confidence),
            },
        })
        if label["rule"] == "dinov2":
            match = detection["dinov2_matches"][label["id"]]
            result[-1]["meta"].update(match)
            result[-1]["meta"]["reason"] = (
                f"素材相似度 {confidence:.3f} · 命中 {match['time']:.1f} 秒 · "
                f"参考 {match['reference_path']} @ {match['reference_time']:.1f} 秒")
    # 文件名中的显式话题是候选标签，用户采纳前不写入标签库。
    for name in dict.fromkeys(re.findall(r"#([^\s#@()（）]+)", Path(rel).stem)):
        if len(name) > 80:
            continue
        registered = [label for label in all_labels if label.get("name", "").casefold() == name.casefold()]
        if registered and not any(label.get("enabled", True) for label in registered):
            continue
        result.append({"name": name, "label_id": None, "source": "auto",
                       "confidence": 0.95,
                       "meta": {"rule": "filename", "category": "person",
                                "reason": "文件名话题标签（不代表画面身份识别）"}})
    # 同名保留置信度最高的
    merged: dict[str, dict] = {}
    for item in result:
        current = merged.get(item["name"])
        if current is None or item["confidence"] > current["confidence"]:
            merged[item["name"]] = item
    return sorted(merged.values(), key=lambda x: -x["confidence"])


def _reason(label: dict, confidence: float) -> str:
    rule = label.get("rule")
    mapping = {
        "filename": "文件名匹配",
        "dirname": "所在目录匹配",
        "resolution": "分辨率达标",
        "fps": "帧率达标",
        "codec": "编码格式匹配",
        "duration": "时长达标",
        "audio": "音轨状态匹配",
        "rotation": "旋转元数据匹配",
        "detection": "检测结果命中",
        "vision": "CLIP 视觉识别",
        "object": "物体检测命中",
        "face": "人脸检测命中",
        "action": "动作时序识别",
        "dinov2": "DINOv2 素材相似度",
    }
    return f"{mapping.get(rule, rule)} · 置信度 {confidence:.2f}"
