"""Progress reflects actual work while JSONL match records remain unchanged."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.dedup.cache import FeatureCache
from app.dedup.cli import ScanOptions, scan
from app.dedup.web import scan_folder


class DedupProgressTests(unittest.TestCase):
    def test_content_scan_reports_all_phases_and_real_counts(self):
        with tempfile.TemporaryDirectory() as tmp, sqlite3.connect(':memory:') as db:
            root=Path(tmp)
            for name, content in [('a.mp4', b'aaaa'), ('b.mp4', b'aaaa'), ('c.mp4', b'cccc')]:
                (root/name).write_bytes(content)
            progress, records = [], []
            frames=bytes(range(256))*20  # 5 frames of 32x32, enough contrast.
            with patch('app.dedup.cli.extract_visual_feature', return_value=(5,frames)):
                scan(ScanOptions([root]),FeatureCache(db),records.append,progress=progress.append)
            self.assertEqual(list(dict.fromkeys(p['phase'] for p in progress)),['discover','hash','frames','compare'])
            for phase in ['hash','frames']:
                entries=[p for p in progress if p['phase']==phase]
                self.assertEqual(entries[-1]['completed'],3)
                self.assertEqual(entries[-1]['total'],3)
                self.assertEqual([p['completed'] for p in entries],sorted(p['completed'] for p in entries))
            self.assertEqual(progress[-1]['phase'],'compare')
            self.assertEqual(progress[-1]['completed'],2)
            self.assertIsNone(progress[-1]['total'])
            self.assertEqual(records[-1]['type'],'summary')
            self.assertTrue(all(p['type'] in ('exact','visual','summary') for p in records))

    def test_web_exact_scan_includes_review_and_relative_current_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); folder=root/'sub';folder.mkdir()
            for name in ['a.mp4','b.mp4']:
                (folder/name).write_bytes(b'same video content')
            updates=[]
            with (patch('app.dedup.web.default_cache',return_value=root/'cache.sqlite3'),
                  patch('app.dedup.web.inspect_video',return_value={})):
                result,review=scan_folder(root,folder,.96,True,progress=updates.append)
            self.assertEqual(list(dict.fromkeys(p['phase'] for p in updates)),['discover','hash','review'])
            self.assertEqual(updates[-1]['completed'],2)
            self.assertEqual(updates[-1]['total'],2)
            self.assertTrue(updates[-1]['current'].startswith('sub/'))
            self.assertFalse(any(str(root) in p['current'] for p in updates))
            self.assertEqual(len(result['matches']),1)

    def test_unreadable_hash_still_advances_completed_count(self):
        with tempfile.TemporaryDirectory() as tmp, sqlite3.connect(':memory:') as db:
            root=Path(tmp)
            for name in ['a.mp4','b.mp4']:(root/name).write_bytes(b'same')
            progress=[]
            with (patch('app.dedup.cli.full_digest',side_effect=OSError('unreadable')),
                  self.assertLogs('app.dedup.cli',level='WARNING')):
                scan(ScanOptions([root],exact_only=True),FeatureCache(db),lambda r:None,progress=progress.append)
            self.assertEqual(progress[-1]['completed'],2)
            self.assertEqual(progress[-1]['total'],2)
