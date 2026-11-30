import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from app.dedup.cache import VideoFile
from app.dedup.review import Review
from app.dedup.session import load_review, save_review


class PersistedReviewTests(unittest.TestCase):
    def make_review(self, root):
        files={}
        for name in ['a.mp4','b.mp4','c.mp4']:
            target=root/name;target.write_bytes(b'test video duplicate')
            files[name]=VideoFile.read(target)
        return Review(root,files,[tuple(files)],{name:[0] for name in files})

    def state(self,root):
        return {'status':'done','root':str(root),'result':{'review_id':'original-token'}}

    def test_restart_preserves_token_and_actual_recycle_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve();review=self.make_review(root);snapshot=root/'review.json'
            save_review(snapshot,self.state(root),review)
            state,restored=load_review(snapshot,root)
            self.assertEqual(state['result']['review_id'],'original-token')
            self.assertEqual(restored.files,review.files)
            trash=root/'test-trash';trash.mkdir()
            outcome=restored.move_to_trash(['b.mp4'],lambda p:shutil.move(p,str(trash/Path(p).name)))
            self.assertEqual(outcome['deleted_paths'],['b.mp4'])
            self.assertFalse((root/'b.mp4').exists())
            self.assertTrue((root/'a.mp4').exists())
            self.assertTrue((trash/'b.mp4').exists())
            save_review(snapshot,state,restored)
            _,again=load_review(snapshot,root)
            self.assertEqual(set(again.files),{'a.mp4','c.mp4'})
            self.assertEqual(again.groups,[('a.mp4','c.mp4')])

    def test_changed_file_after_restart_is_rejected_before_any_trash_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve();review=self.make_review(root);snapshot=root/'review.json'
            save_review(snapshot,self.state(root),review)
            (root/'b.mp4').write_bytes(b'changed data')
            _,restored=load_review(snapshot,root)
            trash=Mock()
            with self.assertRaises(ValueError):restored.move_to_trash(['b.mp4'],trash)
            trash.assert_not_called()
            self.assertTrue((root/'b.mp4').exists())

    def test_other_root_and_escaping_paths_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve();snapshot=root/'review.json'
            save_review(snapshot,self.state(root),self.make_review(root))
            self.assertIsNone(load_review(snapshot,root/'other'))
            data=json.loads(snapshot.read_text(encoding='utf-8'))
            data['files']['a.mp4']['path']=str(root/'..'/'outside.mp4')
            snapshot.write_text(json.dumps(data),encoding='utf-8')
            with self.assertRaises(ValueError):load_review(snapshot,root)
