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
        """各引擎结果按 rule 独立存储：重跑一个引擎不得覆盖其它引擎的分数与检测框。"""
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            video = directory / "sample.mp4"
            video.touch()
            store: dict = {}
            calls = []

            async def submit(*args):
                await args[-1](lambda progress: None)
                return SimpleNamespace(id="task", status="done")

            def score(path, grouped):
                results = {}
                for rule, labels in grouped.items():
                    calls.append(rule)
                    boxes = [] if rule == "vision" else [{"t": 1, "objects": [{"name": "face" if rule == "face" else "person", "box": [0, 0, .5, .5], "score": .8}]}]
                    results[rule] = {"scores": {labels[0]["id"]: .8}, "boxes": boxes, "labels": main.detectors.label_signatures(labels)}
                return results, {}

            labels = [{"id": "v", "name": "海边", "rule": "vision"}, {"id": "o", "name": "汽车", "rule": "object"}, {"id": "f", "name": "人脸", "rule": "face"}]
            with (patch.object(main, "safe_resolve", return_value=directory),
                  patch.object(main, "get_root", return_value=directory),
                  patch.object(main, "rel_posix", return_value=""),
                  patch.object(main.detectors, "status", return_value={"engines": {
                      "clip": {"ready": True, "reason": "", "signature": "m"},
                      "object": {"ready": True, "reason": "", "signature": "m"},
                      "face": {"ready": True, "reason": "", "signature": "m"}}}),
                  patch.object(main.vocabulary, "list_labels", return_value=labels),
                  patch.object(main.detection_store, "read", side_effect=lambda p, m=None: store.get("read", {})),
                  patch.object(main.detection_store, "save", side_effect=lambda p, m, results: store.setdefault("saved", {}).update(results)),
                  patch.object(main.detection_store, "fingerprint", return_value="fp"),
                  patch.object(main.detectors, "score_video", side_effect=score),
                  patch.object(main.queue, "submit", side_effect=submit)):
                await main.run_ai_scan(main.AIScanReq())
            # 每个引擎各写一行，互不覆盖。
            self.assertEqual(set(store["saved"]), {"vision", "object", "face"})
            self.assertEqual(calls, ["vision", "object", "face"])

    async def test_cached_engine_is_skipped_and_force_recomputes(self):
        """签名一致的引擎命中缓存不重跑；force=True 时强制重算。"""
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            video = directory / "sample.mp4"
            video.touch()
            calls = []

            async def submit(*args):
                await args[-1](lambda progress: None)
                return SimpleNamespace(id="task", status="done")

            def score(path, grouped):
                rule, labels = next(iter(grouped.items()))
                calls.append(rule)
                return {rule: {"scores": {labels[0]["id"]: 0.8}, "boxes": [], "labels": {labels[0]["id"]: "sig"}}}, {}

            labels = [{"id": "v", "name": "海边", "rule": "vision"}]
            cached = {"vision": {"signature": "sig", "payload": {"scores": {"v": .5}, "labels": {"v": "sig"}}}}
            with (patch.object(main, "safe_resolve", return_value=directory),
                  patch.object(main, "get_root", return_value=directory),
                  patch.object(main, "rel_posix", return_value=""),
                  patch.object(main.detectors, "status", return_value={"engines": {
                      "clip": {"ready": True, "reason": "", "signature": "m"}}}),
                  patch.object(main.vocabulary, "list_labels", return_value=labels),
                  patch.object(main.detection_store, "read", return_value=cached),
                  patch.object(main.detectors, "scan_signature", return_value="sig"),
                  patch.object(main.detection_store, "save"),
                  patch.object(main.detection_store, "fingerprint", return_value="fp"),
                  patch.object(main.detectors, "score_video", side_effect=score),
                  patch.object(main.queue, "submit", side_effect=submit)):
                await main.run_ai_scan(main.AIScanReq())
                self.assertEqual(calls, [])
                await main.run_ai_scan(main.AIScanReq(force=True))
                self.assertEqual(calls, ["vision"])
