"""Independent IMAGE_TOOL routes. Importing this module does not load AI/Pillow."""
import asyncio
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from . import config, image_tool as images, image_metadata, vision, image_similarity, image_ocr, image_matching, image_history
from . import image_similarity_settings as similarity_settings
from . import image_migration
from . import nas_browser

router = APIRouter(prefix="/api/images", tags=["IMAGE_TOOL"])
active: asyncio.Task | None = None
thumbnail_slots = asyncio.Semaphore(4)
library_lock = asyncio.Lock()


def current_root():
    try:
        return images.root()
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def idle():
    if active and not active.done():
        raise HTTPException(409, "图片任务正在运行，请完成后再操作")


async def background(job, operation, *args):
    try:
        await asyncio.to_thread(operation, *args)
    except Exception as exc:
        job.update(state="failed", error=str(exc)[:500])
        await asyncio.to_thread(images.save_record, job)
        if job.get("plan_id"):
            record = images.get_record(job["plan_id"], Path(job["root"]))
            if record["state"] in {"running", "undoing"}:
                record.update(state="partial", error=str(exc)[:500])
                images.save_record(record)


def launch(base, kind, operation, *args):
    global active
    idle()
    job = images.new_job(base, kind)
    active = asyncio.create_task(background(job, operation, base, *args, job))
    return job


@router.get("/settings")
async def settings():
    value = config.load_settings().get("image_root", "")
    parameters = similarity_settings.load()
    recovery=None
    if value and not Path(value).is_dir():
        recent=images.records(Path(value).resolve(),'jobs')
        recovery=next((job for job in recent if job['kind']=='migration' and job['state'] in {'failed','interrupted','running'}),None)
    return {"root": value, "configured": bool(value and Path(value).is_dir()),
            "native_folder_picker": sys.platform in {"win32", "darwin"}, "rules": images.rules(),
            "extensions": sorted(images.EXTENSIONS), "scan_limit": parameters["scan_limit"] or None,
            "similarity_parameters": parameters, "similarity_defaults": similarity_settings.defaults(), "metadata_engine": image_metadata.status(), "ocr_engine": image_ocr.status(),
            "migration_target": config.load_settings().get("image_migration_target", ""), "migration_job": recovery,
            "nas_entry":config.load_settings().get('image_nas_entry','')}


@router.get("/similarity-settings")
async def similarity_parameters():
    return {"parameters": similarity_settings.load(), "defaults": similarity_settings.defaults(),
            "rule_version": image_matching.VERSION, "rule_order": image_matching.RULE_ORDER}


@router.put("/similarity-settings")
async def set_similarity_parameters(req: similarity_settings.SimilarityParameters):
    idle()
    return {"parameters": similarity_settings.save(req.model_dump()), "defaults": similarity_settings.defaults()}


class RootRequest(BaseModel):
    root: str


@router.post("/settings")
async def set_root(req: RootRequest):
    idle()
    try:
        folder = config.validate_local_directory(req.root, "图片目录")
        if not folder:
            raise ValueError("请选择图片目录")
        config.save_settings({**config.load_settings(), "image_root": folder})
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return await settings()


class Rule(BaseModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    name: str = Field(min_length=1, max_length=60)
    prompts: list[str] = Field(default_factory=list, max_length=10)
    keywords: list[str] = Field(default_factory=list, max_length=30)
    threshold: float = Field(default=.24, ge=.1, le=.9)


class RuleRequest(BaseModel):
    rules: list[Rule] = Field(min_length=1, max_length=40)


@router.put("/rules")
async def save_rules(req: RuleRequest):
    idle()
    entries = [r.model_dump() for r in req.rules]
    if len({r["id"] for r in entries}) != len(entries) or any(r["id"] == "unclassified" for r in entries):
        raise HTTPException(400, "分组 ID 不可重复，也不可使用 unclassified")
    config.save_settings({**config.load_settings(), "image_rules": entries})
    return {"rules": entries}


@router.get("/library")
async def library(path: str = "", recursive: bool = True):
    try:
        async with library_lock:
            base = current_root()
            data = await asyncio.to_thread(images.library, base, path, recursive)
            data["similarity"] = await asyncio.to_thread(image_similarity.results, base, data["items"])
            return data
    except (ValueError, OSError, ImportError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get('/history')
async def directory_history():
    return {'directories':await asyncio.to_thread(image_history.history)}


@router.delete('/history/{history_id}')
async def forget_directory(history_id: str):
    global active
    idle()
    async def clean():
        async with library_lock:
            acquired=0
            try:
                for _ in range(4):
                    await thumbnail_slots.acquire();acquired+=1
                return await asyncio.to_thread(image_history.forget,history_id)
            finally:
                for _ in range(acquired):thumbnail_slots.release()
    active=asyncio.create_task(clean())
    try:
        return await asyncio.shield(active)
    except (ValueError,OSError) as exc:
        raise HTTPException(400,str(exc)) from exc


@router.get("/thumbnail")
async def thumbnail(path: str):
    try:
        async with thumbnail_slots:
            target = await asyncio.to_thread(images.thumbnail, current_root(), path)
        return FileResponse(target, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
    except (ValueError, OSError, ImportError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/file")
async def original(path: str):
    try:
        target = images.resolve(current_root(), path, file=True)
        return FileResponse(target, content_disposition_type="inline")
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/preview")
async def preview(path: str):
    try:
        async with thumbnail_slots:
            target = await asyncio.to_thread(images.thumbnail, current_root(), path, 2048)
        return FileResponse(target, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
    except (ValueError, OSError, ImportError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/engine")
async def engine():
    return await asyncio.to_thread(image_similarity.status)


class ScanRequest(BaseModel):
    path: str = ""
    recursive: bool = True
    force: bool = False
    threshold: float = Field(default=.50, ge=0, le=1)
    parameters: similarity_settings.SimilarityParameters | None = None


@router.post("/scan")
async def scan(req: ScanRequest):
    global active
    idle()
    base = current_root()
    try:
        images.resolve(base, req.path)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    parameters = req.parameters.model_dump() if req.parameters else similarity_settings.load()
    if "threshold" in req.model_fields_set:
        parameters["threshold"] = req.threshold
    job = images.new_job(base, "scan")
    job.update(parameters=parameters)
    images.save_record(job)
    active = asyncio.create_task(background(job, image_similarity.scan, base, job, req.path, req.recursive, req.force, parameters["threshold"], parameters))
    return job


@router.get("/jobs")
async def jobs():
    base = Path(config.load_settings().get("image_root", "")).resolve()
    values=images.records(base,"jobs")
    # Recover a task interrupted between switching roots and saving its final state.
    import json
    with images.database() as db:
        rows=db.execute("SELECT data FROM records WHERE kind='migration' AND json_extract(data,'$.destination')=? ORDER BY rowid DESC LIMIT 1",(str(base),)).fetchall()
    for row in rows:
        job=json.loads(row[0])
        if job['state'] in {'failed','interrupted','running'} and all(value['id']!=job['id'] for value in values):values.insert(0,job)
    return {"jobs": values}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str):
    try:
        base = Path(config.load_settings().get("image_root", "")).resolve()
        try:
            return images.get_record(job_id, base)
        except ValueError:
            # A completed migration changes the configured root while the UI polls its ID.
            with images.database() as db:
                row=db.execute("SELECT data FROM records WHERE id=? AND kind='migration'",(job_id,)).fetchone()
            import json
            value=json.loads(row[0]) if row else None
            if value and str(base) in {value.get('root'),value.get('destination'),value.get('source_root')}:return value
            raise
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


class MigrationRequest(BaseModel):
    target: str = Field(min_length=1, max_length=2048)


class NasConfig(BaseModel):
    entry: str = Field(min_length=1,max_length=2048)


@router.put('/migration/config')
async def save_nas_config(req: NasConfig):
    idle()
    try:entry=nas_browser.normalize(req.entry)
    except ValueError as exc:raise HTTPException(400,str(exc)) from exc
    config.save_settings({**config.load_settings(),'image_nas_entry':entry})
    return {'nas_entry':entry}


@router.get('/migration/folders')
async def nas_folders(path: str=''):
    entry=config.load_settings().get('image_nas_entry','')
    try:return await asyncio.to_thread(nas_browser.folders,entry,path)
    except (ValueError,OSError) as exc:raise HTTPException(400,str(exc)) from exc


@router.post('/migration/plan')
async def migration_plan(req: MigrationRequest):
    idle()
    try:
        async with library_lock:
            return await asyncio.to_thread(image_migration.plan,current_root(),req.target)
    except (ValueError,OSError) as exc:
        raise HTTPException(400,str(exc)) from exc


@router.post('/migration/{manifest_id}/execute')
async def migration_execute(manifest_id: str):
    global active
    idle();base=current_root()
    try:
        manifest=images.get_record(manifest_id,base)
        if manifest['kind']!='migration_manifest' or manifest['state']!='preview':raise ValueError('请重新预览迁移方案')
    except ValueError as exc:raise HTTPException(400,str(exc)) from exc
    job=images.new_job(base,'migration');job.update(manifest_id=manifest_id,destination=manifest['destination']);images.save_record(job)
    async def move():
        async with library_lock:
            acquired=0
            try:
                for _ in range(4):await thumbnail_slots.acquire();acquired+=1
                await background(job,image_migration.run,base,job,manifest_id)
            finally:
                for _ in range(acquired):thumbnail_slots.release()
    active=asyncio.create_task(move())
    return job


@router.post('/migration/jobs/{job_id}/retry')
async def migration_retry(job_id: str):
    global active
    idle()
    try:
        job=await get_job(job_id);base=Path(job.get('source_root') or job['root'])
        if job['kind']!='migration' or job['state'] not in {'failed','interrupted'}:raise ValueError('没有可继续的迁移任务')
    except ValueError as exc:raise HTTPException(400,str(exc)) from exc
    job.update(state='running',error='');images.save_record(job)
    async def resume():
        async with library_lock:
            acquired=0
            try:
                for _ in range(4):await thumbnail_slots.acquire();acquired+=1
                await background(job,image_migration.run,base,job,job['manifest_id'])
            finally:
                for _ in range(acquired):thumbnail_slots.release()
    active=asyncio.create_task(resume())
    return job


class AssignRequest(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=20000)
    group: str


@router.post("/assign")
async def assign(req: AssignRequest):
    idle()
    try:
        await asyncio.to_thread(images.assign, current_root(), req.paths, req.group)
        return {"updated": len(req.paths)}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


class PlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paths: list[str] = Field(min_length=1, max_length=20000)
    write_exif: bool = True
    write_mtime: bool = True
    start_time: str | None = None
    interval: int = Field(default=60, ge=1, le=86400)
    start_number: int = Field(default=1, ge=1, le=999999)
    sort: str = "date"
    pattern: str = "group_seq"


@router.post("/plans")
async def preview_plan(req: PlanRequest):
    idle()
    try:
        return await asyncio.to_thread(images.plan, current_root(), **req.model_dump())
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/plans")
async def plans():
    return {"plans": images.records(current_root(), "plan")}


@router.get("/plans/{plan_id}")
async def get_plan(plan_id: str):
    try:
        record = images.get_record(plan_id, current_root())
        if record["kind"] != "plan":
            raise ValueError("整理方案不存在")
        return record
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/plans/{plan_id}/execute")
async def execute_plan(plan_id: str):
    idle()
    base = current_root()
    try:
        record = images.get_record(plan_id, base)
        if record["kind"] != "plan" or record["state"] != "preview":
            raise ValueError("方案已经执行或不存在，请重新预览")
        return launch(base, "organize", images.execute, record)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/plans/{plan_id}/undo")
async def undo_plan(plan_id: str):
    idle()
    base = current_root()
    try:
        record = images.get_record(plan_id, base)
        if record["kind"] != "plan" or record["state"] not in {"done", "partial", "interrupted"}:
            raise ValueError("这条记录不能撤销")
        return launch(base, "undo", images.undo, record)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/groups/{scan_id}/{group_id}/plan")
async def group_plan(scan_id: str, group_id: str):
    idle()
    try:
        return await asyncio.to_thread(image_similarity.plan, current_root(), scan_id, group_id)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


class MergeGroupsRequest(BaseModel):
    paths: list[str] = Field(min_length=2, max_length=20000)
    scan_id: str | None = None


class ConfirmGroupsRequest(BaseModel):
    scan_id: str
    group_ids: list[str] = Field(min_length=1, max_length=2000)


@router.post("/groups/confirm")
async def confirm_groups(req: ConfirmGroupsRequest):
    return launch(current_root(), "organize", image_similarity.confirm_groups, req.scan_id, req.group_ids)


class ConfirmationChangesRequest(BaseModel):
    paths: list[str] = Field(max_length=20000)


@router.post('/jobs/{job_id}/changes')
async def confirmation_changes(job_id: str, req: ConfirmationChangesRequest):
    try:
        return await asyncio.to_thread(image_similarity.confirmation_changes, current_root(), job_id, req.paths)
    except (ValueError, OSError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/groups/merge")
async def merge_groups(req: MergeGroupsRequest):
    global active
    idle()
    base = current_root()
    active = asyncio.create_task(asyncio.to_thread(image_similarity.merge, base, req.paths, req.scan_id))
    try:
        return await asyncio.shield(active)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


class TrashImage(BaseModel):
    path: str
    fingerprint: str


class TrashImagesRequest(BaseModel):
    items: list[TrashImage] = Field(min_length=1,max_length=20000)


@router.post("/trash")
async def trash_images(req: TrashImagesRequest):
    global active
    idle()
    base=current_root()
    async def recycle():
        async with library_lock:
            return await asyncio.to_thread(images.trash_images,base,[item.model_dump() for item in req.items])
    active=asyncio.create_task(recycle())
    try:
        return await asyncio.shield(active)
    except (ValueError,OSError) as exc:
        raise HTTPException(400,str(exc)) from exc
