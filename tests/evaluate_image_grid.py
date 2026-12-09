"""Read-only label replay. Writes feature caches and ignored reports, never groups/photos."""
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np
from app import image_tool as images, image_features as features, image_similarity as similarity
from analyze_image_groups import prf, best_threshold


def main():
    out = images.BASE.parent / 'analysis' / 'image-groups-20261204'
    audit = json.loads((out / 'metrics.json').read_text(encoding='utf-8'))
    with sqlite3.connect('file:' + images.DB_FILE.as_posix() + '?mode=ro', uri=True) as db:
        record = json.loads(db.execute('SELECT data FROM records WHERE id=?', (audit['snapshot_id'],)).fetchone()[0])
        indexed = {p:json.loads(data) for p,data in db.execute('SELECT path,data FROM images WHERE root=?', (record['root'],))}
    base = Path(record['root'])
    values, labels, manual, paths = [], [], [], []
    start = time.monotonic()
    for g, group in enumerate(record['groups']):
        for rel in group['paths']:
            path = images.resolve(base, rel, file=True)
            stamp = images.fingerprint(path)
            if stamp != group['fingerprints'][rel]:
                raise ValueError('Label snapshot has changed: ' + rel)
            values.append(features.descriptor(path, stamp))
            labels.append(g); manual.append(group.get('method') == 'manual'); paths.append(rel)
            if len(values) % 10 == 0:
                print(f'{len(values)}/{audit["photos"]} {time.monotonic()-start:.1f}s', flush=True)
    values = np.array(values); labels = np.array(labels); manual = np.array(manual)
    old = np.load(out / 'features.npz')
    if not np.array_equal(old['groups'], labels):
        raise ValueError('Baseline and snapshot order do not agree')
    global_scores, aligned, coverage = zip(*(features.components(value, values) for value in values))
    global_scores, aligned, coverage = map(np.array, (global_scores, aligned, coverage))
    grid = .55 * global_scores + .15 * aligned + .30 * coverage
    a, b = np.triu_indices(len(values), 1)
    same = labels[a] == labels[b]; mask = manual[a] & manual[b]
    report = dict(snapshot_id=record['id'], algorithm=features.ALGORITHM, photos=len(values),
                  seconds=round(time.monotonic()-start, 2), note='Diagnostic pair replay on existing labels; different groups are provisional negatives, not final grouping accuracy.', scores={})
    for name, matrix in [('old_center_crop', old['dino']), ('full_frame_only', global_scores), ('full_plus_grid', grid)]:
        scores = matrix[a, b]
        best, threshold = best_threshold(same, scores)
        report['scores'][name] = dict(thresholds={str(t):prf(same, scores >= t) for t in [.5, .6, .7, .8]},
            manual_only={str(t):prf(same[mask], scores[mask] >= t) for t in [.5, .6, .7, .8]}, best_in_sample=dict(threshold=threshold, **best))
    # Replay the actual head+centroid algorithm without writing a similarity record.
    # Recover equivalent old vectors from their Gram matrix (no old model inference).
    eig, basis = np.linalg.eigh(old['dino'])
    old_values = basis * np.sqrt(np.maximum(eig, 0))[None, :]
    order = sorted(range(len(paths)), key=lambda i:(indexed[paths[i]]['date'], images.natural(paths[i])))
    report['clustering_replay'] = {}
    for name, descriptors in [('old_center_crop', old_values), ('full_plus_grid', values)]:
        heads, centers, sums, assigned, sizes = [], [], [], np.full(len(paths), -1), []
        for i in order:
            value = descriptors[i]
            group, _ = similarity.choose_group(value, np.array(heads), np.array(centers), .5)
            if group is None:
                group = len(heads); heads.append(value.copy()); sums.append(value.copy()); centers.append(value.copy()); sizes.append(0)
            else:
                sums[group] += value; centers[group] = features.normalize(sums[group])
            assigned[i] = group; sizes[group] += 1
        report['clustering_replay'][name] = dict(groups=len(heads), sizes=sizes,
            all_pairs=prf(same, assigned[a] == assigned[b]),
            manual_only=prf(same[mask], (assigned[a] == assigned[b])[mask]))
    np.savez_compressed(out / 'grid_features.npz', descriptors=values, paths=paths, labels=labels,
                        global_scores=global_scores, aligned=aligned, coverage=coverage, grid=grid)
    (out / 'grid_metrics.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)


if __name__ == '__main__':
    main()
