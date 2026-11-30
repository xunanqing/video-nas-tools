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

import os
import threading
from pathlib import Path

from .config import DATA_DIR

MODEL_DIR = Path(
    os.environ.get("VIDEO_NAS_DETECT_DIR")
    or str(DATA_DIR / ".workbuddy" / "models" / "detectors")
)
OBJECT_FILE = "object.onnx"     # YOLOv8n COCO，约 12MB
FACE_FILE = "face.onnx"         # YOLOv8n-face，约 12MB
MODEL_VERSION = "detector-yolov8-v2-nms"
INPUT_SIZE = 640
MAX_FRAMES = 5
MIN_CONFIDENCE = 0.25
ACTION_MIN_FRAMES = 2           # 动作至少连续 2 帧命中，降低单帧误报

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
_sessions: dict[str, object] = {}


# ---------- 状态 ----------

def _packages() -> list[str]:
    missing = []
    for name in ("onnxruntime", "numpy"):
        try:
            __import__(name)
        except ImportError:
            missing.append(name)
    return missing


def status() -> dict:
    """各引擎就绪状态，供任务 2 前端展示。"""
    from . import vision

    missing = _packages()
    clip = vision.status()
    object_ready = not missing and (MODEL_DIR / OBJECT_FILE).is_file()
    face_ready = not missing and (MODEL_DIR / FACE_FILE).is_file()
    engines = {
        "clip": {"ready": clip["ready"], "reason": clip["reason"],
                 "version": clip["version"]},
        "object": {"ready": object_ready,
                   "reason": "YOLO 物体检测就绪" if object_ready else
                   ("缺少可选依赖：" + "、".join(missing) if missing else
                    f"缺少模型文件：{OBJECT_FILE}"),
                   "model": OBJECT_FILE},
        "face": {"ready": face_ready,
                 "reason": "人脸检测就绪（默认关闭，隐私敏感）" if face_ready else
                 ("缺少可选依赖：" + "、".join(missing) if missing else
                  f"缺少模型文件：{FACE_FILE}"),
                 "model": FACE_FILE},
        "action": {"ready": clip["ready"],
                   "reason": "CLIP 多帧时序就绪" if clip["ready"] else clip["reason"],
                   "version": clip["version"]},
    }
    from . import dinov2
    engines["dinov2"] = dinov2.status()
    return {"engines": engines, "model_dir": str(MODEL_DIR),
            "any_ready": any(e["ready"] for e in engines.values()),
            "input_size": INPUT_SIZE, "max_frames": MAX_FRAMES}


# ---------- 引擎 ----------

def _session(name: str, filename: str):
    with _lock:
        if name not in _sessions:
            import onnxruntime as ort
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            providers = ["CPUExecutionProvider"]
            try:
                if "CUDAExecutionProvider" in ort.get_available_providers():
                    providers.insert(0, "CUDAExecutionProvider")
            except Exception:  # noqa: BLE001
                pass
            _sessions[name] = ort.InferenceSession(
                str(MODEL_DIR / filename), opts, providers=providers)
        return _sessions[name]


COCO_TO_ZH: dict[str, str] = {}
for _zh, _en in ZH_TO_COCO.items():
    COCO_TO_ZH.setdefault(_en, _zh)
COCO_TO_ZH["face"] = "人脸"


def suppress_duplicate_boxes(items, center=False, threshold=0.5):
    """Class-aware NMS: retain separate objects while removing overlapping anchors."""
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
            union = (x2-x1)*(y2-y1) + (c-a)*(d-b) - intersection
            if union > 0 and intersection / union > threshold:
                duplicate = True
                break
        if not duplicate:
            kept.append(item)
        if len(kept) >= 100:
            break
    return kept


def clean_preview_frames(result):
    """Clean cached boxes too; legacy face boxes used the wrong coordinate units."""
    current = (result.get("ai_box_versions") or {}).get("face") == MODEL_VERSION
    return [{"t": frame["t"], "objects": suppress_duplicate_boxes([
        obj for obj in frame.get("objects", []) if current or obj.get("name") != "face"])}
        for frame in result.get("ai_boxes", [])]


def _decode_detections(out, face_only: bool = False,
                       min_score: float = MIN_CONFIDENCE) -> list[dict]:
    """解码 YOLOv8 输出，返回检测框列表。

    每项 ``{name, score, box:[cx, cy, w, h]}``，box 为相对 letterbox 画布的
    归一化坐标；保留同类多框，供预览叠加显示。
    """
    import numpy as np

    arr = np.asarray(out)
    while arr.ndim > 1 and arr.shape[0] == 1:
        arr = arr[0]
    if arr.ndim != 2:
        return []
    # 统一成 [C, N]（YOLOv8 导出为 84×8400）
    if arr.shape[0] > arr.shape[1]:
        arr = arr.T
    channels, _anchors = arr.shape[0], arr.shape[1]
    if channels < 5:
        return []
    boxes = arr[:4]
    # The installed object model emits normalized coordinates; face emits pixels.
    if np.max(np.abs(boxes)) > 2:
        boxes = boxes / INPUT_SIZE
    scores = arr[4]
    classes = None
    if channels > 5:
        if face_only:
            # 人脸模型常见 [4 box, 1 obj, 1 cls]；取 obj*cls
            scores = arr[4] * arr[5]
        else:
            # COCO 模型 [4 box, 80 cls]，取每列类别概率与类别下标
            classes = np.argmax(arr[4:], axis=0)
            scores = np.max(arr[4:], axis=0)
    keep = scores >= min_score
    if not np.any(keep):
        return []
    result: list[dict] = []
    idxs = np.nonzero(keep)[0]
    for i in idxs[np.argsort(-scores[idxs])]:
        if face_only:
            name = "face"
        elif classes is not None:
            ci = int(classes[i])
            name = COCO_NAMES[ci] if ci < len(COCO_NAMES) else str(ci)
        else:
            continue
        cx, cy, bw, bh = (float(v) for v in boxes[:, i])
        if bw <= 0 or bh <= 0:
            continue
        result.append({"name": name, "score": float(scores[i]),
                       "box": [cx, cy, bw, bh]})
    return suppress_duplicate_boxes(result, center=True)


def _decode_yolo(out, face_only: bool = False) -> dict[str, float]:
    """兼容原调用：返回 {类别名: 最高置信度}。"""
    result: dict[str, float] = {}
    for item in _decode_detections(out, face_only):
        result.setdefault(item["name"], item["score"])
    return result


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


def _detect_frames(path: Path, engine_name: str, filename: str,
                   samples: int, face_only: bool = False,
                   collect_boxes: bool = False,
                   min_score: float = MIN_CONFIDENCE):
    """对视频抽帧跑检测，跨帧取每个类别的最高分。

    collect_boxes=True 时额外返回带时间戳的检测框，坐标已还原到原视频
    画面并归一化到 0~1，可直接按百分比叠加在播放器上。
    """
    import numpy as np
    from .dedup import media

    duration = media.probe_duration(path)
    raw = media.extract_rgb_frames_contain(
        path, duration, samples, size=INPUT_SIZE, decode_mode="auto")
    arr = np.frombuffer(raw, dtype=np.uint8).reshape(samples, INPUT_SIZE, INPUT_SIZE, 3)
    arr = np.ascontiguousarray(arr.transpose(0, 3, 1, 2).astype(np.float32) / 255.0)
    sess = _session(engine_name, filename)
    inputs = sess.get_inputs()
    outputs = sess.get_outputs()
    output_names = [o.name for o in outputs]
    times = media.sample_times(duration, samples)
    geom = None
    width = height = 0
    if collect_boxes:
        width, height = media.probe_video_size(path)
        geom = media.contain_geometry(width, height, INPUT_SIZE)
    result: dict[str, float] = {}
    frames: list[dict] = []
    # 逐帧推理：导出模型 batch 维动态，逐帧更稳妥且便于跨帧取最高分
    for index in range(samples):
        feed = {inputs[0].name: arr[index:index + 1]}
        for item in inputs[1:]:
            name = item.name.lower()
            if "imgsz" in name or "shape" in name:
                feed[item.name] = np.array([[INPUT_SIZE, INPUT_SIZE]], dtype=np.float32)
            elif "ratio" in name or "scale" in name:
                feed[item.name] = np.ones((1, 2), dtype=np.float32)
        objects: list[dict] = []
        for out in sess.run(output_names, feed):
            for item in _decode_detections(out, face_only, min_score):
                result[item["name"]] = max(result.get(item["name"], 0.0), item["score"])
                if not collect_boxes:
                    continue
                box = _letterbox_box_to_frame(item["box"], geom, width, height)
                objects.append({"name": item["name"],
                                "label": COCO_TO_ZH.get(item["name"], item["name"]),
                                "score": round(item["score"], 3), "box": box})
        if objects:
            frames.append({"t": round(times[index], 3), "objects": objects})
    if collect_boxes:
        return result, frames
    return result


def _label_keys(label: dict) -> set[str]:
    """把本体库标签的 prompts/name 映射为 COCO 类别名集合。"""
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


def _score_action(path: Path, labels: list[dict]) -> dict[str, float]:
    """动作识别：复用 CLIP 图像向量，要求至少 2 帧命中以降低误报。"""
    from . import vision

    if not vision.status()["ready"]:
        return {}
    try:
        import numpy as np
        engine = vision.get_engine()
        stat = path.stat()
        cached = vision._image_cache_get(path, stat)
        if cached is not None:
            embeddings = np.frombuffer(cached, dtype=np.float32).reshape(
                -1, vision.EMBED_DIM)
        else:
            from .dedup import media
            duration = media.probe_duration(path)
            samples = min(vision.MAX_FRAMES, max(1, int(duration)))
            raw = media.extract_rgb_frames(
                path, duration, samples, size=vision.VISION_SIZE, decode_mode="auto")
            embeddings = engine.image_embeddings(raw, samples)
            vision._image_cache_put(path, stat, embeddings.astype(np.float32).tobytes(),
                                    duration, samples)
        result: dict[str, float] = {}
        for label in labels:
            prompts = label.get("prompts") or [label.get("name", "")]
            blob = vision._text_cache_get(label["id"], prompts)
            if blob is not None:
                vec = np.frombuffer(blob, dtype=np.float32).reshape(1, -1)
            else:
                vec = engine.text_embeddings([str(p) for p in prompts] or ["action"])
                vec = np.mean(vec, axis=0, keepdims=True)
                vision._text_cache_put(label["id"], prompts,
                                       vec.astype(np.float32).tobytes())
            sims = vision._cosine(embeddings, vec).reshape(-1)
            threshold = float(label.get("threshold", 0.5))
            hits = int(np.sum(sims >= threshold))
            # 只有足够多的帧命中才认定为动作，分数取峰值便于规则复用
            result[label["id"]] = float(np.max(sims)) if hits >= ACTION_MIN_FRAMES else 0.0
        return result
    except Exception:  # noqa: BLE001 - 检测失败不应阻断其它任务
        return {}


def score_video(path: Path, labels: list[dict], collect_boxes: bool = False,
                min_score: float | None = None):
    """对单视频跑多引擎检测，返回 {rule: {label_id: score}}。

    collect_boxes=True 时返回 ``(scores, boxes)``，boxes 为按时间排序的
    ``[{"t": 秒, "objects": [{name, label, score, box:[x1,y1,x2,y2]}]}]``，
    坐标归一化到原视频画面，供预览叠加显示。各引擎独立容错，未就绪或
    检测失败的引擎返回空字典，不影响其它引擎。
    """
    grouped: dict[str, list[dict]] = {}
    for label in labels:
        rule = label.get("rule")
        if rule in ("object", "face", "action", "vision"):
            grouped.setdefault(rule, []).append(label)
    if not grouped:
        return ({}, []) if collect_boxes else {}
    if min_score is None:
        try:
            from .config import get_preferences
            min_score = float(get_preferences()["box_min_score"])
        except Exception:  # noqa: BLE001
            min_score = MIN_CONFIDENCE
    st = status()["engines"]
    result: dict[str, dict] = {}
    box_frames: list[dict] = []
    try:
        from .dedup import media
        duration = media.probe_duration(path)
        samples = max(2, min(MAX_FRAMES, int(duration)))
    except Exception:  # noqa: BLE001
        return ({}, []) if collect_boxes else {}
    if grouped.get("vision") and st["clip"]["ready"]:
        from . import vision
        result["vision"] = vision.score_video(path, grouped["vision"])
    if grouped.get("action") and st["action"]["ready"]:
        result["action"] = _score_action(path, grouped["action"])
    if grouped.get("object") and st["object"]["ready"]:
        try:
            found, frames = _detect_frames(
                path, "object", OBJECT_FILE, samples, collect_boxes=True,
                min_score=min_score)
            box_frames.extend(frames)
            result["object"] = {
                label["id"]: max([found.get(k, 0.0) for k in _label_keys(label)] or [0.0])
                for label in grouped["object"]
            }
        except Exception:  # noqa: BLE001
            result["object"] = {}
    if grouped.get("face") and st["face"]["ready"]:
        try:
            found, frames = _detect_frames(
                path, "face", FACE_FILE, samples, face_only=True,
                collect_boxes=True, min_score=min_score)
            box_frames.extend(frames)
            face_score = found.get("face", 0.0)
            result["face"] = {label["id"]: face_score for label in grouped["face"]}
        except Exception:  # noqa: BLE001
            result["face"] = {}
    merged: dict[float, list[dict]] = {}
    for frame in box_frames:
        merged.setdefault(frame["t"], []).extend(frame["objects"])
    boxes = [{"t": t, "objects": objs} for t, objs in sorted(merged.items())]
    if collect_boxes:
        return result, boxes
    return result


def invalidate() -> None:
    """释放 ONNX session（模型替换后调用）。"""
    with _lock:
        _sessions.clear()
