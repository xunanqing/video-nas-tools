"""Unified non-property label routing: literal filenames + semantic engines."""
import hashlib
import json


def engine_labels(labels, engine_rule):
    result = []
    for label in labels:
        category = label.get("category")
        original = label.get("_original_rule", label.get("rule"))
        # Preserve explicit legacy/API callers; reference matching is no longer a UI task.
        if engine_rule == "dinov2" or category is None:
            if original == engine_rule:
                result.append(dict(label))
            continue
        if category == "property":
            continue
        use = False
        prompts = label.get("prompts") or [label.get("name", "")]
        if original in ("filename", "dirname"):
            prompts = [label.get("name", "")]
        if engine_rule == "vision":
            use = category in ("object", "scene", "action")
            if category == "person" and label.get("name") in ("有人", "有人（检测）", "人物", "人", "行人", "人群"):
                use, prompts = True, (label.get("prompts") if original in ("vision", "semantic") else None) or ["a photo with people"]
        elif engine_rule == "object":
            use = category == "object" or (category == "person" and label.get("name") in ("有人", "有人（检测）", "人物", "人", "行人", "人群"))
        elif engine_rule == "action":
            use = category == "action"
        elif engine_rule == "face":
            use = original == "face" and label.get("name") in ("人脸", "face")
        if use:
            result.append({**label, "rule": engine_rule, "prompts": prompts,
                           "_original_rule": original})
    return result


def score_signature(label):
    """标签打分签名：只取稳定字段，原始标签与路由后标签结果一致。

    ``rule`` 在路由时会被改写为引擎名，若参与签名会导致「存储时用路由标签、
    校验时用原始标签」时签名对不上，缓存永不命中。
    """
    prompts = label.get("prompts") or []
    fields = ["unified-labels-v1", label.get("id"), label.get("name"),
              label.get("category"), sorted(str(p) for p in prompts)]
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def routed_signature(label, engine_rule):
    """按「该标签在目标引擎下的路由结果」计算签名，存储与校验共用。

    标签被路由到不同引擎时 prompts 会重写，因此签名必须基于路由后的形态；
    同时原始标签与路由标签在各自引擎下应得到同一个签名。
    """
    routed = engine_labels([label], engine_rule)
    if not routed:
        return score_signature(label)
    return score_signature(routed[0])


def score_threshold(label, rule):
    if rule in ("object", "face"):
        return float(label.get("threshold", .5)) if label.get("rule") == rule else .5
    return float(label.get("threshold", .25)) if label.get("rule") in (rule, "semantic") else .25


def unified_match(label, rel, detection):
    from pathlib import Path
    name = str(label.get("name", "")).strip()
    if name and name.casefold() in Path(rel).stem.casefold():
        return .95, "filename"
    detection = detection or {}
    best = None
    for rule in ("vision", "object", "action", "face"):
        routed = engine_labels([label], rule)
        if not routed:
            continue
        # 新架构按 rule 分行存储签名，旧架构集中在 ai_score_signatures。
        signatures = (detection.get("ai_score_signatures", {}).get(rule)
                      or detection.get("ai_label_signatures", {}).get(rule) or {})
        if signatures.get(label["id"]) != score_signature(routed[0]):
            continue
        score = (detection.get("ai_scores", {}).get(rule) or {}).get(label["id"])
        if score is not None and score >= score_threshold(label, rule):
            if best is None or score > best[0]:
                best = float(score), rule
    return best
