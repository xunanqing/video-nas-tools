import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
from PIL import Image,ImageDraw
from app import image_color, image_tool as images


class ColorDescriptorTests(unittest.TestCase):
    def test_descriptor_is_cached_versioned_and_invalidated_by_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);path=root/'image.png';Image.new('RGB',(100,100),'red').save(path)
            with patch.object(images,'DB_FILE',root/'cache.sqlite3'):
                stamp=images.fingerprint(path);a=image_color.descriptor(path,stamp)
                self.assertEqual(a.shape,(2,192));self.assertTrue(np.isfinite(a).all())
                self.assertTrue(np.allclose(np.linalg.norm(a,axis=-1),1))
                with patch.object(image_color,'open_image',side_effect=AssertionError('Cache missed')):
                    self.assertTrue(np.array_equal(a,image_color.descriptor(path,stamp)))
                Image.new('RGB',(100,100),'blue').save(path)
                b=image_color.descriptor(path,images.fingerprint(path))
                self.assertLess(float(a[1]@b[1]),.6)
                with patch.object(image_color,'SIGNATURE','new-color-model'):
                    self.assertTrue(np.array_equal(b,image_color.descriptor(path,images.fingerprint(path))))

    def test_body_crop_ignores_footer_colors_without_ignoring_full_frame(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);a=root/'a.png';b=root/'b.png'
            image=Image.new('RGB',(100,100),'teal');image.save(a)
            ImageDraw.Draw(image).rectangle((0,90,99,99),fill='red');image.save(b)
            with patch.object(images,'DB_FILE',root/'cache.sqlite3'):
                da=image_color.descriptor(a,images.fingerprint(a));db=image_color.descriptor(b,images.fingerprint(b))
            self.assertTrue(np.array_equal(da[1],db[1]));self.assertFalse(np.array_equal(da[0],db[0]))
