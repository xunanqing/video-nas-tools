"""在手工标注的本地视频集上评估智能标签。输出每个词条的精确率和召回率。"""
import argparse
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

from app import detectors, vision, vocabulary


def evaluate(manifest: Path) -> dict:
    cases = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(cases, list) or not cases:
        raise ValueError("标注文件必须包含至少一条视频记录")
    labels = {label["id"]: label for label in vocabulary.list_labels()
              if label["rule"] in detectors.ENGINE_RULE.values()}
    engines = detectors.status()["engines"]
    unavailable = {rule: engines[engine]["reason"] for engine, rule in detectors.ENGINE_RULE.items()
                   if not engines[engine]["ready"]}
    counts: dict[str, Counter] = {}
    errors = []
    old_cache = vision.DB_FILE
    with tempfile.TemporaryDirectory() as temp:
        vision.DB_FILE = Path(temp) / "evaluation.sqlite3"
        try:
            for case in cases:
                path = (manifest.parent / case["path"]).resolve(strict=True)
                present, absent = set(case.get("present", [])), set(case.get("absent", []))
                if present & absent or (present | absent) - labels.keys() or not (present or absent):
                    raise ValueError(f"{path.name} 含未知、冲突或缺失词条")
                grouped: dict[str, list] = {}
                for label_id in sorted(present | absent):
                    label = labels[label_id]
                    counts.setdefault(label_id, Counter())
                    if label["rule"] not in unavailable:
                        grouped.setdefault(label["rule"], []).append(label)
                scored, failures = detectors.score_video(path, grouped) if grouped else ({}, {})
                if failures:
                    errors.append({"path": case["path"], "engines": failures})
                for label_id in present | absent:
                    label = labels[label_id]
                    score = scored.get(label["rule"], {}).get("scores", {}).get(label_id)
                    if score is None:
                        counts[label_id]["skipped"] += 1
                        continue
                    predicted = score >= label["threshold"]
                    actual = label_id in present
                    counts[label_id][{(True, True): "tp", (True, False): "fp",
                                      (False, True): "fn", (False, False): "tn"}[predicted, actual]] += 1
        finally:
            vision.DB_FILE = old_cache

    metrics = {}
    for label_id, count in sorted(counts.items()):
        tp, fp, fn = count["tp"], count["fp"], count["fn"]
        metrics[label_id] = {
            **{key: count[key] for key in ("tp", "fp", "fn", "tn", "skipped")},
            "precision": tp / (tp + fp) if tp + fp else None,
            "recall": tp / (tp + fn) if tp + fn else None,
            "threshold": labels[label_id]["threshold"],
        }
    return {"videos": len(cases), "labels": metrics, "unavailable": unavailable, "errors": errors}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="标注 JSON 文件；视频路径相对该文件")
    args = parser.parse_args()
    try:
        result = evaluate(args.manifest)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(any(label["skipped"] for label in result["labels"].values()))


if __name__ == "__main__":
    sys.exit(main())
