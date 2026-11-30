import unittest

import numpy as np

from app import detectors


class BoxTests(unittest.TestCase):
    def test_nms_preserves_separate_objects_and_different_classes(self):
        items = [
            {"name": "car", "score": .9, "box": [.1, .1, .4, .4]},
            {"name": "car", "score": .8, "box": [.11, .11, .41, .41]},
            {"name": "car", "score": .7, "box": [.6, .6, .9, .9]},
            {"name": "person", "score": .6, "box": [.1, .1, .4, .4]},
        ]
        result = detectors.suppress_duplicate_boxes(items)
        self.assertEqual([obj["score"] for obj in result], [.9, .7, .6])

    def test_pixel_face_and_normalized_object_coordinates(self):
        face = np.zeros((1, 5, 100), dtype=np.float32)
        face[0, :, 0] = [320, 320, 128, 128, .9]
        face[0, :, 1] = [321, 321, 128, 128, .8]
        scores, result = detectors._decode_detections(face, face_only=True)
        self.assertEqual(len(result), 1)
        np.testing.assert_allclose(result[0]["box"], [.5, .5, .2, .2])
        coco = np.zeros((1, 84, 100), dtype=np.float32)
        coco[0, :4, 0] = [.5, .5, .2, .2]
        coco[0, 4, 0] = .9
        _, coco_boxes = detectors._decode_detections(coco)
        np.testing.assert_allclose(coco_boxes[0]["box"], [.5, .5, .2, .2])

    def test_legacy_preview_filters_broken_face_and_duplicate_object_boxes(self):
        items = [{"name": "car", "score": .9, "box": [0, 0, .5, .5]},
                 {"name": "car", "score": .8, "box": [.01, 0, .5, .5]},
                 {"name": "face", "score": .95, "box": [0, 0, 1, 1]}]
        result = detectors.clean_preview_frames({"ai_boxes": [{"t": 1, "objects": items}]})
        self.assertEqual([obj["name"] for obj in result[0]["objects"]], ["car"])
