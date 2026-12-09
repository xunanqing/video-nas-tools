"""Offline confirmed-group experiments. Source media and grouping records are read-only."""
import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import numpy as np
from app import image_tool as images, image_features as features, image_similarity_settings as settings
from calibrate_image_blocks import excluded

OUT=images.BASE.parent/'analysis'/'confirmed-20261205'


def prepare():
    OUT.mkdir(parents=True,exist_ok=True);base=images.root()
    with sqlite3.connect('file:'+images.DB_FILE.as_posix()+'?mode=ro',uri=True) as db:
        db.execute('BEGIN')
        record=json.loads(db.execute("SELECT data FROM records WHERE root=? AND kind='similarity' ORDER BY rowid DESC LIMIT 1",(str(base),)).fetchone()[0])
        actions=[json.loads(row[0]) for row in db.execute('SELECT a.data FROM actions a JOIN records r ON r.id=a.plan_id WHERE r.root=?',(str(base),))]
        cache={(path,fp,signature):np.frombuffer(blob,dtype=np.float32).copy() for path,fp,signature,blob in db.execute('SELECT path,fingerprint,signature,data FROM vectors')}
    links={(a['destination'],a['output_fingerprint']):a for a in actions if a.get('output_fingerprint') and not a.get('undone')}
    groups=[g for g in record['groups'] if g['state']=='confirmed' and not excluded(g)]
    rows=[]
    for gi,group in enumerate(groups):
        for rel in group['paths']:
            path=images.resolve(base,rel,file=True);fp=images.fingerprint(path)
            if fp!=group['fingerprints'][rel]:raise ValueError('Confirmed source changed: '+rel)
            node=(rel,fp);lineage=[];seen=set();old_time=group['date']
            while node not in seen:
                seen.add(node);lineage.append(node)
                if node not in links:break
                action=links[node];old_time=action.get('old_time',old_time);node=(action['source'],action['fingerprint'])
            rows.append(dict(path=rel,fingerprint=fp,group=gi,original_time=old_time,lineage=lineage))
    manifest=dict(snapshot_id=record['id'],root=str(base),parameters=settings.load(),groups=[dict(id=g['id'],first=g['first'],count=len(g['paths']),method=g.get('method')) for g in groups],excluded=[dict(first=g['first'],count=len(g['paths'])) for g in record['groups'] if excluded(g)],rows=rows)
    (OUT/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    values=[];hits=0;start=time.perf_counter()
    for row in rows:
        value=None
        for old,stamp in row['lineage']:
            value=cache.get((str(base/old),stamp,features.signature(3)))
            if value is not None:break
        if value is not None and value.size==3840:hits+=1;value=value.reshape(10,384)
        else:value=features.descriptor(base/row['path'],row['fingerprint'],3,2)
        values.append(value)
    labels=np.array([row['group'] for row in rows]);values=np.array(values)
    np.savez_compressed(OUT/'full-grid3.npz',values=values,labels=labels)
    subset=[]
    for gi in range(len(groups)):
        ix=np.where(labels==gi)[0];subset.extend(ix[np.unique(np.linspace(0,len(ix)-1,min(3,len(ix))).astype(int))].tolist())
    (OUT/'subset.json').write_text(json.dumps(subset),encoding='utf-8')
    print(f'CONFIRMED {len(groups)} groups / {len(rows)} photos; grid3 cache lineage hits={hits}; grid comparison subset={len(subset)}',flush=True)
    for grid in [3,2,4]:
        result=[];cold_start=time.perf_counter()
        for step,index in enumerate(subset):
            row=rows[index]
            result.append(values[index] if grid==3 else features.descriptor(base/row['path'],row['fingerprint'],grid,2))
            if (step+1)%15==0:print(f'GRID {grid} {step+1}/{len(subset)} elapsed={time.perf_counter()-cold_start:.1f}s',flush=True)
        np.savez_compressed(OUT/f'subset-grid{grid}.npz',values=np.array(result),labels=labels[subset],indices=subset)
        print(f'GRID {grid} DONE {time.perf_counter()-cold_start:.2f}s',flush=True)
    print(f'PREPARE DONE {time.perf_counter()-start:.2f}s',flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--prepare',action='store_true');args=parser.parse_args()
    if args.prepare:prepare()
