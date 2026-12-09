import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from PIL import Image
from app import image_features as features, image_similarity as similarity, image_tool as images


class GridFeatureTests(unittest.TestCase):
    def test_perimeter_rule_coexists_with_center_and_respects_cutoffs(self):
        left=np.eye(40,dtype=np.float32)[:17];right=np.eye(40,dtype=np.float32)[17:34]
        right[16]=.96*left[1]+.28*right[16]
        p={'grid_size':4,'global_weight':0.,'aligned_weight':1.,'coverage_weight':0.,'threshold':.6,
           'block_thresholds':[.25]*16,'block_match_ratio':.55,'center_priority':True,'center_threshold':.65,'center_match_ratio':.75,
           'edge_priority':True,'edge_threshold':.95}
        self.assertAlmostEqual(float(features.scores(left,right,p)),.96,places=6)
        self.assertAlmostEqual(float(features.scores(right,left,p)),.96,places=6)
        self.assertTrue(float(features.scores(left,right,{**p,'edge_priority':False}))<.6)
        self.assertTrue(float(features.scores(left,right,{**p,'edge_threshold':.99}))<.6)
        cuts=list(p['block_thresholds']);cuts[15]=.99
        self.assertTrue(float(features.scores(left,right,{**p,'block_thresholds':cuts}))<.6)
        inside=np.eye(40,dtype=np.float32)[17:34];inside[6]=left[7]
        self.assertTrue(float(features.scores(left,inside,p))<.6,'Interior-only match is not perimeter evidence')
        batch=np.stack([right,inside,left])
        self.assertTrue(np.allclose(features.scores(left,batch,p),[features.scores(left,v,p) for v in batch]))
        self.assertEqual(len(features.edge_indices(16)),12)

    def test_central_band_shortcut_skips_edges_and_keeps_fallback(self):
        left=np.eye(40,dtype=np.float32)[:17]
        right=np.eye(40,dtype=np.float32)[17:34]
        ids=np.array(features.center_indices(16))+1
        right[ids]=left[ids]
        p={'grid_size':4,'global_weight':0.,'aligned_weight':1.,'coverage_weight':0.,'threshold':.6,
           'block_thresholds':[.25]*16,'block_match_ratio':.55,'center_priority':True,'center_threshold':.65,'center_match_ratio':.75}
        with patch.object(features,'_comparison',wraps=features._comparison) as full:
            self.assertEqual(float(features.scores(left,right,p)),1.)
            full.assert_not_called()
        plain={**p,'center_priority':False}
        self.assertTrue(float(features.scores(left,right,plain))<.6)
        sparse=np.eye(40,dtype=np.float32)[17:34];sparse[ids[:2]]=left[ids[:2]]
        self.assertTrue(float(features.scores(left,sparse,p))<.6,'Two similar tiles cannot decide the band')
        batch=np.stack([right,sparse,left])
        actual=features.scores(left,batch,p)
        self.assertTrue(np.allclose(actual,np.array([features.scores(left,v,p) for v in batch])))
        self.assertEqual(features.center_indices(9),[1,4,7])
        self.assertEqual(features.center_indices(16),[1,2,5,6,9,10,13,14])

    def test_central_shortcut_obeys_each_cutoff_and_is_symmetric(self):
        left=np.eye(40,dtype=np.float32)[:17];right=np.eye(40,dtype=np.float32)[17:34]
        ids=np.array(features.center_indices(16))+1
        right[ids]=.8*left[ids]+.6*right[ids]
        p={'grid_size':4,'global_weight':0.,'aligned_weight':1.,'coverage_weight':0.,'threshold':.6,
           'block_thresholds':[.25]*16,'block_match_ratio':.55,'center_priority':True,'center_threshold':.65,'center_match_ratio':.75}
        self.assertAlmostEqual(float(features.scores(left,right,p)),.8,places=6)
        self.assertAlmostEqual(float(features.scores(left,right,p)),float(features.scores(right,left,p)))
        p['block_thresholds']=[.9]*16
        self.assertFalse(np.isfinite(features.scores(left,right,p)))

    def test_block_cutoff_zeroes_failed_evidence_and_uses_all_blocks(self):
        matrix=np.zeros((9,9));matrix[0,0]=.7;matrix[1,1]=.4
        filtered,ratio=features.block_matches(matrix,{'block_threshold':.5})
        self.assertEqual(filtered[1,1],0)
        self.assertAlmostEqual(filtered.max(-1).mean(),.7/9)
        self.assertAlmostEqual(float(ratio),1/9)
        matrix[2,2]=.5
        filtered,_=features.block_matches(matrix,{'block_threshold':.5})
        self.assertEqual(filtered[2,2],.5,'The cutoff boundary is inclusive')

    def test_per_position_threshold_is_symmetric_and_null_inherits(self):
        matrix=np.zeros((9,9));matrix[0,1]=.7;matrix[2,3]=.7
        parameters={'block_threshold':.5,'block_thresholds':[.8]+[None]*8}
        filtered,ratio=features.block_matches(matrix,parameters)
        self.assertEqual(filtered[0,1],0)
        self.assertEqual(filtered[2,3],.7)
        reverse,reverse_ratio=features.block_matches(matrix.T,parameters)
        np.testing.assert_array_equal(reverse,filtered.T)
        self.assertAlmostEqual(float(reverse_ratio),float(ratio))

    def test_coverage_gate_blocks_one_to_many_and_rejection_is_finite_in_groups(self):
        left=np.eye(20,dtype=np.float32)[:10]
        right=np.eye(20,dtype=np.float32)[10:20];right[0]=left[0]
        right[1:]=left[1]  # All right tiles match only one left tile.
        parameters={'global_weight':1.,'aligned_weight':0.,'coverage_weight':0.,'block_threshold':.5,'block_match_ratio':.55}
        self.assertFalse(np.isfinite(features.scores(left,right,parameters)))
        group,score=similarity.choose_group(left,np.stack([right]),np.stack([right]),.5,parameters)
        self.assertIsNone(group);self.assertTrue(np.isfinite(score))
        parameters['block_threshold']=0;parameters['block_match_ratio']=0
        self.assertAlmostEqual(float(features.scores(left,right,parameters)),1)

    def test_grid_covers_every_pixel_including_odd_edges(self):
        original = np.arange(11 * 7 * 3, dtype=np.uint8).reshape(11, 7, 3)
        views = features.views(Image.fromarray(original))
        self.assertEqual(len(views), 10)
        reconstructed = np.zeros_like(original)
        for row in range(3):
            for col in range(3):
                reconstructed[row*11//3:(row+1)*11//3, col*7//3:(col+1)*7//3] = np.asarray(views[1+row*3+col])
        np.testing.assert_array_equal(reconstructed, original)

    def test_full_frame_preserves_both_edges_and_orientation(self):
        image = Image.new('RGB', (400, 100), 'green')
        image.paste('red', (0, 0, 50, 100)); image.paste('blue', (350, 0, 400, 100))
        value = features.pixels(features.views(image)[0])
        self.assertGreater(value[0, 112, 5], value[2, 112, 5])
        self.assertGreater(value[2, 112, 218], value[0, 112, 218])
        image.getexif()[274] = 6
        self.assertEqual(features.views(image)[0].size, (100, 400))

    def test_cross_position_matching_and_single_common_tile_guard(self):
        left = np.eye(20, dtype=np.float32)[:10]
        moved = left.copy(); moved[1:] = np.roll(left[1:], 3, axis=0)
        same = float(features.scores(left, left))
        shifted = float(features.scores(left, moved))
        self.assertAlmostEqual(same, 1)
        self.assertGreater(shifted, .8)
        other = np.eye(20, dtype=np.float32)[10:20]
        other[4] = left[4]
        self.assertLess(float(features.scores(left, other)), .1)
        np.testing.assert_allclose(features.scores(left, np.stack([left, moved])), [same, shifted])
        self.assertAlmostEqual(float(features.scores(moved, left)), shifted)

    def test_regional_centers_normalize_each_region_independently(self):
        value = np.arange(1, 41).reshape(10, 4)
        np.testing.assert_allclose(np.linalg.norm(features.normalize(value), axis=-1), np.ones(10), atol=1e-6)

    def test_descriptor_cache_is_versioned_and_changed_files_are_not_cached(self):
        class Session:
            calls = 0
            def get_inputs(self): return [SimpleNamespace(name='pixel_values')]
            def get_outputs(self): return [SimpleNamespace(name='last_hidden_state')]
            def run(self, _, inputs):
                self.calls += 1
                return [np.ones((len(inputs['pixel_values']), 257, 384), dtype=np.float32)]
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory); path = base/'test.png'
            Image.new('RGB', (90, 60), 'teal').save(path)
            stamp = images.fingerprint(path); session = Session()
            with patch.object(images, 'DB_FILE', base/'library.sqlite3'), patch.object(features.dinov2, '_get_session', return_value=session), patch.object(features.dinov2, 'version', return_value='model-test'):
                first = features.descriptor(path, stamp)
                self.assertEqual(first.shape, (10, 384))
                np.testing.assert_allclose(np.linalg.norm(first, axis=-1), 1, atol=1e-6)
                np.testing.assert_array_equal(features.descriptor(path, stamp), first)
                self.assertEqual(session.calls, 5)
                with patch.object(features, 'ALGORITHM', 'different-preprocessor'), patch.object(images, 'fingerprint', return_value='changed'):
                    with self.assertRaisesRegex(ValueError, '图片已变化'):
                        features.descriptor(path, stamp)
                with images.database() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM vectors').fetchone()[0], 1)

    def test_grid_size_separates_cache_but_batch_size_reuses_it(self):
        class Session:
            batches=[]
            def get_inputs(self):return [SimpleNamespace(name='pixels')]
            def get_outputs(self):return [SimpleNamespace(name='pooler_output')]
            def run(self,_,inputs):
                self.batches.append(len(inputs['pixels']))
                return [np.ones((len(inputs['pixels']),384),dtype=np.float32)]
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory);path=base/'grid.png';Image.new('RGB',(43,37),'teal').save(path)
            stamp=images.fingerprint(path);session=Session()
            with patch.object(images,'DB_FILE',base/'library.sqlite3'),patch.object(features.dinov2,'_get_session',return_value=session):
                self.assertEqual(features.descriptor(path,stamp,2,3).shape,(5,384))
                self.assertEqual(session.batches,[3,2])
                features.descriptor(path,stamp,2,1)
                self.assertEqual(session.batches,[3,2])
                self.assertEqual(features.descriptor(path,stamp,4,8).shape,(17,384))
                self.assertEqual(session.batches,[3,2,8,8,1])
                with images.database() as db:self.assertEqual(db.execute('SELECT count(*) FROM vectors').fetchone()[0],2)


if __name__ == '__main__':
    unittest.main()
