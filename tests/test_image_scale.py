import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
from PIL import Image
from app import image_scale as scale, image_tool as images, config


class ScaleFeaturesTests(unittest.TestCase):
    def test_windows_obey_orientation_and_include_top_bottom_and_vertical_context(self):
        picture=Image.new('RGB',(80,120),'teal')
        exif=picture.getexif();exif[274]=6
        windows=scale.views(picture)
        self.assertEqual(len(windows),11)
        self.assertEqual(windows[0].size,(60,40))
        self.assertEqual(windows[6].size,(60,80))
        self.assertEqual(windows[-1].size,(120,40))

    def test_cache_signature_fingerprint_and_eight_window_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory);path=base/'photo.jpg'
            Image.new('RGB',(80,120),'teal').save(path)
            original=hashlib.sha256(path.read_bytes()).hexdigest();stamp=images.fingerprint(path)
            with patch.object(images,'DB_FILE',base/'cache.sqlite3'),patch.object(scale.dinov2,'version',return_value='test-model'):
                eight=np.zeros((8,384),dtype=np.float32);eight[:,0]=1
                with images.database() as db:
                    db.execute('INSERT INTO vectors VALUES (?,?,?,?)',(str(path),stamp,'dino-scale-eight-windows-v1|test-model',eight.tobytes()))
                def encode(crops,batch):
                    value=np.zeros((len(crops),384),dtype=np.float32);value[:,1]=1;return value
                with patch.object(scale.features,'encode_views',side_effect=encode) as inference:
                    value=scale.descriptor(path,stamp)
                    self.assertEqual(value.shape,(11,384))
                    self.assertEqual(len(inference.call_args.args[0]),3)
                    self.assertTrue(np.array_equal(scale.descriptor(path,stamp),value))
                    self.assertEqual(inference.call_count,1)
                    self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),original)
                    Image.new('RGB',(80,120),'orange').save(path)
                    new_stamp=images.fingerprint(path)
                    scale.descriptor(path,new_stamp)
                    self.assertEqual(len(inference.call_args.args[0]),11)
                self.assertNotEqual(hashlib.sha256(path.read_bytes()).hexdigest(),original)

    @unittest.skipUnless(os.environ.get('IMAGE_TOOL_SCALE_SMOKE')=='1','opt-in real local DINO scale test')
    def test_real_zoom_crop_matches_and_cached_windows_preserve_source(self):
        from PIL import ImageDraw
        from app import image_features, image_matching, image_similarity_settings
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory)
            picture=Image.effect_noise((320,480),35).convert('RGB');draw=ImageDraw.Draw(picture)
            draw.rectangle((60,270,180,430),fill='orange');draw.ellipse((190,310,290,460),fill='teal')
            wide=base/'wide.png';close=base/'close.png'
            picture.save(wide);picture.crop((0,240,320,480)).save(close)
            before={p:hashlib.sha256(p.read_bytes()).hexdigest() for p in [wide,close]}
            with patch.object(images,'DB_FILE',base/'cache.sqlite3'):
                window_values={p:scale.descriptor(p,images.fingerprint(p)) for p in [wide,close]}
                globals={}
                for p in [wide,close]:
                    with Image.open(p) as im:globals[p]=image_features.encode_views([im],2)[0]
                parameters={**image_similarity_settings.defaults(),'scale_priority':True,'scale_threshold':.99,'scale_global_min':0.,'scale_min_gain':0.}
                value=np.tile(globals[close],(17,1));heads=np.array([np.tile(globals[wide],(17,1))])
                index,_,evidence=image_matching.choose(value,heads,heads,.5,parameters,lambda *args:(None,0.),
                    scale_loader=lambda:window_values[close],head_scale_loader=lambda i:window_values[wide])
                self.assertEqual(index,0);self.assertEqual(evidence['rule'],'scale')
                self.assertGreater(evidence['similarity'],.999)
                self.assertEqual(evidence['box'],[0,.5,1,1])
                with patch.object(scale.features,'encode_views',side_effect=AssertionError('Cache must avoid inference')):
                    scale.descriptor(wide,images.fingerprint(wide))
                self.assertEqual(before,{p:hashlib.sha256(p.read_bytes()).hexdigest() for p in before})


if __name__=='__main__':unittest.main()
