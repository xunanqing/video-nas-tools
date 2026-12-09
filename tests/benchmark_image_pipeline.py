"""Controlled speed measurements on disposable copies; never writes original media."""
import argparse
import copy
import hashlib
import json
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import numpy as np
from app import image_tool as images, image_metadata as metadata, image_features as features, image_codecs, config, dinov2
from confirmed_parameter_study import OUT


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--metadata-only',action='store_true');args=parser.parse_args()
    manifest=json.loads((OUT/'manifest.json').read_text(encoding='utf-8'));root=Path(manifest['root'])
    chosen=[manifest['rows'][i] for i in [0,len(manifest['rows'])//2,-1]]
    sources=[root/row['path'] for row in chosen]
    original_hashes=[images.file_hash(path) for path in sources]
    result={'samples':[str(path.name) for path in sources],'inference':[],'metadata':[],'plan_index':{}}
    if args.metadata_only:result['inference']=json.loads((OUT/'performance.json').read_text(encoding='utf-8'))['inference']
    session=None if args.metadata_only else dinov2._get_session()
    for grid,batch in ([] if args.metadata_only else [(3,1),(3,2),(3,4),(3,8),(2,2),(4,2)]):
        timings=[]
        for repeat in range(2):
            start=time.perf_counter()
            for path in sources:
                with image_codecs.open_image(path) as image:views=features.views(image,grid)
                for i in range(0,len(views),batch):
                    pixels=np.stack([features.pixels(v) for v in views[i:i+batch]])
                    session.run(None,{session.get_inputs()[0].name:pixels})
            timings.append((time.perf_counter()-start)/len(sources))
        result['inference'].append(dict(grid_size=grid,inference_batch=batch,seconds_per_photo=round(statistics.median(timings),4),repeats=timings))
        print('INFERENCE',result['inference'][-1],flush=True)
    original_run=subprocess.run
    launches=0
    def measured_run(args,**options):
        nonlocal launches
        launches+=1
        return original_run(args,**options)
    def old_two_processes(args,**options):
        if '-execute' not in args:return measured_run(args,**options)
        split=args.index('-execute');prefix=metadata.command()
        first=measured_run(args[:split],**options);second=measured_run(prefix+args[split+1:],**options)
        return subprocess.CompletedProcess(args,first.returncode or second.returncode,first.stdout+second.stdout,first.stderr+second.stderr)
    command=metadata.command()
    with tempfile.TemporaryDirectory(dir='.testdata') as temporary:
        base=Path(temporary).resolve()
        # Simulate old/new end-to-end execute, including backup/hash/publish and index refresh.
        for mode in ['old_two_process_reprobe','new_combined_verified_hint']:
            photo_root=base/mode;photo_root.mkdir();cache_root=base/(mode+'-cache');cache_root.mkdir()
            for path in sources:shutil.copy2(path,photo_root/path.name)
            with patch.object(config,'SETTINGS_FILE',cache_root/'settings.json'),patch.object(images,'DB_FILE',cache_root/'library.sqlite3'),patch.object(images,'BASE',cache_root),patch.object(metadata,'command',return_value=command):
                config.save_settings({'image_root':str(photo_root)})
                plan=images.plan(photo_root,[p.name for p in sources],pattern='first_seq',interval=1)
                if mode.startswith('old'):
                    for item in plan['items']:item.pop('metadata_hint',None)
                before=time.perf_counter()
                launches=0
                publisher=images.copy_exclusive if mode.startswith('old') else images.publish_exclusive
                with patch.object(subprocess,'run',side_effect=old_two_processes if mode.startswith('old') else measured_run),patch.object(images,'publish_exclusive',side_effect=publisher):
                    images.execute(photo_root,plan,images.new_job(photo_root,'organize'))
                result['metadata'].append(dict(mode=mode,photos=len(sources),seconds=round(time.perf_counter()-before,3),process_launches=launches))
                # Read actual output dates; restore the complete bytes using the normal undo path.
                for item in plan['items']:
                    actual=images.metadata(photo_root/item['destination'])
                    if actual['date']!=item['sort_time']:raise AssertionError('Output date mismatch')
                images.undo(photo_root,images.get_record(plan['id'],photo_root),images.new_job(photo_root,'undo'))
                if [images.file_hash(photo_root/p.name) for p in sources]!=original_hashes:raise AssertionError('Copy undo mismatch')
                print('METADATA',result['metadata'][-1],flush=True)
    groups=manifest['groups'][:6]
    snapshot_id=manifest['snapshot_id']
    record=images.get_record(snapshot_id,root)
    selected=[next(g for g in record['groups'] if g['id']==sample['id']) for sample in groups]
    for reused in [False,True]:
        start=time.perf_counter();indexed={p['path']:p for p in images.library(root)['items']} if reused else None
        for group in selected:images.plan(root,group['paths'],pattern='first_seq',sort='manual',interval=1,_persist=False,_indexed=indexed)
        result['plan_index']['shared' if reused else 'repeated']=dict(groups=len(selected),seconds=round(time.perf_counter()-start,4),directory_reads=1 if reused else len(selected))
    if [images.file_hash(path) for path in sources]!=original_hashes:raise AssertionError('Original media changed')
    result['scan_limit_controls']=[dict(scan_limit=limit,meaning='all pending' if limit==0 else f'at most {limit} pending',changes_recognition_formula=False) for limit in [50,100,200,0]]
    (OUT/'performance.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print('PERFORMANCE DONE',flush=True)


if __name__=='__main__':main()
