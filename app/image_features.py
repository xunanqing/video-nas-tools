"""Full-frame + 3x3 regional DINO descriptors; no source image writes."""
from . import dinov2, image_tool as images
from .image_codecs import open_image

ALGORITHM = "dino-full-grid3-v1"


def signature(grid_size=3):
    # Keep the existing 3x3 cache; only extraction geometry changes descriptor identity.
    geometry = "" if grid_size == 3 else f"|grid={grid_size}"
    return ALGORITHM + geometry + "|" + dinov2.version()


def views(picture, grid_size=3):
    """Partition every source pixel, preserving EXIF orientation and all edges."""
    from PIL import ImageOps
    rgb = ImageOps.exif_transpose(picture).convert("RGB")
    if min(rgb.size) < grid_size:
        raise ValueError("图片尺寸不足以按指定网格分块")
    width, height = rgb.size
    result = [rgb]
    for row in range(grid_size):
        for col in range(grid_size):
            result.append(rgb.crop((col * width // grid_size, row * height // grid_size,
                                    (col + 1) * width // grid_size, (row + 1) * height // grid_size)))
    return result


def pixels(picture):
    # Contain, never center-crop or stretch. Padding is approximately zero after normalization.
    import numpy as np
    from PIL import Image, ImageOps
    fitted = ImageOps.contain(picture, (224, 224), Image.Resampling.BICUBIC)
    canvas = Image.new("RGB", (224, 224), (124, 116, 104))
    canvas.paste(fitted, ((224 - fitted.width) // 2, (224 - fitted.height) // 2))
    value = np.asarray(canvas, dtype=np.float32) / 255
    value = (value - np.array([.485, .456, .406], dtype=np.float32)) / np.array([.229, .224, .225], dtype=np.float32)
    return value.transpose(2, 0, 1)


def normalize(value):
    import numpy as np
    value = np.asarray(value, dtype=np.float32)
    return value / np.maximum(np.linalg.norm(value, axis=-1, keepdims=True), 1e-9)


def descriptor(path, stamp, grid_size=3, inference_batch=2):
    import numpy as np
    key = signature(grid_size)
    regions = 1 + grid_size * grid_size
    with images.database() as db:
        row = db.execute("SELECT data FROM vectors WHERE path=? AND signature=? AND fingerprint=?", (str(path), key, stamp)).fetchone()
    if row:
        value = np.frombuffer(row[0], dtype=np.float32)
        if value.size == regions * 384 and np.isfinite(value).all():
            return value.reshape(regions, 384).copy()
    with open_image(path) as picture:
        crops = views(picture, grid_size)
    value = encode_views(crops, inference_batch)
    if value.shape != (regions, 384):
        raise ValueError("DINOv2 分块向量无效")
    if images.fingerprint(path) != stamp:
        raise ValueError("图片已变化，请重新分组")
    with images.database() as db:
        db.execute("INSERT OR REPLACE INTO vectors VALUES (?,?,?,?)", (str(path), stamp, key, value.tobytes()))
    return value


def encode_views(crops, inference_batch=2):
    import numpy as np
    session = dinov2._get_session()
    chunks = []
    # Small batches bound CPU RAM and support the dynamic-batch local ONNX model.
    for start in range(0, len(crops), inference_batch):
        batch = np.stack([pixels(crop) for crop in crops[start:start + inference_batch]])
        output = session.run(None, {session.get_inputs()[0].name: batch})
        named = {meta.name: data for meta, data in zip(session.get_outputs(), output)}
        value = named.get("pooler_output")
        if value is None:
            value = named["last_hidden_state"][:, 0, :]
        chunks.append(np.asarray(value, dtype=np.float32))
    value = np.concatenate(chunks, axis=0)
    if value.shape != (len(crops), 384) or not np.isfinite(value).all() or np.any(np.linalg.norm(value, axis=-1) < 1e-9):
        raise ValueError("DINOv2 分块向量无效")
    return normalize(value)


def block_matches(matrix, parameters):
    """Threshold each regional pair symmetrically; unmatched evidence contributes zero."""
    import numpy as np
    n = matrix.shape[-1]
    overrides = parameters.get("block_thresholds") or [None] * n
    if len(overrides) != n:
        raise ValueError("逐块阈值数量与特征分块不一致")
    cuts = np.array([parameters.get("block_threshold", 0) if value is None else value for value in overrides])
    # Region i at one position can match region j elsewhere only if both cuts pass.
    valid = matrix >= np.maximum(cuts[:, None], cuts[None, :])
    filtered = np.where(valid, matrix, 0)
    coverage_ratio = np.minimum(valid.any(axis=-1).mean(axis=-1), valid.any(axis=-2).mean(axis=-1))
    return filtered, coverage_ratio


def _comparison(left, right, parameters=None):
    """Global, spatially aligned, and bidirectional regional coverage scores."""
    import numpy as np
    left, right = np.asarray(left), np.asarray(right)
    global_score = np.sum(left[..., 0, :] * right[..., 0, :], axis=-1)
    matrix = left[..., 1:, :] @ np.swapaxes(right[..., 1:, :], -1, -2)
    ratio = None
    if parameters is not None:
        matrix, ratio = block_matches(matrix, parameters)
    aligned = np.mean(np.diagonal(matrix, axis1=-2, axis2=-1), axis=-1)
    # Nine row/column maxima: a single common tile cannot decide the match.
    coverage = (matrix.max(axis=-1).mean(axis=-1) + matrix.max(axis=-2).mean(axis=-1)) / 2
    return global_score, aligned, coverage, ratio


def components(left, right, parameters=None):
    return _comparison(left, right, parameters)[:3]


def scores(left, right, parameters=None):
    import numpy as np
    left, right = np.asarray(left), np.asarray(right)
    if left.ndim == 1:  # CLIP fallback and legacy single-vector callers
        return right @ left
    if parameters and (parameters.get("center_priority", False) or parameters.get("edge_priority", False)):
        broadcast_left, broadcast_right = np.broadcast_arrays(left, right)
        shape = broadcast_left.shape[:-2]
        passed = np.zeros(shape, dtype=bool)
        result = np.full(shape, -np.inf)
        if parameters.get("center_priority", False):
            central, support = center_evidence(left, right, parameters)
            passed = (central >= parameters.get("center_threshold", .60)) & (support + 1e-8 >= parameters.get("center_match_ratio", .75))
            result = np.where(passed, np.maximum(central, parameters.get("threshold", .5)), result)
        if parameters.get("edge_priority", False) and np.any(~passed):
            edge = edge_evidence(broadcast_left[~passed], broadcast_right[~passed], parameters)
            matched = edge >= parameters.get("edge_threshold", .95)
            result[~passed] = np.where(matched, np.maximum(edge, parameters.get("threshold", .5)), -np.inf)
            passed = np.isfinite(result)
        # Evaluate full-frame evidence only for candidates that failed both shortcuts.
        plain = {**parameters, "center_priority": False, "edge_priority": False}
        if np.ndim(passed) == 0:
            return result if passed else scores(left, right, plain)
        result = np.array(result, copy=True)
        if np.any(~passed):
            result[~passed] = scores(broadcast_left[~passed], broadcast_right[~passed], plain)
        return result
    # Omitted gates preserve legacy diagnostic callers and old parameter snapshots.
    gate_enabled = parameters is not None and (parameters.get("block_threshold", 0) > 0 or
        parameters.get("block_match_ratio", 0) > 0 or any(value is not None and value > 0 for value in parameters.get("block_thresholds", [])))
    global_score, aligned, coverage, ratio = _comparison(left, right, parameters if gate_enabled else None)
    weights = parameters or {"global_weight": .55, "aligned_weight": .15, "coverage_weight": .30}
    score = weights["global_weight"] * global_score + weights["aligned_weight"] * aligned + weights["coverage_weight"] * coverage
    if gate_enabled:
        score = np.where(ratio + 1e-8 >= parameters.get("block_match_ratio", 0), score, -np.inf)
    return score


def center_indices(regions):
    import math
    grid = math.isqrt(regions)
    if grid * grid != regions:
        raise ValueError("分块数量不是完整网格")
    return [row * grid + col for row in range(grid) for col in range((grid - 1) // 2, grid // 2 + 1)]


def center_evidence(left, right, parameters):
    """Central vertical band; no identity features. Require multiple aligned regions."""
    import numpy as np
    left, right = np.asarray(left), np.asarray(right)
    indices = center_indices(left.shape[-2] - 1)
    cuts = parameters.get("block_thresholds") or [None] * (left.shape[-2] - 1)
    cuts = np.array([parameters.get("block_threshold", .25) if cuts[i] is None else cuts[i] for i in indices])
    a, b = np.take(left, np.array(indices) + 1, axis=-2), np.take(right, np.array(indices) + 1, axis=-2)
    matrix = a @ np.swapaxes(b, -1, -2)
    valid = matrix >= np.maximum(cuts[:, None], cuts[None, :])
    filtered = np.where(valid, matrix, 0)
    aligned = np.diagonal(filtered, axis1=-2, axis2=-1).mean(-1)
    coverage = (filtered.max(-1).mean(-1) + filtered.max(-2).mean(-1)) / 2
    support = np.diagonal(valid, axis1=-2, axis2=-1).mean(-1)
    return (aligned + coverage) / 2, support


def edge_indices(regions):
    import math
    grid = math.isqrt(regions)
    if grid * grid != regions:
        raise ValueError("分块数量不是完整网格")
    return [row * grid + col for row in range(grid) for col in range(grid) if row in (0, grid-1) or col in (0, grid-1)]


def edge_evidence(left, right, parameters):
    """Strongest perimeter pair, respecting both independent position cutoffs."""
    import numpy as np
    left, right = np.asarray(left), np.asarray(right)
    indices=edge_indices(left.shape[-2]-1)
    overrides=parameters.get("block_thresholds") or [None]*(left.shape[-2]-1)
    cuts=np.array([parameters.get("block_threshold",.25) if overrides[i] is None else overrides[i] for i in indices])
    a,b=np.take(left,np.array(indices)+1,axis=-2),np.take(right,np.array(indices)+1,axis=-2)
    matrix=a@np.swapaxes(b,-1,-2)
    return np.where(matrix>=np.maximum(cuts[:,None],cuts[None,:]),matrix,-np.inf).max(axis=(-1,-2))
