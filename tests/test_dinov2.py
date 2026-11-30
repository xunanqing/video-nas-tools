"""Reference safety, cache invalidation and DINOv2 score/evidence integration."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from fastapi import HTTPException

from app import dinov2, main, tag_rules


class ReferenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_reference_validation_rejects_escape_time_and_wrong_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            video = root / "sample.mp4"
            video.touch()
            with (patch.object(main, "get_root", return_value=root),
                  patch("app.dedup.media.probe_duration", return_value=10)):
                valid = await main._validate_references([{"path": "sample.mp4", "time": 2}])
                self.assertEqual(valid, [{"path": "sample.mp4", "time": 2.0, "root": str(root)}])
                for second in (-1, 10, float("nan"), None):
                    with self.assertRaises(ValueError):
                        await main._validate_references([{"path": "sample.mp4", "time": second}])
                with self.assertRaises(HTTPException):
                    await main._validate_references([{"path": "../outside.mp4"}])
                with self.assertRaises(ValueError):
                    await main._validate_references([{"path": "sample.mp4", "root": "other"}])

    async def test_dino_task_preserves_other_engine_and_records_evidence(self):
        """DINOv2 结果按 dinov2 行独立存储，含参考画面证据，不覆盖其它引擎。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample.mp4").touch()
            store: dict = {}
            async def submit(*args):
                await args[-1](lambda progress: None)
                return SimpleNamespace(id="test", status="done")
            matches = {"aaa": {"score": .9, "time": 2, "signature": "sig"}}
            with (patch.object(main, "safe_resolve", return_value=root),
                  patch.object(main, "get_root", return_value=root),
                  patch.object(main, "rel_posix", return_value=""),
                  patch.object(main.detectors, "status", return_value={"engines": {
                      "dinov2": {"ready": True, "reason": "", "signature": "m"}}}),
                  patch.object(main.vocabulary, "list_labels", return_value=[{"id": "aaa", "rule": "dinov2"}]),
                  patch.object(main.detection_store, "read", return_value={}),
                  patch.object(main.detection_store, "save", side_effect=lambda p, m, results: store.update(results)),
                  patch.object(main.detection_store, "fingerprint", return_value="fp"),
                  patch("app.dedup.media.probe_duration", return_value=10),
                  patch.object(dinov2, "score_video", return_value=({"aaa": .9}, matches)),
                  patch.object(main.queue, "submit", side_effect=submit)):
                await main.run_ai_scan(main.AIScanReq(engine="dinov2"))
            self.assertIn("dinov2", store)
            payload = store["dinov2"][1]
            self.assertEqual(payload["scores"], {"aaa": .9})
            self.assertEqual(payload["matches"], matches)


class SimilarityTests(unittest.TestCase):
    def test_embedding_cache_closes_database_and_refreshes_changed_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "sample.mp4"
            video.write_bytes(b"one")
            session = Mock()
            session.get_inputs.return_value = [SimpleNamespace(name="pixel_values")]
            session.get_outputs.return_value = [SimpleNamespace(name="last_hidden_state")]
            session.run.return_value = [np.ones((1, 257, 384), dtype=np.float32)]
            with (patch.object(dinov2, "CACHE_FILE", root / "cache.sqlite3"),
                  patch.object(dinov2, "_get_session", return_value=session),
                  patch.object(dinov2, "_frame_pixels", return_value=np.zeros((1, 3, 224, 224)))):
                first = dinov2.embedding(video, 1)
                np.testing.assert_allclose(np.linalg.norm(first), 1, rtol=1e-6)
                np.testing.assert_array_equal(first, dinov2.embedding(video, 1))
                self.assertEqual(session.run.call_count, 1)
                video.write_bytes(b"changed")
                dinov2.embedding(video, 1)
                self.assertEqual(session.run.call_count, 2)
            # On Windows this fails if sqlite connections still hold the database open.
            (root / "cache.sqlite3").unlink()

    def test_scores_find_best_frame_with_reference_evidence(self):
        label = {"id": "aaa", "name": "AAA", "references": [{"path": "ref.mp4", "time": 1}]}
        def vector(path, second):
            return np.array([1., 0.]) if path.name == "ref.mp4" or second == 2 else np.array([0., 1.])
        with (patch("app.dedup.media.probe_duration", return_value=3),
              patch("app.dedup.media.sample_times", return_value=[1, 2]),
              patch.object(dinov2, "embedding", side_effect=vector),
              patch.object(dinov2, "resolve_reference", return_value=Path("ref.mp4")),
              patch.object(dinov2, "label_signature", return_value="sig")):
            scores, matches = dinov2.score_video(Path("target.mp4"), [label])
        self.assertEqual(scores, {"aaa": 1.0})
        self.assertEqual(matches["aaa"]["time"], 2)
        self.assertEqual(matches["aaa"]["reference_path"], "ref.mp4")

    def test_changed_reference_invalidates_suggestion(self):
        label = {"id": "aaa", "threshold": .8}
        detection = {"ai_scores": {"dinov2": {"aaa": .9}},
                     "dinov2_matches": {"aaa": {"signature": "old"}}}
        with patch.object(dinov2, "label_signature", return_value="new"):
            self.assertIsNone(tag_rules.r_dinov2(label, "target.mp4", None, detection))
        with patch.object(dinov2, "label_signature", return_value="old"):
            self.assertEqual(tag_rules.r_dinov2(label, "target.mp4", None, detection), .9)

    def test_reference_file_changes_invalidate_signature_and_wrong_root_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            video = root / "ref.mp4"
            video.write_bytes(b"a")
            label = {"references": [{"root": str(root), "path": "ref.mp4", "time": 1}]}
            with patch.object(dinov2, "get_root", return_value=root):
                first = dinov2.label_signature(label)
                video.write_bytes(b"changed")
                self.assertNotEqual(first, dinov2.label_signature(label))
            with patch.object(dinov2, "get_root", return_value=root / "elsewhere"):
                with self.assertRaises(ValueError):
                    dinov2.label_signature(label)
