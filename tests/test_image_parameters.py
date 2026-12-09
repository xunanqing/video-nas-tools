import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
from PIL import Image
from pydantic import ValidationError
from app import config, image_tool as images, image_similarity as similarity, image_similarity_settings as settings


class ParameterTests(unittest.TestCase):
    def test_invalid_parameters_rejected(self):
        for change in [dict(global_weight=.9),dict(grid_size=1),dict(grid_size=2.5),dict(scan_limit=-1),
                       dict(inference_batch=9),dict(group_check='unknown'),dict(threshold=float('nan')),dict(unexpected=True),
                       dict(block_threshold=-.1),dict(block_match_ratio=1.1),dict(block_thresholds=[.5]),
                       dict(block_thresholds=[float('nan')]*9),dict(block_thresholds=[1.2]*9),
                       dict(center_threshold=-.1),dict(center_match_ratio=1.1),dict(edge_threshold=float('nan')),
                       dict(color_similarity_min=1.1),dict(color_similarity_min=float('nan')),
                       dict(scale_threshold=1.1),dict(scale_global_min=-.1),dict(scale_min_gain=float('nan')),
                       dict(candidate_lookback=-1),dict(candidate_lookback=1.5),dict(candidate_lookback=10001)]:
            with self.subTest(change=change), self.assertRaises(ValidationError):
                settings.SimilarityParameters(**{**settings.defaults(),**change})

    def test_individual_block_thresholds_persist_and_grid_changes_require_reset(self):
        with tempfile.TemporaryDirectory() as directory,patch.object(config,'SETTINGS_FILE',Path(directory)/'settings.json'):
            value={**settings.defaults(),'block_thresholds':[None]*7+[.45,None]}
            self.assertEqual(settings.save(value),value)
            self.assertEqual(settings.load()['block_thresholds'][7],.45)
            with self.assertRaises(ValidationError):settings.save({**value,'grid_size':4})
            self.assertEqual(settings.save({**value,'grid_size':4,'block_thresholds':[]})['grid_size'],4)

    def test_weights_and_group_check_reach_scoring(self):
        left = np.eye(20, dtype=np.float32)[:10]
        shifted = left.copy(); shifted[1:] = np.roll(left[1:], 3, axis=0)
        parameters = {**settings.defaults(),'global_weight':0.,'aligned_weight':1.,'coverage_weight':0.}
        self.assertAlmostEqual(float(similarity.image_features.scores(left,shifted,parameters)),0.)
        parameters.update(aligned_weight=0.,coverage_weight=1.)
        self.assertAlmostEqual(float(similarity.image_features.scores(left,shifted,parameters)),1.)
        value=np.array([0.,1.]);heads=np.array([[1.,0.]]);centers=np.array([[0.,1.]])
        for mode, expected in [('both',None),('head',None),('center',0)]:
            parameters['group_check']=mode
            self.assertEqual(similarity.choose_group(value,heads,centers,.5,parameters)[0],expected)

    def test_head_and_center_modes_skip_unused_comparison(self):
        value=np.array([1.,0.]);heads=np.array([[1.,0.]]);centers=np.array([[0.,1.]])
        actual=similarity.image_features.scores
        for mode,count in [('head',1),('center',1),('both',2)]:
            with patch.object(similarity.image_features,'scores',wraps=actual) as scoring:
                similarity.choose_group(value,heads,centers,.5,{**settings.defaults(),'group_check':mode})
                self.assertEqual(scoring.call_count,count)

    def test_saved_parameters_persist_and_scan_snapshot_does_not_change(self):
        with tempfile.TemporaryDirectory() as directory:
            base=Path(directory).resolve();root=base/'photos';root.mkdir()
            for i in range(3):Image.new('RGB',(40,30),'teal').save(root/f'{i}.jpg')
            with patch.object(config,'SETTINGS_FILE',base/'settings.json'),patch.object(images,'DB_FILE',base/'library.sqlite3'),patch.object(images,'BASE',base/'cache'):
                config.save_settings({'image_root':str(root),'unrelated':'preserve'})
                parameters={**settings.defaults(),'grid_size':2,'scan_limit':2,'threshold':.3}
                settings.save(parameters)
                self.assertEqual(settings.load(),parameters)
                self.assertEqual(config.load_settings()['unrelated'],'preserve')
                calls=[]
                def vector(path,stamp,engine,snapshot):
                    calls.append(dict(snapshot))
                    settings.save({**parameters,'grid_size':4,'scan_limit':1,'threshold':.9})
                    return np.tile([1.,0.],(5,1))
                with patch.object(similarity,'status',return_value={'ready':True,'engine':'dinov2'}),patch.object(similarity,'vector',side_effect=vector):
                    job=images.new_job(root,'scan');similarity.scan(root,job,'',True)
                self.assertEqual(len(calls),2)
                self.assertTrue(all(call==parameters for call in calls))
                self.assertEqual(job['parameters'],parameters)
                record=images.get_record(job['similarity_id'],root)
                self.assertEqual(record['parameters'],parameters)
                self.assertEqual(record['scan_limit'],2)
                result=similarity.results(root,images.library(root)['items'])
                self.assertEqual(result['parameters'],parameters)
                merged=similarity.merge(root,['0.jpg','1.jpg'],result['id'])
                self.assertEqual(merged['parameters'],parameters)
                self.assertEqual(settings.load()['grid_size'],4)
                settings.save({**parameters,'scan_limit':0})
                with patch.object(similarity,'status',return_value={'ready':True,'engine':'dinov2'}),patch.object(similarity,'vector',return_value=np.tile([1.,0.],(5,1))):
                    job=images.new_job(root,'scan');similarity.scan(root,job,'',True)
                self.assertEqual(job['total'],1)
                self.assertEqual(job['skipped_count'],2)
                self.assertIsNone(job['scan_limit'])

    def test_api_settings_no_scan_and_busy_is_rejected(self):
        from app import image_api
        from fastapi import HTTPException
        with tempfile.TemporaryDirectory() as directory,patch.object(config,'SETTINGS_FILE',Path(directory)/'settings.json'),patch.object(image_api,'active',None):
            value=settings.SimilarityParameters(grid_size=4,threshold=.25)
            result=asyncio.run(image_api.set_similarity_parameters(value))
            self.assertEqual(result['parameters']['grid_size'],4)
            self.assertIsNone(image_api.active)
            self.assertEqual(asyncio.run(image_api.similarity_parameters())['parameters'],value.model_dump())
            class Running:
                def done(self):return False
            with patch.object(image_api,'active',Running()),self.assertRaises(HTTPException) as caught:
                asyncio.run(image_api.set_similarity_parameters(value))
            self.assertEqual(caught.exception.status_code,409)


if __name__=='__main__':unittest.main()
