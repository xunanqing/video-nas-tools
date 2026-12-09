import asyncio
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from app import config, image_tool as images, image_api, image_metadata


class ImageToolTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name).resolve();self.root=self.base/'photos';self.root.mkdir()
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        for module,field,value in [(config,'SETTINGS_FILE',self.base/'settings.json'),(images,'DB_FILE',self.base/'images.sqlite3'),(images,'BASE',self.base/'cache')]:
            self.stack.enter_context(patch.object(module,field,value))
        config.save_settings({'root':str(self.base/'videos'),'image_root':str(self.root)})

    def photo(self,name,color='orange',**kwargs):
        path=self.root/name;path.parent.mkdir(parents=True,exist_ok=True)
        Image.new('RGB',(80,50),color).save(path,**kwargs)
        os.utime(path,(1700000000,1700000000))
        return path

    def test_exclusive_publish_and_copy_fallback(self):
        source=self.root/'prepared';target=self.root/'published';source.write_bytes(b'prepared')
        images.publish_exclusive(source,target)
        self.assertEqual(target.read_bytes(),b'prepared');self.assertFalse(source.exists())
        source.write_bytes(b'other')
        with self.assertRaises(FileExistsError):images.publish_exclusive(source,target)
        self.assertEqual(target.read_bytes(),b'prepared');self.assertEqual(source.read_bytes(),b'other')
        target.unlink()
        with patch.object(os,'link',side_effect=OSError('unsupported')):images.publish_exclusive(source,target)
        self.assertEqual(target.read_bytes(),b'other');self.assertTrue(source.exists())

    def test_copy_hash_matches_persisted_backup_and_never_overwrites(self):
        source=self.root/'original';target=self.root/'backup'
        source.write_bytes(b'photo data' * 200000)
        digest=images.copy_exclusive(source,target,digest=True)
        self.assertEqual(digest,images.file_hash(target))
        self.assertEqual(source.read_bytes(),target.read_bytes())
        with self.assertRaises(FileExistsError):images.copy_exclusive(source,target,digest=True)

    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool integration')
    def test_confirmation_reuses_two_exif_processes_and_one_database_connection(self):
        for name in ['IMG_1.jpg','IMG_2.jpg','IMG_3.jpg']:self.photo(name)
        plan=images.plan(self.root,['IMG_1.jpg','IMG_2.jpg','IMG_3.jpg'],pattern='first_seq',_smart_names=True)
        job=images.new_job(self.root,'organize')
        import subprocess
        with patch.object(subprocess,'Popen',wraps=subprocess.Popen) as processes, patch.object(images.sqlite3,'connect',wraps=images.sqlite3.connect) as connections:
            images.execute(self.root,plan,job)
        self.assertEqual(processes.call_count,2)
        self.assertEqual(connections.call_count,1)
        for item in plan['items']:
            self.assertEqual(images.metadata(self.root/item['destination'])['date'],item['sort_time'])

    def test_parallel_preparation_failure_only_publishes_in_order_and_is_undoable(self):
        import threading
        paths=['first.jpg','second.jpg']
        original={name:self.photo(name).read_bytes() for name in paths}
        plan=images.plan(self.root,paths,sort='manual',pattern='first_seq',write_exif=False)
        barrier=threading.Barrier(2,timeout=5)
        prepare=images._prepare_image
        def controlled(*args):
            barrier.wait()
            result=prepare(*args)
            if args[2]==1:raise ValueError('second preparation failed')
            return result
        publishing=[];publish=images.publish_exclusive
        def observed(*args):
            publishing.append(threading.current_thread().name)
            return publish(*args)
        with patch.object(images,'_prepare_image',side_effect=controlled),patch.object(images,'publish_exclusive',side_effect=observed):
            with self.assertRaisesRegex(ValueError,'second preparation failed'):
                images.execute(self.root,plan,images.new_job(self.root,'organize'))
        self.assertEqual(publishing,[threading.current_thread().name])
        self.assertEqual((self.root/'second.jpg').read_bytes(),original['second.jpg'])
        self.assertFalse(list(self.root.glob('.__image_tool_*')))
        stored=images.get_record(plan['id'],self.root)
        self.assertEqual(stored['state'],'partial')
        self.assertEqual(len(stored['applied']),1)
        images.undo(self.root,stored,images.new_job(self.root,'undo'))
        self.assertEqual(original,{name:(self.root/name).read_bytes() for name in paths})

    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool integration')
    def test_disguised_heic_confirmation_writes_correct_working_extension_without_extra_copy(self):
        from pillow_heif import register_heif_opener
        register_heif_opener()
        source=self.root/'hidden.JPG'
        Image.new('RGB',(80,50),'teal').save(source,format='HEIF')
        original=source.read_bytes()
        plan=images.plan(self.root,['hidden.JPG'],pattern='first_seq',_smart_names=True)
        with patch.object(image_metadata,'_write',wraps=image_metadata._write) as writer,patch.object(image_metadata.shutil,'copyfileobj',wraps=shutil.copyfileobj) as copier:
            images.execute(self.root,plan,images.new_job(self.root,'organize'))
        self.assertEqual(writer.call_args.args[0].suffix,'.heic')
        self.assertEqual(copier.call_count,1,'Only backup-to-work copy; no HEIC alias copy')
        self.assertEqual(source.name,'hidden.JPG')
        self.assertEqual(images.metadata(source)['date'],plan['items'][0]['sort_time'])
        images.undo(self.root,images.get_record(plan['id'],self.root),images.new_job(self.root,'undo'))
        self.assertEqual(source.read_bytes(),original)

    def test_final_index_failure_preserves_written_journal_and_exact_undo(self):
        source=self.photo('recover.jpg');original=source.read_bytes()
        plan=images.plan(self.root,['recover.jpg'],pattern='first_seq',write_exif=False)
        job=images.new_job(self.root,'organize')
        with patch.object(images,'reindex',side_effect=RuntimeError('index failed')):
            with self.assertRaisesRegex(RuntimeError,'index failed'):images.execute(self.root,plan,job)
        stored=images.get_record(plan['id'],self.root)
        self.assertEqual(stored['state'],'partial')
        self.assertEqual(stored['applied'][0]['stage'],'written')
        self.assertIsNone(getattr(images._database_local,'connection',None))
        images.undo(self.root,stored,images.new_job(self.root,'undo'))
        self.assertEqual(source.read_bytes(),original)

    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool integration')
    def test_exif_batch_drains_errors_and_supports_following_requests(self):
        invalid=self.root/'bad.jpg';invalid.write_bytes(b'not a photo')
        valid=self.photo('good.jpg')
        session=None
        with image_metadata.batch():
            with self.assertRaisesRegex(ValueError,'元数据写入失败'):
                image_metadata.write(invalid,datetime(2024,1,2),'bad','group')
            session=image_metadata._local.batch['session']
            image_metadata.write(valid,datetime(2024,1,2),'good','group')
        self.assertIsNotNone(session.process.poll())
        self.assertEqual(images.metadata(valid)['date'],'2024-01-02T00:00:00')

    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool integration')
    def test_exif_timeout_keeps_original_and_closes_batch_process(self):
        source=self.photo('timeout.jpg');original=source.read_bytes()
        plan=images.plan(self.root,['timeout.jpg'],pattern='first_seq')
        sessions=[];factory=image_metadata.ExifSession
        def create():
            session=factory();sessions.append(session);return session
        with patch.object(image_metadata,'ExifSession',side_effect=create), patch.object(image_metadata.queue.Queue,'get',side_effect=image_metadata.queue.Empty):
            with self.assertRaises(TimeoutError):images.execute(self.root,plan,images.new_job(self.root,'organize'))
        self.assertEqual(source.read_bytes(),original)
        self.assertIsNotNone(sessions[0].process.poll())
        self.assertEqual(images.get_record(plan['id'],self.root)['state'],'partial')
        self.assertFalse(list(self.root.glob('.__image_tool_*')))

    def test_root_is_independent_and_paths_cannot_escape(self):
        self.photo('one.jpg')
        self.assertEqual(images.root(),self.root)
        asyncio.run(image_api.set_root(image_api.RootRequest(root=str(self.root))))
        self.assertEqual(config.load_settings()['root'],str(self.base/'videos'))
        for relative in ['../outside.jpg',str(self.root/'one.jpg')]:
            with self.assertRaises(ValueError):images.resolve(self.root,relative,file=True)

    def test_smart_group_names_keep_single_numbered_and_rename_mixed_templates(self):
        for name in ['Loose.JPG','IMG_7001.JPG','IMG_7003.png','OTHER_7004.jpg']:
            self.photo(name)
        for paths,policy in [(['Loose.JPG'],'keep_single'),(['IMG_7003.png','IMG_7001.JPG'],'keep_numbered'),
                             (['IMG_7001.JPG','OTHER_7004.jpg'],'rename')]:
            with self.subTest(paths=paths):
                plan=images.plan(self.root,paths,sort='manual',pattern='first_seq',_smart_names=True,_persist=False)
                self.assertEqual(plan['naming_policy'],policy)
                if policy!='rename':self.assertEqual([p['destination'] for p in plan['items']],paths)
                else:self.assertTrue(all(p['source']!=p['destination'] for p in plan['items']))
        self.photo('IMG_7001.png')
        plan=images.plan(self.root,['IMG_7001.JPG','IMG_7001.png'],pattern='first_seq',_smart_names=True,_persist=False)
        self.assertEqual(plan['naming_policy'],'rename','Repeated numeric identifiers do not form an ordered series')

    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool integration')
    def test_numbered_group_keeps_original_names_and_supports_exact_undo(self):
        paths=['IMG_7001.JPG','IMG_7003.png']
        for name in paths:self.photo(name)
        original={name:images.file_hash(self.root/name) for name in paths}
        plan=images.plan(self.root,paths,sort='manual',pattern='first_seq',_smart_names=True,interval=1)
        images.execute(self.root,plan,images.new_job(self.root,'organize'))
        self.assertEqual({p.name for p in self.root.iterdir() if p.is_file()},set(paths))
        for item in plan['items']:
            self.assertEqual(images.metadata(self.root/item['source'])['date'],item['sort_time'])
        images.undo(self.root,images.get_record(plan['id'],self.root),images.new_job(self.root,'undo'))
        self.assertEqual(original,{name:images.file_hash(self.root/name) for name in paths})

    def test_library_orientation_corruption_and_backup_exclusion(self):
        exif=Image.Exif();exif[274]=6;exif[306]='2020:03:04 12:30:00'
        self.photo('rotate.jpg',exif=exif)
        self.photo('_IMAGE_TOOL/backups/hidden.jpg')
        self.photo('sub/nested.png')
        (self.root/'broken.jpg').write_bytes(b'broken')
        result=images.library(self.root)
        self.assertEqual({p['path'] for p in result['items']},{'rotate.jpg','sub/nested.png'})
        item=next(p for p in result['items'] if p['name']=='rotate.jpg')
        self.assertEqual((item['width'],item['height']),(50,80))
        self.assertEqual(item['date'],'2020-03-04T12:30:00')
        self.assertEqual(len(result['errors']),1)
        self.assertEqual(len(images.library(self.root,recursive=False)['items']),1)
        with self.assertRaises(ValueError):images.plan(self.root,['_IMAGE_TOOL/backups/hidden.jpg'])

    def test_heic_preview_metadata_and_original_are_preserved(self):
        from pillow_heif import register_heif_opener
        from app.image_codecs import open_image
        register_heif_opener()
        path=self.root/'portrait.HEIC'
        Image.new('RGB',(900,1500),'#5ba6ad').save(path,format='HEIF',quality=90)
        original=path.read_bytes()
        item=images.library(self.root)['items'][0]
        self.assertEqual((item['width'],item['height']),(900,1500))
        small=images.thumbnail(self.root,path.name)
        large=images.thumbnail(self.root,path.name,2048)
        with Image.open(small) as im:self.assertEqual(im.size,(384,640));self.assertEqual(im.format,'JPEG')
        with Image.open(large) as im:self.assertEqual(im.size,(900,1500))
        self.assertEqual(path.read_bytes(),original)
        if image_metadata.status()['ready']:
            with open_image(path) as im:before=im.convert('RGB').tobytes()
            image_metadata.write(path,datetime(2024,1,2,3,4,5),'HEIC preview',['test'])
            with open_image(path) as im:self.assertEqual(im.convert('RGB').tobytes(),before)

    def test_heif_compatibility_cache_and_misnamed_jpeg(self):
        import io
        from app import image_codecs
        path=self.root/'actually_heif.JPG'
        original=b'\0\0\0\x18ftypheic'+b'\0'*20
        path.write_bytes(original)
        self.assertTrue(image_codecs.is_heif(path))
        encoded=io.BytesIO();Image.new('RGB',(100,60),'teal').save(encoded,format='JPEG')
        with patch.object(config,'DATA_DIR',self.base), patch.object(image_codecs.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=encoded.getvalue(),stderr=b'')) as decode:
            for _ in range(2):
                with image_codecs.open_image(path) as preview:self.assertEqual(preview.size,(100,60))
            self.assertEqual(decode.call_count,1)
        headers={'ImageWidth':100,'ImageHeight':60,'DateTimeOriginal':'2024:01:02 12:30:00','Orientation':6}
        with patch.object(images,'compatible_metadata',return_value=headers):
            item=images.metadata(path)
        self.assertEqual((item['width'],item['height']),(60,100))
        self.assertEqual(item['date_source'],'EXIF 拍摄时间')
        self.assertEqual(path.read_bytes(),original)

    def test_unsupported_heif_headers_are_batched_and_cached(self):
        for i in range(45):(self.root/f'grid_{i}.heic').write_bytes(b'not a Pillow-readable HEIF')
        def headers(paths):
            return {str(p.resolve()):{'ImageWidth':100,'ImageHeight':200,'DateTimeOriginal':'2024:01:02 12:30:00'} for p in paths}
        with patch.object(images,'compatible_metadata_batch',side_effect=headers) as batches:
            result=images.library(self.root)
            self.assertEqual(len(result['items']),45)
            self.assertEqual(result['errors'],[])
            self.assertEqual([len(call.args[0]) for call in batches.call_args_list],[40,5])
            self.assertEqual(len(images.library(self.root)['items']),45)
            self.assertEqual(batches.call_count,2,'Repeated listing reuses cached metadata')

    def test_chronological_scan_and_conservative_sequence_grouping(self):
        # Filenames deliberately disagree with capture order.
        for name,date in [('a_late.jpg','2024:01:02 12:00:30'),('z_early.jpg','2024:01:02 12:00:00')]:
            exif=Image.Exif();exif[306]=date;self.photo(name,exif=exif)
        self.assertEqual([p['name'] for p in images.library(self.root)['items']],['z_early.jpg','a_late.jpg'])
        visited=[]
        with patch.object(images.vision,'get_engine',side_effect=RuntimeError('no AI')), patch.object(images,'put_image',side_effect=lambda base,rel,*args:visited.append(rel)):
            images.scan(self.root,images.new_job(self.root,'scan'),'',True)
        self.assertEqual(visited,['z_early.jpg','a_late.jpg'])
        previous={'path':'z_early.jpg','date':'2024-01-02T12:00:00','date_source':'EXIF 拍摄时间','group':'nature'}
        item={'path':'a_late.jpg','date':'2024-01-02T12:00:30','date_source':'EXIF 拍摄时间','tags':[{'id':'city','score':.28,'source':'clip'},{'id':'nature','score':.27,'source':'clip'}]}
        self.assertEqual(images.sequence_group(item,previous,.96),('nature','z_early.jpg'))
        for changed,similarity in [({},.7),({'date':'2024-01-03T12:00:00'},.96),({'path':'other/a.jpg'},.96),({'date_source':'文件修改时间'},.96),({'tags':[{'id':'city','score':.4,'source':'clip'},{'id':'nature','score':.27,'source':'clip'}]},.96)]:
            self.assertEqual(images.sequence_group({**item,**changed},previous,similarity),('city',None))
        self.assertEqual(images.sequence_group({**item,'manual_group':'city'},previous,.99),('city',None))

    def test_plan_is_read_only_and_name_order_is_natural(self):
        for name in ['img10.jpg','img2.jpg']:self.photo(name)
        before={p.name:p.read_bytes() for p in self.root.glob('*.jpg')}
        result=images.plan(self.root,list(before),sort='name',write_exif=False,write_mtime=False,start_number=8)
        self.assertEqual([p['source'] for p in result['items']],['img2.jpg','img10.jpg'])
        self.assertIn('00008',result['items'][0]['destination'])
        self.assertEqual({p.name:p.read_bytes() for p in self.root.glob('*.jpg')},before)
        self.assertFalse((self.root/images.OUTPUT).exists())

    def test_collision_or_source_change_blocks_whole_execution(self):
        self.photo('a.jpg');self.photo('b.jpg')
        plan=images.plan(self.root,['a.jpg','b.jpg'],write_exif=False)
        target=self.root/plan['items'][1]['destination'];target.write_bytes(b'occupied')
        with self.assertRaises(ValueError):images.execute(self.root,plan,images.new_job(self.root,'organize'))
        self.assertEqual(target.read_bytes(),b'occupied')
        self.assertTrue((self.root/'a.jpg').exists());self.assertTrue((self.root/'b.jpg').exists())
        self.assertFalse((self.root/images.OUTPUT).exists())

    def test_rename_and_mtime_can_be_reversed_exactly(self):
        source=self.photo('original.jpg');original=source.read_bytes();mtime=source.stat().st_mtime_ns
        plan=images.plan(self.root,['original.jpg'],write_exif=False,start_time='2024-05-06T07:08:09')
        images.execute(self.root,plan,images.new_job(self.root,'organize'))
        target=self.root/plan['items'][0]['destination']
        self.assertFalse(source.exists());self.assertEqual(target.read_bytes(),original)
        self.assertEqual(int(target.stat().st_mtime),int(datetime(2024,5,6,7,8,9).timestamp()))
        plan=images.get_record(plan["id"],self.root)
        recycle=self.base/'trash';recycle.mkdir()
        with patch('send2trash.send2trash',side_effect=lambda p:shutil.move(p,recycle/Path(p).name)):
            images.undo(self.root,plan,images.new_job(self.root,'undo'))
        self.assertEqual(source.read_bytes(),original);self.assertEqual(source.stat().st_mtime_ns,mtime)
        self.assertFalse(target.exists());self.assertEqual(plan['state'],'undone')
        self.assertTrue(images.get_record(plan['id'],self.root)['applied'][0]['undone'])

    def test_undo_rejects_new_user_edits(self):
        source=self.photo('original.jpg')
        plan=images.plan(self.root,['original.jpg'],write_exif=False)
        images.execute(self.root,plan,images.new_job(self.root,'organize'))
        target=self.root/plan['items'][0]['destination'];target.write_bytes(b'user edit')
        with self.assertRaises(ValueError):images.undo(self.root,plan,images.new_job(self.root,'undo'))
        self.assertEqual(target.read_bytes(),b'user edit');self.assertFalse(source.exists())

    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool optional integration')
    def test_real_exif_write_preserves_pixels_and_complete_original_backup(self):
        exif=Image.Exif();exif[271]='Test Camera';exif[306]='2021:01:02 03:04:05'
        source=self.photo('原图.jpg',exif=exif)
        original=source.read_bytes()
        with Image.open(source) as picture:pixel_hash=hashlib.sha256(picture.tobytes()).hexdigest()
        plan=images.plan(self.root,['原图.jpg'],start_time='2025-04-03T02:01:00')
        images.execute(self.root,plan,images.new_job(self.root,'organize'))
        target=self.root/plan['items'][0]['destination']
        with Image.open(target) as picture:
            self.assertEqual(hashlib.sha256(picture.tobytes()).hexdigest(),pixel_hash)
            self.assertEqual(picture.getexif()[271],'Test Camera')
            self.assertEqual(picture.getexif().get_ifd(34665)[36867],'2025:04:03 02:01:00')
        self.assertEqual((self.root/plan['applied'][0]['backup']).read_bytes(),original)
        self.assertEqual(images.metadata(target)['date'],'2025-04-03T02:01:00')

    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool integration')
    def test_verified_write_indexes_hint_without_reopening_photo(self):
        source=self.photo('hint.jpg')
        plan=images.plan(self.root,['hint.jpg'],start_time='2024-02-03T04:05:06')
        with patch.object(images,'metadata',side_effect=AssertionError('Unexpected per-file metadata probe')):
            images.execute(self.root,plan,images.new_job(self.root,'organize'))
        item=images.library(self.root)['items'][0]
        self.assertEqual(item['date'],'2024-02-03T04:05:06')
        self.assertEqual(item['size'],(self.root/item['path']).stat().st_size)
        actual=images.metadata(self.root/item['path'])
        self.assertEqual((item['width'],item['height'],item['date']),(actual['width'],actual['height'],actual['date']))

    def test_mtime_only_hint_preserves_existing_capture_date(self):
        exif=Image.Exif();exif[306]='2021:01:02 03:04:05'
        self.photo('capture.jpg',exif=exif)
        plan=images.plan(self.root,['capture.jpg'],write_exif=False,start_time='2025-04-03T02:01:00')
        images.execute(self.root,plan,images.new_job(self.root,'organize'))
        self.assertEqual(images.library(self.root)['items'][0]['date'],'2021-01-02T03:04:05')

    def test_classifier_uses_real_image_pipeline_and_reuses_cached_analysis(self):
        import numpy as np
        self.photo('海边2.jpg');self.photo('other.jpg')
        entries=[{'id':'nature','name':'自然风景','prompts':['landscape'],'keywords':['海边'],'threshold':.24},
                 {'id':'food','name':'美食','prompts':['food'],'keywords':[],'threshold':.24}]
        config.save_settings({**config.load_settings(),'image_rules':entries})
        calls=[]
        def encode(raw,count):calls.append(count);return np.array([[1.,0.]],dtype=np.float32)
        engine=SimpleNamespace(signature='test-model',image_embeddings=encode,text_embeddings=lambda texts:np.array([[1.,0.] if texts[0]=='landscape' else [0.,1.]],dtype=np.float32))
        with patch.object(images.vision,'get_engine',return_value=engine):
            first=images.new_job(self.root,'scan');images.scan(self.root,first,'',True)
            self.assertEqual(first['state'],'done');self.assertEqual(len(calls),2)
            second=images.new_job(self.root,'scan');images.scan(self.root,second,'',True)
            self.assertEqual(second['cached'],2);self.assertEqual(len(calls),2)
        self.assertTrue(all(p['group']=='nature' for p in images.library(self.root)['items']))
        images.assign(self.root,['other.jpg'],'food')
        self.assertEqual(next(p for p in images.library(self.root)['items'] if p['path']=='other.jpg')['group'],'food')

    def test_job_status_survives_restart_and_is_marked_interrupted(self):
        job=images.new_job(self.root,'scan');job['completed']=7;images.save_record(job)
        images.recover_jobs()
        result=images.get_record(job['id'],self.root)
        self.assertEqual(result['state'],'interrupted');self.assertEqual(result['completed'],7)
        with self.assertRaises(ValueError):images.get_record(job['id'],self.base/'other')

    def test_incremental_journal_recovers_an_interrupted_file_operation(self):
        source=self.photo('original.jpg')
        plan=images.plan(self.root,['original.jpg'],write_exif=False)
        plan['state']='running';images.save_record(plan)
        item=plan['items'][0];target=self.root/item['destination']
        backup_rel=f"{plan['backup_directory']}/original.jpg"
        backup=self.root/backup_rel
        images.copy_exclusive(source,backup);images.copy_exclusive(source,target)
        entry={**item,'stage':'prepared','backup':backup_rel,'original_hash':images.file_hash(backup),'prepared_hash':images.file_hash(target)}
        images.save_action(plan,entry)
        images.recover_jobs()
        restored=images.get_record(plan['id'],self.root)
        self.assertEqual(restored['state'],'interrupted')
        self.assertEqual(restored['applied'][0]['stage'],'written')
        self.assertEqual(restored['applied'][0]['output_fingerprint'],images.fingerprint(target))

    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool optional integration')
    def test_metadata_keeps_existing_keywords_and_repeated_writes_work(self):
        import subprocess
        path=self.photo('keywords.jpg')
        moment=datetime(2024,1,2,3,4,5)
        image_metadata.write(path,moment,'original','existing tag')
        image_metadata.write(path,moment,'sorted title','new group')
        image_metadata.write(path,moment,'sorted title','new group')
        result=subprocess.run(image_metadata.command()+['-j','-XMP:Subject',path.as_posix()],capture_output=True,check=True,encoding='utf-8',creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        keywords=json.loads(result.stdout)[0]['Subject']
        self.assertEqual(set(keywords),{'existing tag','new group'})
        self.assertEqual(len(keywords),2)

    def test_changed_original_is_not_modified_by_an_old_plan(self):
        source=self.photo('original.jpg')
        plan=images.plan(self.root,['original.jpg'],write_exif=False)
        source.write_bytes(b'new user content')
        with self.assertRaises(ValueError):images.execute(self.root,plan,images.new_job(self.root,'organize'))
        self.assertEqual(source.read_bytes(),b'new user content')
        self.assertFalse((self.root/images.OUTPUT).exists())


    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool integration')
    def test_heic_disguised_as_jpg_writes_exif_without_reencoding(self):
        from pillow_heif import register_heif_opener
        from app.image_codecs import open_image
        register_heif_opener()
        path=self.root/'disguised.JPG'
        Image.new('RGB',(90,60),'teal').save(path,format='HEIF',quality=90)
        with open_image(path) as picture:before=picture.convert('RGB').tobytes()
        image_metadata.write(path,datetime(2024,1,2,3,4,5),'new title','group')
        with open_image(path) as picture:
            self.assertEqual(picture.convert('RGB').tobytes(),before)
            self.assertEqual(picture.getexif().get_ifd(34665)[36867],'2024:01:02 03:04:05')
        self.assertFalse(list(self.root.glob('.__image_tool_metadata_*')))

    def test_misnamed_heic_failure_keeps_original_and_cleans_staging(self):
        from pillow_heif import register_heif_opener
        register_heif_opener()
        path=self.root/'disguised.JPG';Image.new('RGB',(90,60),'teal').save(path,format='HEIF')
        before=path.read_bytes()
        with patch.object(image_metadata,'_write',side_effect=ValueError('write failed')) as write:
            with self.assertRaises(ValueError):image_metadata.write(path,datetime(2024,1,2),'title','group')
        self.assertEqual(write.call_args.args[0].suffix,'.heic')
        self.assertEqual(path.read_bytes(),before)
        self.assertFalse(list(self.root.glob('.__image_tool_metadata_*')))


    @unittest.skipUnless(image_metadata.status()['ready'],'ExifTool integration')
    def test_bad_heic_thumbnail_ifd_is_repaired_and_all_dates_verified(self):
        from pillow_heif import register_heif_opener
        from app.image_codecs import open_image
        register_heif_opener()
        exif=Image.Exif();exif[271]='test camera';exif[306]='2020:01:02 03:04:05'
        exif[34665]={36867:'2020:01:02 03:04:05',36868:'2020:01:02 03:04:05'}
        raw=bytearray(exif.tobytes());order='big' if raw[6:8]==b'MM' else 'little'
        ifd=6+int.from_bytes(raw[10:14],order);count=int.from_bytes(raw[ifd:ifd+2],order)
        pointer=ifd+2+12*count;raw[pointer:pointer+4]=(0xffffff00).to_bytes(4,order)
        path=self.root/'bad-thumbnail.JPG';Image.new('RGB',(90,60),'teal').save(path,format='HEIF',exif=bytes(raw))
        with open_image(path) as picture:before=picture.convert('RGB').tobytes()
        image_metadata.write(path,datetime(2024,1,2,3,4,5),'fixed','group')
        with open_image(path) as picture:
            result=picture.getexif()
            self.assertEqual(result.get_ifd(34665)[36867],'2024:01:02 03:04:05')
            self.assertEqual(result[271],'test camera')
            self.assertEqual(picture.convert('RGB').tobytes(),before)
