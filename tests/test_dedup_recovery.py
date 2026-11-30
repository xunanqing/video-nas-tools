"""Dedup reconnects after refresh/disconnect without launching another scan."""
import asyncio
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import main


class DedupRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0
        self.result = {"summary": {"files": 2, "exact_groups": 1, "visual_pairs": 0, "errors": 0},
                       "matches": [{"paths": ["a", "b"], "path_count": 2}],
                       "files": {"a": {}, "b": {}}, "selected": ["b"]}
        self.review = SimpleNamespace(root=self.root)
        def scan(*args, **kwargs):
            self.calls += 1
            kwargs['progress']({'phase': 'frames', 'completed': 2, 'total': 5, 'current': 'sample.mp4'})
            self.started.set()
            self.release.wait(5)
            return self.result.copy(), self.review
        self.stack = ExitStack()
        for name, value in [("dedup_lock", asyncio.Lock()), ("dedup_job", None),
                            ("dedup_state", {"status": "idle"}), ("dedup_review", None)]:
            self.stack.enter_context(patch.object(main, name, value))
        self.stack.enter_context(patch.object(main, "get_root", return_value=self.root))
        self.stack.enter_context(patch.object(main, "safe_resolve", return_value=self.root))
        self.stack.enter_context(patch.object(main, "get_preferences", return_value={
            "dedup_threshold": .96, "dedup_exact_only": True, "dedup_decode_mode": "cpu",
            "dedup_excluded_dirs": [], "dedup_workers": 1}))
        self.stack.enter_context(patch.object(main, "scan_folder", side_effect=scan))
        self.stack.enter_context(patch.object(main, "save_review"))

    async def asyncTearDown(self):
        self.release.set()
        if main.dedup_job:
            await main.dedup_job
        self.stack.close()
        self.tmp.cleanup()

    async def wait_started(self):
        self.assertTrue(await asyncio.to_thread(self.started.wait, 2))

    async def test_background_refresh_reattaches_and_restores_finished_result(self):
        first = await main.dedup_scan(main.DedupReq(background=True))
        self.assertEqual(first["status"], "running")
        await self.wait_started()
        state = await main.dedup_status()
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["progress"], {"phase": "frames", "completed": 2, "total": 5, "current": "sample.mp4"})
        again = await main.dedup_scan(main.DedupReq(background=True))
        self.assertEqual(again["status"], "running")
        self.assertEqual(self.calls, 1)
        self.release.set()
        await main.dedup_job
        recovered = await main.dedup_status()
        self.assertEqual(recovered["status"], "done")
        self.assertEqual(recovered["result"]["selected"], ["b"])
        self.assertEqual(recovered["result"]["review_id"], main.dedup_review[0])
        self.assertEqual((await main.dedup_status())["result"], recovered["result"])

    async def test_disconnect_does_not_cancel_scan(self):
        request = asyncio.create_task(main.dedup_scan(main.DedupReq()))
        await self.wait_started()
        request.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await request
        self.assertFalse(main.dedup_job.cancelled())
        self.release.set()
        await main.dedup_job
        self.assertEqual((await main.dedup_status())["status"], "done")

    async def test_failed_scan_can_retry_and_other_root_cannot_restore_results(self):
        with patch.object(main, "scan_folder", side_effect=OSError("unavailable")):
            await main.dedup_scan(main.DedupReq(background=True))
            await main.dedup_job
        self.assertEqual((await main.dedup_status())["status"], "failed")
        await main.dedup_scan(main.DedupReq(background=True))
        await self.wait_started()
        with patch.object(main, "get_root", return_value=self.root / "other"):
            self.assertEqual(await main.dedup_status(), {"status": "busy"})
        self.release.set()
        await main.dedup_job
        with patch.object(main, "get_root", return_value=self.root / "other"):
            self.assertEqual(await main.dedup_status(), {"status": "idle"})

    async def test_trash_prunes_restorable_result(self):
        self.release.set()
        await main.dedup_scan(main.DedupReq())
        self.review.move_to_trash = lambda paths, trash: {"deleted_paths": paths, "errors": []}
        await main.trash_duplicates(main.DedupTrashReq(review_id=main.dedup_review[0], paths=["b"]))
        recovered = (await main.dedup_status())["result"]
        self.assertEqual(recovered["matches"], [])
        self.assertEqual(recovered["files"], {})
        self.assertEqual(recovered["selected"], [])
