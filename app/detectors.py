"""多引擎智能检测框架（阶段 4）。

设计（沿用现有智能任务逻辑）：
- 本体库每条标签的 rule 决定走哪个引擎：vision=CLIP 零样本、object=YOLO
  物体检测、face=人脸检测、action=CLIP 多帧时序。
- 所有引擎的可选依赖 / 模型缺失时 status() 标记未就绪，score_video() 安全
  降级为 {}，不影响规则标签与其它引擎。
- 分数统一写入 detection['ai_scores']（vision 同时兼容旧的 vision_scores），
  tag_rules 按 label_id 读取，结果照常回填到同一个扫描列表。
- 复用 dedup.media 的均匀采样与硬解/CPU 回退；检测用 letterbox 抽帧保留
  完整画面，CLIP/动作用中心裁剪抽帧。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
from pathlib import Path

from .config import DATA_DIR
from . import vision

MODEL_DIR = Path(
    os.environ.get("VIDEO_NAS_DETECT_DIR")
    or str(DATA_DIR / ".workbuddy" / "models" / "detectors")
)
OBJECT_FILE = "object.onnx"     # YOLOv8n COCO，约 12MB
FACE_FILE = "face.onnx"         # YOLOv8n-face，约 12MB
MODEL_VERSION = "detector-yolov8-v2"
INPUT_SIZE = 640
MAX_FRAMES = 5
MIN_CONFIDENCE = 0.25
ACTION_MIN_FRAMES = 2
LOGGER = logging.getLogger(__name__)

# COCO 80 类，顺序与 Ultralytics 导出一致
COCO_NAMES = [
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck",
    "boat", "traffic light", "fire hydrant", "stop sign", "parking meter", "bench",
    "bird", "cat", "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra",
    "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove",
    "skateboard", "surfboard", "tennis racket", "bottle", "wine glass", "cup",
    "fork", "knife", "spoon", "bowl", "banana", "apple", "sandwich", "orange",
    "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse",
    "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink",
    "refrigerator", "book", "clock", "vase", "scissors", "teddy bear", "hair drier",
    "toothbrush",
]

# 中文标签名 → COCO 类；用于把本体库 prompts 映射到检测输出
ZH_TO_COCO = {
    "人": "person", "人物": "person", "行人": "person",
    "自行车": "bicycle", "汽车": "car", "小汽车": "car", "轿车": "car",
    "摩托车": "motorcycle", "飞机": "airplane", "公交车": "bus", "巴士": "bus",
    "火车": "train", "卡车": "truck", "船": "boat",
    "鸟": "bird", "猫": "cat", "狗": "dog", "马": "horse", "羊": "sheep",
    "牛": "cow", "大象": "elephant", "熊": "bear", "斑马": "zebra", "长颈鹿": "giraffe",
    "背包": "backpack", "雨伞": "umbrella", "手提包": "handbag", "行李箱": "suitcase",
    "球": "sports ball", "篮球": "sports ball", "风筝": "kite",
    "瓶子": "bottle", "杯子": "cup", "碗": "bowl", "香蕉": "banana", "苹果": "apple",
    "三明治": "sandwich", "橙子": "orange", "披萨": "pizza", "蛋糕": "cake",
    "椅子": "chair", "沙发": "couch", "床": "bed", "桌子": "dining table",
    "电视": "tv", "笔记本电脑": "laptop", "电脑": "laptop", "手机": "cell phone",
    "键盘": "keyboard", "鼠标": "mouse", "冰箱": "refrigerator", "微波炉": "microwave",
    "书": "book", "时钟": "clock", "花瓶": "vase", "剪刀": "scissors",
    "泰迪熊": "teddy bear", "玩偶": "teddy bear",
}

_lock = threading.Lock()
_sessions: dict[str, tuple] = {}


# ---------- 状态 ----------

ENGINE_RULE = {"clip": "vision", "object": "object", "face": "face", "action": "action",
               "dinov2": "dinov2"}


def status() -> dict:
    """加载模型并用测试张量验证输出；只有验证通过的引擎标记就绪。"""
    clip = vision.status()
    engines = {
        "clip": {key: clip[key] for key in ("ready", "reason", "version", "signature", "providers")},
        "action": {key: clip[key] for key in ("ready", "reason", "version", "signature", "providers")},
    }
    for name, filename in (("object", OBJECT_FILE), ("face", FACE_FILE)):
        try:
            if not (MODEL_DIR / filename).is_file():
                raise FileNotFoundError(f"缺少模型文件：{filename}")
            signature, session = _session(name, filename)
            engines[name] = {"ready": True, "reason": "模型已通过推理检查", "model": filename,
                             "signature": signature, "providers": session.get_providers()}
        except Exception as exc:
            engines[name] = {"ready": False, "reason": f"模型不可用：{exc}"[:260],
                             "model": filename, "signature": None, "providers": []}
    from . import dinov2
    dino = dinov2.status()
    engines["dinov2"] = {"ready": bool(dino.get("ready")),
                         "reason": dino.get("reason", ""),
                         "version": dino.get("version"),
                         "signature": dino.get("signature"),
                         "providers": []}
    return {"engines": engines, "model_dir": str(MODEL_DIR),
            "any_ready": any(e["ready"] for e in engines.values()),
            "input_size": INPUT_SIZE, "max_frames": MAX_FRAMES}


def _session(name: str, filename: str):
    import numpy as np
    import onnxruntime as ort

    path = MODEL_DIR / filename
    signature = vision.model_signature(MODEL_VERSION, [path])
    with _lock:
        cached = _sessions.get(name)
        if cached and cached[0] == signature:
            if cached[2]:
                raise RuntimeError(cached[2])
            return signature, cached[1]
        try:
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            providers = ["CPUExecutionProvider"]
            if "CUDAExecutionProvider" in ort.get_available_providers():
                providers.insert(0, "CUDAExecutionProvider")
            session = ort.InferenceSession(str(path), opts, providers=providers)
            inputs = session.get_inputs()
            if len(inputs) != 1 or inputs[0].type != "tensor(float)":
                raise ValueError("需要单个 float32 NCHW 图片输入")
            outputs = session.run(None, {inputs[0].name: np.zeros(
                (1, 3, INPUT_SIZE, INPUT_SIZE), dtype=np.float32)})
            if len(outputs) != 1:
                raise ValueError("需要单个 YOLO 原始输出张量（关闭导出 NMS）")
            _raw_predictions(outputs[0], name == "face")
        except Exception as exc:
            _sessions[name] = (signature, None, str(exc))
            raise
        _sessions[name] = (signature, session, None)
        return signature, session


COCO_TO_ZH: dict[str, str] = {}
for _zh, _en in ZH_TO_COCO.items():
    COCO_TO_ZH.setdefault(_en, _zh)
COCO_TO_ZH["face"] = "人脸"


def _raw_predictions(out, face_only: bool):
    import numpy as np

    arr = np.asarray(out)
    if arr.ndim == 3 and arr.shape[0] == 1:
        arr = arr[0]
    channels = (5, 6) if face_only else (4 + len(COCO_NAMES),)
    if arr.ndim != 2:
        raise ValueError(f"不支持的 YOLO 输出形状：{arr.shape}")
    if arr.shape[0] not in channels and arr.shape[1] in channels:
        arr = arr.T
    if arr.shape[0] not in channels or not arr.shape[1] or not np.isfinite(arr).all():
        raise ValueError(f"不支持的 YOLO 输出形状或数值：{arr.shape}")
    boxes, scores = arr[:4], arr[4:]
    if face_only and len(scores) == 2:
        scores = scores[:1] * scores[1:2]
    if np.max(np.abs(boxes)) > 2:
        boxes = boxes / INPUT_SIZE
    return boxes, scores


def _overlaps(a, b, limit: float = 0.5) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    width = max(0, min(ax + aw / 2, bx + bw / 2) - max(ax - aw / 2, bx - bw / 2))
    height = max(0, min(ay + ah / 2, by + bh / 2) - max(ay - ah / 2, by - bh / 2))
    intersection = width * height
    return intersection > limit * (aw * ah + bw * bh - intersection)


def suppress_duplicate_boxes(items, center=False, threshold=0.5):
    """同类 NMS：保留不同物体与不同类别，剔除重叠的重复锚点。

    ``center=True`` 时 box 视为 [cx, cy, w, h]，否则视为 [x1, y1, x2, y2]。
    """
    def corners(item):
        a, b, c, d = item["box"]
        return (a - c / 2, b - d / 2, a + c / 2, b + d / 2) if center else (a, b, c, d)

    kept = []
    for item in sorted(items, key=lambda item: -item.get("score", 0)):
        if len(item.get("box", [])) != 4:
            continue
        x1, y1, x2, y2 = corners(item)
        if x2 <= x1 or y2 <= y1:
            continue
        duplicate = False
        for old in kept:
            if item.get("name") != old.get("name"):
                continue
            a, b, c, d = corners(old)
            intersection = max(0, min(x2, c) - max(x1, a)) * max(0, min(y2, d) - max(y1, b))
            union = (x2 - x1) * (y2 - y1) + (c - a) * (d - b) - intersection
            if union > 0 and intersection / union > threshold:
                duplicate = True
                break
        if not duplicate:
            kept.append(item)
        if len(kept) >= 100:
            break
    return kept


def clean_preview_frames(result):
    """清洗历史缓存的预览框：旧版人脸框坐标单位错误，需丢弃并做同类去重。"""
    current = (result.get("ai_box_versions") or {}).get("face") == MODEL_VERSION
    return [{"t": frame["t"], "objects": suppress_duplicate_boxes([
        obj for obj in frame.get("objects", []) if current or obj.get("name") != "face"])}
        for frame in result.get("ai_boxes", [])]


def _decode_detections(out, face_only: bool = False, min_score: float = MIN_CONFIDENCE):
    """每个类别保留最高分；同类预览框按 IoU 去重，限制单帧框数。"""
    import numpy as np

    boxes, scores = _raw_predictions(out, face_only)
    valid = (boxes[2] > 0) & (boxes[3] > 0)
    classes = np.argmax(scores, axis=0)
    confidence = np.max(scores, axis=0)
    names = ("face",) if face_only else COCO_NAMES
    maxima = np.zeros(len(names), dtype=np.float32)
    np.maximum.at(maxima, classes[valid], confidence[valid])
    peak = {name: float(score) for name, score in zip(names, maxima) if score > 0}
    candidates = np.flatnonzero(valid & (confidence >= min_score))
    selected: dict[str, list] = {}
    result = []
    for index in candidates[np.argsort(-confidence[candidates])[:300]]:
        name = names[classes[index]]
        box = tuple(float(value) for value in boxes[:, index])
        siblings = selected.setdefault(name, [])
        if any(_overlaps(box, previous) for previous in siblings):
            continue
        siblings.append(box)
        result.append({"name": name, "score": float(confidence[index]), "box": box})
        if len(result) >= 100:
            break
    return peak, result


def _letterbox_box_to_frame(box: list[float], geom: dict,
                            width: int, height: int) -> list[float]:
    """把 YOLO 在 letterbox 画布上的归一化 [cx,cy,w,h] 还原为原画面 [x1,y1,x2,y2]。"""
    cx, cy, bw, bh = box
    x = (cx - bw / 2) * INPUT_SIZE
    y = (cy - bh / 2) * INPUT_SIZE
    x2 = (cx + bw / 2) * INPUT_SIZE
    y2 = (cy + bh / 2) * INPUT_SIZE
    return [
        round(max(0.0, min(1.0, (x - geom["pad_x"]) / geom["scale"] / width)), 4),
        round(max(0.0, min(1.0, (y - geom["pad_y"]) / geom["scale"] / height)), 4),
        round(max(0.0, min(1.0, (x2 - geom["pad_x"]) / geom["scale"] / width)), 4),
        round(max(0.0, min(1.0, (y2 - geom["pad_y"]) / geom["scale"] / height)), 4),
    ]


def _detect_frames(engine_name: str, duration: float, samples: int,
                   frames_rgb: bytes, geometry: tuple):
    import numpy as np
    from .dedup import media

    face = engine_name == "face"
    filename = FACE_FILE if face else OBJECT_FILE
    _, session = _session(engine_name, filename)
    input_name = session.get_inputs()[0].name
    arr = np.frombuffer(frames_rgb, dtype=np.uint8).reshape(samples, INPUT_SIZE, INPUT_SIZE, 3)
    arr = np.ascontiguousarray(arr.transpose(0, 3, 1, 2).astype(np.float32) / 255.0)
    width, height, geom = geometry
    result: dict[str, float] = {}
    frames: list[dict] = []
    for index, timestamp in enumerate(media.sample_times(duration, samples)):
        out = session.run(None, {input_name: arr[index:index + 1]})[0]
        scores, boxes = _decode_detections(out, face, min_score=0.01)
        for name, score in scores.items():
            result[name] = max(result.get(name, 0.0), score)
        objects = []
        for item in boxes:
            name = item["name"]
            box = _letterbox_box_to_frame(item["box"], geom, width, height)
            if box[0] < box[2] and box[1] < box[3]:
                objects.append({"name": name, "label": COCO_TO_ZH.get(name, name),
                                "score": round(item["score"], 3), "box": box})
        frames.append({"t": round(timestamp, 3), "objects": objects})
    return result, frames


def _label_keys(label: dict) -> set[str]:
    """把本体库标签的 prompts/name 映射为 COCO 类别名集合。"""
    if label["rule"] == "face":
        return {"face"}
    keys: set[str] = set()
    for text in [label.get("name", ""), *(label.get("prompts") or [])]:
        text = str(text).strip().lower()
        if not text:
            continue
        if text in COCO_NAMES:
            keys.add(text)
        for zh, en in ZH_TO_COCO.items():
            if zh in text:
                keys.add(en)
    return keys


def label_signatures(labels: list[dict]) -> dict[str, str]:
    """标签签名：与规则引擎校验保持一致。

    统一扫描的标签会被路由到不同引擎并重写 prompts，因此签名按
    ``smart_labels.routed_signature`` 计算——存储与校验都用同一形态，
    否则缓存永不命中。
    """
    from . import smart_labels

    result = {}
    for label in labels:
        if label.get("rule") == "dinov2":
            from . import dinov2
            try:
                result[label["id"]] = dinov2.label_signature(label)
            except (ValueError, OSError, KeyError):
                result[label["id"]] = "dinov2-invalid"
            continue
        if label.get("_original_rule"):
            # 已是路由后的标签：直接按当前形态计算。
            result[label["id"]] = smart_labels.score_signature(label)
            continue
        # 原始标签：按其归属引擎的路由形态计算，与存储时一致。
        result[label["id"]] = smart_labels.routed_signature(label, label.get("rule", "vision"))
    return result


def scan_signature(model_signature: str, labels: list[dict]) -> str:
    return hashlib.sha256(json.dumps(["scoring-v2", model_signature, label_signatures(labels)],
                                     sort_keys=True).encode()).hexdigest()


def _action_score(scores) -> float:
    # 次高分超过阈值才代表至少两帧支持；调整阈值时无需重新跑模型。
    return float(sorted(scores, reverse=True)[ACTION_MIN_FRAMES - 1]) if len(scores) >= ACTION_MIN_FRAMES else 0.0


def score_video(path: Path, grouped: dict[str, list[dict]]) -> tuple[dict, dict]:
    """返回按引擎分开的结果和错误；共享同尺寸的抽帧数据。"""
    from .dedup import media

    try:
        duration = media.probe_duration(path)
    except Exception as exc:
        LOGGER.warning("无法分析 %s：%s", path, exc)
        return {}, {rule: str(exc)[:240] for rule in grouped}
    results, errors = {}, {}

    frames_rgb = None
    geometry = None
    for rule, labels in grouped.items():
        try:
            if rule == "dinov2":
                from . import dinov2
                values, matches = dinov2.score_video(path, labels)
                results[rule] = {"scores": values, "boxes": [], "matches": matches}
            elif rule in ("vision", "action"):
                scores = vision.score_frames(path, labels, duration)
                reduce_score = _action_score if rule == "action" else max
                values = {key: float(reduce_score(samples)) for key, samples in scores.items()}
                results[rule] = {"scores": values, "boxes": []}
            else:
                count = max(2, min(MAX_FRAMES, int(duration)))
                if frames_rgb is None:
                    width, height = media.probe_video_size(path)
                    geometry = (width, height, media.contain_geometry(width, height, INPUT_SIZE))
                    frames_rgb = media.extract_rgb_frames_contain(path, duration, count, size=INPUT_SIZE)
                found, frames = _detect_frames(rule, duration, count, frames_rgb, geometry)
                values = {label["id"]: max((found.get(key, 0.0) for key in _label_keys(label)), default=0.0)
                          for label in labels}
                results[rule] = {"scores": values, "boxes": frames}
            results[rule]["labels"] = label_signatures(labels)
        except Exception as exc:
            LOGGER.warning("%s 在 %s 分析失败：%s", rule, path, exc)
            errors[rule] = str(exc)[:240]
    return results, errors


def invalidate() -> None:
    """释放 ONNX session（模型替换后调用）。"""
    with _lock:
        _sessions.clear()
