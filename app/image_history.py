"""Scanned-root history and application-only cleanup. Never edits source media."""
import hashlib
import json
import os
from pathlib import Path
from . import image_tool as images, config


def normalized(value):
    return Path(os.path.normcase(os.path.normpath(value)))


def identity(root):
    return hashlib.sha256(str(normalized(root)).encode()).hexdigest()[:24]


def history():
    current=config.load_settings().get('image_root','')
    seen=set();result=[]
    with images.database() as db:
        rows=db.execute("SELECT root,data FROM records WHERE kind='scan' ORDER BY rowid DESC").fetchall()
    for row in rows:
        record=json.loads(row['data']);key=identity(row['root'])
        if key in seen:continue
        seen.add(key)
        result.append({'id':key,'root':row['root'],'name':Path(row['root']).name or row['root'],
                       'last_scan':record.get('finished_at',record.get('started_at',0)),
                       'scanned':record.get('completed',0),'state':record.get('state'),
                       'active':bool(current and identity(current)==key),'available':Path(row['root']).is_dir()})
    return result


def register_cache(source, target):
    with images.database() as db:
        db.execute('INSERT OR IGNORE INTO image_cache_files VALUES (?,?)',(str(source),str(target)))


def forget(history_id):
    entry=next((item for item in history() if item['id']==history_id),None)
    if entry is None:raise ValueError('目录历史不存在，请刷新')
    base=normalized(entry['root'])
    with images.database() as db:
        roots={row[0] for row in db.execute('SELECT DISTINCT root FROM records UNION SELECT DISTINCT root FROM images')}
        selected={root for root in roots if identity(root)==history_id}
        other=[normalized(root) for root in roots if root not in selected]
        def owned(path):
            value=normalized(path)
            return value.is_relative_to(base) and not any(value.is_relative_to(root) for root in other)
        pairs=set()
        for row in db.execute('SELECT root,path,fingerprint FROM images'):
            if row['root'] in selected:pairs.add((str(Path(row['root'])/row['path']),row['fingerprint']))
        vectors=[tuple(row) for row in db.execute('SELECT DISTINCT path,fingerprint FROM vectors') if owned(row['path'])]
        pairs.update(vectors)
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='image_ocr'").fetchone():
            pairs.update(tuple(row) for row in db.execute('SELECT path,fingerprint FROM image_ocr') if owned(row['path']))
        records=[json.loads(row[0]) for root in selected for row in db.execute('SELECT data FROM records WHERE root=?',(root,))]
        plan_ids={r['id'] for r in records}
        record_roots={r['id']:Path(r['root']) for r in records}
        for record in records:
            if record['kind']=='similarity':
                for group in record.get('groups',[]):
                    pairs.update((str(Path(record['root'])/path),fp) for path,fp in group.get('fingerprints',{}).items())
            if record['kind']=='plan':
                for item in record.get('items',[]):
                    pairs.add((str(Path(record['root'])/item['source']),item['fingerprint']))
        for row in db.execute('SELECT plan_id,data FROM actions'):
            if row['plan_id'] not in plan_ids:continue
            item=json.loads(row['data'])
            pairs.add((str(record_roots[row['plan_id']]/item['source']),item['fingerprint']))
            if item.get('output_fingerprint'):pairs.add((str(record_roots[row['plan_id']]/item['destination']),item['output_fingerprint']))
        registered=[tuple(row) for row in db.execute('SELECT path,file FROM image_cache_files') if owned(row['path'])]
        files={Path(file) for _,file in registered}
        for path,stamp in pairs:
            if not owned(path):continue
            for edge in [640,2048]:
                key=hashlib.sha256(f'{path}|{stamp}|preview-v2|{edge}'.encode()).hexdigest()
                files.add(images.BASE/'thumbnails'/(key+'.jpg'))
            parts=stamp.split(':')
            if len(parts)>=3:
                key=hashlib.sha256(f'{path}|{parts[0]}|{parts[1]}|{parts[2]}'.encode()).hexdigest()
                files.add(images.BASE/'heif_previews'/(key+'.jpg'))
        allowed=[(images.BASE/name).resolve() for name in ['thumbnails','heif_previews']]
        removed=0
        for file in files:
            target=file.resolve()
            if not any(target.is_relative_to(folder) for folder in allowed):
                raise ValueError('缓存路径异常，已停止清理')
            if target.is_file():target.unlink();removed+=1
        # All deletions remain inside this application's cache and database.
        for root in selected:
            db.execute('DELETE FROM actions WHERE plan_id IN (SELECT id FROM records WHERE root=?)',(root,))
            db.execute('DELETE FROM records WHERE root=?',(root,))
            db.execute('DELETE FROM images WHERE root=?',(root,))
        paths={path for path,_ in pairs if owned(path)}|{path for path,_ in registered}
        for path in paths:
            db.execute('DELETE FROM vectors WHERE path=?',(path,))
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='image_ocr'").fetchone():
                db.execute('DELETE FROM image_ocr WHERE path=?',(path,))
            db.execute('DELETE FROM image_cache_files WHERE path=?',(path,))
        # OCR-only entries may not have a vector or an image index anymore.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='image_ocr'").fetchone():
            for row in db.execute('SELECT DISTINCT path FROM image_ocr').fetchall():
                if owned(row[0]):db.execute('DELETE FROM image_ocr WHERE path=?',(row[0],))
    current=config.load_settings().get('image_root','')
    cleared=bool(current and identity(current)==history_id)
    if cleared:config.save_settings({**config.load_settings(),'image_root':''})
    return {'deleted':True,'root':entry['root'],'cleared_current':cleared,'cache_files_removed':removed}
