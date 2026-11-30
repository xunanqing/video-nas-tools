import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import main, smart_labels, tag_rules


class UnifiedLabelsTests(unittest.TestCase):
    def setUp(self):
        self.labels = [
            {"id": "a", "name": "AAA", "category": "scene", "rule": "filename", "enabled": True, "threshold": .9},
            {"id": "b", "name": "汽车", "category": "object", "rule": "semantic", "enabled": True, "threshold": .25},
            {"id": "c", "name": "跑步", "category": "action", "rule": "vision", "enabled": True, "threshold": .26},
            {"id": "d", "name": "4K", "category": "property", "rule": "resolution", "enabled": True},
            {"id": "e", "name": "别名", "category": "person", "rule": "filename", "enabled": True},
            {"id": "f", "name": "有人", "category": "person", "rule": "vision", "enabled": True},
        ]

    def test_old_rules_do_not_restrict_semantic_routing_and_properties_excluded(self):
        routed = smart_labels.engine_labels(self.labels, "vision")
        self.assertEqual({label["id"] for label in routed}, {"a", "b", "c", "f"})
        self.assertTrue(all(label["rule"] == "vision" for label in routed))
        self.assertEqual([l["id"] for l in smart_labels.engine_labels(self.labels, "object")], ["b"])
        self.assertEqual([l["id"] for l in smart_labels.engine_labels(self.labels, "action")], ["c"])
        self.assertEqual(smart_labels.score_threshold(self.labels[0], "vision"), .25)

    def test_all_non_properties_match_literal_names_and_disabled_labels_stay_disabled(self):
        labels = [*self.labels, {"id": "g", "name": "停用", "category": "scene", "rule": "semantic", "enabled": False}]
        with patch.object(tag_rules.vocabulary, "list_labels", return_value=labels):
            suggestions = tag_rules.suggest("AAA_汽车_跑步_别名_#停用.mp4")
        self.assertEqual({s["label_id"] for s in suggestions}, {"a", "b", "c", "e"})
        self.assertTrue(all(s["meta"]["rule"] == "filename" for s in suggestions))

    def test_semantic_scores_are_used_without_references_and_edits_invalidate_scores(self):
        label = self.labels[0]
        routed = smart_labels.engine_labels([label], "vision")[0]
        detection = {"ai_scores": {"vision": {"a": .31}},
                     "ai_score_signatures": {"vision": {"a": smart_labels.score_signature(routed)}}}
        with patch.object(tag_rules.vocabulary, "list_labels", return_value=[label]):
            suggestions = tag_rules.suggest("video.mp4", detection=detection)
        self.assertEqual(suggestions[0]["meta"]["rule"], "vision")
        self.assertEqual(suggestions[0]["confidence"], .31)
        changed = {**label, "name": "海边"}
        self.assertIsNone(smart_labels.unified_match(changed, "video.mp4", detection))

    def test_new_api_labels_need_no_reference(self):
        request = main.VocabAddReq(id="test", name="海边", category="scene")
        self.assertEqual(request.rule, "semantic")
        self.assertEqual(request.references, [])
        self.assertEqual(request.threshold, .25)


class UnifiedScanTests(unittest.IsolatedAsyncioTestCase):
    async def test_enabled_legacy_filename_label_is_scored_by_clip_and_cached_with_signature(self):
        label = {"id": "a", "name": "海边", "category": "scene", "rule": "filename",
                 "enabled": True, "threshold": .9}
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "video.mp4").touch()
            data, routed = {}, []
            async def submit(*args):
                await args[-1](lambda progress: None)
                return SimpleNamespace(id="task", status="done")
            def score(path, labels, collect):
                routed.extend(labels)
                return {"vision": {"a": .31}}, []
            with (patch.object(main, "safe_resolve", return_value=directory),
                  patch.object(main, "rel_posix", return_value=""),
                  patch.object(main.vocabulary, "list_labels", return_value=[label]),
                  patch.object(main.detectors, "status", return_value={"engines": {"clip": {"ready": True}}}),
                  patch.object(main.detectors, "score_video", side_effect=score),
                  patch.object(main, "_detections_load", side_effect=lambda: data.copy()),
                  patch.object(main, "_detections_save", side_effect=lambda value: data.update(value)),
                  patch.object(main.queue, "submit", side_effect=submit)):
                await main.run_ai_scan(main.AIScanReq(engine="clip"))
                await main.run_ai_scan(main.AIScanReq(engine="clip"))
            self.assertEqual(len(routed), 1, "unchanged scores should be reused")
            self.assertEqual(routed[0]["rule"], "vision")
            result = next(iter(data.values()))["result"]
            with patch.object(tag_rules.vocabulary, "list_labels", return_value=[label]):
                suggestions = tag_rules.suggest("video.mp4", detection=result)
            self.assertEqual(suggestions[0]["name"], "海边")
            self.assertEqual(suggestions[0]["confidence"], .31)
