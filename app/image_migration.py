"""Reviewed whole-directory NAS moves with verified copies and a durable retry journal."""
import copy
import os
import shutil
import time
import uuid
from pathlib import Path
from . import image_tool as images, image_similarity, config


def inventory(base):
    files=[];directories=[]
    for folder, dirs, names in os.walk(base, followlinks=False):
        dirs[:]=[name for name in dirs if name.casefold()!=images.OUTPUT.casefold()]
        for name in dirs+names:
            path=Path(folder)/name
            if path.is_symlink() or (hasattr(path,'is_junction') and path.is_junction()):
                raise ValueError('迁移目录含符号链接或目录联接，暂不支持：'+str(path))
        directories.extend((Path(folder)/name).relative_to(base).as_posix() for name in dirs)
        for name in names:
            path=Path(folder)/name
            if not path.is_file():raise ValueError('不支持的文件类型：'+str(path))
            files.append({'path':path.relative_to(base).as_posix(),'fingerprint':images.fingerprint(path),'size':path.stat().st_size})
    return sorted(files,key=lambda p:p['path']), sorted(directories)


def plan(base, target):
    base=base.resolve();parent=Path(target.strip()).expanduser()
    if not parent.is_absolute() or not parent.is_dir():raise ValueError('请选择已挂载且可访问的 NAS 目标父目录')
    parent=parent.resolve();destination=parent/base.name
    if destination==base or destination.is_relative_to(base) or base.is_relative_to(destination):
        raise ValueError('源目录与目标目录不能相同或互相包含')
    if not base.name or images.DB_FILE.resolve().is_relative_to(base):raise ValueError('不能迁移磁盘根目录或包含工具数据库的目录')
    if destination.exists():raise ValueError('目标同名文件夹已存在；请选择其他父目录，不会覆盖已有文件')
    data=images.library(base);result=image_similarity.results(base,data['items'])
    if data['truncated']:raise ValueError('图片数量超过索引上限，请拆分目录后迁移')
    confirmed={p for g in (result or {}).get('groups',[]) if g['state']=='confirmed' for p in g['paths']}
    pending=[p['path'] for p in data['items'] if p['path'] not in confirmed]
    if data['errors']:raise ValueError('目录存在读取失败的图片，请先处理后再迁移')
    if not data['items'] or pending:raise ValueError(f'当前目录还有 {len(pending)} 张未确认图片，全部确认后可整体迁移')
    files,dirs=inventory(base)
    record={'id':uuid.uuid4().hex,'kind':'migration_manifest','root':str(base),'state':'preview','destination':str(destination),
            'parent':str(parent),'files':files,'directories':dirs,'bytes':sum(p['size'] for p in files),'photos':len(data['items']),
            'similarity':result,'items':data['items'],'created_at':time.time()}
    images.save_record(record)
    return summary(record)


def summary(record):
    return {key:record[key] for key in ['id','root','destination','bytes','photos','state']}|{'files':len(record['files'])}


def persist(job, manifest):
    images.save_record(manifest);images.save_record(job)


def finish_records(base, job):
    """Keep destination groups/completion, remove only the migrated source's old work."""
    import json
    with images.database() as db:
        db.execute("DELETE FROM actions WHERE plan_id IN (SELECT id FROM records WHERE root=? AND kind='plan')",(str(base),))
        db.execute("DELETE FROM records WHERE root=?",(str(base),))
        db.execute("INSERT OR REPLACE INTO records VALUES (?,?,?,?)",(job['id'],job['kind'],job['root'],json.dumps(job,ensure_ascii=False)))


def copy_file(source, target, progress=None):
    with source.open('rb') as reader,target.open('xb') as writer:
        while block:=reader.read(4*1024*1024):
            writer.write(block)
            if progress:progress(len(block))
        writer.flush();os.fsync(writer.fileno())
    shutil.copystat(source,target)


def run(base, job, manifest_id):
    manifest=images.get_record(manifest_id,base)
    if manifest['kind']!='migration_manifest':raise ValueError('迁移方案不存在')
    if any(images.OUTPUT.casefold() in {part.casefold() for part in Path(p).parts}
           for p in [e['path'] for e in manifest['files']]+manifest['directories']):
        raise ValueError('旧迁移方案包含 _IMAGE_TOOL，请重新检查迁移范围；未继续移动文件')
    destination=Path(manifest['destination'])
    job.update(destination=str(destination),manifest_id=manifest_id,total=len(manifest['files']),phase='复制并校验文件',completed=0)
    manifest.update(state='running')
    if not manifest.get('owned'):
        data=images.library(base);latest=image_similarity.results(base,data['items'])
        if not latest or latest['id']!=manifest['similarity']['id'] or any(g['state']!='confirmed' for g in latest['groups']):
            raise ValueError('分组结果已变化，请重新检查迁移范围')
        current,dirs=inventory(base)
        if current!=manifest['files'] or dirs!=manifest['directories']:raise ValueError('源目录已变化，请重新预览迁移方案')
        if shutil.disk_usage(destination.parent).free<manifest['bytes']:raise ValueError('NAS 目标空间不足')
        # Exclusive creation: never merge into an unrelated existing folder.
        destination.mkdir();manifest['owned']=True
        persist(job,manifest)
    if destination.is_symlink() or destination.resolve()!=destination:raise ValueError('目标目录已被替换或指向其他目录')
    for relative in manifest['directories']:
        path=destination/relative
        if path.exists() and (path.is_symlink() or not path.is_dir() or path.resolve()!=path):raise ValueError('目标子目录被替换：'+relative)
        path.mkdir(parents=True,exist_ok=True)
    transferred=0;last_report=time.monotonic()
    for index,entry in enumerate(manifest['files']):
        source=base/entry['path'];target=destination/entry['path']
        job['current']=entry['path']
        if target.is_symlink() or target.resolve()!=target:raise ValueError('目标文件路径被替换：'+entry['path'])
        if not entry.get('sha256'):
            if images.fingerprint(source)!=entry['fingerprint']:raise ValueError('源文件已变化：'+entry['path'])
            entry['sha256']=images.file_hash(source);persist(job,manifest)
        if target.exists():
            if images.file_hash(target)!=entry['sha256']:raise ValueError('目标文件冲突或校验失败，保留本地原件：'+entry['path'])
        else:
            if images.fingerprint(source)!=entry['fingerprint']:raise ValueError('源文件已变化：'+entry['path'])
            temporary=target.with_name('.'+target.name+'.'+manifest['id']+'.part')
            # This task owns only its uniquely named staging file.
            temporary.unlink(missing_ok=True)
            copied=0
            def progress(size):
                nonlocal copied,last_report
                copied+=size
                if time.monotonic()-last_report>=1:
                    job['transferred_bytes']=transferred+copied;images.save_record(job);last_report=time.monotonic()
            copy_file(source,temporary,progress)
            if images.file_hash(temporary)!=entry['sha256']:raise ValueError('NAS 副本校验失败，本地原件未删除：'+entry['path'])
            # Link publishes exclusively on local/SMB filesystems; unsupported links fall back to exclusive copy.
            try:os.link(temporary,target)
            except FileExistsError:raise ValueError('目标文件已存在，未覆盖：'+entry['path'])
            except OSError:
                copy_file(temporary,target)
            temporary.unlink()
            if images.file_hash(target)!=entry['sha256']:raise ValueError('NAS 最终文件校验失败：'+entry['path'])
        transferred+=entry['size'];job.update(completed=index+1,transferred_bytes=transferred);persist(job,manifest)
    # Recheck the entire source inventory and all copies before deleting any local original.
    expected={e['path']:e for e in manifest['files']}
    current,_=inventory(base)
    if any(e['path'] not in expected or e['fingerprint']!=expected[e['path']]['fingerprint'] for e in current):
        raise ValueError('源目录出现新增或变化文件，停止清理；NAS 副本和本地文件均保留')
    for entry in manifest['files']:
        if images.file_hash(destination/entry['path'])!=entry['sha256']:raise ValueError('NAS 文件复核失败，停止清理：'+entry['path'])
        source=base/entry['path']
        if source.exists() and images.file_hash(source)!=entry['sha256']:raise ValueError('本地文件内容已变化，停止清理：'+entry['path'])
        if not source.exists() and not manifest.get('deleting'):raise ValueError('本地文件意外缺失，停止清理：'+entry['path'])
    manifest['deleting']=True;job.update(phase='副本已校验，清理本地原件',completed=0);persist(job,manifest)
    for index,entry in enumerate(manifest['files']):
        source=base/entry['path'];target=destination/entry['path']
        if source.exists():
            if images.fingerprint(source)!=entry['fingerprint'] or images.file_hash(target)!=entry['sha256']:
                raise ValueError('文件状态已变化，停止清理：'+entry['path'])
            source.unlink()
        job.update(completed=index+1,current=entry['path']);persist(job,manifest)
    # Restore directory timestamps after all file writes, including ancillary files.
    for relative in sorted(manifest['directories'],key=lambda p:p.count('/'),reverse=True):
        source=base/relative
        if source.is_dir():shutil.copystat(source,destination/relative)
    if base.exists():shutil.copystat(base,destination)
    migrated=copy.deepcopy(manifest['similarity']);migrated.update(id=uuid.uuid4().hex,root=str(destination),kind='similarity',state='done',created_at=time.time())
    by_path={p['path']:p for p in manifest['items']}
    for entry in manifest['files']:
        if entry['path'] in by_path:
            item=by_path[entry['path']];stamp=images.fingerprint(destination/entry['path']);item['fingerprint']=stamp
            images.put_image(destination,entry['path'],stamp,item)
    for group in migrated['groups']:group['fingerprints']={p:by_path[p]['fingerprint'] for p in group['paths'] if p in by_path}
    images.save_record(migrated)
    history=images.new_job(destination,'scan');history.update(state='done',completed=manifest['photos'],total=manifest['photos'],finished_at=time.time(),similarity_id=migrated['id']);images.save_record(history)
    # Remove empty directories only. Unexpected new files keep the source directory intact.
    for relative in sorted(manifest['directories'],key=lambda p:p.count('/'),reverse=True):
        try:(base/relative).rmdir()
        except OSError:pass
    # Keep the empty source root available until configuration is safely published.
    config.save_settings({**config.load_settings(),'image_root':str(destination),'image_migration_target':manifest['parent']})
    manifest['state']='done';job.update(state='done',finished_at=time.time(),phase='迁移完成',root=str(destination),source_root=str(base))
    finish_records(base,job)
    try:base.rmdir()
    except OSError:
        remaining,_=inventory(base)
        if remaining:
            job['warning']='迁移文件已完成；源目录仍有新增文件或无法移除的空目录，已保留。';images.save_record(job)
