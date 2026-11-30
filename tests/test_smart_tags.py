import asyncio
import contextlib
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app import config, detection_store, detectors, main, tag_store, vocabulary
from app.dedup import media
from app.task_queue import TaskQueue


class SmartTagTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / "library"
        self.root.mkdir()
        self.video = self.root / "sample.mp4"
        self.video.write_bytes(b"fixture")
        self.queue = TaskQueue()
        for module, attr, value in (
            (config, "SETTINGS_FILE", self.base / "settings.json"),
            (tag_store, "TAGS_FILE", self.base / "tags.json"),
            (vocabulary, "VOCAB_FILE", self.base / "vocabulary.json"),
            (detection_store, "DB_FILE", self.base / "detections.sqlite3"),
            (detection_store, "LEGACY_FILE", self.base / "detections.json"),
            (main, "queue", self.queue),
        ):
            mocker = patch.object(module, attr, value)
            mocker.start()
            self.addCleanup(mocker.stop)
        config.set_root(str(self.root))

    async def await_task(self, submission):
        task = self.queue.get(submission["taskId"])
        async with asyncio.timeout(3):
            while task.finished_at is None:
                await asyncio.sleep(0.005)
        return task

    async def test_cache_follows_prompts_and_preserves_independent_results(self):
        enabled = vocabulary.list_labels(enabled_only=True)
        label = next(label for label in enabled if label["id"] == "person")
        engines = {
            "clip": {"ready": True, "signature": "model-a"},
            "action": {"ready": False, "reason": "missing"},
            "object": {"ready": False, "reason": "missing"},
        }

        def recognize(path, grouped):
            return ({"vision": {"scores": {"person": 0.85}, "boxes": [],
                                "labels": detectors.label_signatures(grouped["vision"])}}, {})

        with patch.object(detectors, "status", return_value={"engines": {
            **engines, "face": {"ready": False, "reason": "missing"},
        }}), patch.object(detectors, "score_video", side_effect=recognize) as model:
            first = await self.await_task(await main.run_ai_scan(main.AIScanReq()))
            self.assertEqual(first.result["engines"]["vision"]["scored"], 1)
            self.assertEqual(first.result["engines"]["object"]["skipped"], 1)
            cached = await self.await_task(await main.run_ai_scan(main.AIScanReq()))
            self.assertEqual(cached.result["engines"]["vision"]["cached"], 1)
            vocabulary.update(label["id"], {"threshold": .8})
            await self.await_task(await main.run_ai_scan(main.AIScanReq()))
            self.assertEqual(model.call_count, 1)
            vocabulary.update(label["id"], {"prompts": ["an edited prompt"]})
            self.assertNotIn("person", main._detection_for(self.video).get("ai_scores", {}).get("vision", {}))
            await self.await_task(await main.run_ai_scan(main.AIScanReq()))
            self.assertEqual(model.call_count, 2)
            engines["clip"]["signature"] = "model-b"
            await self.await_task(await main.run_ai_scan(main.AIScanReq()))
            await self.await_task(await main.run_ai_scan(main.AIScanReq(force=True)))
            self.assertEqual(model.call_count, 4)
        with patch.object(main.ff, "detect_media", new=AsyncMock(return_value={"types": ["black"], "black": []})):
            await self.await_task(await main.run_detection(main.DetectReq(path=self.video.name, types=["black"])))
        result = (await main.get_detection(self.video.name))["result"]
        self.assertEqual(result["black"], [])
        self.assertEqual(result["ai_scores"]["vision"]["person"], .85)

    async def test_failure_is_reported_and_not_cached(self):
        state = {"engines": {engine: {"ready": False, "reason": "bad weights"}
                             for engine in detectors.ENGINE_RULE}}
        with patch.object(detectors, "status", return_value=state):
            with self.assertRaises(HTTPException) as failure:
                await main.run_ai_scan(main.AIScanReq())
            self.assertEqual(failure.exception.status_code, 503)
            state["engines"]["clip"] = {"ready": True, "signature": "test"}
            with patch.object(detectors, "score_video", return_value=({}, {"vision": "bad frame"})):
                task = await self.await_task(await main.run_ai_scan(main.AIScanReq()))
            self.assertEqual(task.status, "failed")
            self.assertEqual(task.result["engines"]["vision"]["failed"], 1)
            self.assertEqual(task.result["errors"][0]["error"], "bad frame")
            self.assertEqual(detection_store.read(self.video), {})

    async def test_legacy_migration_feedback_rename_and_root_isolation(self):
        st = self.video.stat()
        legacy_key = f"{self.video.name}|{int(st.st_mtime * 1000)}|{st.st_size}"
        detection_store.LEGACY_FILE.write_text(json.dumps({
            legacy_key: {"result": {"types": ["black"], "black": [], "ai_scores": {"vision": {}}}}
        }))
        tag_store.TAGS_FILE.write_text(json.dumps({
            "version": 1, "items": {self.video.name: {"tags": [{"name": "旧标签", "source": "manual"}]}}
        }))
        main.migrate_media_stores()
        main.migrate_media_stores()
        self.assertEqual([tag["name"] for tag in tag_store.get(self.video.name)], ["旧标签"])
        self.assertIn("black", main._detection_for(self.video))
        self.assertNotIn("ai_scores", main._detection_for(self.video))
        original = vocabulary.get("person")["threshold"]
        req = main.TagReq(path=self.video.name, name="有人", source="auto", confidence=.6, label_id="person")
        await main.add_tag(req)
        await main.add_tag(req)
        self.assertEqual(vocabulary.get("person")["accepted"], 1)
        self.assertEqual(vocabulary.get("person")["threshold"], original)
        await main.update_vocabulary("person", main.VocabUpdateReq(changes={"name": "画面里有人"}))
        self.assertEqual(tag_store.files_with_tag("画面里有人", "person"), [self.video.name])
        self.assertEqual(tag_store.association_counts([vocabulary.get("person")]), {"person": 1})
        await main.rename_files(main.RenameReq(paths=[self.video.name], base="renamed"))
        new = self.root / "renamed_1.mp4"
        self.assertEqual(tag_store.files_with_tag("旧标签"), [new.name])
        self.assertIn("black", main._detection_for(new))
        self.assertEqual(vocabulary.samples("person")["positive"][0]["path"], new.name)
        await main.delete_tag(main.TagDeleteReq(path=new.name, name="画面里有人", source="auto"))
        await main.delete_tag(main.TagDeleteReq(path=new.name, name="画面里有人", source="auto", label_id="person"))
        self.assertEqual(vocabulary.get("person")["rejected"], 1)
        self.assertEqual(vocabulary.samples("person")["positive"], [])
        self.assertEqual(len(vocabulary.samples("person")["negative"]), 1)
        other = self.base / "other"
        other.mkdir()
        (other / new.name).write_bytes(new.read_bytes())
        await main.update_settings(main.SettingsReq(root=str(other)))
        self.assertEqual(tag_store.get(new.name), [])
        self.assertEqual(main._detection_for(other / new.name), {})
        await main.update_settings(main.SettingsReq(root=str(self.root)))
        self.assertEqual(tag_store.files_with_tag("旧标签"), [new.name])
        with contextlib.closing(sqlite3.connect(detection_store.DB_FILE)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM analysis").fetchone(), (1,))

    def test_codec_and_action_score(self):
        suggestions = tag_store.suggest("sample.mp4", {"codec": "h264"})
        self.assertIn("h264", {item["label_id"] for item in suggestions})
        self.assertEqual(detectors._action_score([.8, .25, .19]), .25)
        self.assertEqual(detectors._action_score([.9]), 0)
        self.assertEqual(detectors._label_keys(vocabulary.get("face")), {"face"})
        with patch.object(media, "run_tool", return_value=b'{"streams":[{"width":640,"height":480,"side_data_list":[{"rotation":-90}]}]}'):
            self.assertEqual(media.probe_video_size(self.video), (480, 640))

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "检测框测试需要 numpy")
    def test_same_class_boxes_are_suppressed_and_pixel_predictions_are_normalized(self):
        import numpy as np

        faces = np.array([[[320, 322, 80], [320, 322, 80], [100, 100, 40],
                           [100, 100, 40], [.9, .8, .7]]], dtype=np.float32)
        scores, boxes = detectors._decode_detections(faces, face_only=True)
        self.assertAlmostEqual(scores["face"], .9)
        self.assertEqual(len(boxes), 2)
        self.assertAlmostEqual(boxes[0]["box"][0], .5)
