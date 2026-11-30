"""Filename suggestions and independently scheduled engine cache regressions."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import main, tag_rules


class FilenameTests(unittest.TestCase):
    def test_hashtags_are_suggestions_without_saving(self):
        with patch.object(tag_rules.vocabulary, "list_labels", return_value=[]):
            suggestions = tag_rules.suggest(
                "#ROCKMAN #清妩 #夏柏 TG@datouhuiyuan1Bot (3).mp4")
        self.assertEqual({s["name"] for s in suggestions}, {"ROCKMAN", "清妩", "夏柏"})
        self.assertTrue(all(s["label_id"] is None for s in suggestions))


class EngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_separate_engines_merge_cache_and_skip_only_own_scores(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            video = directory / "sample.mp4"
            video.touch()
            data = {}
            calls = []

            async def submit(*args):
                await args[-1](lambda progress: None)
                return SimpleNamespace(id="task", status="done")

            def score(path, labels, collect):
                rule = labels[0]["rule"]
                calls.append(rule)
                boxes = [] if rule == "vision" else [{"t": 1, "objects": [{"name": "face" if rule == "face" else "person", "box": [0, 0, .5, .5], "score": .8}]}]
                return {rule: {labels[0]["id"]: 0.8}}, boxes

            labels = [{"id": "v", "rule": "vision"}, {"id": "o", "rule": "object"}, {"id": "f", "rule": "face"}]
            with (patch.object(main, "safe_resolve", return_value=directory),
                  patch.object(main, "rel_posix", return_value=""),
                  patch.object(main.detectors, "status", return_value={"engines": {
                      "clip": {"ready": True}, "object": {"ready": True}, "face": {"ready": True}}}),
                  patch.object(main.vocabulary, "list_labels", return_value=labels),
                  patch.object(main, "_detections_load", side_effect=lambda: data.copy()),
                  patch.object(main, "_detections_save", side_effect=lambda value: data.update(value)),
                  patch.object(main.detectors, "score_video", side_effect=score),
                  patch.object(main.queue, "submit", side_effect=submit)):
                await main.run_ai_scan(main.AIScanReq(engine="object"))
                # Updating object boxes must not validate legacy face scores/boxes.
                next(iter(data.values()))["result"]["ai_scores"]["face"] = {"f": .7}
                await main.run_ai_scan(main.AIScanReq(engine="clip"))
                await main.run_ai_scan(main.AIScanReq(engine="object"))
                await main.run_ai_scan(main.AIScanReq(engine="face"))
                await main.run_ai_scan(main.AIScanReq(engine="face"))
            self.assertEqual(calls, ["object", "vision", "face"])
            result = next(iter(data.values()))["result"]
            self.assertEqual(set(result["ai_scores"]), {"object", "vision", "face"})
            self.assertEqual(len(result["ai_boxes"]), 1)
            self.assertEqual(len(result["ai_boxes"][0]["objects"]), 2)
            self.assertEqual(set(result["ai_box_versions"]), {"object", "face"})
