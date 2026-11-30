"""Opt-in real ONNX/FFmpeg smoke test, isolated from user settings and labels.

VIDEO_NAS_DINOV2_SMOKE=1 python -m unittest discover -s tests -p test_dinov2_integration.py -v
"""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import detection_store, dinov2, main, tag_store, vocabulary
from app.config import media_tools
from app.dedup.media import run_tool
from app.task_queue import TaskQueue


@unittest.skipUnless(os.environ.get("VIDEO_NAS_DINOV2_SMOKE") == "1", "opt-in real model smoke test")
class RealModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_reference_scan_suggestions_and_explicit_adoption(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ffmpeg = media_tools()[0]
            for name, source in (("source.mp4", "testsrc2"), ("different.mp4", "smptebars")):
                run_tool(ffmpeg, ["-f", "lavfi", "-i", f"{source}=size=640x360:rate=12:duration=3",
                                  "-c:v", "libx264", "-pix_fmt", "yuv420p", str(root / name)])
            run_tool(ffmpeg, ["-i", str(root / "source.mp4"), "-vf", "scale=320:180",
                              "-c:v", "libx264", "-crf", "30", str(root / "transcoded.mp4")])
            vocab = root / "vocabulary.json"
            vocab.write_text(json.dumps({"version": 4, "labels": {}}))
            queue = TaskQueue()
            with (patch.object(main, "get_root", return_value=root),
                  patch.object(dinov2, "get_root", return_value=root),
                  patch.object(main, "queue", queue),
                  patch.object(vocabulary, "VOCAB_FILE", vocab),
                  patch.object(detection_store, "DB_FILE", root / "detections.sqlite3"),
                  patch.object(detection_store, "LEGACY_FILE", root / "detections.json"),
                  patch.object(tag_store, "TAGS_FILE", root / "tags.json"),
                  patch.object(dinov2, "CACHE_FILE", root / "vectors.sqlite3")):
                await main.add_vocabulary(main.VocabAddReq(
                    id="aaa", name="AAA", category="scene", rule="dinov2", threshold=.8,
                    references=[{"path": "source.mp4", "time": 1}]))
                response = await main.run_ai_scan(main.AIScanReq(engine="dinov2"))
                task = queue.get(response["taskId"])
                async with asyncio.timeout(60):
                    while task.status not in ("done", "failed"):
                        await asyncio.sleep(.1)
                self.assertEqual(task.status, "done", task.error)
                hits = {}
                for name in ("source.mp4", "transcoded.mp4", "different.mp4"):
                    suggestions, _ = await main._suggest_for(root / name, name)
                    hits[name] = [s["name"] for s in suggestions]
                self.assertEqual(hits, {"source.mp4": ["AAA"], "transcoded.mp4": ["AAA"], "different.mp4": []})
                self.assertFalse(tag_store.get("transcoded.mp4"))
                await main.add_tag(main.TagReq(path="transcoded.mp4", name="AAA", source="auto",
                                                confidence=.95, label_id="aaa"))
                self.assertEqual(tag_store.get("transcoded.mp4")[0]["name"], "AAA")
                self.assertEqual(len(vocabulary.get("aaa")["references"]), 1)
