"""Whole-photo similarity groups. No text labels or identity recognition."""
import hashlib
import json
import time
import uuid
from pathlib import Path

from . import image_tool as images, dinov2, vision
from . import image_features, image_similarity_settings as similarity_settings, image_matching, image_ocr, image_color, image_scale


def status():
    state = dinov2.status()
    if state["ready"]:
        return {**state, "engine": "dinov2", "algorithm": image_features.ALGORITHM, "reason": "DINOv2 全画面＋分块相似分组就绪"}
    clip = vision.status()
    return {**clip, "engine": "clip", "reason": "CLIP 图片向量相似分组" if clip["ready"] else state["reason"] + "；" + clip["reason"]}


def vector(path, stamp, engine, parameters=None):
    if engine == "clip":
        return images.image_vector(path, stamp, vision.get_engine())
    parameters = parameters or similarity_settings.defaults()
    return image_features.descriptor(path, stamp, parameters["grid_size"], parameters["inference_batch"])


def choose_group(value, heads, centers, threshold, parameters=None):
    """Both anchor and centroid must match, preventing transitive chain merges."""
    import numpy as np
    if not len(heads):
        return None, 1.0
    mode = (parameters or {}).get("group_check", "both")
    if mode == "head":
        scores = image_features.scores(value, heads, parameters)
    elif mode == "center":
        scores = image_features.scores(value, centers, parameters)
    else:
        scores = np.minimum(image_features.scores(value, heads, parameters), image_features.scores(value, centers, parameters))
    index = int(np.argmax(scores))
    if not np.isfinite(scores[index]):
        return None, 0.0
    return (index if float(scores[index]) >= threshold else None), float(scores[index])


def scan(base, job, relative, recursive, force=False, threshold=None, parameters=None):
    import numpy as np
    parameters = dict(similarity_settings.load() if parameters is None else parameters)
    if threshold is not None:
        parameters["threshold"] = threshold
    parameters = similarity_settings.SimilarityParameters.model_validate(parameters).model_dump()
    threshold = parameters["threshold"]
    limit = parameters["scan_limit"] or None
    state = status()
    if not state["ready"]:
        raise ValueError(state["reason"])
    data = images.library(base, relative, recursive)
    ordered = sorted(data["items"], key=lambda p: (p["date"], images.natural(p["path"])))
    available_count = len(ordered)
    previous = results(base, data["items"])
    preserved = [{k: v for k, v in group.items() if k != "visible_paths"} for group in (previous or {}).get("groups", []) if group["state"] == "confirmed" or (group.get("method") == "manual" and group["state"] == "proposed")]
    confirmed_paths = {path for group in preserved for path in group["paths"]}
    ordered = [item for item in ordered if item["path"] not in confirmed_paths]
    pending_count = len(ordered)
    skipped_count = available_count - pending_count
    # Rebuild every unprotected result already shown to the user. The limit applies
    # only to newly discovered/unscanned files, never to old automatic groups.
    known_paths = {path for group in (previous or {}).get("groups", []) for path in group["paths"]}
    repeated = [item for item in ordered if item["path"] in known_paths]
    new_items = [item for item in ordered if item["path"] not in known_paths]
    selected_new = new_items if limit is None else new_items[:limit]
    selected_paths = {item["path"] for item in repeated + selected_new}
    ordered = [item for item in ordered if item["path"] in selected_paths]
    record = {"id": uuid.uuid4().hex, "kind": "similarity", "root": str(base), "path": relative,
              "recursive": recursive, "engine": state["engine"], "algorithm": image_features.ALGORITHM if state["engine"] == "dinov2" else "clip-global-v1", "parameters": parameters, "threshold": threshold, "scan_limit": limit, "available_count": available_count, "scanned_count": len(ordered), "created_at": time.time(), "groups": [], "state": "running"}
    record.update(skipped_count=skipped_count, pending_count=pending_count, remaining_count=pending_count-len(ordered), rule_version=image_matching.VERSION, rule_order=image_matching.RULE_ORDER, automatic_rescan_count=len(repeated), new_scan_count=len(selected_new), scale_algorithm=image_scale.VERSION if parameters.get('scale_priority') else None)
    job.update(total=len(ordered), phase=f"重新分组 {len(repeated)} 张，新增扫描 {len(selected_new)} 张", parameters=parameters, engine=state["engine"], scan_limit=limit, available_count=available_count, skipped_count=skipped_count, pending_count=pending_count, remaining_count=pending_count-len(ordered), errors=data["errors"][:100], automatic_rescan_count=len(repeated), new_scan_count=len(selected_new))
    images.save_record(job)
    groups, head_vectors, sums, centers = [], [], [], []
    previous = None
    head_items = []
    last_seen = []
    head_colors = []
    text_cache = {}
    scale_cache = {}
    def read_scale(entry):
        key=(entry['path'],entry['fingerprint'])
        if key not in scale_cache:
            try:
                scale_cache[key]=image_scale.descriptor(images.resolve(base,entry['path'],file=True),entry['fingerprint'],parameters['inference_batch'])
            except Exception as exc:
                scale_cache[key]=None
                warning='近远景规则读取失败：'+str(exc)[:180]
                if warning not in job.setdefault('rule_warnings',[]) and len(job['rule_warnings'])<20:
                    job['rule_warnings'].append(warning)
        return scale_cache[key]
    def read_text(entry):
        key = (entry['path'], entry['fingerprint'])
        if key not in text_cache:
            try:
                text_cache[key] = image_ocr.texts(images.resolve(base, entry['path'], file=True), entry['fingerprint'], parameters)
            except Exception as exc:
                text_cache[key] = set()
                warning = '文字规则读取失败：' + str(exc)[:180]
                if warning not in job.setdefault('rule_warnings', []) and len(job['rule_warnings']) < 20:
                    job['rule_warnings'].append(warning)
        return text_cache[key]
    for index, item in enumerate(ordered):
        job.update(current=item["path"], completed=index)
        images.save_record(job)
        try:
            path = images.resolve(base, item["path"], file=True)
            value = vector(path, item["fingerprint"], state["engine"], parameters)
            if images.fingerprint(path) != item["fingerprint"]:
                raise ValueError("图片已变化")
            # Only recently active automatic groups compete; continuous groups
            # remain eligible even when their first photo is much older.
            color = image_color.descriptor(path,item['fingerprint']) if parameters.get('color_guard',False) else None
            color_scores = np.asarray(head_colors) @ color[1] if color is not None and head_colors else np.array([])
            group_index, score, evidence = image_matching.choose_recent(value, np.asarray(head_vectors), np.asarray(centers), threshold, parameters, choose_group,
                position=index,last_seen=last_seen,
                previous=previous, text_loader=lambda: read_text(item), head_text_loader=lambda i: read_text(head_items[i]), color_scores=color_scores,
                scale_loader=lambda:read_scale(item),head_scale_loader=lambda i:read_scale(head_items[i]))
            if group_index is not None:
                evidence["reference"] = previous["path"] if evidence.get("rule") == "offset" else groups[group_index]["first"]
            if group_index is None:
                score = 1.0  # A new group's first photo matches itself, not a rejected candidate.
                group_index = len(groups)
                gid = hashlib.sha256((item["path"] + item["fingerprint"]).encode()).hexdigest()[:20]
                groups.append({"id": gid, "name": Path(item["name"]).stem, "first": item["path"], "paths": [], "fingerprints": {}, "state": "proposed", "date": item["date"], "min_score": 1.0, "method": "similarity"})
                head_vectors.append(value.copy()); sums.append(value.copy()); centers.append(value.copy())
                head_items.append(item)
                last_seen.append(index)
                if color is not None:head_colors.append(color[1].copy())
            else:
                sums[group_index] += value
                centers[group_index] = image_features.normalize(sums[group_index])
            group = groups[group_index]
            last_seen[group_index]=index
            group["paths"].append(item["path"])
            group["fingerprints"][item["path"]] = item["fingerprint"]
            group["min_score"] = min(group["min_score"], round(score, 4))
            group.setdefault('matches', {})[item['path']] = evidence
            previous = {'vector': value, 'group_index': group_index, 'path': item['path']}
        except Exception as exc:
            previous = None
            if len(job["errors"]) < 100:
                job["errors"].append({"path": item["path"], "error": str(exc)[:180]})
        job.update(completed=index + 1, groups=len(groups))
        images.save_record(job)
    if not groups and not preserved and (ordered or data["errors"]):
        raise ValueError("没有图片成功完成相似分组：" + str(job["errors"][0]["error"] if job["errors"] else "请检查模型和图片"))
    groups = sorted(preserved + groups, key=lambda g: (g["date"], images.natural(g["first"])))
    record.update(state="done", groups=groups, rule_warnings=job.get('rule_warnings', []))
    images.save_record(record)
    job.update(state="done", finished_at=time.time(), similarity_id=record["id"], groups=len(groups), matched_groups=sum(len(g["paths"]) > 1 for g in groups))
    images.save_record(job)


def results(base, items):
    records = images.records(base, "similarity")
    if not records:
        return None
    record = next((r for r in records if r["state"] == "done"), None)
    if not record:
        return None
    return project_results(record, items)


def project_results(record, items):
    indexed = {p["path"]: p for p in items}
    groups = []
    for entry in record["groups"]:
        shown = [p for p in entry["paths"] if p in indexed]
        if not shown:
            continue
        stale = any(p not in indexed or indexed[p]["fingerprint"] != entry["fingerprints"].get(p) for p in entry["paths"])
        groups.append({**entry, "state": "stale" if stale else entry["state"], "visible_paths": shown})
    return {"id": record["id"], "engine": record["engine"], "algorithm": record.get("algorithm"), "threshold": record["threshold"], "groups": groups, "legacy_time_grouping": bool(record.get("time_window") or record.get("creation_window")), **{k: record.get(k) for k in ("scan_limit", "available_count", "scanned_count", "parameters", "skipped_count", "pending_count", "remaining_count", "rule_version", "rule_order", "rule_warnings", "automatic_rescan_count", "new_scan_count", "scale_algorithm")}}


def plan(base, scan_id, group_id):
    record = images.get_record(scan_id, base)
    if record["kind"] != "similarity" or record["state"] != "done":
        raise ValueError("相似分组不存在")
    group = next((g for g in record["groups"] if g["id"] == group_id), None)
    if not group or group["state"] == "confirmed":
        raise ValueError("分组不存在或已经确认")
    for path in group["paths"]:
        if images.fingerprint(images.resolve(base, path, file=True)) != group["fingerprints"][path]:
            raise ValueError("组内图片已变化，请重新分组")
    result = images.plan(base, group["paths"], sort="manual", pattern="first_seq", interval=1, _smart_names=True)
    result.update(similarity_scan_id=scan_id, similarity_group_id=group_id)
    images.save_record(result)
    return result


def batch_plan(base, scan_id, group_ids):
    if not group_ids or len(set(group_ids)) != len(group_ids):
        raise ValueError("请选择不重复的分组")
    latest = next((r for r in images.records(base, "similarity") if r["state"] == "done"), None)
    if not latest or latest["id"] != scan_id:
        raise ValueError("分组结果已更新，请刷新后重试")
    indexed = {g["id"]: g for g in latest["groups"]}
    selected = []
    for gid in group_ids:
        group = indexed.get(gid)
        if not group:
            raise ValueError("分组不存在")
        if group["state"] == "confirmed":
            continue
        if group["state"] != "proposed" or not group["paths"] or group.get("method") not in {"manual","similarity"}:
            raise ValueError("批量确认仅支持有效的手动组或自动组")
        for path in group["paths"]:
            if images.fingerprint(images.resolve(base, path, file=True)) != group["fingerprints"][path]:
                raise ValueError("组内图片已变化，请刷新后重试")
        selected.append(group)
    if not selected:
        raise ValueError("所选分组均已确认")
    file_index = images.selected_index(base, [path for group in selected for path in group['paths']])
    plans = [images.plan(base, group["paths"], sort="manual", pattern="first_seq", interval=1, _persist=False, _indexed=file_index, _smart_names=True) for group in selected]
    items = [item for plan in plans for item in plan["items"]]
    if len({item["source"] for item in items}) != len(items) or len({images.resolve(base, item["destination"]) for item in items}) != len(items):
        raise ValueError("所选组存在重复文件或目标文件名冲突，请调整分组")
    result = plans[0]
    result.update(items=items, groups=len(selected), bytes=sum(p["bytes"] for p in plans), output='原目录内整理（按组保留原名或重命名）', naming_policy='per_group', renamed_count=sum(p['source']!=p['destination'] for p in items),
                  similarity_scan_id=scan_id, similarity_group_ids=[g["id"] for g in selected])
    images.save_record(result)
    return result


def confirm_groups(base, scan_id, group_ids, job):
    job.update(phase=f"校验并整理 {len(group_ids)} 个分组")
    images.save_record(job)
    record = batch_plan(base, scan_id, group_ids)
    images.execute(base, record, job)


def confirmation_changes(base, job_id, paths):
    job = images.get_record(job_id, base)
    if job.get('kind') != 'organize' or job.get('state') != 'done' or not job.get('plan_id'):
        raise ValueError('任务尚未完成，请刷新列表')
    plan = images.get_record(job['plan_id'], base)
    if plan.get('kind') != 'plan' or plan.get('state') != 'done':
        raise ValueError('整理结果已变化，请刷新列表')
    visible = set(paths)
    mappings = {item['source']: item['destination'] for item in plan['items'] if item['source'] in visible}
    unchanged = images.selected_index(base, [p for p in paths if p not in mappings], verify=False)
    changed = images.selected_index(base, list(mappings.values()))
    return {'removed': list(mappings), 'mapping': mappings, 'items': list(changed.values()),
            'similarity': results(base, list(unchanged.values()) + list(changed.values()))}


def applied(base, plan, undo=False):
    if not plan.get("similarity_scan_id"):
        return
    original = images.get_record(plan["similarity_scan_id"], base)
    paths = [p["source" if undo else "destination"] for p in plan["items"]]
    snapshots = {p: images.fingerprint(images.resolve(base, p, file=True)) for p in paths}
    records = list(reversed(images.records(base, "similarity")))
    if not any(r["id"] == original["id"] for r in records):
        records.insert(0, original)
    mapping = {p["destination" if undo else "source"]: p["source" if undo else "destination"] for p in plan["items"]}
    for record in records:
        changed = False
        for group in record["groups"]:
            target = group["id"] in plan.get("similarity_group_ids", [plan.get("similarity_group_id")]) and (not undo or group.get("plan_id") == plan["id"])
            if any(p in mapping for p in group["paths"]):
                if group.get('matches'):
                    group['matches'] = {mapping.get(path,path): {**evidence, **{key: mapping.get(evidence[key],evidence[key]) for key in ('previous','reference') if key in evidence}} for path,evidence in group['matches'].items()}
                group["paths"] = [mapping.get(p, p) for p in group["paths"]]
                group["fingerprints"] = {mapping.get(p, p): snapshots[mapping[p]] if p in mapping else stamp for p, stamp in group["fingerprints"].items()}
                group["first"] = group["paths"][0]
                changed = True
            if target:
                group.update(state="proposed" if undo else "confirmed", plan_id=None if undo else plan["id"])
                changed = True
        if changed:
            images.save_record(record)


def merge(base, paths, scan_id=None):
    if len(paths) < 2 or len(set(paths)) != len(paths):
        raise ValueError("请选择至少两张不重复的图片")
    data = images.library(base)
    indexed = {item["path"]: item for item in data["items"]}
    if any(path not in indexed for path in paths):
        raise ValueError("所选图片已变化或越界，请刷新")
    previous = results(base, data["items"])
    if scan_id and (not previous or previous["id"] != scan_id):
        raise ValueError("分组结果已更新，请刷新后再合并")
    selected = sorted((indexed[path] for path in paths), key=lambda p: (p["date"], images.natural(p["path"])))
    chosen = set(paths)
    groups = []
    for old in (previous or {}).get("groups", []):
        remainder = [p for p in old["paths"] if p not in chosen]
        if not remainder:
            continue
        if any(p not in indexed or indexed[p]["fingerprint"] != old["fingerprints"].get(p) for p in old["paths"]):
            if chosen.intersection(old["paths"]):
                raise ValueError("所选组的文件已变化，请重新分组")
        group = {k: v for k, v in old.items() if k != "visible_paths"}
        if chosen.intersection(old["paths"]):
            first = indexed[remainder[0]]
            group.update(paths=remainder, first=first["path"], name=Path(first["name"]).stem, date=first["date"], fingerprints={p: old["fingerprints"][p] for p in remainder})
        groups.append(group)
    first = selected[0]
    groups.append({"id": uuid.uuid4().hex[:20], "name": Path(first["name"]).stem, "first": first["path"], "paths": [p["path"] for p in selected], "fingerprints": {p["path"]: p["fingerprint"] for p in selected}, "state": "proposed", "method": "manual", "date": first["date"], "min_score": None})
    record = {"id": uuid.uuid4().hex, "kind": "similarity", "root": str(base), "path": "", "recursive": True, "engine": (previous or {}).get("engine", "manual"), "algorithm": (previous or {}).get("algorithm"), "threshold": (previous or {}).get("threshold", .50), "created_at": time.time(), "state": "done", "groups": sorted(groups, key=lambda g: (g["date"], images.natural(g["first"]))), **{k: (previous or {}).get(k) for k in ("scan_limit", "available_count", "scanned_count", "parameters", "skipped_count", "pending_count", "remaining_count", "rule_version", "rule_order", "rule_warnings", "automatic_rescan_count", "new_scan_count")}}
    images.save_record(record)
    return results(base, data["items"])


def remove_paths(base, deleted):
    # One transaction for all affected snapshots, instead of a connection and
    # commit per snapshot. Keep the existing latest-30 history policy.
    with images.database() as db:
        rows=db.execute("SELECT data FROM records WHERE root=? AND kind='similarity' ORDER BY rowid DESC LIMIT 30",(str(base),)).fetchall()
        records=[json.loads(row[0]) for row in rows]
        updates=[]
        for record in reversed(records):
            changed=False;groups=[]
            for group in record['groups']:
                kept=[path for path in group['paths'] if path not in deleted]
                if len(kept)!=len(group['paths']):
                    changed=True
                    if not kept:continue
                    if group['first'] not in kept:group.update(first=kept[0],name=Path(kept[0]).stem)
                    group['paths']=kept
                    group['fingerprints']={path:group['fingerprints'][path] for path in kept}
                groups.append(group)
            if changed:
                record['groups']=groups
                updates.append((json.dumps(record,ensure_ascii=False),record['id'],str(base)))
        db.executemany('UPDATE records SET data=? WHERE id=? AND root=?',updates)
        latest=next((record for record in records if record['state']=='done'),None)
        indexed=[dict(row) for row in db.execute('SELECT path,fingerprint FROM images WHERE root=?',(str(base),))]
    return project_results(latest,indexed) if latest else None
