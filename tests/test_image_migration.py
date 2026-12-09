import tempfile,unittest,os
from pathlib import Path
from unittest.mock import patch
from contextlib import ExitStack
from PIL import Image
from app import image_tool as images,image_migration as migration,image_similarity,config

class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir='.testdata');self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve();self.source=self.root/'photos';self.target=self.root/'nas';self.source.mkdir();self.target.mkdir()
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        for module,key,value in [(images,'DB_FILE',self.root/'db.sqlite3'),(images,'BASE',self.root/'cache'),(config,'SETTINGS_FILE',self.root/'settings.json')]:self.stack.enter_context(patch.object(module,key,value))
        config.save_settings({'image_root':str(self.source),'keep':'yes'})
        (self.source/'nested').mkdir();Image.new('RGB',(20,30),'red').save(self.source/'nested/a.jpg')
        Image.new('RGB',(30,20),'blue').save(self.source/'b.jpg')
        (self.source/'nested/a.mov').write_bytes(b'live-photo-companion')
        (self.source/'_IMAGE_TOOL/backups').mkdir(parents=True);(self.source/'_IMAGE_TOOL/backups/old.jpg').write_bytes(b'backup')
        (self.source/'empty').mkdir()
        data=images.library(self.source)
        record={'id':'groups','kind':'similarity','root':str(self.source),'state':'done','engine':'manual','threshold':.5,'groups':[{'id':'g','name':'g','state':'confirmed','method':'manual','paths':[p['path'] for p in data['items']],'fingerprints':{p['path']:p['fingerprint'] for p in data['items']},'first':'b.jpg','date':'2024-01-01'}]}
        images.save_record(record)
        self.hashes={p.relative_to(self.source).as_posix():images.file_hash(p) for p in self.source.rglob('*') if p.is_file()}
        self.times={p.relative_to(self.source).as_posix():p.stat().st_mtime_ns for p in self.source.rglob('*') if p.is_file()}
    def prepared(self):
        result=migration.plan(self.source,str(self.target));job=images.new_job(self.source,'migration');return result,job
    def test_complete_preserves_all_files_times_and_confirmed_groups(self):
        result,job=self.prepared();self.assertEqual(result['files'],3);self.assertEqual(result['photos'],2)
        migration.run(self.source,job,result['id']);destination=self.target/'photos'
        self.assertTrue((self.source/'_IMAGE_TOOL/backups/old.jpg').exists());self.assertTrue((destination/'empty').is_dir())
        self.assertFalse((destination/'_IMAGE_TOOL').exists())
        expected={p:h for p,h in self.hashes.items() if not p.startswith('_IMAGE_TOOL/')}
        self.assertEqual(expected,{p.relative_to(destination).as_posix():images.file_hash(p) for p in destination.rglob('*') if p.is_file()})
        for path,stamp in self.times.items():
            if path in expected:self.assertEqual((destination/path).stat().st_mtime_ns,stamp)
        self.assertEqual(config.load_settings()['image_root'],str(destination));self.assertEqual(config.load_settings()['keep'],'yes')
        self.assertEqual(image_similarity.results(destination,images.library(destination)['items'])['groups'][0]['state'],'confirmed')
        self.assertEqual(job['state'],'done')
    def test_pending_images_and_conflicts_are_rejected(self):
        record=images.get_record('groups',self.source);record['groups'][0]['state']='proposed';images.save_record(record)
        with self.assertRaisesRegex(ValueError,'未确认'):self.prepared()
        record['groups'][0]['state']='confirmed';images.save_record(record)
        (self.target/'photos').mkdir()
        with self.assertRaisesRegex(ValueError,'已存在'):self.prepared()
        with self.assertRaisesRegex(ValueError,'包含'):migration.plan(self.source,str(self.source/'nested'))
    def test_changed_source_after_preview_never_moves(self):
        result,job=self.prepared();(self.source/'added.txt').write_text('new')
        with self.assertRaisesRegex(ValueError,'源目录已变化'):migration.run(self.source,job,result['id'])
        self.assertTrue((self.source/'b.jpg').exists());self.assertFalse((self.target/'photos').exists())
    def test_group_change_after_preview_blocks_execution(self):
        result,job=self.prepared();record=images.get_record('groups',self.source)
        record['id']='changed';record['groups'][0]['state']='proposed';images.save_record(record)
        with self.assertRaisesRegex(ValueError,'分组结果已变化'):migration.run(self.source,job,result['id'])
        self.assertFalse((self.target/'photos').exists());self.assertTrue((self.source/'b.jpg').exists())
    def test_configuration_write_failure_can_resume_without_source_files(self):
        result,job=self.prepared()
        with patch.object(config,'save_settings',side_effect=OSError('settings locked')):
            with self.assertRaises(OSError):migration.run(self.source,job,result['id'])
        self.assertTrue(self.source.is_dir(),'Keep empty source root accessible for retry')
        self.assertFalse((self.source/'b.jpg').exists())
        migration.run(self.source,job,result['id']);self.assertEqual(job['state'],'done')
    def test_copy_failure_preserves_originals_and_can_resume(self):
        result,job=self.prepared();real=migration.copy_file;calls=[]
        def failing(source,target,progress=None):
            calls.append(source)
            if len(calls)==2:raise OSError('network disconnected')
            return real(source,target,progress)
        with patch.object(migration,'copy_file',side_effect=failing):
            with self.assertRaises(OSError):migration.run(self.source,job,result['id'])
        self.assertEqual(self.hashes,{p.relative_to(self.source).as_posix():images.file_hash(p) for p in self.source.rglob('*') if p.is_file()})
        migration.run(self.source,job,result['id']);self.assertEqual(job['state'],'done')
    def test_corrupt_target_never_removes_local_source(self):
        result,job=self.prepared();real=images.file_hash
        def bad(path):
            value=real(path)
            return 'bad' if str(path).endswith('.part') else value
        with patch.object(images,'file_hash',side_effect=bad):
            with self.assertRaisesRegex(ValueError,'校验失败'):migration.run(self.source,job,result['id'])
        self.assertTrue((self.source/'b.jpg').exists())
        migration.run(self.source,job,result['id']);self.assertEqual(job['state'],'done')
    def test_new_source_file_before_delete_stops_cleanup(self):
        result,job=self.prepared();real=migration.copy_file
        def add(source,target,progress=None):
            real(source,target,progress);(self.source/'new.txt').write_text('keep')
        with patch.object(migration,'copy_file',side_effect=add):
            with self.assertRaisesRegex(ValueError,'新增或变化'):migration.run(self.source,job,result['id'])
        self.assertTrue((self.source/'b.jpg').exists());self.assertTrue((self.source/'new.txt').exists())
    def test_resume_after_partial_local_cleanup(self):
        result,job=self.prepared();real=Path.unlink;removed=[]
        def fail(path,*args,**kwargs):
            if path.is_relative_to(self.source):
                removed.append(path)
                if len(removed)==2:raise PermissionError('locked')
            return real(path,*args,**kwargs)
        with patch.object(Path,'unlink',fail):
            with self.assertRaises(PermissionError):migration.run(self.source,job,result['id'])
        self.assertEqual(len(list((self.target/'photos').rglob('*.jpg'))),2)
        migration.run(self.source,job,result['id']);self.assertEqual(job['state'],'done')
    def test_api_task_polling_root_switch_and_job_visibility(self):
        import asyncio
        from app import image_api
        async def scenario():
            with patch.object(image_api,'active',None):
                result=await image_api.migration_plan(image_api.MigrationRequest(target=str(self.target)))
                job=await image_api.migration_execute(result['id'])
                await image_api.active
                outcome=await image_api.get_job(job['id'])
                self.assertEqual(outcome['state'],'done')
                listed=(await image_api.jobs())['jobs']
                self.assertFalse(any(r['kind']=='migration_manifest' for r in listed))
                self.assertEqual(listed[0]['kind'],'migration')
        asyncio.run(scenario())
    def test_api_retry_after_root_switch_uses_original_source(self):
        import asyncio
        from app import image_api
        destination=self.target/'photos';destination.mkdir()
        config.save_settings({'image_root':str(destination)})
        job=images.new_job(self.source,'migration');job.update(state='interrupted',destination=str(destination),manifest_id='journal');images.save_record(job)
        called=[]
        def resume(base,value,manifest_id):called.append((base,manifest_id));value['state']='done';images.save_record(value)
        async def scenario():
            with patch.object(image_api,'active',None),patch.object(migration,'run',side_effect=resume):
                self.assertEqual((await image_api.jobs())['jobs'][0]['id'],job['id'])
                await image_api.migration_retry(job['id']);await image_api.active
        asyncio.run(scenario());self.assertEqual(called,[(self.source,'journal')])

    def test_success_removes_source_tasks_and_actions_only(self):
        other=self.root/'other';other.mkdir()
        images.new_job(self.source,'scan');unrelated=images.new_job(other,'scan')
        images.save_record({'id':'old-plan','kind':'plan','root':str(self.source),'state':'done'})
        images.save_action({'id':'old-plan'},{'source':'b.jpg','stage':'applied'})
        result,job=self.prepared();migration.run(self.source,job,result['id'])
        with images.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM records WHERE root=?',(str(self.source),)).fetchone()[0],0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM actions WHERE plan_id='old-plan'").fetchone()[0],0)
        self.assertEqual(images.get_record(unrelated['id'],other)['id'],unrelated['id'])
        self.assertEqual(images.get_record(job['id'],self.target/'photos')['state'],'done')
        self.assertEqual((self.source/'_IMAGE_TOOL/backups/old.jpg').read_bytes(),b'backup')

    def test_failed_migration_keeps_previous_tasks_and_backups(self):
        previous=images.new_job(self.source,'scan');result,job=self.prepared()
        with patch.object(migration,'copy_file',side_effect=OSError('offline')):
            with self.assertRaises(OSError):migration.run(self.source,job,result['id'])
        self.assertEqual(images.get_record(previous['id'],self.source)['id'],previous['id'])
        self.assertEqual(images.get_record(result['id'],self.source)['kind'],'migration_manifest')
        self.assertEqual((self.source/'_IMAGE_TOOL/backups/old.jpg').read_bytes(),b'backup')

    def test_record_cleanup_rolls_back_actions_on_failure(self):
        import sqlite3
        images.save_record({'id':'old-plan','kind':'plan','root':str(self.source),'state':'done'})
        images.save_action({'id':'old-plan'},{'source':'b.jpg','stage':'applied'})
        with images.database() as db:
            db.execute("CREATE TRIGGER fail_cleanup BEFORE DELETE ON records WHEN OLD.id='old-plan' BEGIN SELECT RAISE(ABORT,'blocked'); END")
        job={'id':'finished','kind':'migration','root':str(self.target/'photos'),'state':'done'}
        with self.assertRaises(sqlite3.IntegrityError):migration.finish_records(self.source,job)
        with images.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records WHERE id='old-plan'").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM actions WHERE plan_id='old-plan'").fetchone()[0],1)

    def test_inventory_excludes_nested_backup_directories(self):
        (self.source/'nested/_IMAGE_TOOL').mkdir();(self.source/'nested/_IMAGE_TOOL/backup.bin').write_bytes(b'keep')
        files,dirs=migration.inventory(self.source)
        self.assertEqual(len(files),3)
        self.assertFalse(any('_IMAGE_TOOL' in entry['path'] for entry in files))
        self.assertFalse(any('_IMAGE_TOOL' in path for path in dirs))

if __name__=='__main__':unittest.main()
