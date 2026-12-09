import hashlib
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from PIL import Image
from app import image_tool as images, image_history as history, config


class DirectoryHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name).resolve();self.a=self.base/'photos-a';self.b=self.base/'photos-b'
        self.a.mkdir();self.b.mkdir()
        stack=ExitStack();self.addCleanup(stack.close)
        for module,key,value in [(images,'DB_FILE',self.base/'cache.sqlite3'),(images,'BASE',self.base/'cache'),(config,'SETTINGS_FILE',self.base/'settings.json')]:
            stack.enter_context(patch.object(module,key,value))
        config.save_settings({'image_root':str(self.a),'unrelated':'keep'})
        for root in [self.a,self.b]:Image.new('RGB',(80,60),'teal').save(root/'image.png')

    def scanned(self,root):
        images.library(root)
        job=images.new_job(root,'scan');job.update(state='done',completed=1,finished_at=123);images.save_record(job)
        return job

    def test_history_only_lists_scanned_roots_deduplicates_and_supports_missing_directory(self):
        images.library(self.b)
        self.assertEqual(history.history(),[])
        self.scanned(self.a);self.scanned(self.a)
        rows=history.history();self.assertEqual(len(rows),1);self.assertTrue(rows[0]['active'])
        (self.a/'image.png').unlink();self.a.rmdir()
        self.assertFalse(history.history()[0]['available'])
        history.forget(rows[0]['id']);self.assertEqual(history.history(),[])
        self.assertEqual(config.load_settings()['image_root'],'')

    def test_forget_clears_database_and_old_caches_but_preserves_modified_photos_backups_and_other_root(self):
        self.scanned(self.a);self.scanned(self.b)
        legacy=images.thumbnail(self.a,'image.png')
        plan=images.plan(self.a,['image.png'],pattern='first_seq',write_exif=False)
        images.execute(self.a,plan,images.new_job(self.a,'organize'))
        destination=plan['items'][0]['destination']
        latest=images.thumbnail(self.a,destination,2048)
        other_cache=images.thumbnail(self.b,'image.png')
        missing=str(self.a/'old-deleted.png')
        with images.database() as db:
            db.execute('DELETE FROM image_cache_files WHERE file=?',(str(legacy),))
            for root,name in [(self.a,destination),(self.b,'image.png')]:
                path=root/name;stamp=images.fingerprint(path)
                db.execute('INSERT INTO vectors VALUES (?,?,?,?)',(str(path),stamp,'test',b'vector'))
            db.execute('CREATE TABLE image_ocr (path TEXT,fingerprint TEXT,signature TEXT,data TEXT)')
            db.execute('INSERT INTO image_ocr VALUES (?,?,?,?)',(missing,'old','test','[]'))
        before={p.relative_to(self.a).as_posix():images.file_hash(p) for p in self.a.rglob('*') if p.is_file()}
        result=history.forget(history.identity(str(self.a)))
        self.assertTrue(result['cleared_current'])
        self.assertFalse(legacy.exists());self.assertFalse(latest.exists());self.assertTrue(other_cache.exists())
        self.assertEqual(before,{p.relative_to(self.a).as_posix():images.file_hash(p) for p in self.a.rglob('*') if p.is_file()})
        with images.database() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM records WHERE root=?',(str(self.a),)).fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM actions WHERE plan_id=?',(plan['id'],)).fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM images WHERE root=?',(str(self.a),)).fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM vectors').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM image_ocr').fetchone()[0],0)
        self.assertEqual([r['root'] for r in history.history()],[str(self.b)])
        self.assertEqual(config.load_settings()['unrelated'],'keep')

    def test_nested_root_keeps_shared_cache_and_other_history(self):
        nested=self.a/'nested';nested.mkdir();Image.new('RGB',(80,60),'orange').save(nested/'shared.png')
        self.scanned(self.a);self.scanned(nested)
        cache=images.thumbnail(nested,'shared.png')
        path=nested/'shared.png'
        with images.database() as db:db.execute('INSERT INTO vectors VALUES (?,?,?,?)',(str(path),images.fingerprint(path),'test',b'vector'))
        config.save_settings({**config.load_settings(),'image_root':str(nested)})
        result=history.forget(history.identity(str(self.a)))
        self.assertFalse(result['cleared_current']);self.assertTrue(cache.exists())
        self.assertEqual([r['root'] for r in history.history()],[str(nested)])
        with images.database() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM vectors').fetchone()[0],1)

    def test_cleanup_rejects_external_cache_path_without_deleting_source_or_records(self):
        self.scanned(self.a);path=self.a/'image.png';before=images.file_hash(path)
        history.register_cache(path,path)
        with self.assertRaises(ValueError):history.forget(history.identity(str(self.a)))
        self.assertEqual(images.file_hash(path),before);self.assertEqual(len(history.history()),1)
        with self.assertRaises(ValueError):history.forget('unknown')


if __name__=='__main__':unittest.main()
