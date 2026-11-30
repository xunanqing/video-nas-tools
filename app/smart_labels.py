"""Unified non-property label routing: literal filenames + semantic engines."""
import hashlib
import json


def engine_labels(labels, engine_rule):
    result = []
    for label in labels:
        category = label.get("category")
        original = label.get("rule")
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
            if category == "person" and label.get("name") in ("有人", "人物", "人", "行人", "人群"):
                use, prompts = True, ["a photo with people"]
        elif engine_rule == "object":
            use = category == "object"
        elif engine_rule == "action":
            use = category == "action"
        elif engine_rule == "face":
            use = original == "face" and label.get("name") in ("人脸", "face")
        if use:
            result.append({**label, "rule": engine_rule, "prompts": prompts,
                           "_original_rule": original})
    return result


def score_signature(label):
    fields = ["unified-labels-v1", label.get("id"), label.get("name"),
              label.get("category"), label.get("rule"), label.get("prompts")]
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def score_threshold(label, rule):
    if rule in ("object", "face"):
        return float(label.get("threshold", .5)) if label.get("rule") == rule else .5
    return float(label.get("threshold", .25)) if label.get("rule") in (rule, "semantic") else .25


def unified_match(label, rel, detection):
    from pathlib import Path
    name = str(label.get("name", "")).strip()
    if name and name.casefold() in Path(rel).stem.casefold():
        return .95, "filename"
    best = None
    for rule in ("vision", "object", "action", "face"):
        routed = engine_labels([label], rule)
        if not routed:
            continue
        signatures = (detection or {}).get("ai_score_signatures", {}).get(rule, {})
        if signatures.get(label["id"]) != score_signature(routed[0]):
            continue
        score = (detection or {}).get("ai_scores", {}).get(rule, {}).get(label["id"])
        if score is not None and score >= score_threshold(label, rule):
            if best is None or score > best[0]:
                best = float(score), rule
    return best
