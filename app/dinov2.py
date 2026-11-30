"""Whole-frame DINOv2 similarity for reference footage, scenes and objects.

No face crops or identity templates. Scores are cosine similarities, not probabilities.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from .config import DATA_DIR, VIDEO_EXTS, get_root

MODEL_DIR = Path(os.environ.get("VIDEO_NAS_DINOV2_DIR") or
                 DATA_DIR / ".workbuddy/models/dinov2")
CACHE_FILE = DATA_DIR / ".workbuddy/dinov2.sqlite3"
MAX_FRAMES = 12
_session = None
_lock = threading.Lock()


def version():
    path = MODEL_DIR / "model.onnx"
    if not path.is_file():
        return "dinov2-small-missing"
    stat = path.stat()
    return f"dinov2-small-fullframe-v1|{stat.st_size}|{stat.st_mtime_ns}"


def status():
    try:
        import onnxruntime  # noqa: F401
        import numpy  # noqa: F401
        from PIL import Image  # noqa: F401
    except (ImportError, OSError) as exc:
        return {"ready": False, "reason": f"DINOv2 依赖不可用：{exc}"}
    ready = (MODEL_DIR / "model.onnx").is_file()
    return {"ready": ready, "reason": "DINOv2 Small 素材相似就绪" if ready else
            "缺少模型：.workbuddy/models/dinov2/model.onnx", "version": version()}


def resolve_reference(ref):
    root = get_root().resolve()
    if ref.get("root") != str(root):
        raise ValueError("参考画面属于其他根目录，请重新选择参考画面")
    path = (root / ref["path"]).resolve()
    if not path.is_relative_to(root) or not path.is_file() or path.suffix.lower() not in VIDEO_EXTS:
        raise ValueError(f"参考视频不存在或越界：{ref['path']}")
    return path


def label_signature(label):
    references = []
    for ref in label.get("references", []):
        path = resolve_reference(ref)
        stat = path.stat()
        references.append([str(path), ref["time"], stat.st_size, stat.st_mtime_ns])
    return hashlib.sha256(json.dumps([version(), references], sort_keys=True).encode()).hexdigest()


def _get_session():
    global _session
    with _lock:
        if _session is None:
            import onnxruntime as ort
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            _session = ort.InferenceSession(str(MODEL_DIR / "model.onnx"), opts,
                                            providers=["CPUExecutionProvider"])
    return _session


def _frame_pixels(path, second):
    from PIL import Image
    from io import BytesIO
    from .dedup.media import media_tools, run_tool
    raw = run_tool(media_tools()[0], [
        "-nostdin", "-protocol_whitelist", "file", "-ss", f"{second:.6f}",
        "-i", str(path), "-map", "0:V:0", "-frames:v", "1", "-threads", "1",
        "-f", "image2pipe", "-vcodec", "png", "pipe:1"])
    with Image.open(BytesIO(raw)) as image:
        image = image.convert("RGB")
        # Official processor: shortest edge 256, bicubic, center crop 224.
        width, height = image.size
        scale = 256 / min(width, height)
        image = image.resize((int(width * scale), int(height * scale)), Image.Resampling.BICUBIC)
        left, top = (image.width - 224) // 2, (image.height - 224) // 2
        import numpy as np
        pixels = np.asarray(image.crop((left, top, left + 224, top + 224)), dtype=np.float32) / 255
    return ((pixels - [0.485, 0.456, 0.406]) / [0.229, 0.224, 0.225]).transpose(2, 0, 1)[None].astype("float32")


def embedding(path, second):
    import numpy as np
    stat = path.stat()
    key = hashlib.sha256(json.dumps([str(path.resolve()), stat.st_size, stat.st_mtime_ns,
                                    second, version()]).encode()).hexdigest()
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(CACHE_FILE, timeout=30)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS frames (key TEXT PRIMARY KEY, vector BLOB)")
        row = db.execute("SELECT vector FROM frames WHERE key=?", (key,)).fetchone()
    if row:
        return np.frombuffer(row[0], dtype=np.float32).copy()
    session = _get_session()
    outputs = session.run(None, {session.get_inputs()[0].name: _frame_pixels(path, second)})
    by_name = {meta.name: value for meta, value in zip(session.get_outputs(), outputs)}
    vector = by_name.get("pooler_output")
    if vector is None:
        vector = by_name["last_hidden_state"][:, 0, :]
    vector = np.asarray(vector, dtype=np.float32).reshape(-1)
    if vector.size != 384 or not np.isfinite(vector).all():
        raise RuntimeError("DINOv2 输出向量无效")
    vector /= max(float(np.linalg.norm(vector)), 1e-9)
    with closing(sqlite3.connect(CACHE_FILE, timeout=30)) as db, db:
        db.execute("INSERT OR REPLACE INTO frames VALUES (?, ?)", (key, vector.tobytes()))
    return vector


def score_video(path, labels):
    """Compare sampled frames to references; return scores and review evidence."""
    import numpy as np
    from .dedup.media import probe_duration, sample_times
    duration = probe_duration(path)
    times = sample_times(duration, min(MAX_FRAMES, max(1, int(duration))))
    vectors = np.stack([embedding(path, t) for t in times])
    scores, matches = {}, {}
    for label in labels:
        best = None
        for ref in label.get("references", []):
            ref_path = resolve_reference(ref)
            sims = vectors @ embedding(ref_path, ref["time"])
            index = int(np.argmax(sims))
            score = max(0.0, min(1.0, float(sims[index])))
            if best is None or score > best["score"]:
                best = {"score": score, "time": times[index],
                        "reference_path": ref["path"], "reference_time": ref["time"]}
        if best is None:
            raise ValueError(f"{label['name']} 未设置参考画面")
        scores[label["id"]] = best["score"]
        matches[label["id"]] = {**best, "signature": label_signature(label)}
    return scores, matches
