"""CLIP 零样本视觉识别引擎（阶段 2）。

设计：
- 可选依赖（onnxruntime / numpy / Pillow / tokenizers）与模型文件缺失时，
  status() 返回未就绪，所有函数安全降级，不影响阶段 1 规则标签。
- 视频抽 224×224 RGB 帧（复用 dedup.media 的采样与硬解回退），
  经 CLIP vision tower 得到图像向量；本体库每条视觉标签的 prompts
  经 text tower 得到文本向量，余弦相似度按帧取最大值作为置信度。
- 图像向量按 path|size|mtime_ns|model_version 缓存在 SQLite；
  文本向量按 label_id|prompts_hash 缓存，改提示词才重算（毫秒级）。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path

from .config import DATA_DIR

MODEL_DIR = Path(
    os.environ.get("VIDEO_NAS_CLIP_DIR")
    or str(DATA_DIR / ".workbuddy" / "models" / "clip")
)
VISION_FILE = "vision_model_quantized.onnx"
TEXT_FILE = "text_model_quantized.onnx"
TOKENIZER_FILE = "tokenizer.json"
MODEL_VERSION = "clip-vit-base-patch32-quantized-v1"
MODEL_SOURCE = "Xenova/clip-vit-base-patch32"

DB_FILE = DATA_DIR / ".workbuddy" / "vision.sqlite3"
VISION_SIZE = 224
MAX_FRAMES = 5
MAX_TOKENS = 77
EMBED_DIM = 512

CLIP_MEAN = (0.48145466, 0.4578275, 0.40821073)
CLIP_STD = (0.26862954, 0.26130258, 0.27577711)

_engine = None
_engine_failure = None
_engine_lock = threading.Lock()
_db_init_lock = threading.Lock()


# ---------- 状态 ----------

def model_signature(version: str, paths: list[Path]) -> str:
    parts = []
    for path in paths:
        st = path.stat()
        parts.append((str(path.resolve()), st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    return version + ":" + hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _signature() -> str:
    return model_signature(MODEL_VERSION, [MODEL_DIR / name for name in (VISION_FILE, TEXT_FILE, TOKENIZER_FILE)])


def status() -> dict:
    missing_packages = []
    for name in ("onnxruntime", "numpy", "tokenizers"):
        try:
            __import__(name)
        except (ImportError, OSError):
            missing_packages.append(name)
    missing_files = [name for name in (VISION_FILE, TEXT_FILE, TOKENIZER_FILE)
                     if not (MODEL_DIR / name).is_file()]
    engine = None
    if missing_packages:
        reason = "缺少可选依赖：" + "、".join(missing_packages)
    elif missing_files:
        reason = "缺少模型文件：" + "、".join(missing_files)
    else:
        try:
            engine = get_engine()
            reason = "CLIP 视觉引擎就绪"
        except Exception as exc:
            reason = f"CLIP 模型加载失败：{exc}"[:260]
    return {
        "ready": engine is not None,
        "reason": reason,
        "version": MODEL_VERSION,
        "signature": engine.signature if engine else None,
        "providers": engine.vision_sess.get_providers() if engine else [],
        "model_source": MODEL_SOURCE,
        "model_dir": str(MODEL_DIR),
        "missing_packages": missing_packages,
        "missing_files": missing_files,
        "max_frames": MAX_FRAMES,
        "image_size": VISION_SIZE,
    }


# ---------- SQLite 缓存 ----------

@contextmanager
def _connect():
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(DB_FILE, timeout=10)) as conn, conn:
        with _db_init_lock:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS vision_features_v2 (
                    path TEXT NOT NULL,
                    model_version TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    ctime_ns INTEGER NOT NULL,
                    duration REAL,
                    frames INTEGER NOT NULL,
                    data BLOB NOT NULL,
                    PRIMARY KEY (path, model_version)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS vision_text (
                    label_id TEXT NOT NULL,
                    prompt_hash TEXT NOT NULL,
                    data BLOB NOT NULL,
                    PRIMARY KEY (label_id, prompt_hash)
                )
            """)
        yield conn


def _image_cache_get(path: Path, stat, signature: str) -> bytes | None:
    try:
        with _connect() as conn:
            row = conn.execute("""
                SELECT data FROM vision_features_v2
                WHERE path=? AND model_version=? AND size=? AND mtime_ns=? AND ctime_ns=?
            """, (str(path), signature, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def _image_cache_put(path: Path, stat, signature: str, data: bytes, duration: float, frames: int) -> None:
    try:
        with _connect() as conn:
            conn.execute("""
                INSERT INTO vision_features_v2
                    (path, model_version, size, mtime_ns, ctime_ns, duration, frames, data)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (path, model_version) DO UPDATE SET
                    size=excluded.size, mtime_ns=excluded.mtime_ns,
                    ctime_ns=excluded.ctime_ns, duration=excluded.duration, frames=excluded.frames, data=excluded.data
            """, (str(path), signature, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
                  duration, frames, data))
    except sqlite3.Error:
        pass


def _text_cache_get(label_id: str, prompts: list[str], signature: str):
    digest = hashlib.sha256(json.dumps([signature, prompts]).encode()).hexdigest()
    try:
        with _connect() as conn:
            row = conn.execute("""
                SELECT data FROM vision_text WHERE label_id=? AND prompt_hash=?
            """, (label_id, digest)).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def _text_cache_put(label_id: str, prompts: list[str], signature: str, data: bytes) -> None:
    digest = hashlib.sha256(json.dumps([signature, prompts]).encode()).hexdigest()
    try:
        with _connect() as conn:
            conn.execute("""
                INSERT INTO vision_text (label_id, prompt_hash, data) VALUES (?, ?, ?)
                ON CONFLICT (label_id, prompt_hash) DO UPDATE SET data=excluded.data
            """, (label_id, digest, data))
    except sqlite3.Error:
        pass


def invalidate(path: Path | None = None) -> None:
    """清除图像向量缓存；path=None 清空全部。"""
    try:
        with _connect() as conn:
            if path is None:
                conn.execute("DELETE FROM vision_features_v2")
            else:
                conn.execute("DELETE FROM vision_features_v2 WHERE path=?", (str(path),))
    except sqlite3.Error:
        pass


# ---------- 引擎 ----------

class _Engine:
    def __init__(self, signature: str):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.signature = signature
        self.np = np
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        providers = ["CPUExecutionProvider"]
        try:
            if "CUDAExecutionProvider" in ort.get_available_providers():
                providers.insert(0, "CUDAExecutionProvider")
        except Exception:  # noqa: BLE001
            pass
        self.vision_sess = ort.InferenceSession(
            str(MODEL_DIR / VISION_FILE), opts, providers=providers)
        self.text_sess = ort.InferenceSession(
            str(MODEL_DIR / TEXT_FILE), opts, providers=providers)
        self.tokenizer = Tokenizer.from_file(str(MODEL_DIR / TOKENIZER_FILE))
        self.vision_input = self.vision_sess.get_inputs()[0].name
        self.vision_output = self.vision_sess.get_outputs()[0].name
        self.text_inputs = [i.name for i in self.text_sess.get_inputs()]
        self.text_output = self.text_sess.get_outputs()[0].name
        self.mean = np.array(CLIP_MEAN, dtype=np.float32).reshape(1, 1, 1, 3)
        self.std = np.array(CLIP_STD, dtype=np.float32).reshape(1, 1, 1, 3)
        if (self.vision_sess.get_inputs()[0].type != "tensor(float)"
                or self.vision_sess.get_outputs()[0].shape[-1] != EMBED_DIM
                or self.text_sess.get_outputs()[0].shape[-1] != EMBED_DIM):
            raise ValueError("CLIP 模型必须支持 RGB 输入与 512 维图像、文本向量")
        self.image_embeddings(bytes(VISION_SIZE * VISION_SIZE * 3), 1)
        self.text_embeddings(["a photo"])

    def image_embeddings(self, raw: bytes, count: int, size: int = VISION_SIZE):
        np = self.np
        arr = np.frombuffer(raw, dtype=np.uint8).reshape(count, size, size, 3)
        arr = arr.astype(np.float32) / 255.0
        arr = (arr - self.mean) / self.std
        arr = np.ascontiguousarray(arr.transpose(0, 3, 1, 2))
        out = self.vision_sess.run(
            [self.vision_output], {self.vision_input: arr})[0]
        return np.asarray(out, dtype=np.float32).reshape(count, -1)

    def text_embeddings(self, texts: list[str]):
        np = self.np
        # CLIP 标准：BOS/EOS 由 tokenizer 添加，不足 77 用 EOS 填充（无 attention mask）。
        encoded = self.tokenizer.encode_batch(texts, add_special_tokens=True)
        pad_id = self.tokenizer.token_to_id("<|endoftext|>")
        if pad_id is None:
            pad_id = self.tokenizer.token_to_id("</w>") or 49407
        input_width = self.text_sess.get_inputs()[0].shape[-1]
        limit = min(input_width, MAX_TOKENS) if isinstance(input_width, int) else MAX_TOKENS
        seqs = [e.ids if len(e.ids) <= limit else [*e.ids[:limit - 1], pad_id] for e in encoded]
        length = input_width if isinstance(input_width, int) else max(map(len, seqs))
        ids = np.asarray(
            [s + [pad_id] * (length - len(s)) for s in seqs], dtype=np.int64)
        mask = np.asarray(
            [[1] * len(s) + [0] * (length - len(s)) for s in seqs], dtype=np.int64)
        feeds = {}
        for name in self.text_inputs:
            lower = name.lower()
            if "mask" in lower:
                feeds[name] = mask
            elif "type" in lower:
                feeds[name] = np.zeros_like(ids)
            else:
                feeds[name] = ids
        out = self.text_sess.run([self.text_output], feeds)[0]
        return np.asarray(out, dtype=np.float32).reshape(len(texts), -1)


def get_engine() -> _Engine:
    global _engine, _engine_failure
    with _engine_lock:
        signature = _signature()
        if _engine is not None and _engine.signature == signature:
            return _engine
        if _engine_failure and _engine_failure[0] == signature:
            raise RuntimeError(_engine_failure[1])
        try:
            _engine = _Engine(signature)
        except Exception as exc:
            _engine_failure = (signature, str(exc))
            raise
        _engine_failure = None
        return _engine


def _cosine(a, b):
    import numpy as np

    a = a / np.maximum(np.linalg.norm(a, axis=-1, keepdims=True), 1e-9)
    b = b / np.maximum(np.linalg.norm(b, axis=-1, keepdims=True), 1e-9)
    return a @ b.T


def score_frames(path: Path, labels: list[dict], duration: float | None = None) -> dict:
    """对每个标签保留各采样帧的分数，阈值在建议层应用。"""
    if not labels:
        return {}
    engine = get_engine()
    np = engine.np
    stat = path.stat()
    cached = _image_cache_get(path, stat, engine.signature)
    if cached is not None:
        embeddings = np.frombuffer(cached, dtype=np.float32).reshape(-1, EMBED_DIM)
    else:
        from .dedup import media
        duration = duration if duration is not None else media.probe_duration(path)
        samples = min(MAX_FRAMES, max(2, int(duration)))
        raw = media.extract_rgb_frames(path, duration, samples, size=VISION_SIZE)
        embeddings = engine.image_embeddings(raw, samples)
        _image_cache_put(path, stat, engine.signature, embeddings.astype(np.float32).tobytes(),
                         duration, samples)
    result = {}
    for label in labels:
        prompts = label.get("prompts") or [label["name"]]
        blob = _text_cache_get(label["id"], prompts, engine.signature)
        if blob is None:
            vec = np.mean(engine.text_embeddings(prompts), axis=0, keepdims=True)
            _text_cache_put(label["id"], prompts, engine.signature, vec.astype(np.float32).tobytes())
        else:
            vec = np.frombuffer(blob, dtype=np.float32).reshape(1, -1)
        sims = _cosine(embeddings, vec).reshape(-1)
        if not np.isfinite(sims).all():
            raise ValueError("CLIP 返回无效分数")
        result[label["id"]] = sims
    return result


def score_video(path: Path, labels: list[dict]) -> dict[str, float]:
    return {label_id: float(frames.max()) for label_id, frames in score_frames(path, labels).items()}
