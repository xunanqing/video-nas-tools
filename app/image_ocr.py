"""Local, fingerprinted bottom-strip OCR. Never writes source media or uses cloud OCR."""
import importlib.metadata
import importlib.util
import json
import threading
import unicodedata
from pathlib import Path

from . import image_tool as images
from .image_codecs import open_image

_engine = None
_lock = threading.Lock()


def model_info():
    spec = importlib.util.find_spec('rapidocr')
    if spec is None:
        raise ValueError('文字规则缺少 RapidOCR，请安装 requirements-smart.txt')
    folder = Path(spec.origin).parent / 'models'
    models = {}
    for key, pattern in [('Det', '*det*.onnx'), ('Rec', '*rec*.onnx'), ('Cls', '*cls*.onnx')]:
        paths = sorted(folder.glob(pattern))
        if not paths:
            raise ValueError('文字规则缺少本地 OCR 模型：' + key)
        models[key] = paths[0]
    signature = 'bottom-ocr-v1|' + importlib.metadata.version('rapidocr') + '|' + '|'.join(
        f'{p.name}:{p.stat().st_size}:{p.stat().st_mtime_ns}' for p in models.values())
    return models, signature


def status():
    try:
        model_info()
        return {'ready': True, 'reason': '本地底部文字识别模型就绪'}
    except (ValueError, OSError) as exc:
        return {'ready': False, 'reason': str(exc)}


def engine():
    global _engine
    with _lock:
        if _engine is None:
            from rapidocr import RapidOCR
            models, _ = model_info()
            params = {f'{key}.model_path': str(path) for key, path in models.items()}
            params.update({'Global.log_level': 'error', 'EngineConfig.onnxruntime.intra_op_num_threads': 2,
                           'EngineConfig.onnxruntime.inter_op_num_threads': 1})
            _engine = RapidOCR(params=params)
    return _engine


def normalize(text):
    return ''.join(ch for ch in unicodedata.normalize('NFKC', text).casefold() if ch.isalnum())


def texts(path, stamp, parameters):
    import numpy as np
    from PIL import ImageOps
    _, version = model_info()
    fraction = parameters.get('ocr_bottom_fraction', .30)
    signature = version + f'|bottom={fraction:.8f}'
    with images.database() as db:
        db.execute('CREATE TABLE IF NOT EXISTS image_ocr (path TEXT, fingerprint TEXT, signature TEXT, data TEXT, PRIMARY KEY(path,signature))')
        row = db.execute('SELECT data FROM image_ocr WHERE path=? AND signature=? AND fingerprint=?', (str(path), signature, stamp)).fetchone()
    if row:
        lines = json.loads(row[0])
    else:
        with open_image(path) as picture:
            picture = ImageOps.exif_transpose(picture).convert('RGB')
            width, height = picture.size
            strip = picture.crop((0, int(height * (1-fraction)), width, height))
            strip.thumbnail((1600, 1600))
            # ndarray inputs to RapidOCR are BGR.
            pixels = np.asarray(strip)[:, :, ::-1].copy()
        recognizer = engine()
        with _lock:
            result = recognizer(pixels)
        lines = [{'text': text, 'score': float(score)} for text, score in zip(
            () if result.txts is None else result.txts, () if result.scores is None else result.scores)]
        if images.fingerprint(path) != stamp:
            raise ValueError('OCR期间图片已变化')
        with images.database() as db:
            db.execute('INSERT OR REPLACE INTO image_ocr VALUES (?,?,?,?)', (str(path), stamp, signature, json.dumps(lines, ensure_ascii=False)))
    return {normalize(line['text']) for line in lines if line['score'] >= parameters.get('ocr_min_confidence', .75)
            and len(normalize(line['text'])) >= parameters.get('ocr_min_chars', 2)}
